"""The deploy command: preflight, then deploy the template built from main.bicep."""

import argparse
import json
import time
from typing import Any

from . import (
    foundry_account,
    foundry_azure,
    foundry_capacity,
    foundry_diagnostics,
    foundry_firewall,
    paths,
)
from .foundry_azure import FoundryError

DEFAULT_LOCATION = "francecentral"

# The name Bicep gives to the first file that a template loads.
MODELS_VARIABLE = "$fxv#0"

# The template creates resources of these providers.
RESOURCE_PROVIDERS = ("Microsoft.CognitiveServices", "Microsoft.Network")
REGISTRATION_POLLS = 120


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
    """Create the resource group if needed and deploy the template."""
    target = foundry_account.resolve_target(args, allow_generate=True)
    public_ip = foundry_azure.egress_ip(args.public_ip)

    # Before the journal records a request, so that a mistake in the models file
    # does not leave a deployment behind that Azure never received.
    template = deployment_template()
    register_providers(target.subscription)

    journal = foundry_firewall.deployment(
        paths.state_root(),
        target.subscription,
        target.resource_group,
        target.name,
        public_ip,
    )
    with journal as begin_deployment:
        group_exists, account_exists = deployment_target_exists(target)

        acknowledged = args.name and args.allow_existing_account
        if account_exists and not acknowledged:
            raise FoundryError(
                f"Foundry account {target} already exists. To redeploy it, specify "
                "--name and --allow-existing-account. This replaces its IP "
                "allow-list and enables public network access and key "
                "authentication. No Azure resources were changed."
            )

        parameters = {
            "foundryName": target.name,
            "allowedPublicIp": public_ip,
            "location": args.location,
            "modelCapacity": args.capacity or 0,
        }

        if args.max_quota:
            capacities = foundry_capacity.maximum_capacities(
                target.subscription, args.location
            )
            if account_exists:
                require_new_model_aliases(target, capacities)

            summary = ", ".join(f"{alias}={n}" for alias, n in capacities.items())
            print(f"Preflight capacity units: {summary}", flush=True)

            parameters["modelCapacities"] = capacities

        if not group_exists:
            _create_resource_group(target, args.location)

        _submit_deployment(
            target, begin_deployment(), template, parameters, args.location
        )

    print(f"Deployed Foundry target: {target}\nPermitted public IP: {public_ip}")
    print(
        "Use 'foundry-local-proxy target' with the deployed account flags to select it."
    )


def register_providers(subscription: str) -> None:
    """Enable the resource providers the template needs, once per subscription.

    Someone who may only deploy to one resource group cannot read their state.
    Then the deployment itself shows whether anything is missing.
    """
    for provider in RESOURCE_PROVIDERS:
        path = f"/subscriptions/{subscription}/providers/{provider}"
        try:
            state = _registration_state(path)
        except foundry_azure.AzureError:
            continue
        if state == "Registered":
            continue

        print(f"Registering {provider} for the subscription...", flush=True)
        foundry_azure.request(
            "POST",
            f"{path}/register",
            foundry_azure.RESOURCES_API,
            action=f"register {provider}; ask a subscription owner to do it",
        )
        _wait_until_registered(path, provider)


def _registration_state(path: str) -> Any:
    response = foundry_azure.request(
        "GET",
        path,
        foundry_azure.RESOURCES_API,
        action="read the resource provider",
    )
    return response.get("registrationState") if isinstance(response, dict) else None


def _wait_until_registered(path: str, provider: str) -> None:
    for _ in range(REGISTRATION_POLLS):
        if _registration_state(path) == "Registered":
            return
        time.sleep(foundry_azure.POLL_SECONDS)
    raise FoundryError(f"Azure is still registering {provider}; try again later.")


def deployment_target_exists(target: foundry_account.Target) -> tuple[bool, bool]:
    """Return whether the resource group and the account already exist."""
    group_exists = foundry_azure.exists(
        foundry_account.group_path(target),
        foundry_azure.RESOURCES_API,
        action="check the resource group",
        method="HEAD",
    )
    if not group_exists:
        return False, False

    account_exists = foundry_azure.exists(
        foundry_account.account_path(target),
        foundry_azure.COGNITIVE_SERVICES_API,
        action="check the account",
    )
    return True, account_exists


def require_new_model_aliases(
    target: foundry_account.Target, capacities: dict[str, int]
) -> None:
    """Stop --max-quota from resizing deployments that already exist."""
    deployments = foundry_account.read_deployments(target)

    if any(not isinstance(row.get("name"), str) for row in deployments):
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


def deployment_template() -> dict[str, Any]:
    """Return the compiled template with the current foundry-models.json.

    Compiling main.bicep copied that file into a variable. Read it again, so that
    choosing another model or version does not need the Bicep compiler.
    """
    template: dict[str, Any] = json.loads(paths.TEMPLATE.read_bytes())
    try:
        models = json.loads(paths.MODELS.read_bytes())
    except ValueError as error:
        raise FoundryError(f"{paths.MODELS} is not valid JSON: {error}") from None

    template["variables"][MODELS_VARIABLE] = models
    return template


def _create_resource_group(target: foundry_account.Target, location: str) -> None:
    foundry_azure.request(
        "PUT",
        foundry_account.group_path(target),
        foundry_azure.RESOURCES_API,
        action="create the resource group",
        body={"location": location},
    )


def _submit_deployment(
    target: foundry_account.Target,
    deployment_name: str,
    template: dict[str, Any],
    parameters: dict[str, Any],
    location: str,
) -> None:
    """Run the ARM deployment, explaining a failure whose cause is known.

    Anything not recognised propagates unchanged. The journal and firewall
    recovery see the same exception either way: it is raised from here and the
    journal's pending record is left for the next run to settle.
    """
    path = foundry_account.deployment_path(target, deployment_name)
    action = "deploy the template"
    properties = {
        # Incremental: resources that the template does not name are left alone.
        "mode": "Incremental",
        "template": template,
        "parameters": {name: {"value": value} for name, value in parameters.items()},
    }

    try:
        foundry_azure.request(
            "PUT",
            path,
            foundry_azure.RESOURCES_API,
            action=action,
            body={"properties": properties},
        )
        finished = foundry_azure.wait_until_finished(
            path, foundry_azure.RESOURCES_API, action=action
        )

        if finished["properties"]["provisioningState"] != "Succeeded":
            entries = foundry_azure.error_entries(finished["properties"])
            raise foundry_azure.failure(action, entries)
    except foundry_azure.AzureError as error:
        raise foundry_diagnostics.deployment_failure(error, location) from None
