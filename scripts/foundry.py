#!/usr/bin/env python3
"""Select a Foundry account, deploy, manage keys, or inspect deployments and quotas."""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import secrets
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

if __package__:
    from . import foundry_capacity, foundry_deployments, foundry_firewall
    from .foundry_azure import FoundryError, az, egress_ip
    from .private_files import _reject_links, atomic_write, exclusive_lock
    from .upstream_credentials import legacy_pair, responses_endpoint
else:
    import foundry_capacity
    import foundry_deployments
    import foundry_firewall
    from foundry_azure import FoundryError, az, egress_ip
    from private_files import _reject_links, atomic_write, exclusive_lock
    from upstream_credentials import legacy_pair, responses_endpoint


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GROUP = "rg-litellm-foundry"
DEFAULT_LOCATION = "francecentral"


def name_value(value):
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}[a-z0-9]", value):
        raise argparse.ArgumentTypeError("must be 2-64 lowercase letters, digits or interior hyphens")
    return value


def capacity_value(value):
    try:
        capacity = int(value)
        if 1 <= capacity <= 1000:
            return capacity
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be an integer between 1 and 1000")


@dataclass(frozen=True)
class Target:
    subscription: str
    resource_group: str
    name: str

    def __str__(self):
        return f"{self.subscription}/{self.resource_group}/{self.name}"


def add_target_arguments(parser):
    """Register the common account flags on a management subcommand."""
    parser.add_argument("--subscription", help="Azure subscription ID or name")
    parser.add_argument("--resource-group", help="Azure resource group")
    parser.add_argument("--name", type=name_value, help="Foundry account name")


def credentials_path():
    return ROOT / ".secrets" / "foundry.json"


def read_json_credentials():
    path = credentials_path()
    try:
        _reject_links(path)
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        raise FoundryError("Cannot read local Foundry credentials; check the private JSON file.") from None
    if not isinstance(data, dict):
        raise FoundryError("Local Foundry credentials must be a JSON object.")
    return data


def selected_target(data):
    if data is None or "target" not in data:
        return None
    target = data["target"]
    if not isinstance(target, dict):
        raise FoundryError("Invalid saved Foundry target.")
    try:
        subscription, group, name = (target[field] for field in ("subscription", "resource_group", "name"))
        return Target(str(UUID(subscription)), group_value(group), name_value(name))
    except (KeyError, ValueError, TypeError, AttributeError, argparse.ArgumentTypeError):
        raise FoundryError("Invalid saved Foundry target.") from None


def group_value(value):
    if (not isinstance(value, str) or not re.fullmatch(r"[\w.()\-]{1,90}", value)
            or value.endswith(".")):
        raise ValueError("Invalid resource group.")
    return value


def resolve_target(args, *, allow_generate=False):
    """Return a Target for account operations; never infer identity from a key or endpoint."""
    saved = selected_target(read_json_credentials())
    subscription = args.subscription if args.subscription is not None else (saved.subscription if saved else None)
    if not subscription or subscription.startswith("-") or not subscription.strip():
        raise FoundryError("Specify --subscription or select a Foundry account with 'foundry target'.")
    try:
        subscription = str(UUID(subscription))
    except ValueError:
        # One stable identity for firewall ownership when different CLI invocations use a name or ID.
        result = az(["account", "show", "--query", "id"], subscription)
        try:
            subscription = str(UUID(result))
        except (TypeError, ValueError, AttributeError):
            raise FoundryError("Could not resolve the Azure subscription ID.") from None
    same_subscription = saved is not None and subscription.casefold() == saved.subscription.casefold()
    resource_group = args.resource_group
    if resource_group is None:
        if saved and not same_subscription:
            raise FoundryError("Specify --resource-group and --name when overriding the selected subscription.")
        resource_group = saved.resource_group if saved else DEFAULT_GROUP
    try:
        resource_group = group_value(resource_group)
    except ValueError:
        raise FoundryError("Invalid Azure resource group.") from None
    name = args.name
    if name is None and saved:
        if not same_subscription or resource_group.casefold() != saved.resource_group.casefold():
            raise FoundryError("Specify --name when overriding the selected subscription or resource group.")
        name = saved.name
    if name is None:
        if not allow_generate:
            raise FoundryError("Specify --name or select a Foundry account with 'foundry target'.")
        name = "litellm-foundry-" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789")
                                            for _ in range(8))
    return Target(subscription, resource_group, name)


