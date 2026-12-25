"""The selected Foundry account: saved selection, command flags and Azure identity."""

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import secrets
import string
from typing import Any, override
from uuid import UUID

from . import foundry_azure, paths
from .foundry_azure import FoundryError
from .upstream_credentials import SAVED_FILE, saved_credentials

DEFAULT_GROUP = "rg-litellm-foundry"
GENERATED_NAME_PREFIX = "litellm-foundry-"
GENERATED_NAME_SUFFIX_LENGTH = 8


@dataclass(frozen=True)
class Target:
    """The Azure account that management commands act on."""

    subscription: str
    resource_group: str
    name: str

    @override
    def __str__(self) -> str:
        return f"{self.subscription}/{self.resource_group}/{self.name}"


def name_value(value: str) -> str:
    """Check a Foundry account name."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}[a-z0-9]", value):
        raise argparse.ArgumentTypeError(
            "must be 2-64 lowercase letters, digits or interior hyphens"
        )
    return value


def group_value(value: object) -> str:
    """Check an Azure resource group name."""
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[\w.()\-]{1,90}", value)
        or value.endswith(".")
    ):
        raise ValueError("Invalid resource group.")
    return value


def credentials_path() -> Path:
    return paths.secrets() / SAVED_FILE


def read_json_credentials() -> dict[str, Any] | None:
    """Return the saved credentials, or None if there is no file."""
    path = credentials_path()
    try:
        return saved_credentials(path.parent, [path.name])
    except OSError, ValueError:
        raise FoundryError(
            "Cannot read local Foundry credentials; check that the private file "
            "holds a JSON object and is not a link."
        ) from None


def selected_target(data: dict[str, Any] | None) -> Target | None:
    """Return the account recorded in the credentials data, if any."""
    if data is None or "target" not in data:
        return None

    target = data["target"]
    try:
        subscription, group, name = (
            target[field] for field in ("subscription", "resource_group", "name")
        )
        return Target(str(UUID(subscription)), group_value(group), name_value(name))
    except (
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
        argparse.ArgumentTypeError,
    ):
        raise FoundryError("Invalid saved Foundry target.") from None


def resolve_target(args: argparse.Namespace, *, allow_generate: bool = False) -> Target:
    """Return a Target for account operations.

    Command-line flags override the saved selection. Identity is never inferred
    from a key or endpoint. ``allow_generate`` is for deploy, which may invent a
    new account name but never silently reuses the selected one.
    """
    saved = selected_target(read_json_credentials())
    subscription = _resolve_subscription(args.subscription, saved)

    same_subscription = (
        saved is not None and subscription.casefold() == saved.subscription.casefold()
    )
    resource_group = _resolve_resource_group(
        args.resource_group, saved, same_subscription=same_subscription
    )

    name = args.name
    if name is None and saved:
        if allow_generate:
            raise FoundryError(
                "Specify --name for deploy; it will not implicitly reuse the "
                "selected Foundry account."
            )

        same_group = resource_group.casefold() == saved.resource_group.casefold()
        if not same_subscription or not same_group:
            raise FoundryError(
                "Specify --name when overriding the selected subscription or "
                "resource group."
            )
        name = saved.name

    if name is None:
        if not allow_generate:
            raise FoundryError(
                "Specify --name or select a Foundry account with "
                "'foundry-local-proxy target'."
            )
        name = _generate_name()

    return Target(subscription, resource_group, name)


def _resolve_subscription(requested: str | None, saved: Target | None) -> str:
    """Return the subscription ID, asking Azure when given a subscription name."""
    subscription = requested
    if subscription is None and saved:
        subscription = saved.subscription

    if not subscription or subscription.startswith("-") or not subscription.strip():
        raise FoundryError(
            "Specify --subscription or select a Foundry account with "
            "'foundry-local-proxy target'."
        )

    return subscription_id(subscription)


def subscription_id(value: str) -> str:
    """Return a subscription's ID, asking Azure when given its name.

    The ID is one stable identity for firewall ownership, whichever of the two
    a command was given.
    """
    try:
        return str(UUID(value))
    except ValueError:
        pass  # Not an ID, so it is a name.

    subscriptions = foundry_azure.listing(
        "/subscriptions",
        foundry_azure.SUBSCRIPTIONS_API,
        action="list the subscriptions",
    )
    matches = [
        row.get("subscriptionId")
        for row in subscriptions
        if str(row.get("displayName")).casefold() == value.casefold()
    ]

    if len(matches) != 1:
        found = "No" if not matches else "More than one"
        raise FoundryError(
            f"{found} subscription with that name is visible to this sign-in; "
            "specify its ID."
        )
    try:
        return str(UUID(matches[0]))
    except TypeError, ValueError, AttributeError:
        raise FoundryError("Could not resolve the Azure subscription ID.") from None


def _resolve_resource_group(
    requested: str | None, saved: Target | None, *, same_subscription: bool
) -> str:
    resource_group = requested

    if resource_group is None:
        if saved and not same_subscription:
            raise FoundryError(
                "Specify --resource-group and --name when overriding the selected "
                "subscription."
            )
        resource_group = saved.resource_group if saved else DEFAULT_GROUP

    try:
        return group_value(resource_group)
    except ValueError:
        raise FoundryError("Invalid Azure resource group.") from None


def _generate_name() -> str:
    alphabet = string.ascii_lowercase + string.digits
    suffix = "".join(
        secrets.choice(alphabet) for _ in range(GENERATED_NAME_SUFFIX_LENGTH)
    )
    return GENERATED_NAME_PREFIX + suffix


def group_path(target: Target) -> str:
    return (
        f"/subscriptions/{target.subscription}/resourceGroups/{target.resource_group}"
    )


def account_path(target: Target) -> str:
    """Return the account's Azure resource ID, which is also its address."""
    return (
        f"{group_path(target)}/providers/Microsoft.CognitiveServices"
        f"/accounts/{target.name}"
    )


