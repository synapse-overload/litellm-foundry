"""Keep Azure credentials from following a redirect to another origin.

LiteLLM's HTTP handler builds an httpx client with ``follow_redirects=True``,
and no proxy or route setting turns that off (the choice is a constructor
argument of ``AsyncHTTPHandler``, which the Azure adapter does not expose).
httpx drops only ``Authorization`` when a redirect leaves the origin, so Azure's
``api-key`` header would be sent to whatever host a 3xx ``Location`` names.

Supplying our own client or transport instead would change transport selection
and connection management, which this project leaves to LiteLLM. The smallest
control is therefore to wrap httpx's own computation of the redirect request's
headers. ``BaseClient._redirect_headers`` is private, but every redirect of the
sync and the async client (and of LiteLLM's response-limit reader) goes through
it, and the version is pinned. A same-origin redirect is unchanged.

``install`` fails loudly if the method is missing, has another signature, is
overridden by a client class, or does not strip a credential in a probe, so an
upgrade can never silently drop the protection.
"""

from collections.abc import Callable
import inspect
from typing import Any

import httpx
from httpx import _client

CREDENTIAL_HEADERS = (
    "api-key",
    "Authorization",
    "x-api-key",
    "Ocp-Apim-Subscription-Key",
)

_MARKER = "_foundry_credential_guard"
_PARAMETERS = ["self", "request", "url", "method"]


def _origin(url: httpx.URL) -> tuple[str, str, int | None]:
    """Scheme, host and effective port: what a browser calls the origin."""
    port = url.port
    if port is None:
        port = {"http": 80, "https": 443}.get(url.scheme)
    return url.scheme, url.host, port


def guard(redirect_headers: Callable[..., httpx.Headers]) -> Callable[..., Any]:
    """Wrap httpx's ``_redirect_headers`` to drop credentials across origins.

    Any change of scheme, host or port counts, including an http to https
    upgrade of the same host, where httpx itself would keep ``Authorization``.
    """
    if getattr(redirect_headers, _MARKER, False):
        return redirect_headers

    def guarded(
        self: object, request: httpx.Request, url: httpx.URL, method: str
    ) -> httpx.Headers:
        headers = redirect_headers(self, request, url, method)

        if _origin(request.url) != _origin(url):
            for name in CREDENTIAL_HEADERS:
                # ``Headers`` compares names case-insensitively.
                headers.pop(name, None)

        return headers

    guarded.__wrapped__ = redirect_headers  # type: ignore[attr-defined]
    setattr(guarded, _MARKER, True)
    return guarded


def _check_signature(method: Callable[..., object]) -> None:
    names = list(inspect.signature(method).parameters)
    if names != _PARAMETERS:
        raise RuntimeError(
            "httpx changed BaseClient._redirect_headers"
            f" (parameters {names}, expected {_PARAMETERS}); the redirect"
            " credential guard in scripts/foundry_redirects.py needs review."
        )


def _probe(client: httpx.Client | httpx.AsyncClient) -> None:
    """Build real redirect requests and check what a client would send."""
    secrets = dict.fromkeys(CREDENTIAL_HEADERS, "probe")

    def redirected(origin: str, location: str) -> httpx.Headers:
        request = httpx.Request("POST", origin, headers=secrets)
        response = httpx.Response(307, headers={"Location": location}, request=request)
        return client._build_redirect_request(request, response).headers

    leaving = (
        ("https://one.example/a", "https://two.example/b"),
        ("https://one.example/a", "https://one.example:8443/b"),
        ("https://one.example/a", "http://one.example/b"),
        ("http://one.example/a", "https://one.example/b"),
    )
    for origin, location in leaving:
        sent = redirected(origin, location)
        leaked = [name for name in CREDENTIAL_HEADERS if name in sent]
        if leaked:
            raise RuntimeError(
                f"{type(client).__name__} still sends credential headers"
                f" {leaked} to another origin; the redirect guard is not in"
                " effect."
            )

    kept = redirected("https://one.example/a", "https://one.example/b")
    if any(name not in kept for name in CREDENTIAL_HEADERS):
        raise RuntimeError("The redirect guard removed headers on the same origin.")


def verify() -> None:
    """Raise RuntimeError unless every httpx client strips cross-origin keys."""
    for cls in (_client.BaseClient, httpx.Client, httpx.AsyncClient):
        method = getattr(cls, "_redirect_headers", None)
        if not getattr(method, _MARKER, False):
            raise RuntimeError(
                f"httpx {cls.__name__}._redirect_headers is missing, replaced or"
                " not guarded; scripts/foundry_redirects.py needs review."
            )

    for cls in (httpx.Client, httpx.AsyncClient):
        # A mock transport opens no socket; an async client holds nothing to close.
        _probe(cls(transport=httpx.MockTransport(lambda _: httpx.Response(200))))


def install() -> None:
    """Guard every httpx client in this process, once; raise RuntimeError if unsafe."""
    base = _client.BaseClient
    current = getattr(base, "_redirect_headers", None)
    if current is None:
        raise RuntimeError(
            "httpx BaseClient has no _redirect_headers; the redirect"
            " credential guard in scripts/foundry_redirects.py needs review."
        )
    if not getattr(current, _MARKER, False):
        _check_signature(current)
        base._redirect_headers = guard(current)  # type: ignore[method-assign]

    verify()