def credential_update():
    return exclusive_lock(credentials_path().with_name("foundry.lock"))


def account_az(action, target, *flags, output="json"):
    return az(["cognitiveservices", "account", *action, "--name", target.name,
               "--resource-group", target.resource_group, *flags], target.subscription, output)


def account_details(target, *, require_key_auth=True):
    result = account_az(["show"], target)
    try:
        match = re.fullmatch(r"/subscriptions/([^/]+)/resourceGroups/([^/]+)/providers/"
                             r"Microsoft\.CognitiveServices/accounts/([^/]+)", result["id"], re.I)
        subscription, group, name = match.groups()
        subscription = str(UUID(subscription))
        if (group.casefold(), name.casefold()) != (target.resource_group.casefold(), target.name.casefold()):
            raise ValueError
        if target.subscription != subscription:
            raise ValueError
        properties = result["properties"]
        subdomain = name_value(properties["customSubDomainName"].lower())
    except (KeyError, TypeError, AttributeError, ValueError, argparse.ArgumentTypeError):
        raise FoundryError("Azure CLI did not return the expected account identity and custom subdomain.") from None
    if require_key_auth and properties.get("disableLocalAuth") is True:
        raise FoundryError("Key authentication is disabled for this Foundry account.")
    return Target(subscription, group, name.lower()), f"https://{subdomain}.openai.azure.com"


SLOTS = ("key1", "key2")


def valid_key(key):
    return isinstance(key, str) and bool(key) and not any(c.isspace() for c in key)


def account_keys(target):
    keys = account_az(["keys", "list"], target)
    if (not isinstance(keys, dict) or any(not valid_key(keys.get(slot)) for slot in SLOTS)
            or keys["key1"] == keys["key2"]):
        raise FoundryError("Azure CLI did not return two distinct, nonempty account keys.")
    return keys


def legacy_credentials():
    for suffix in ("ps1", "sh"):
        path = credentials_path().with_name(f"foundry.env.{suffix}")
        try:
            _reject_links(path)
            endpoint, key = legacy_pair(path)
            return {"endpoint": endpoint, "api_key": key}
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            raise FoundryError("Cannot read local legacy Foundry credentials.") from None
    return {}


def local_slot(data, target, endpoint, keys):
    saved = selected_target(data)
    if saved and str(saved).casefold() != str(target).casefold():
        return None
    if data is None:
        data = legacy_credentials()
    try:
        if responses_endpoint(data.get("endpoint")) != responses_endpoint(endpoint):
            return None
    except ValueError:
        return None
    return next((slot for slot in SLOTS if keys[slot] == data.get("api_key")), None)


def publish_credentials(target, endpoint, key):
    data = {"target": {"subscription": target.subscription, "resource_group": target.resource_group,
                       "name": target.name}, "endpoint": endpoint, "api_key": key}
    try:
        atomic_write(credentials_path(), json.dumps(data) + "\n")
    except OSError:
        raise FoundryError("Could not publish local Foundry credentials.") from None


def refresh_target(target, slot=None):
    target, endpoint = account_details(target)
    keys = account_keys(target)
    slot = slot or local_slot(read_json_credentials(), target, endpoint, keys) or "key1"
    publish_credentials(target, endpoint, keys[slot])
    print(f"Selected {target}; local upstream credentials saved using {slot}.")
    print("Restart the proxy to load the file; environment overrides and other consumers are unchanged.")


def require_new_model_aliases(target, capacities):
    expected = (f"/subscriptions/{target.subscription}/resourceGroups/{target.resource_group}/"
                f"providers/Microsoft.CognitiveServices/accounts/{target.name}").casefold()
    ids = az(["resource", "list", "--resource-type", "Microsoft.CognitiveServices/accounts",
              "--name", target.name, "--query", "[].id"], target.subscription)
    if not isinstance(ids, list) or any(not isinstance(value, str) for value in ids):
        raise FoundryError("Could not confirm which Foundry deployment aliases already exist.")
    if expected not in {value.casefold() for value in ids}:
        return
    deployments = account_az(["deployment", "list"], target)
    if not isinstance(deployments, list) or any(not isinstance(row, dict) or
            not isinstance(row.get("name"), str) for row in deployments):
        raise FoundryError("Could not confirm which Foundry deployment aliases already exist.")
    existing = {row["name"].casefold() for row in deployments}
    if collisions := existing.intersection(capacities):
        raise FoundryError("--max-quota is for new deployments and will not resize existing aliases: "
                           + ", ".join(sorted(collisions)) + ". No Azure resources were changed.")


