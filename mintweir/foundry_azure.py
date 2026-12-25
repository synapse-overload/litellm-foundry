"""Azure Resource Manager requests, and IP discovery, for account operations."""

from functools import cache
import ipaddress
import re
import time
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote, urlencode, urlsplit
import urllib.request

from . import foundry_login
from .foundry_login import ENDPOINT, FoundryError

if TYPE_CHECKING:
    from azure.core.pipeline import Pipeline
    from azure.core.rest import HttpRequest, HttpResponse

# The REST API version used for each resource provider.
SUBSCRIPTIONS_API = "2022-12-01"
RESOURCES_API = "2021-04-01"
COGNITIVE_SERVICES_API = "2025-06-01"

READ_RETRIES = 3
CONNECTION_TIMEOUT = 30
READ_TIMEOUT = 120
POLL_SECONDS = 5
FINISHED_STATES = ("Succeeded", "Failed", "Canceled")

# Limits for reading error codes out of a failed request's body.
MAX_ERROR_MESSAGE = 500
MAX_ERROR_ENTRIES = 20
MAX_ERROR_DEPTH = 8
ERROR_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_.]{1,79}")

__all__ = ["AzureError", "ErrorEntry", "FoundryError"]


class ErrorEntry(NamedTuple):
    """One service error read from a response: a code and its message."""

    code: str
    message: str = ""


