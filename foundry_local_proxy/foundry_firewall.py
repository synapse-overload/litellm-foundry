"""Replace one explicitly managed Foundry IPv4 rule without changing other ACLs.

State is private and separate per account. Concurrent operations for the same
target are rejected. After interruption, retry with the same public_ip and old_ip.

The state file holds two things:

* ``managed``: the IP rule this checkout added and may therefore remove.
* ``pending``: a change that was started and not yet confirmed. It is either an
  ARM deployment (``deployment``, ``new``) or a rule replacement
  (``old``, ``new``, ``manage_new``).
"""

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
import hashlib
import ipaddress
import json
from pathlib import Path
import re
from typing import Any, Literal
from uuid import uuid4

from . import foundry_azure as foundry
from . import private_files
from .foundry_account import Target, account_path, deployment_path, read_account

# Version 1 records did not say who added a rule, so they never authorize removal.
STATE_VERSIONS = (1, 2, 3)

State = dict[str, Any]
Rules = list[tuple[str, ipaddress.IPv4Network]]


# --- Public operations --------------------------------------------------------


@contextmanager
def deployment(
    root: Path, subscription: str, resource_group: str, name: str, ip: str
) -> Iterator[Callable[[], str]]:
    """Lock the account and journal the ARM request just before submission.

    Yields a function that records the request and returns the ARM deployment
    name to use. A deployment counts as successful if the block exits normally.
    """
    account = Target(subscription, resource_group, name)
    target = _target(subscription, resource_group, name)
    address = foundry.ipv4(ip)
    path = _state_path(root, target)

    with _locked(path):
        state = _recover_deployment(path, target, account, redeploy_ip=address)
        if state and state["pending"] is not None:
            raise foundry.FoundryError(
                "A firewall update is pending; finish it before deploying."
            )

        managed = state["managed"] if state and state["version"] != 1 else None
        deployment_name = "foundry-" + uuid4().hex
        started = False

        def begin() -> str:
            nonlocal started
            journal = {"deployment": deployment_name, "new": address}
            _save(path, target, managed, journal)
            started = True
            return deployment_name

        yield begin

        if started:
            _save(path, target, address, None)


def update(
    root: Path,
    subscription: str,
    resource_group: str,
    name: str,
    public_ip: str | None = None,
    old_ip: str | None = None,
    *,
    keep_existing: bool = False,
) -> str:
    """Allow public_ip, then remove only the tracked (or explicit) old host rule.

    Existing unrelated rules are never guessed as the old IP. For initial
    adoption with other IP rules, provide old_ip explicitly. A pending change
    must be retried with the same new IP; concurrent updates are rejected.

    With keep_existing, a first rule for this machine is added next to rules that
    may belong to other machines, instead of asking which one it replaces.
    """
    account = Target(subscription, resource_group, name)
    target = _target(subscription, resource_group, name)
    if old_ip is not None:
        old_ip = foundry.ipv4(old_ip)
    new = foundry.egress_ip(public_ip)
    path = _state_path(root, target)

    with _locked(path):
        return _update_locked(
            path, target, account, new, old_ip, keep_existing=keep_existing
        )


def is_allowed(account: Target, address: str) -> bool:
    """Whether the account's firewall already admits this address."""
    response = read_account(account)
    try:
        acl = response["properties"].get("networkAcls")
        if acl is None or acl["defaultAction"] == "Allow":
            return True
        host = ipaddress.IPv4Address(address)
        return any(host in network for _, network in _parse_rules(acl))
    except AttributeError, KeyError, TypeError, ValueError:
        raise foundry.FoundryError("Unexpected account network ACLs.") from None


# --- State file ---------------------------------------------------------------


def _target(subscription: str, resource_group: str, name: str) -> list[str]:
    # Resolve/validate the Azure account flags in the CLI before entering this module.
    return [value.casefold() for value in (subscription, resource_group, name)]


def _state_path(root: Path, target: list[str]) -> Path:
    key = json.dumps(target, ensure_ascii=True, separators=(",", ":"))
    digest = hashlib.sha256(key.encode("ascii")).hexdigest()
    return root / ".local" / "foundry-firewall" / (digest + ".json")


