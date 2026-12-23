"""The sync-deployments and render-config commands."""

import argparse
from collections.abc import Callable
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from . import foundry_account, foundry_deployments
    from .foundry_azure import FoundryError
    from .private_files import exclusive_lock
    from .upstream_credentials import responses_endpoint
else:
    # Run directly from the package directory, without the package.
    import foundry_account
    from foundry_azure import FoundryError
    import foundry_deployments
    from private_files import exclusive_lock
    from upstream_credentials import responses_endpoint


def sync_deployments(
    args: argparse.Namespace, *, report: Callable[[str], None] = print
) -> str:
    """Save a key-free snapshot of the account's deployments.

    Progress goes to ``report``. Returns the account's Responses endpoint.
    """
    target, endpoint = foundry_account.account_details(
        foundry_account.resolve_target(args), require_key_auth=False
    )
    endpoint = responses_endpoint(endpoint)
    path = foundry_deployments.snapshot_path(foundry_account.ROOT, endpoint)

    with exclusive_lock(path.with_suffix(".lock")):
        try:
            previous = foundry_deployments.load_snapshot(foundry_account.ROOT, endpoint)
        except ValueError:
            # A successful sync replaces an older or malformed snapshot.
            previous = None

        response = foundry_account.account_az(["deployment", "list"], target)
        try:
            deployments = foundry_deployments.normalize_deployments(response)
        except ValueError as error:
            raise FoundryError(str(error)) from None

        foundry_deployments.save_snapshot(
            foundry_account.ROOT, endpoint, target, deployments
        )

    report(
        f"Synced deployments for {target}. "
        "Azure resources and local credentials were not changed."
    )
    for _, row in sorted(deployments.items()):
        report(_describe_deployment(row))

    healthy = [
        row
        for row in deployments.values()
        if foundry_deployments.unavailability(row) is None
    ]
    if not healthy:
        report(
            "No healthy Azure OpenAI Responses deployments found; "
            "the proxy will not start with this snapshot."
        )

    if previous and previous["account"].casefold() == str(target).casefold():
        changed = _changed_names(previous["deployments"], deployments)
        report(f"Changed since last sync: {', '.join(changed) or 'none'}")

    report("Restart the proxy to apply the snapshot.")
    return endpoint


def _describe_deployment(row: dict[str, Any]) -> str:
    """Summarize one synced deployment on a single line."""
    name = row["name"]
    if reason := foundry_deployments.unavailability(row):
        return f"  {name}: omitted ({reason})"

    version = f" version {row['version']}" if row.get("version") else ""
    sku = f" [{row['sku']}]" if row.get("sku") else ""

    limits = []
    for unit in foundry_deployments.LIMITS.values():
        if unit in row["limits"]:
            limits.append(f"{row['limits'][unit]:,} {unit.upper()}")
        else:
            limits.append(f"{unit.upper()} not reported")

    return f"  {name}: {row['model']}{version}{sku}; {', '.join(limits)}"


def _changed_names(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Return the deployments that were added, removed or altered."""
    return sorted(
        name for name in old.keys() | new.keys() if old.get(name) != new.get(name)
    )


def render_config(args: argparse.Namespace) -> None:
    """Sync, then print the LiteLLM configuration to stdout."""
    import yaml

    def report(message: str) -> None:
        # Keep stdout clean for the YAML.
        print(message, file=sys.stderr)

    endpoint = sync_deployments(args, report=report)
    try:
        config, notes = foundry_deployments.effective_config(
            foundry_account.ROOT / "litellm.policy.yaml", foundry_account.ROOT, endpoint
        )
    except ValueError as error:
        raise FoundryError(str(error)) from None

    for note in notes:
        report(f"Warning: {note}")
    print(yaml.safe_dump(config, sort_keys=False), end="")