def deploy(args):
    target = resolve_target(args, allow_generate=True)
    public_ip = egress_ip(args.public_ip)
    with (foundry_firewall.deployment(ROOT, target.subscription, target.resource_group,
                                     target.name, public_ip) as begin_deployment,
          TemporaryDirectory(prefix="foundry-deploy-") as directory):
        parameters = [f"foundryName={target.name}", f"allowedPublicIp={public_ip}",
                      f"location={args.location}", f"modelCapacity={args.capacity or 0}"]
        if args.max_quota:
            capacities = foundry_capacity.maximum_capacities(az, ROOT, target.subscription, args.location)
            require_new_model_aliases(target, capacities)
            print("Preflight capacity units: " + ", ".join(f"{alias}={n}" for alias, n in capacities.items()),
                  flush=True)
            path = Path(directory) / "capacity.json"
            path.write_text(json.dumps({
                "$schema": "https://schema.management.azure.com/schemas/2019-04-01/deploymentParameters.json#",
                "contentVersion": "1.0.0.0", "parameters": {"modelCapacities": {"value": capacities}},
            }), encoding="utf-8")
            parameters.insert(0, f"@{path}")
        az(["group", "create", "--name", target.resource_group, "--location", args.location],
           target.subscription, "none")
        az(["deployment", "group", "create", "--resource-group", target.resource_group,
            "--name", begin_deployment(), "--mode", "Incremental",
            "--template-file", str(ROOT / "main.bicep"), "--parameters", *parameters],
           target.subscription, "none")
    print(f"Deployed Foundry target: {target}\nPermitted public IP: {public_ip}")
    print("Use 'foundry target' with the deployed account flags to select it.")


def firewall(args):
    target = resolve_target(args)
    ip = foundry_firewall.update(ROOT, target.subscription, target.resource_group, target.name,
                                 public_ip=args.public_ip, old_ip=args.old_ip)
    print(f"Confirmed firewall IP for {target}: {ip}")


def sync_deployments(args, *, report=print):
    target, endpoint = account_details(resolve_target(args), require_key_auth=False)
    endpoint = responses_endpoint(endpoint)
    path = foundry_deployments.snapshot_path(ROOT, endpoint)
    with exclusive_lock(path.with_suffix(".lock")):
        try:
            previous = foundry_deployments.load_snapshot(ROOT, endpoint)
        except ValueError:
            previous = None  # A successful sync replaces an older or malformed snapshot.
        response = account_az(["deployment", "list"], target)
        try:
            deployments = foundry_deployments.normalize_deployments(response)
        except ValueError as error:
            raise FoundryError(str(error)) from None
        foundry_deployments.save_snapshot(ROOT, endpoint, target, deployments)

    report(f"Synced deployments for {target}. Azure resources and local credentials were not changed.")
    for _, row in sorted(deployments.items()):
        name = row["name"]
        if reason := foundry_deployments.unavailability(row):
            report(f"  {name}: omitted ({reason})")
            continue
        version = f" version {row['version']}" if row.get("version") else ""
        sku = f" [{row['sku']}]" if row.get("sku") else ""
        limits = [f"{row['limits'][unit]:,} {unit.upper()}" if unit in row["limits"]
                  else f"{unit.upper()} not reported" for unit in foundry_deployments.LIMITS.values()]
        report(f"  {name}: {row['model']}{version}{sku}; {', '.join(limits)}")
    if not any(foundry_deployments.unavailability(row) is None for row in deployments.values()):
        report("No healthy Azure OpenAI Responses deployments found; the proxy will not start with this snapshot.")
    if previous and previous["account"].casefold() == str(target).casefold():
        old = previous["deployments"]
        changed = sorted(name for name in old.keys() | deployments.keys()
                         if old.get(name) != deployments.get(name))
        report(f"Changed since last sync: {', '.join(changed) or 'none'}")
    report("Restart the proxy to apply the snapshot.")
    return endpoint


