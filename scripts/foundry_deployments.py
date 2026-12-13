"""Build an effective LiteLLM catalog from an account's Azure deployment snapshot."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re

if __package__:
    from .private_files import _reject_links, atomic_write
    from .upstream_credentials import responses_endpoint
else:
    from private_files import _reject_links, atomic_write
    from upstream_credentials import responses_endpoint


LIMITS = {"token": "tpm", "request": "rpm"}
SNAPSHOT_MAX_AGE = timedelta(hours=24)
SNAPSHOT_SCHEMA = 3  # Older snapshots cannot distinguish paused deployments.
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")


def load_policy(path):
    import yaml

    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise ValueError(f"Invalid YAML in {path}.") from None
    if not isinstance(config, dict) or "model_list" in config:
        raise ValueError(f"Expected proxy policy without model_list in {path}; routes come from Azure.")
    policy = config.pop("foundry_sync", {})
    if not isinstance(policy, dict) or set(policy) - {"local_caps"}:
        raise ValueError("Expected only local_caps under foundry_sync.")
    caps = policy.get("local_caps", {})
    if not isinstance(caps, dict) or any(
        not isinstance(name, str) or not MODEL_NAME.fullmatch(name) or not valid_limits(values)
        for name, values in caps.items()
    ):
        raise ValueError("foundry_sync.local_caps must map Azure deployment names to positive integer tpm/rpm.")
    normalized = {name.casefold(): values for name, values in caps.items()}
    if len(normalized) != len(caps):
        raise ValueError("Duplicate deployment names under foundry_sync.local_caps.")
    return config, normalized


def valid_limits(limits):
    return (isinstance(limits, dict) and set(limits).issubset(LIMITS.values())
            and all(type(value) is int and value > 0 for value in limits.values()))


def azure_rate_limits(rules):
    limits = {}
    for rule in rules if isinstance(rules, list) else ():
        if not isinstance(rule, dict) or rule.get("matchPatterns") not in (None, []):
            continue
        key, count = rule.get("key"), rule.get("count")
        if (not isinstance(key, str) or key not in LIMITS or rule.get("renewalPeriod") != 60
                or type(count) not in (int, float) or count <= 0 or count % 1 != 0):
            continue
        unit, count = LIMITS[key], int(count)
        limits[unit] = min(limits.get(unit, count), count)
    return limits


def capability_enabled(capabilities, key):
    value = capabilities.get(key) if isinstance(capabilities, dict) else None
    return value is True or isinstance(value, str) and value.casefold() == "true"


def normalize_deployments(response):
    if not isinstance(response, list):
        raise ValueError("Azure CLI did not return a deployment list.")
    deployments = {}
    for item in response:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not MODEL_NAME.fullmatch(name):
            raise ValueError("Azure returned an invalid deployment name; snapshot not updated.")
        key = name.casefold()
        props = item.get("properties")
        if (key in deployments or not isinstance(props, dict)
                or not isinstance(props.get("provisioningState"), str) or not props["provisioningState"]):
            raise ValueError(f"Azure returned duplicate or invalid metadata for {name}; snapshot not updated.")
        state = props["provisioningState"]
        model, sku = props.get("model"), item.get("sku")
        row = {"name": name, "state": state}
        if isinstance(deployment_state := props.get("deploymentState"), str):
            row["deployment_state"] = deployment_state
        if state == "Succeeded":
            if (not isinstance(model, dict) or not isinstance(model.get("name"), str) or not model["name"]
                    or not isinstance(model.get("format"), str) or not model["format"]):
                raise ValueError(f"Azure returned no usable model metadata for {name}; snapshot not updated.")
            capabilities = props.get("capabilities")
            row.update(model=model["name"], format=model["format"],
                       responses=capability_enabled(capabilities, "responses"),
                       limits=azure_rate_limits(props.get("rateLimits")))
            if isinstance(model.get("version"), str):
                row["version"] = model["version"]
            if isinstance(sku, dict):
                if isinstance(sku.get("name"), str):
                    row["sku"] = sku["name"]
                if type(sku.get("capacity")) is int:
                    row["capacity"] = sku["capacity"]
        deployments[key] = row
    return deployments


def snapshot_path(root, endpoint):
    digest = hashlib.sha256(responses_endpoint(endpoint).encode("utf-8")).hexdigest()
    return root / ".local" / "foundry-deployments" / f"{digest}.json"


def load_snapshot(root, endpoint):
    path = snapshot_path(root, endpoint)
    try:
        _reject_links(path)
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        snapshot = None
    try:
        if (snapshot["schema"] != SNAPSHOT_SCHEMA
                or responses_endpoint(snapshot["endpoint"]) != responses_endpoint(endpoint)
                or not isinstance(snapshot["account"], str) or not snapshot["account"]):
            raise ValueError
        synced = datetime.fromisoformat(snapshot["synced_at"])
        if synced.utcoffset() is None:
            raise ValueError
        for key, row in snapshot["deployments"].items():
            if (row["name"].casefold() != key or not MODEL_NAME.fullmatch(row["name"])
                    or not isinstance(row["state"], str) or not row["state"]
                    or not isinstance(row.get("deployment_state", ""), str)):
                raise ValueError
            if row["state"] == "Succeeded" and (not isinstance(row["model"], str) or not row["model"]
                                                 or not isinstance(row["format"], str) or not row["format"]
                                                 or type(row["responses"]) is not bool
                                                 or not valid_limits(row["limits"])):
                raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("Invalid, outdated, or mismatched deployment snapshot; rerun 'uv run foundry sync-deployments'.") from None
    return snapshot


def save_snapshot(root, endpoint, account, deployments):
    endpoint = responses_endpoint(endpoint)
    snapshot = {"schema": SNAPSHOT_SCHEMA, "endpoint": endpoint, "account": str(account),
                "synced_at": datetime.now(timezone.utc).isoformat(), "deployments": deployments}
    atomic_write(snapshot_path(root, endpoint), json.dumps(snapshot, indent=2) + "\n")


def unavailability(row):
    if row["state"] != "Succeeded":
        return f"Azure state: {row['state']}"
    if row.get("deployment_state", "").casefold() == "paused":
        return "Azure deployment is paused"
    if row["format"].casefold() != "openai":
        return f"unsupported Azure model format: {row['format']}"
    if not MODEL_NAME.fullmatch(row["model"]):
        return "unsupported Azure model name"
    if not row["responses"]:
        return "Azure does not advertise Responses API support"
    return None


def effective_config(path, root, endpoint):
    snapshot = load_snapshot(root, endpoint)
    if snapshot is None:
        raise ValueError("No deployment snapshot for this endpoint. Run 'uv run foundry sync-deployments' "
                         "for the account used by the proxy.")
    config, caps = load_policy(path)
    notes, active = [], []
    if datetime.now(timezone.utc) - datetime.fromisoformat(snapshot["synced_at"]) > SNAPSHOT_MAX_AGE:
        notes.append("Deployment snapshot is older than 24 hours; rerun 'uv run foundry sync-deployments'.")
    for key, row in sorted(snapshot["deployments"].items()):
        name = row["name"]
        if reason := unavailability(row):
            notes.append(f"Omitting {name}: {reason} (per deployment snapshot).")
            continue
        params = {"model": f"azure/{name}", "api_base": "os.environ/FOUNDRY_BASE_URL",
                  "api_key": "os.environ/AZURE_API_KEY", **row["limits"]}
        for unit in LIMITS.values():
            cap = caps.get(key, {}).get(unit)
            if cap is not None:
                params[unit] = min(params.get(unit, cap), cap)
            elif unit not in params:
                notes.append(f"{name}: no usable Azure {unit.upper()} limit in the snapshot; no local cap set.")
        active.append({"model_name": name, "litellm_params": params,
                       "model_info": {"mode": "responses", "base_model": f"azure/{row['model']}"}})
    if not active:
        raise ValueError("No healthy Azure OpenAI Responses deployments in the snapshot; "
                         "check the account and rerun 'uv run foundry sync-deployments'.")
    config["model_list"] = active
    return config, notes
