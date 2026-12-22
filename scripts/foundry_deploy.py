"""The deploy command: preflight, then deploy main.bicep."""

import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

if TYPE_CHECKING or __package__:
    from . import (
        foundry_account,
        foundry_azure,
        foundry_capacity,
        foundry_diagnostics,
        foundry_firewall,
    )
    from .foundry_azure import FoundryError
else:
    # Run directly from the scripts directory, without the package.
    import foundry_account
    import foundry_azure
    from foundry_azure import FoundryError
    import foundry_capacity
    import foundry_diagnostics
    import foundry_firewall


DEFAULT_LOCATION = "francecentral"
DEPLOYMENT_PARAMETERS_SCHEMA = (
    "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#"
)


def capacity_value(value: str) -> int:
    """Check a model deployment capacity given on the command line."""
    try:
        capacity = int(value)
    except ValueError:
        capacity = 0

    if not 1 <= capacity <= 1000:
        raise argparse.ArgumentTypeError("must be an integer between 1 and 1000")
    return capacity


def deploy(args: argparse.Namespace) -> None:
    """Create the resource group if needed and deploy main.bicep."""
    target = foundry_account.resolve_target(args, allow_generate=True)
    public_ip = foundry_azure.egress_ip(args.public_ip)

    journal = foundry_firewall.deployment(
        foundry_account.ROOT,
        target.subscription,
        target.resource_group,
        target.name,
        public_ip,
    )
    with (
        journal as begin_deployment,
        TemporaryDirectory(prefix="foundry-deploy-") as directory,
    ):
        group_exists, account_exists = deployment_target_exists(target)

        acknowledged = args.name and args.allow_existing_account
        if account_exists and not acknowledged:
            raise FoundryError(
                f"Foundry account {target} already exists. To redeploy it, specify "
                "--name and --allow-existing-account. This replaces its IP "
                "allow-list and enables public network access and key "
                "authentication. No Azure resources were changed."
            )

        parameters = [
            f"foundryName={target.name}",
            f"allowedPublicIp={public_ip}",
            f"location={args.location}",
            f"modelCapacity={args.capacity or 0}",
        ]

        if args.max_quota:
            capacities = foundry_capacity.maximum_capacities(
                foundry_azure.az,
                foundry_account.ROOT,
                target.subscription,
                args.location,
            )
            if account_exists:
                require_new_model_aliases(target, capacities)

            summary = ", ".join(f"{alias}={n}" for alias, n in capacities.items())
            print(f"Preflight capacity units: {summary}", flush=True)

            # The file comes first, so that later name=value pairs override it.
            parameter_file = _write_capacities(Path(directory), capacities)
            parameters.insert(0, f"@{parameter_file}")

        if not group_exists:
            _create_resource_group(target, args.location)

        _submit_deployment(target, begin_deployment(), parameters, args.location)

    print(f"Deployed Foundry target: {target}\nPermitted public IP: {public_ip}")
    print("Use 'foundry target' with the deployed account flags to select it.")


def deployment_target_exists(target: foundry_account.Target) -> tuple[bool, bool]:
    """Return whether the resource group and the account already exist."""
    group_exists = foundry_azure.az(
        ["group", "exists", "--name", target.resource_group], target.subscription
    )
    if type(group_exists) is not bool:
        raise FoundryError("Could not confirm whether the Azure resource group exists.")
    if not group_exists:
        return False, False

    ids = foundry_azure.az(
        [
            "resource",
            "list",
            "--resource-group",
            target.resource_group,
            "--resource-type",
            "Microsoft.CognitiveServices/accounts",
            "--name",
            target.name,
            "--query",
            "[].id",
        ],
        target.subscription,
    )
    if not isinstance(ids, list) or any(not isinstance(value, str) for value in ids):
        raise FoundryError("Could not confirm whether the Foundry account exists.")

    expected = (
        f"/subscriptions/{target.subscription}"
        f"/resourceGroups/{target.resource_group}"
        f"/providers/Microsoft.CognitiveServices/accounts/{target.name}"
    ).casefold()
    return True, any(value.casefold() == expected for value in ids)


def require_new_model_aliases(
    target: foundry_account.Target, capacities: dict[str, int]
) -> None:
    """Stop --max-quota from resizing deployments that already exist."""
    deployments = foundry_account.account_az(["deployment", "list"], target)

    if not isinstance(deployments, list) or any(
        not isinstance(row, dict) or not isinstance(row.get("name"), str)
        for row in deployments
    ):
        raise FoundryError(
            "Could not confirm which Foundry deployment aliases already exist."
        )

    existing = {row["name"].casefold() for row in deployments}
    if collisions := existing.intersection(capacities):
        raise FoundryError(
            "--max-quota is for new deployments and will not resize existing "
            f"aliases: {', '.join(sorted(collisions))}. "
            "No Azure resources were changed."
        )


def _write_capacities(directory: Path, capacities: dict[str, int]) -> Path:
    """Write the per-model capacities as an ARM parameter file."""
    document = {
        "$schema": DEPLOYMENT_PARAMETERS_SCHEMA,
        "contentVersion": "1.0.0.0",
        "parameters": {"modelCapacities": {"value": capacities}},
    }
    path = directory / "capacity.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def _create_resource_group(target: foundry_account.Target, location: str) -> None:
    foundry_azure.az(
        [
            "group",
            "create",
            "--name",
            target.resource_group,
            "--location",
            location,
        ],
        target.subscription,
        "none",
    )


def _submit_deployment(
    target: foundry_account.Target,
    deployment_name: str,
    parameters: list[str],
    location: str,
) -> None:
    """Submit the ARM deployment, explaining a failure whose cause is known.

    Anything not recognised propagates unchanged. The journal and firewall
    recovery see the same exception either way: it is raised from here and the
    journal's pending record is left for the next run to settle.
    """
    try:
        foundry_azure.az(
            [
                "deployment",
                "group",
                "create",
                "--resource-group",
                target.resource_group,
                "--name",
                deployment_name,
                "--mode",
                "Incremental",
                "--template-file",
                str(foundry_account.ROOT / "main.bicep"),
                "--parameters",
                *parameters,
            ],
            target.subscription,
            "none",
        )
    except foundry_azure.AzureError as error:
        explained = foundry_diagnostics.deployment_failure(error, location)
        if explained is error:
            raise
        raise explained from None
