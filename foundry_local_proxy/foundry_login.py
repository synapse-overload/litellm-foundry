"""Sign-in to Azure for the account commands.

The first of these that is configured is used:

1. a service principal in the standard ``AZURE_CLIENT_ID``, ``AZURE_TENANT_ID``
   and ``AZURE_CLIENT_SECRET`` or ``AZURE_CLIENT_CERTIFICATE_PATH`` variables;
2. the sign-in saved by ``foundry login``;
3. an existing Azure CLI sign-in, if Azure CLI is installed.

The proxy itself never uses any of them: it only holds the model key.
"""

import argparse
import json
import os
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any

from . import paths
from .private_files import _reject_links, atomic_write

if TYPE_CHECKING:
    from azure.core.credentials import AccessToken, TokenCredential

ENDPOINT = "https://management.azure.com"
SCOPE = f"{ENDPOINT}/.default"

METHODS = ("device-code", "browser", "managed-identity")
DEFAULT_TENANT = "organizations"

# Azure CLI's public application, which Microsoft's own libraries also sign in
# as. Every tenant knows it, so that nobody has to register an application.
CLIENT_ID = "04b07795-8ddb-461a-bbee-02f9e1bf7b46"

BROWSER_TIMEOUT = 300
# Azure CLI can take far longer to start on a small computer than the default.
AZURE_CLI_TIMEOUT = 60

SIGN_IN_ADVICE = (
    "Not signed in to Azure, or the sign-in is no longer accepted. "
    "Run 'foundry-local-proxy login'."
)


class FoundryError(Exception):
    """An operation failed, with a message that is safe to show to the user."""


class SignInRequired(FoundryError):
    """No sign-in is configured, or Azure no longer accepts it."""

    def __init__(self) -> None:
        super().__init__(SIGN_IN_ADVICE)


def tenant_value(value: str) -> str:
    """Check a tenant ID or domain, which becomes part of the sign-in address."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", value):
        raise argparse.ArgumentTypeError("must be a tenant ID or domain name")
    return value


def login_path() -> Path:
    return paths.secrets() / "azure-login.json"


def _read_login() -> dict[str, str] | None:
    """Return the saved sign-in, or None if there is none."""
    path = login_path()
    try:
        _reject_links(path)
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except OSError, ValueError:
        data = None

    if (
        not isinstance(data, dict)
        or set(data) != {"method", "tenant", "cache"}
        or any(not isinstance(value, str) for value in data.values())
        or data["method"] not in METHODS
    ):
        raise FoundryError(
            "Cannot read the saved Azure sign-in; run 'foundry-local-proxy login'."
        )
    return data


def _save_login(method: str, tenant: str, cache: str) -> None:
    document = {"method": method, "tenant": tenant, "cache": cache}
    atomic_write(login_path(), json.dumps(document) + "\n")


class SavedLogin:
    """An access token source backed by a sign-in that this project saved.

    The refresh token is kept in the state directory next to the model key, with
    the same protection, so that it works without a desktop keyring and
    ``foundry logout`` can remove it.
    """

    def __init__(self, tenant: str, method: str, cache: str = "") -> None:
        import msal

        self.tenant = tenant
        self.method = method
        self._cache = msal.SerializableTokenCache()
        if cache:
            self._cache.deserialize(cache)
        self._application = msal.PublicClientApplication(
            CLIENT_ID,
            authority=f"https://login.microsoftonline.com/{tenant}",
            token_cache=self._cache,
        )

    def get_token(self, *scopes: str, **_options: Any) -> AccessToken:
        """Return a current access token, refreshing it if needed."""
        from azure.core.exceptions import ClientAuthenticationError

        accounts = self._application.get_accounts()
        result = (
            self._application.acquire_token_silent(list(scopes), accounts[0])
            if accounts
            else None
        )
        if not result or "access_token" not in result:
            raise ClientAuthenticationError(SIGN_IN_ADVICE)

        if self._cache.has_state_changed:
            self.save()
        return _access_token(result)

    def sign_in(self) -> str:
        """Sign in interactively and return the user name."""
        if self.method == "browser":
            result = self._application.acquire_token_interactive(
                [SCOPE], timeout=BROWSER_TIMEOUT
            )
        else:
            flow = self._application.initiate_device_flow([SCOPE])
            if "message" not in flow:
                raise _sign_in_failure(flow)
            print(flow["message"], flush=True)
            result = self._application.acquire_token_by_device_flow(flow)

        if "access_token" not in result:
            raise _sign_in_failure(result)

        self.save()
        return str(result.get("id_token_claims", {}).get("preferred_username", ""))

    def save(self) -> None:
        _save_login(self.method, self.tenant, self._cache.serialize())


def _access_token(result: dict[str, Any]) -> AccessToken:
    from azure.core.credentials import AccessToken

    return AccessToken(
        str(result["access_token"]), int(time.time()) + int(result["expires_in"])
    )


def _sign_in_failure(result: dict[str, Any]) -> FoundryError:
    """Say why Microsoft Entra ID refused, by its error name only.

    The full description repeats request details. Its AADSTS number is what an
    administrator needs in order to look the refusal up.
    """
    reason = str(result.get("error", "unknown error"))
    if codes := result.get("error_codes"):
        reason += f", AADSTS{codes[0]}"
    return FoundryError(
        f"Azure sign-in failed ({reason}). If your organization blocks this way "
        "of signing in, try another --method."
    )


def credential(subscription: str | None) -> TokenCredential:
    """Return the configured sign-in, without contacting Azure."""
    from azure.identity import (
        AzureCliCredential,
        EnvironmentCredential,
        ManagedIdentityCredential,
    )

    if _service_principal_configured():
        return EnvironmentCredential()

    saved = _read_login()
    if saved is None:
        # Naming the subscription selects the tenant that it belongs to.
        return AzureCliCredential(
            subscription=subscription, process_timeout=AZURE_CLI_TIMEOUT
        )
    if saved["method"] == "managed-identity":
        return ManagedIdentityCredential()

    return SavedLogin(saved["tenant"], saved["method"], saved["cache"])


def _service_principal_configured() -> bool:
    secrets = ("AZURE_CLIENT_SECRET", "AZURE_CLIENT_CERTIFICATE_PATH")
    return all(
        os.environ.get(name) for name in ("AZURE_CLIENT_ID", "AZURE_TENANT_ID")
    ) and any(os.environ.get(name) for name in secrets)


# --- Commands -----------------------------------------------------------------


def login(args: argparse.Namespace) -> None:
    """Sign in to Azure and save the sign-in for later commands."""
    if args.method == "managed-identity":
        _save_login(args.method, args.tenant, "")
        print("Saved: the account commands will use this machine's managed identity.")
    else:
        user = SavedLogin(args.tenant, args.method).sign_in()
        print(f"Signed in to Azure{f' as {user}' if user else ''}.")

    if _service_principal_configured():
        print(
            "Note: the service principal in the AZURE_CLIENT_ID variables still "
            "takes precedence."
        )


def logout(args: argparse.Namespace) -> None:
    """Forget the saved sign-in, including its refresh token."""
    path = login_path()
    _reject_links(path)
    try:
        path.unlink()
    except FileNotFoundError:
        print("No saved Azure sign-in.")
        return
    print("Removed the saved Azure sign-in. An Azure CLI sign-in is not affected.")
