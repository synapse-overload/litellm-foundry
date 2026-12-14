"""The quotas command: list unallocated regional quota."""

import argparse
import json
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from . import foundry_account, foundry_azure
    from .foundry_azure import FoundryError
else:
    # Run directly from the scripts directory, without the package.
    import foundry_account
    import foundry_azure
    from foundry_azure import FoundryError


# A meter's label names its unit; the first phrase found wins.
QUOTA_UNITS = (
    ("tokens per minute", "TPM"),
    ("requests per minute", "RPM"),
    ("throughput unit", "PTU"),
    ("deployments", "Deployments"),
)
QUOTA_COLUMNS = (
    "Region",
    "Model",
    "DeploymentType",
    "Unit",
    "Limit",
    "Allocated",
    "Free",
)


def quotas(args: argparse.Namespace) -> None:
    """Print the unallocated quota in the requested regions."""
    if args.subscription is None:
        target = foundry_account.selected_target(
            foundry_account.read_json_credentials()
        )
        if target is None:
            raise FoundryError(
                "Specify --subscription or select a Foundry account with "
                "'foundry target'."
            )
        args.subscription = target.subscription

    regions = args.region or discover_regions(args.subscription)
    rows = _collect_quota_rows(args, regions)

    rows.sort(
        key=lambda row: (
            row["Unit"],
            -row["Free"],
            row["Model"],
            row["Region"],
            row["DeploymentType"],
        )
    )

    if args.json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No matching quota meters. Remove a filter or use --include-zero.")
    else:
        _print_quota_table(rows)


def discover_regions(subscription: str) -> list[str]:
    """Return the physical regions that publish Cognitive Services quota."""
    provider = foundry_azure.az(
        ["provider", "show", "--namespace", "Microsoft.CognitiveServices"], subscription
    )

    usage_locations = set()
    for resource_type in provider.get("resourceTypes", []):
        if resource_type.get("resourceType", "").casefold() != "locations/usages":
            continue
        for location in resource_type.get("locations", []):
            usage_locations.add(location.casefold())

    available = foundry_azure.az(["account", "list-locations"], subscription)
    # The provider may list a region under any of these spellings.
    name_fields = ("name", "displayName", "regionalDisplayName")

    regions = []
    for location in available:
        region_type = location.get("metadata", {}).get("regionType", "")
        if region_type.casefold() != "physical":
            continue

        if any(
            str(location.get(field, "")).casefold() in usage_locations
            for field in name_fields
        ):
            regions.append(location["name"])

    if not regions:
        raise FoundryError("No regional quota endpoints found; specify --region.")
    return regions


def _collect_quota_rows(
    args: argparse.Namespace, regions: list[str]
) -> list[dict[str, Any]]:
    """Read each region, skipping the ones that fail, and apply the filters."""
    rows: list[dict[str, Any]] = []
    successes = 0

    for region in sorted(set(regions), key=str.casefold):
        try:
            usage = foundry_azure.az(
                ["cognitiveservices", "usage", "list", "--location", region],
                args.subscription,
            )
        except FoundryError as error:
            print(
                f"Warning: could not read quota in {region}; skipping. {error}",
                file=sys.stderr,
            )
            continue

        successes += 1
        rows.extend(_matching_quota_rows(args, region, usage))

    if not successes:
        raise FoundryError("Could not read quota in any requested region.")
    return rows


def _matching_quota_rows(
    args: argparse.Namespace, region: str, usage: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Keep the OpenAI meters that pass the command-line filters."""
    models = {value.casefold() for value in args.model or []}
    kinds = {value.casefold() for value in args.deployment_type or []}

    rows = []
    for quota in usage:
        meter = (quota.get("name") or {}).get("value", "")
        if not meter.casefold().startswith("openai."):
            continue
        if not args.include_zero and quota.get("limit", 0) == 0:
            continue

        row = quota_row(region, quota)
        if models and row["Model"].casefold() not in models:
            continue
        if kinds and row["DeploymentType"].casefold() not in kinds:
            continue
        rows.append(row)

    return rows


def quota_row(region: str, quota: dict[str, Any]) -> dict[str, Any]:
    """Turn one Azure usage meter into a row with plain units.

    Meter names look like "OpenAI.<deployment type>.<model>".
    """
    name = quota.get("name") or {}
    parts = name.get("value", "").split(".", 2)
    kind = parts[1] if len(parts) > 1 else ""

    model = "(shared)"
    if len(parts) == 3 and kind.casefold() != "finetuned":
        model = parts[2]

    label = name.get("localizedValue", "").casefold()
    scale = _quota_scale(label)
    limit = quota.get("limit", 0) * scale
    allocated = quota.get("currentValue", 0) * scale

    return {
        "Region": region,
        "Model": model,
        "DeploymentType": kind,
        "Unit": _quota_unit(label),
        "Limit": limit,
        "Allocated": allocated,
        "Free": limit - allocated,
    }


def _quota_unit(label: str) -> str:
    if label.startswith("enqueued"):
        return "Queued tokens"

    for phrase, unit in QUOTA_UNITS:
        if phrase in label:
            return unit
    return "Quota units"


def _quota_scale(label: str) -> int:
    """Some meters count in thousands or ten thousands."""
    if "ten thousand" in label or "10,000" in label:
        return 10000
    if "thousand" in label or "1,000" in label:
        return 1000
    return 1


def _print_quota_table(rows: list[dict[str, Any]]) -> None:
    widths = {
        column: max(len(column), *(len(str(row[column])) for row in rows))
        for column in QUOTA_COLUMNS
    }

    print("  ".join(column.ljust(widths[column]) for column in QUOTA_COLUMNS))
    for row in rows:
        cells = (str(row[column]).ljust(widths[column]) for column in QUOTA_COLUMNS)
        print("  ".join(cells))