def render_config(args):
    import yaml

    def report(message):
        print(message, file=sys.stderr)

    endpoint = sync_deployments(args, report=report)
    try:
        config, notes = foundry_deployments.effective_config(ROOT / "litellm.policy.yaml", ROOT, endpoint)
    except ValueError as error:
        raise FoundryError(str(error)) from None
    for note in notes:
        report(f"Warning: {note}")
    print(yaml.safe_dump(config, sort_keys=False), end="")


def target_command(args):
    if all(value is None for value in (args.subscription, args.resource_group, args.name)):
        target = selected_target(read_json_credentials())
        if target is None:
            raise FoundryError("No Foundry account selected; supply the account flags to 'foundry target'.")
        print(target)
        return
    credentials(args)


def credentials(args):
    with credential_update():
        refresh_target(resolve_target(args), getattr(args, "slot", None))


def rotate_key(args):
    with credential_update():
        target, endpoint = account_details(resolve_target(args))
        before = account_keys(target)
        active = local_slot(read_json_credentials(), target, endpoint, before)
        if active is None:
            raise FoundryError("Cannot match the local upstream key to this account. "
                               "Run 'foundry credentials' for the account before rotating.")
        slot = args.slot
        standby = next(candidate for candidate in SLOTS if candidate != slot)
        impact = (f"Regenerating {slot} on {target} invalidates it for every consumer, including "
                  "running proxies still using that slot. The other slot will not be rotated.")
        if not args.yes:
            raise FoundryError(f"{impact} Coordinate consumers first, then rerun with --yes.")
        print(impact, flush=True)
        if active == slot:
            publish_credentials(target, endpoint, before[standby])
            print(f"Saved {standby} locally before regenerating {slot}.", flush=True)
        try:
            account_az(["keys", "regenerate"], target, "--key-name", slot.capitalize(), output="none")
            after = account_keys(target)
            if after[slot] == before[slot] or after[standby] != before[standby]:
                raise FoundryError("Could not confirm the expected key slot changes.")
            publish_credentials(target, endpoint, after[slot])
        except FoundryError:
            raise FoundryError(f"Could not complete rotation of {slot}; Azure may have changed it. "
                               "Run 'foundry credentials' for the same account "
                               f"(optionally with --slot {slot}) to refresh without regenerating again.") from None
        print(f"Rotated {slot}; refreshed local upstream credentials. Restart the proxy to load them.")


def discover_regions(subscription):
    provider = az(["provider", "show", "--namespace", "Microsoft.CognitiveServices"], subscription)
    locations = {
        loc.casefold()
        for item in provider.get("resourceTypes", [])
        if item.get("resourceType", "").casefold() == "locations/usages"
        for loc in item.get("locations", [])
    }
    available = az(["account", "list-locations"], subscription)
    regions = [item["name"] for item in available
               if item.get("metadata", {}).get("regionType", "").casefold() == "physical"
               and any(str(item.get(field, "")).casefold() in locations
                       for field in ("name", "displayName", "regionalDisplayName"))]
    if not regions:
        raise FoundryError("No regional quota endpoints found; specify --region.")
    return regions


def quota_row(region, quota):
    name = quota.get("name") or {}
    parts = name.get("value", "").split(".", 2)
    kind = parts[1] if len(parts) > 1 else ""
    model = parts[2] if len(parts) == 3 and kind.casefold() != "finetuned" else "(shared)"
    label = name.get("localizedValue", "").casefold()
    scale = 10000 if "ten thousand" in label or "10,000" in label else (
        1000 if "thousand" in label or "1,000" in label else 1)
    unit = ("Queued tokens" if label.startswith("enqueued") else
            "TPM" if "tokens per minute" in label else
            "RPM" if "requests per minute" in label else
            "PTU" if "throughput unit" in label else
            "Deployments" if "deployments" in label else "Quota units")
    limit = quota.get("limit", 0) * scale
    allocated = quota.get("currentValue", 0) * scale
    return {"Region": region, "Model": model, "DeploymentType": kind, "Unit": unit,
            "Limit": limit, "Allocated": allocated, "Free": limit - allocated}