def deployment_path(target: Target, deployment_name: str) -> str:
    """Return the address of an ARM deployment in the account's resource group."""
    return (
        f"{group_path(target)}/providers/Microsoft.Resources"
        f"/deployments/{deployment_name}"
    )


def read_account(target: Target) -> Any:
    """Return Azure's description of the account."""
    return foundry_azure.request(
        "GET",
        account_path(target),
        foundry_azure.COGNITIVE_SERVICES_API,
        action="read the account",
        sensitive=True,
    )


def list_accounts(subscription: str) -> list[Target]:
    """Return the subscription's accounts that can hold model deployments."""
    rows = foundry_azure.listing(
        f"/subscriptions/{subscription}/providers/Microsoft.CognitiveServices/accounts",
        foundry_azure.COGNITIVE_SERVICES_API,
        action="list the Foundry accounts",
    )

    accounts = []
    for row in rows:
        group = re.search(r"/resourceGroups/([^/]+)/", str(row.get("id")), re.I)
        if group and row.get("kind") in ("AIServices", "OpenAI"):
            name = str(row.get("name")).lower()
            accounts.append(Target(subscription, group[1], name))
    return sorted(accounts, key=lambda account: (account.name, account.resource_group))


def list_subscriptions() -> list[tuple[str, str]]:
    """Return the (ID, name) of each enabled subscription this sign-in can use."""
    rows = foundry_azure.listing(
        "/subscriptions",
        foundry_azure.SUBSCRIPTIONS_API,
        action="list the subscriptions",
    )
    enabled = [
        (str(row["subscriptionId"]), str(row.get("displayName")))
        for row in rows
        if row.get("subscriptionId") and row.get("state", "Enabled") == "Enabled"
    ]
    return sorted(enabled, key=lambda subscription: subscription[1].casefold())


def read_deployments(target: Target) -> list[dict[str, Any]]:
    """Return Azure's description of each model deployment in the account."""
    return foundry_azure.listing(
        f"{account_path(target)}/deployments",
        foundry_azure.COGNITIVE_SERVICES_API,
        action="list the model deployments",
    )


def account_details(
    target: Target, *, require_key_auth: bool = True
) -> tuple[Target, str]:
    """Return the account as Azure spells it, and its endpoint.

    Fails if Azure describes any account other than the one asked for.
    """
    result = read_account(target)

    try:
        match = re.fullmatch(
            r"/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/"
            r"Microsoft\.CognitiveServices/accounts/([^/]+)",
            result["id"],
            re.I,
        )
        if match is None:
            raise ValueError

        subscription, group, name = match.groups()
        subscription = str(UUID(subscription))

        expected = (target.resource_group.casefold(), target.name.casefold())
        if (group.casefold(), name.casefold()) != expected:
            raise ValueError
        if target.subscription != subscription:
            raise ValueError

        properties = result["properties"]
        subdomain = name_value(properties["customSubDomainName"].lower())
    except (
        KeyError,
        TypeError,
        AttributeError,
        ValueError,
        argparse.ArgumentTypeError,
    ):
        raise FoundryError(
            "Azure did not return the expected account identity and custom subdomain."
        ) from None

    if require_key_auth and properties.get("disableLocalAuth") is True:
        raise FoundryError("Key authentication is disabled for this Foundry account.")

    actual = Target(subscription, group, name.lower())
    return actual, f"https://{subdomain}.openai.azure.com"