def _locked(path: Path) -> AbstractContextManager[None]:
    return private_files.exclusive_lock(path.with_suffix(".lock"))


def _save(
    path: Path, target: list[str], managed: str | None, pending: State | None
) -> None:
    state = {"version": 3, "target": target, "managed": managed, "pending": pending}
    private_files.atomic_write(path, json.dumps(state) + "\n")


def _load(path: Path, target: list[str]) -> State | None:
    """Read the account's state, or None if there is none yet."""
    private_files._reject_links(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        _check_state(data, target)
    except FileNotFoundError:
        return None
    except ValueError, TypeError, KeyError, foundry.FoundryError:
        raise foundry.FoundryError(
            "Invalid firewall state; refusing to guess managed IP."
        ) from None

    state: State = data
    return state


def _check_state(data: Any, target: list[str]) -> None:
    """Raise if the state is malformed or describes another account."""
    if (
        not isinstance(data, dict)
        or data.get("version") not in STATE_VERSIONS
        or data.get("target") != target
        or set(data) != {"version", "target", "managed", "pending"}
    ):
        raise ValueError

    if data["managed"] is not None:
        _check_address(data["managed"])

    pending = data["pending"]
    if pending is None:
        return
    if not isinstance(pending, dict):
        raise ValueError

    if data["version"] == 3 and set(pending) == {"deployment", "new"}:
        _check_pending_deployment(pending)
    else:
        _check_pending_update(pending, data["version"], data["managed"])


def _check_pending_deployment(pending: State) -> None:
    if not re.fullmatch(r"foundry-[0-9a-f]{32}", pending["deployment"]):
        raise ValueError
    _check_address(pending["new"])


def _check_pending_update(pending: State, version: int, managed: str | None) -> None:
    fields = {"old", "new"}
    if version != 1:
        fields.add("manage_new")

    if set(pending) != fields:
        raise ValueError
    if version != 1 and type(pending["manage_new"]) is not bool:
        raise ValueError

    if pending["old"] is not None:
        _check_address(pending["old"])
    _check_address(pending["new"], public=True)

    if managed is not None and pending["old"] != managed:
        raise ValueError


def _check_address(value: Any, *, public: bool = False) -> None:
    """Require an address already in canonical form."""
    if foundry.ipv4(value, public=public) != value:
        raise ValueError


# --- Azure account network settings -------------------------------------------


def _rules(account: Target, *, require_public_access: bool = False) -> Rules:
    """Return the account's IP rules as (value as Azure wrote it, network)."""
    response = read_account(account)

    try:
        properties = response["properties"]
        acl = properties["networkAcls"]
        if not isinstance(acl, dict):
            raise ValueError
        if acl.get("defaultAction") not in ("Allow", "Deny"):
            raise ValueError

        # Azure omits this property (or returns null) when it has its default,
        # which is enabled.
        disabled = properties.get("publicNetworkAccess") == "Disabled"
        if require_public_access and disabled:
            raise foundry.FoundryError(
                "Public network access is disabled for this Foundry account; "
                "an IP rule cannot grant public access."
            )

        return _parse_rules(acl)
    except KeyError, TypeError, ValueError:
        raise foundry.FoundryError(
            "Unexpected account network ACLs; refusing to modify them."
        ) from None


def _parse_rules(acl: dict[str, Any]) -> Rules:
    ip_rules = acl.get("ipRules")
    if ip_rules is None:
        ip_rules = []

    network_rules = acl.get("virtualNetworkRules")
    if network_rules is None:
        network_rules = []

    if not isinstance(ip_rules, list) or not isinstance(network_rules, list):
        raise ValueError

    parsed = []
    for rule in ip_rules:
        value = rule["value"]
        if not isinstance(value, str):
            raise ValueError
        parsed.append((value, ipaddress.IPv4Network(value, strict=True)))
    return parsed


def _matches(rules: Rules, address: str) -> list[str]:
    """Return the rules that allow exactly this one host."""
    return [
        value
        for value, network in rules
        if network.prefixlen == 32 and str(network.network_address) == address
    ]


def _change(action: Literal["add", "remove"], account: Target, address: str) -> None:
    """Add or remove one IP rule.

    Azure has no request for a single rule: the network settings are replaced as
    a whole. Everything but the one rule is sent back as it was just read.
    """
    response = read_account(account)
    try:
        acl = response["properties"]["networkAcls"]
        rules = acl.get("ipRules") or []
        if action == "add":
            changed = [*rules, {"value": address}]
        else:
            changed = [rule for rule in rules if rule["value"] != address]
    except AttributeError, KeyError, TypeError:
        raise foundry.FoundryError(
            "Unexpected account network ACLs; refusing to modify them."
        ) from None

    foundry.request(
        "PATCH",
        account_path(account),
        foundry.COGNITIVE_SERVICES_API,
        action=f"{action} the firewall rule",
        body={"properties": {"networkAcls": {**acl, "ipRules": changed}}},
        sensitive=True,
    )
    foundry.wait_until_finished(
        account_path(account),
        foundry.COGNITIVE_SERVICES_API,
        action=f"{action} the firewall rule",
        sensitive=True,
    )


# --- Recovering an interrupted deployment -------------------------------------


def _recover_deployment(
    path: Path,
    target: list[str],
    account: Target,
    *,
    old_ip: str | None = None,
    redeploy_ip: str | None = None,
) -> State | None:
    """Resolve a journaled ARM deployment and return the state that results.

    ``redeploy_ip`` is set when a new deployment is about to replace the old one.
    Without it (a firewall update), the resolved ownership is saved.
    """
    state = _load(path, target)
    pending = state["pending"] if state else None
    if state is None or not pending or "deployment" not in pending:
        return state

    deployment_name, address = pending["deployment"], pending["new"]
    status = _finished_status(account, deployment_name)

    if status is None:
        if redeploy_ip == address:
            # Retrying the same IP cannot leave a second unresolved ACL address.
            return dict(state, pending=None)
        raise foundry.FoundryError(
            f"ARM deployment {deployment_name} was not found; "
            f"retry the deployment with --public-ip {address}."
        )

    managed = state["managed"]
    applied = status == "Succeeded" or _account_write_succeeded(
        account, deployment_name
    )

    if redeploy_ip == address:
        return dict(state, managed=address if applied else managed, pending=None)

    if applied:
        rules = _rules(account)
        managed = address if _matches(rules, address) else None
    elif managed != address and _matches(_rules(account), address):
        # A matching IP alone is not ownership evidence; it may predate this
        # deployment.
        if old_ip != address:
            raise foundry.FoundryError(
                f"Could not confirm ownership of {address} after ARM deployment "
                f"{deployment_name}; redeploy with that IP or confirm with "
                f"--old-ip {address}."
            )
        managed = address

    if redeploy_ip is None:
        _save(path, target, managed, None)
    return dict(state, managed=managed, pending=None)


def _finished_status(account: Target, deployment_name: str) -> str | None:
    """Return the terminal state of an ARM deployment, or None if ARM has none.

    Raises if the deployment may still be running.
    """
    try:
        response = foundry.request(
            "GET",
            deployment_path(account, deployment_name),
            foundry.RESOURCES_API,
            action="read the ARM deployment",
        )
    except foundry.AzureError as error:
        # Only this code: the resource group may be missing for other reasons.
        if [entry.code for entry in error.entries] == ["DeploymentNotFound"]:
            return None
        raise

    match response:
        case {
            "properties": {
                "provisioningState": ("Succeeded" | "Failed" | "Canceled") as status
            }
        }:
            return str(status)
        case _:
            raise foundry.FoundryError(
                f"ARM deployment {deployment_name} is not confirmed finished; "
                "retry after it finishes."
            )


def _account_write_succeeded(account: Target, deployment_name: str) -> bool:
    """Whether a failed deployment still got as far as writing the account."""
    resource_id = account_path(account).casefold()
    rows = foundry.listing(
        f"{deployment_path(account, deployment_name)}/operations",
        foundry.RESOURCES_API,
        action="read the ARM deployment's operations",
    )

    for row in rows:
        match row:
            case {
                "properties": {
                    "provisioningOperation": "Create",
                    "provisioningState": "Succeeded",
                    "targetResource": {"id": str(resource)},
                }
            } if resource.casefold() == resource_id:
                return True
    return False


# --- Replacing the managed rule -----------------------------------------------


def _update_locked(
    path: Path,
    target: list[str],
    account: Target,
    new: str,
    old_ip: str | None,
    *,
    keep_existing: bool,
) -> str:
    """Carry out ``update`` while holding the account's lock."""
    state = _recover_deployment(path, target, account, old_ip=old_ip)

    trusted = state is not None and state["version"] != 1
    managed = state["managed"] if state and trusted else None
    pending = state["pending"] if state else None
    _check_request(pending, managed, new, old_ip)

    rules = _rules(account, require_public_access=True)
    new_already_allowed = bool(_matches(rules, new))

    # A pending change from a current record is resumed exactly as planned.
    if not (trusted and pending):
        pending = _plan_change(
            pending,
            rules,
            trusted=trusted,
            managed=managed,
            new=new,
            old_ip=old_ip,
            keep_existing=keep_existing,
        )
        _save(path, target, managed, pending)

    _apply_change(account, pending["old"], new, add=not new_already_allowed)

    _save(path, target, new if pending["manage_new"] else None, None)
    return new


def _check_request(
    pending: State | None, managed: str | None, new: str, old_ip: str | None
) -> None:
    """Refuse a request that contradicts what is already recorded."""
    if pending:
        different_old = old_ip is not None and old_ip != pending["old"]
        if pending["new"] != new or different_old:
            raise foundry.FoundryError(
                "A firewall update is pending; retry with "
                f"--public-ip {pending['new']} and the same --old-ip if supplied."
            )
    elif managed is not None and old_ip is not None and old_ip != managed:
        raise foundry.FoundryError(
            "Explicit old IP conflicts with the previously managed IP."
        )


def _plan_change(
    pending: State | None,
    rules: Rules,
    *,
    trusted: bool,
    managed: str | None,
    new: str,
    old_ip: str | None,
    keep_existing: bool,
) -> State:
    """Decide which rule the change replaces, refusing to guess.

    ``pending`` is only set here for a version 1 record, which did not say who
    added the rules. Its old IP is not removed without confirmation.
    """
    new_rules = _matches(rules, new)

    if (
        pending
        and old_ip is None
        and pending["old"] not in (None, new)
        and _matches(rules, pending["old"])
    ):
        raise foundry.FoundryError(
            "Legacy firewall update pending; confirm the previous rule with "
            f"--public-ip {new} --old-ip {pending['old']}."
        )

    old = managed if managed is not None else old_ip

    if not pending:
        has_other_rules = len(new_rules) != len(rules)
        if not trusted and old is None and has_other_rules and not keep_existing:
            raise foundry.FoundryError(
                "Specify --old-ip for the previous host rule, or --keep-existing "
                "to add a rule for this machine; other rules are left alone."
            )
        if managed is None and old_ip is not None and not _matches(rules, old_ip):
            raise foundry.FoundryError(
                "--old-ip does not match an existing host rule; nothing was changed."
            )

    # A rule that someone else already added for the new IP is not taken over.
    return {"old": old, "new": new, "manage_new": old == new or not new_rules}


def _apply_change(account: Target, old: str | None, new: str, *, add: bool) -> None:
    """Allow the new IP and, once that is confirmed, remove the old one."""
    if add:
        _change("add", account, new)

    rules = _rules(account)
    if not _matches(rules, new):
        raise foundry.FoundryError(
            "New IP rule was not confirmed; old IP was retained. Retry the update."
        )

    if not old or old == new:
        return

    # Removal compares strings exactly; use each representation returned by Azure.
    for value in dict.fromkeys(_matches(rules, old)):
        _change("remove", account, value)

    rules = _rules(account)
    if not _matches(rules, new) or _matches(rules, old):
        raise foundry.FoundryError(
            "Firewall update was not confirmed; retry the update."
        )