def quotas(args):
    if args.subscription is None:
        target = selected_target(read_json_credentials())
        if target is None:
            raise FoundryError("Specify --subscription or select a Foundry account with 'foundry target'.")
        args.subscription = target.subscription
    regions = args.region or discover_regions(args.subscription)
    models = {value.casefold() for value in args.model or []}
    kinds = {value.casefold() for value in args.deployment_type or []}
    rows, successes = [], 0
    for region in sorted(set(regions), key=str.casefold):
        try:
            usage = az(["cognitiveservices", "usage", "list", "--location", region],
                       args.subscription)
        except FoundryError as error:
            print(f"Warning: could not read quota in {region}; skipping. {error}", file=sys.stderr)
            continue
        successes += 1
        for quota in usage:
            if not (quota.get("name") or {}).get("value", "").casefold().startswith("openai."):
                continue
            if not args.include_zero and quota.get("limit", 0) == 0:
                continue
            row = quota_row(region, quota)
            if models and row["Model"].casefold() not in models:
                continue
            if kinds and row["DeploymentType"].casefold() not in kinds:
                continue
            rows.append(row)
    if not successes:
        raise FoundryError("Could not read quota in any requested region.")
    rows.sort(key=lambda row: (row["Unit"], -row["Free"], row["Model"],
                               row["Region"], row["DeploymentType"]))
    if args.json:
        print(json.dumps(rows, indent=2))
    elif not rows:
        print("No matching quota meters. Remove a filter or use --include-zero.")
    else:
        columns = ("Region", "Model", "DeploymentType", "Unit", "Limit", "Allocated", "Free")
        widths = {col: max(len(col), *(len(str(row[col])) for row in rows)) for col in columns}
        print("  ".join(col.ljust(widths[col]) for col in columns))
        for row in rows:
            print("  ".join(str(row[col]).ljust(widths[col]) for col in columns))


def parser():
    root = argparse.ArgumentParser(prog="foundry", description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    deployment = commands.add_parser("deploy", help="create a resource group and deploy main.bicep")
    selection = commands.add_parser("target", help="show or select the checkout's Foundry account")
    credentials_parser = commands.add_parser("credentials", help="refresh local credentials without rotation")
    rotation = commands.add_parser("rotate-key", help="regenerate one shared upstream Azure key")
    quota_parser = commands.add_parser("quotas", help="list and filter regional quota meters")
    firewall_parser = commands.add_parser("firewall", help="replace only the managed public IP rule")
    firewall_parser.add_argument("--public-ip", help="new public IPv4 (default: discover via ipify.org)")
    firewall_parser.add_argument("--old-ip", help="existing host rule to explicitly adopt if none is managed")
    firewall_parser.set_defaults(handler=firewall)
    sync = commands.add_parser("sync-deployments", help="read Azure deployment metadata for the local proxy")
    sync.set_defaults(handler=sync_deployments)
    render = commands.add_parser("render-config", help="sync an Azure account and print key-free LiteLLM YAML")
    render.set_defaults(handler=render_config)
    for sub in (deployment, selection, credentials_parser, rotation, firewall_parser, sync, render):
        add_target_arguments(sub)
    quota_parser.add_argument("--subscription", help="Azure subscription (defaults to selected target)")
    selection.set_defaults(handler=target_command)
    credentials_parser.add_argument("--slot", choices=SLOTS,
                                    help="key to save (default: keep matching local slot, otherwise key1)")
    rotation.add_argument("--slot", choices=SLOTS, required=True,
                          help="shared Azure key slot to invalidate for all consumers")
    rotation.add_argument("--yes", action="store_true", help="acknowledge impact on all consumers of the slot")
    rotation.set_defaults(handler=rotate_key)
    deployment.add_argument("--location", default=DEFAULT_LOCATION)
    models = deployment.add_mutually_exclusive_group()
    models.add_argument("--capacity", type=capacity_value, help="deploy all four models at a fixed capacity")
    models.add_argument("--max-quota", action="store_true",
                        help="deploy all four models at their largest preflighted capacity (default: no models)")
    deployment.add_argument("--public-ip", help="public IPv4 (otherwise discovered via ipify.org)")
    deployment.set_defaults(handler=deploy)
    credentials_parser.set_defaults(handler=credentials)
    quota_parser.add_argument("--region", action="append", help="Azure region; repeat to select multiple")
    quota_parser.add_argument("--model", action="append", help="model name; repeat to select multiple")
    quota_parser.add_argument("--deployment-type", action="append", help="meter type; repeat to select multiple")
    quota_parser.add_argument("--include-zero", action="store_true")
    quota_parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    quota_parser.set_defaults(handler=quotas)
    return root


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        args.handler(args)
    except (FoundryError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
