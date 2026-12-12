#!/usr/bin/env python3
"""Deploy the Foundry template, save credentials, or inspect quotas."""

import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timezone

if __package__:
    from .private_files import atomic_write
else:
    from private_files import atomic_write


ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GROUP = "rg-litellm-foundry"
DEFAULT_LOCATION = "francecentral"


class FoundryError(Exception):
    pass


def az(arguments, subscription, output="json"):
    """Run Azure CLI, suppressing all output from credential operations."""
    executable = shutil.which("az.cmd" if os.name == "nt" else "az")
    if not executable and os.name == "nt":
        executable = shutil.which("az.exe")
    if not executable:
        raise FoundryError("Azure CLI not found; install it and sign in first.")
    command = [executable, *arguments, "--subscription", subscription,
               "--output", output, "--only-show-errors"]
    if os.name == "nt" and executable.lower().endswith((".cmd", ".bat")):
        # cmd expands percent and exclamation sequences even inside quotes.
        if any(any(char in arg for char in '"%!\r\n') for arg in command):
            raise FoundryError("Azure CLI arguments contain unsafe Windows shell characters.")
        command = (subprocess.list2cmdline([os.environ.get("COMSPEC", "cmd.exe")])
                   + ' /d /v:off /s /c "' + " ".join(f'"{arg}"' for arg in command) + '"')
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", check=False)
    except OSError:
        raise FoundryError("Could not start Azure CLI.") from None
    if result.returncode:
        if arguments[:4] == ["cognitiveservices", "account", "keys", "list"]:
            raise FoundryError("Azure CLI credential request failed; check sign-in and permissions.")
        operation = []
        for argument in arguments:
            if argument.startswith("--"):
                break
            operation.append(argument)
        detail = result.stderr.strip()
        raise FoundryError(f"Azure CLI operation az {' '.join(operation)} failed"
                           + (f": {detail}" if detail else "."))
    if output == "none":
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        raise FoundryError("Azure CLI returned invalid JSON.") from None


def name_value(value):
    if not re.fullmatch(r"[a-z0-9-]{2,64}", value):
        raise argparse.ArgumentTypeError("must be 2-64 lowercase letters, digits or hyphens")
    return value


def capacity_value(value):
    try:
        capacity = int(value)
        if 1 <= capacity <= 1000:
            return capacity
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("must be an integer between 1 and 1000")


def ipv4(value):
    try:
        return str(ipaddress.IPv4Address(value.strip()))
    except ipaddress.AddressValueError:
        raise FoundryError("A valid public egress IPv4 address is required.") from None


def deploy(args):
    name = args.name or "litellm-foundry-" + "".join(
        secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(8))
    if args.public_ip:
        public_ip = ipv4(args.public_ip)
    else:
        try:
            with urllib.request.urlopen("https://api.ipify.org", timeout=10) as response:
                public_ip = ipv4(response.read(128).decode("ascii"))
        except (OSError, UnicodeError, urllib.error.URLError):
            raise FoundryError("Could not discover public IP; specify --public-ip.") from None
    az(["group", "create", "--name", args.resource_group, "--location", args.location],
       args.subscription, "none")
    az(["deployment", "group", "create", "--resource-group", args.resource_group,
        "--name", "foundry-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S"),
        "--template-file", str(ROOT / "main.bicep"), "--parameters",
        f"foundryName={name}", f"allowedPublicIp={public_ip}",
        f"location={args.location}", f"modelCapacity={args.capacity}"],
       args.subscription, "none")
    print(f"Deployment submitted. Foundry resource: {name}\nPermitted public IP: {public_ip}")


def credentials(args):
    result = az(["cognitiveservices", "account", "keys", "list", "--name", args.name,
                 "--resource-group", args.resource_group, "--query", "key1"],
                args.subscription)
    if not isinstance(result, str) or not result.strip():
        raise FoundryError("Azure CLI did not return an API key.")
    path = ROOT / ".secrets" / "foundry.json"
    atomic_write(path, json.dumps({"endpoint": f"https://{args.name}.openai.azure.com",
                                   "api_key": result}) + "\n")
    print(f"Credentials saved privately to {path}")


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
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    deployment = commands.add_parser("deploy", help="create a resource group and deploy main.bicep")
    credentials_parser = commands.add_parser("credentials", help="save the Azure key privately")
    quota_parser = commands.add_parser("quotas", help="list and filter regional quota meters")
    for sub in (deployment, credentials_parser, quota_parser):
        sub.add_argument("--subscription", required=True, help="target Azure subscription ID")
    for sub in (deployment, credentials_parser):
        sub.add_argument("--resource-group", default=DEFAULT_GROUP)
        sub.add_argument("--name", type=name_value, required=sub is credentials_parser,
                         help="Foundry account name" + (" (generated if omitted)" if sub is deployment else ""))
    deployment.add_argument("--location", default=DEFAULT_LOCATION)
    deployment.add_argument("--capacity", type=capacity_value, default=10)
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
