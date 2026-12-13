"""Replace one explicitly managed Foundry IPv4 rule without changing other ACLs.

State is private and separate per account. Concurrent operations for the same
target are rejected. After interruption, retry with the same public_ip and old_ip.
"""

from contextlib import contextmanager
import hashlib
import ipaddress
import json
from pathlib import Path
import re
from uuid import uuid4

if __package__:
    from . import foundry_azure as foundry, private_files
else:
    import foundry_azure as foundry
    import private_files


def _target(subscription, resource_group, name):
    # Resolve/validate the Azure account flags in the CLI before entering this module.
    return [value.casefold() for value in (subscription, resource_group, name)]


def _state_path(root, target):
    key = json.dumps(target, ensure_ascii=True, separators=(",", ":"))
    digest = hashlib.sha256(key.encode("ascii")).hexdigest()
    return Path(root) / ".local" / "foundry-firewall" / (digest + ".json")


def _locked(path):
    return private_files.exclusive_lock(path.with_suffix(".lock"))


def _load(path, target):
    private_files._reject_links(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
        if (not isinstance(data, dict) or data.get("version") not in (1, 2, 3)
                or data.get("target") != target or set(data) != {"version", "target", "managed", "pending"}):
            raise ValueError
        managed = data["managed"]
        if managed is not None and foundry.ipv4(managed) != managed:
            raise ValueError
        pending = data["pending"]
        if pending is not None:
            if not isinstance(pending, dict):
                raise ValueError
            if data["version"] == 3 and set(pending) == {"deployment", "new"}:
                if (not re.fullmatch(r"foundry-[0-9a-f]{32}", pending["deployment"])
                        or foundry.ipv4(pending["new"]) != pending["new"]):
                    raise ValueError
            else:
                fields = {"old", "new"} if data["version"] == 1 else {"old", "new", "manage_new"}
                if set(pending) != fields or (data["version"] != 1 and type(pending["manage_new"]) is not bool):
                    raise ValueError
                if pending["old"] is not None and foundry.ipv4(pending["old"]) != pending["old"]:
                    raise ValueError
                if foundry.ipv4(pending["new"], public=True) != pending["new"]:
                    raise ValueError
                if managed is not None and pending["old"] != managed:
                    raise ValueError
        return data
    except (ValueError, TypeError, KeyError, foundry.FoundryError):
        raise foundry.FoundryError("Invalid firewall state; refusing to guess managed IP.") from None


def _save(path, target, managed, pending):
    private_files.atomic_write(path, json.dumps({"version": 3, "target": target,
                                                "managed": managed, "pending": pending}) + "\n")


def _account_write_succeeded(subscription, resource_group, name, deployment_name):
    resource_id = (f"/subscriptions/{subscription}/resourceGroups/{resource_group}/"
                   f"providers/Microsoft.CognitiveServices/accounts/{name}")
    rows = foundry.az(["deployment", "operation", "group", "list", "--resource-group", resource_group,
                      "--name", deployment_name, "--query",
                      "[].properties.{action: provisioningOperation, state: provisioningState, "
                      "resource: targetResource.id}"], subscription)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise foundry.FoundryError(f"Could not confirm ACL ownership for ARM deployment {deployment_name}.")
    return any(row.get("action") == "Create" and row.get("state") == "Succeeded"
               and str(row.get("resource")).casefold() == resource_id.casefold() for row in rows)


def _recover_deployment(path, target, subscription, resource_group, name, *, old_ip=None, redeploy_ip=None):
    state = _load(path, target)
    pending = state["pending"] if state else None
    if not pending or "deployment" not in pending:
        return state

    deployment_name, address = pending["deployment"], pending["new"]
    statuses = foundry.az(["deployment", "group", "list", "--resource-group", resource_group,
                          "--query", f"[?name=='{deployment_name}'].{{state: properties.provisioningState}}"],
                         subscription)
    match statuses:
        case [] if redeploy_ip == address:
            # Retrying the same IP cannot leave a second unresolved ACL address.
            return dict(state, pending=None)
        case []:
            raise foundry.FoundryError(f"ARM deployment {deployment_name} was not found; "
                                     f"retry the deployment with --public-ip {address}.")
        case [{"state": ("Succeeded" | "Failed" | "Canceled") as terminal}]:
            status = terminal
        case _:
            raise foundry.FoundryError(f"ARM deployment {deployment_name} is not confirmed finished; "
                                     "retry after it finishes.")
    managed = state["managed"]
    applied = status == "Succeeded" or _account_write_succeeded(subscription, resource_group, name, deployment_name)

    if redeploy_ip == address:
        return dict(state, managed=address if applied else managed, pending=None)
    if applied:
        rules = _rules(subscription, resource_group, name)
        managed = address if _matches(rules, address) else None
    elif managed != address and _matches(_rules(subscription, resource_group, name), address):
        # A matching IP alone is not ownership evidence; it may predate this deployment.
        if old_ip != address:
            raise foundry.FoundryError(f"Could not confirm ownership of {address} after ARM deployment "
                                     f"{deployment_name}; redeploy with that IP or confirm with --old-ip {address}.")
        managed = address
    if redeploy_ip is None:
        _save(path, target, managed, None)
    return dict(state, managed=managed, pending=None)


@contextmanager
def deployment(root, subscription, resource_group, name, ip):
    """Lock the account and journal the ARM request just before submission."""
    target = _target(subscription, resource_group, name)
    address = foundry.ipv4(ip)
    path = _state_path(root, target)
    with _locked(path):
        state = _recover_deployment(path, target, subscription, resource_group, name, redeploy_ip=address)
        if state and state["pending"] is not None:
            raise foundry.FoundryError("A firewall update is pending; finish it before deploying.")
        managed = state["managed"] if state and state["version"] != 1 else None
        deployment_name = "foundry-" + uuid4().hex
        started = False

        def begin():
            nonlocal started
            _save(path, target, managed, {"deployment": deployment_name, "new": address})
            started = True
            return deployment_name

        yield begin
        if started:
            _save(path, target, address, None)


def _rules(subscription, resource_group, name):
    account = foundry.az(["cognitiveservices", "account", "show", "--name", name,
                          "--resource-group", resource_group], subscription)
    try:
        acl = account["properties"]["networkAcls"]
        if not isinstance(acl, dict) or acl.get("defaultAction") not in ("Allow", "Deny"):
            raise ValueError
        rules = acl.get("ipRules")
        vnets = acl.get("virtualNetworkRules")
        if rules is None:
            rules = []
        if vnets is None:
            vnets = []
        if not isinstance(rules, list) or not isinstance(vnets, list):
            raise ValueError
        values = []
        for rule in rules:
            value = rule["value"]
            if not isinstance(value, str):
                raise ValueError
            network = ipaddress.IPv4Network(value, strict=True)
            values.append((value, network))
        return values
    except (KeyError, TypeError, ValueError):
        raise foundry.FoundryError("Unexpected account network ACLs; refusing to modify them.") from None


def _matches(rules, address):
    return [value for value, network in rules
            if network.prefixlen == 32 and str(network.network_address) == address]


def _change(action, subscription, resource_group, name, address):
    foundry.az(["cognitiveservices", "account", "network-rule", action,
                "--name", name, "--resource-group", resource_group,
                "--ip-address", address], subscription, "none")


def update(root, subscription, resource_group, name, public_ip=None, old_ip=None):
    """Allow public_ip, then remove only the tracked (or explicit) old host rule.

    Existing unrelated rules are never guessed as the old IP. For initial
    adoption with other IP rules, provide old_ip explicitly. A pending change
    must be retried with the same new IP; concurrent updates are rejected.
    """
    target = _target(subscription, resource_group, name)
    if old_ip is not None:
        old_ip = foundry.ipv4(old_ip)
    new = foundry.egress_ip(public_ip, public=True)
    path = _state_path(root, target)
    with _locked(path):
        return _update_locked(path, target, subscription, resource_group, name, new, old_ip)


def _update_locked(path, target, subscription, resource_group, name, new, old_ip):
    state = _recover_deployment(path, target, subscription, resource_group, name, old_ip=old_ip)
    trusted = state is not None and state["version"] != 1
    managed = state["managed"] if trusted else None
    pending = state["pending"] if state else None
    if pending and (pending["new"] != new or (old_ip is not None and old_ip != pending["old"])):
        raise foundry.FoundryError(f"A firewall update is pending; retry with --public-ip {pending['new']} "
                                 "and the same --old-ip if supplied.")
    if not pending and managed is not None and old_ip is not None and old_ip != managed:
        raise foundry.FoundryError("Explicit old IP conflicts with the previously managed IP.")

    rules = _rules(subscription, resource_group, name)
    new_rules = _matches(rules, new)
    if not (trusted and pending):
        # Version 1 did not record rule provenance; do not remove its old IP on retry without confirmation.
        if pending and old_ip is None and pending["old"] not in (None, new) and _matches(rules, pending["old"]):
            raise foundry.FoundryError(f"Legacy firewall update pending; confirm the previous rule with "
                                     f"--public-ip {new} --old-ip {pending['old']}.")
        old = managed if managed is not None else old_ip
        if not pending:
            if not trusted and old is None and len(new_rules) != len(rules):
                raise foundry.FoundryError("Specify --old-ip for the previous host rule; other rules are left alone.")
            if managed is None and old_ip is not None and not _matches(rules, old_ip):
                raise foundry.FoundryError("--old-ip does not match an existing host rule; nothing was changed.")
        pending = {"old": old, "new": new, "manage_new": old == new or not new_rules}
        _save(path, target, managed, pending)
    old = pending["old"]
    if not new_rules:
        _change("add", subscription, resource_group, name, new)
    rules = _rules(subscription, resource_group, name)
    if not _matches(rules, new):
        raise foundry.FoundryError("New IP rule was not confirmed; old IP was retained. Retry the update.")
    if old and old != new:
        # CLI removal compares strings exactly; use each representation returned by Azure.
        for value in dict.fromkeys(_matches(rules, old)):
            _change("remove", subscription, resource_group, name, value)
        rules = _rules(subscription, resource_group, name)
        if not _matches(rules, new) or _matches(rules, old):
            raise foundry.FoundryError("Firewall update was not confirmed; retry the update.")
    _save(path, target, new if pending["manage_new"] else None, None)
    return new