class AzureError(FoundryError):
    """Azure refused a request, or an operation it had accepted failed.

    ``status`` is the HTTP status, or None for an operation that failed later.
    ``entries`` holds the service error codes, outermost first, so callers can
    tell why without re-reading the response. Callers that recognise the cause
    replace the message, and the rest keep it.
    """

    def __init__(
        self,
        message: str,
        entries: tuple[ErrorEntry, ...] = (),
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.entries = entries
        self.status = status


# --- Requests -----------------------------------------------------------------


def request(
    method: str,
    path: str,
    api_version: str,
    *,
    action: str,
    query: dict[str, str] | None = None,
    body: dict[str, Any] | None = None,
    sensitive: bool = False,
) -> Any:
    """Send one Azure Resource Manager request and return its decoded JSON.

    ``path`` is a resource path, or a complete next-page link from Azure.
    ``action`` completes "Azure could not ..." in an error message. The response
    to a ``sensitive`` request holds keys or account details, so an error only
    reports its HTTP status. Returns None if the response has no body.
    """
    from azure.core.exceptions import AzureError as TransportError
    from azure.core.exceptions import ClientAuthenticationError
    from azure.core.rest import HttpRequest

    url = _url(path, api_version, query or {})
    message = HttpRequest(method, url, json=body)

    # azure-core would also repeat a POST or PATCH after some server errors. A
    # repeated write could regenerate a key twice, so only reads are retried.
    retries = READ_RETRIES if method in ("GET", "HEAD") else 0

    try:
        response = _send(message, _subscription(path), retries)
        content = response.read()
    except ClientAuthenticationError:
        raise foundry_login.SignInRequired from None
    except TransportError:
        raise FoundryError(
            f"Could not reach Azure to {action}; check the network connection."
        ) from None

    if not 200 <= response.status_code < 300:
        raise _refusal(response, action, sensitive=sensitive)
    if not content:
        return None

    try:
        return response.json()
    except ValueError:
        raise FoundryError(
            f"Azure returned invalid JSON when asked to {action}."
        ) from None


def listing(
    path: str,
    api_version: str,
    *,
    action: str,
    query: dict[str, str] | None = None,
    sensitive: bool = False,
) -> list[dict[str, Any]]:
    """Return the rows of a collection, following its next-page links."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    invalid = FoundryError(f"Azure returned an invalid list when asked to {action}.")

    while True:
        page = request(
            "GET", path, api_version, action=action, query=query, sensitive=sensitive
        )
        values = page.get("value") if isinstance(page, dict) else None
        if not isinstance(values, list) or any(
            not isinstance(row, dict) for row in values
        ):
            raise invalid
        rows.extend(values)

        link = page.get("nextLink")
        if not link:
            return rows
        if not isinstance(link, str) or link in seen:
            raise invalid
        seen.add(link)

        # The link already carries the API version and the query.
        path, query = link, None


def exists(path: str, api_version: str, *, action: str, method: str = "GET") -> bool:
    """Whether a resource exists. Any answer but found or not found is an error."""
    try:
        request(method, path, api_version, action=action, sensitive=True)
    except AzureError as error:
        if error.status == 404:
            return False
        raise
    return True


def wait_until_finished(
    path: str, api_version: str, *, action: str, sensitive: bool = False
) -> dict[str, Any]:
    """Poll a resource until its last write has finished, however it ended."""
    while True:
        resource = request("GET", path, api_version, action=action, sensitive=sensitive)

        properties = resource.get("properties") if isinstance(resource, dict) else None
        state = (
            properties.get("provisioningState")
            if isinstance(properties, dict)
            else None
        )
        if not isinstance(state, str):
            raise FoundryError(
                f"Azure did not report the state of the request to {action}."
            )
        if state in FINISHED_STATES:
            finished: dict[str, Any] = resource
            return finished

        time.sleep(POLL_SECONDS)


def _url(path: str, api_version: str, query: dict[str, str]) -> str:
    """Build a request URL, refusing to send the token to any other host."""
    if not path.startswith("/"):
        host = urlsplit(ENDPOINT).netloc
        parts = urlsplit(path)
        # Azure sometimes spells out the default port.
        if parts.scheme != "https" or parts.netloc not in (host, f"{host}:443"):
            raise FoundryError("Azure returned an unexpected next page address.")
        return path

    parameters = urlencode({"api-version": api_version, **query})
    return f"{ENDPOINT}{quote(path)}?{parameters}"


def _subscription(path: str) -> str | None:
    match = re.search(r"/subscriptions/([^/?]+)", path, re.I)
    return match[1] if match else None


def _send(message: HttpRequest, subscription: str | None, retries: int) -> HttpResponse:
    return (
        _pipeline(subscription)
        .run(
            message,
            retry_total=retries,
            connection_timeout=CONNECTION_TIMEOUT,
            read_timeout=READ_TIMEOUT,
        )
        .http_response
    )


@cache
def _pipeline(subscription: str | None) -> Pipeline[HttpRequest, HttpResponse]:
    """Return the client for one subscription, which keeps its access token.

    There is no logging policy, so that no response can reach a log, and no
    redirect policy, so that the token never follows one.
    """
    from azure.core.pipeline import Pipeline
    from azure.core.pipeline.policies import (
        BearerTokenCredentialPolicy,
        RetryPolicy,
    )
    from azure.core.pipeline.transport import RequestsTransport

    credential = foundry_login.credential(subscription)
    policies = [
        RetryPolicy(),
        BearerTokenCredentialPolicy(credential, foundry_login.SCOPE),
    ]
    return Pipeline(RequestsTransport(), policies)


def forget_sign_in() -> None:
    """Use the sign-in that was just saved instead of the one used so far."""
    _pipeline.cache_clear()


# --- Errors -------------------------------------------------------------------


def _refusal(response: HttpResponse, action: str, *, sensitive: bool) -> AzureError:
    status = response.status_code
    if sensitive:
        return AzureError(
            f"Azure could not {action} (HTTP {status}); check sign-in and permissions.",
            status=status,
        )

    try:
        entries = error_entries(response.json())
    except ValueError:
        entries = ()
    return failure(action, entries, status)


def failure(
    action: str, entries: tuple[ErrorEntry, ...], status: int | None = None
) -> AzureError:
    """Describe a refused request, or an operation that failed after acceptance."""
    details = "; ".join(f"({entry.code}) {entry.message}".strip() for entry in entries)
    if not details:
        details = f"HTTP {status}" if status else "no reason given"
    return AzureError(f"Azure could not {action}: {details}", entries, status)


def error_entries(document: Any) -> tuple[ErrorEntry, ...]:
    """Read the service error codes out of a JSON error.

    Azure nests them: a ``DeploymentFailed`` wrapper can hold the
    ``InsufficientQuota`` that matters. Only structured codes count, never one
    mentioned in a message. Entries are outermost first and de-duplicated by code.
    """
    found: list[ErrorEntry] = []
    _walk_error(document, found, MAX_ERROR_DEPTH)

    merged: dict[str, str] = {}
    for entry in found:
        if not merged.get(entry.code):
            merged[entry.code] = entry.message[:MAX_ERROR_MESSAGE]

    return tuple(ErrorEntry(code, message) for code, message in merged.items())[
        :MAX_ERROR_ENTRIES
    ]


def _walk_error(node: Any, entries: list[ErrorEntry], depth: int) -> None:
    """Read an error object and, to a bounded depth, the errors nested in it."""
    if depth <= 0 or not isinstance(node, dict):
        return

    code, message = node.get("code"), node.get("message")
    if isinstance(code, str) and ERROR_CODE.fullmatch(code):
        entries.append(ErrorEntry(code, message if isinstance(message, str) else ""))

    for key in ("error", "details", "innererror", "innerError"):
        child = node.get(key)
        for item in child if isinstance(child, list) else [child]:
            _walk_error(item, entries, depth - 1)


# --- IP addresses -------------------------------------------------------------


def ipv4(value: Any, *, public: bool = False) -> str:
    """Return ``value`` as a canonical IPv4 host address.

    With ``public``, the address must also be globally routable. Anything that
    is not a string holding an address raises FoundryError.
    """
    message = (
        "A globally routable public IPv4 address is required."
        if public
        else "A valid IPv4 host address is required."
    )

    try:
        address = ipaddress.IPv4Address(value.strip())
    except AttributeError, ValueError:
        raise FoundryError(message) from None

    routable = address.is_global and not (address.is_multicast or address.is_reserved)
    if public and not routable:
        raise FoundryError(message)

    return str(address)


def egress_ip(value: str | None = None) -> str:
    """Validate ``value``, or discover this machine's public IPv4 when omitted.

    Azure sees clients by their public address, so a rule for a private one
    would lock all of them out.
    """
    if value is None:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=10) as reply:
                value = reply.read(128).decode("ascii")
        except OSError, UnicodeError:
            raise FoundryError(
                "Could not discover public IP; specify --public-ip."
            ) from None

    return ipv4(value, public=True)
