"""Build an effective LiteLLM catalog from an account's Azure deployment snapshot."""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from .foundry_admission import deployment_overrides, settings_for
    from .private_files import _reject_links, atomic_write
    from .upstream_credentials import responses_endpoint
else:
    # Run directly from the package directory, without the package.
    from foundry_admission import deployment_overrides, settings_for
    from private_files import _reject_links, atomic_write
    from upstream_credentials import responses_endpoint


# Azure rate-limit rule keys, mapped to LiteLLM's parameter names.
LIMITS = {"token": "tpm", "request": "rpm"}

SNAPSHOT_MAX_AGE = timedelta(hours=24)
SNAPSHOT_SCHEMA = 3  # Older snapshots cannot distinguish paused deployments.
MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]*")

# One deployment as stored in the snapshot.
Row = dict[str, Any]


# --- Proxy policy -------------------------------------------------------------


def load_policy(
    path: Path,
) -> tuple[dict[str, Any], dict[str, dict[str, int]], dict[str, Any] | None]:
    """Read the proxy policy and split off the parts LiteLLM does not know.

    Returns the LiteLLM settings, the local caps keyed by casefolded deployment
    name, and the ``foundry_admission`` section (None when absent).
    """
    import yaml

    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError:
        raise ValueError(f"Invalid YAML in {path}.") from None

    if not isinstance(config, dict) or "model_list" in config:
        raise ValueError(
            f"Expected proxy policy without model_list in {path}; "
            "routes come from Azure."
        )

    policy = config.pop("foundry_sync", {})
    if not isinstance(policy, dict) or set(policy) - {"local_caps"}:
        raise ValueError("Expected only local_caps under foundry_sync.")

    admission = config.pop("foundry_admission", None)
    _check_admission(admission)
    _check_retry_ownership(config)

    return config, _normalize_caps(policy.get("local_caps", {})), admission


def _check_admission(admission: Any) -> None:
    """Validate foundry_admission now, so a mistake stops startup."""
    if admission is None:
        return
    if not isinstance(admission, dict):
        raise ValueError("foundry_admission must be a map of settings.")

    # Checking the defaults and each override validates every value.
    settings_for(admission, "")
    for name in deployment_overrides(admission):
        if not MODEL_NAME.fullmatch(name):
            raise ValueError(
                f"foundry_admission.deployments: {name!r} is not a deployment name."
            )
        settings_for(admission, name)


# LiteLLM settings with which the router could resend a request, or send it to
# another group, without the admission controller admitting that send.
_FALLBACK_SETTINGS = (
    "fallbacks",
    "context_window_fallbacks",
    "content_policy_fallbacks",
    "default_fallbacks",
)


def _check_retry_ownership(config: dict[str, Any]) -> None:
    """Reject settings that would give LiteLLM retries of its own.

    The admission controller is the only owner of retries. A second owner
    would send to Azure without an admission, so the policy may not enable one;
    a mistake stops startup instead of silently multiplying sends.
    """
    for section in ("router_settings", "litellm_settings"):
        settings = config.get(section)
        if not isinstance(settings, dict):
            continue

        def reject(key: str, section: str = section) -> None:
            raise ValueError(
                f"{section}.{key} would let LiteLLM resend requests that the "
                "admission controller never admitted; retries belong to "
                "foundry_admission.max_retries."
            )

        for key in _FALLBACK_SETTINGS:
            if settings.get(key):
                reject(key)
        if settings.get("num_retries") not in (None, 0):
            reject("num_retries")
        if section == "router_settings":
            if settings.get("model_group_retry_policy"):
                reject("model_group_retry_policy")
            if settings.get("enable_mid_stream_fallback_continuation"):
                reject("enable_mid_stream_fallback_continuation")
            retry_policy = settings.get("retry_policy")
            if isinstance(retry_policy, dict) and any(retry_policy.values()):
                reject("retry_policy")


def _normalize_caps(caps: Any) -> dict[str, dict[str, int]]:
    """Validate local_caps and casefold its deployment names."""
    valid = isinstance(caps, dict) and all(
        isinstance(name, str) and MODEL_NAME.fullmatch(name) and valid_limits(values)
        for name, values in caps.items()
    )
    if not valid:
        raise ValueError(
            "foundry_sync.local_caps must map Azure deployment names to positive "
            "integer tpm/rpm."
        )

    normalized = {name.casefold(): values for name, values in caps.items()}
    if len(normalized) != len(caps):
        raise ValueError("Duplicate deployment names under foundry_sync.local_caps.")
    return normalized


def valid_limits(limits: Any) -> bool:
    """Whether ``limits`` holds only positive integer tpm/rpm values."""
    return (
        isinstance(limits, dict)
        and set(limits).issubset(LIMITS.values())
        and all(type(value) is int and value > 0 for value in limits.values())
    )


# --- Reading Azure's deployment list ------------------------------------------


def normalize_deployments(response: Any) -> dict[str, Row]:
    """Reduce Azure's deployment list to snapshot rows keyed by casefolded name."""
    if not isinstance(response, list):
        raise ValueError("Azure CLI did not return a deployment list.")

    deployments: dict[str, Row] = {}

    for item in response:
        name = item.get("name") if isinstance(item, dict) else None
        if not isinstance(name, str) or not MODEL_NAME.fullmatch(name):
            raise ValueError(
                "Azure returned an invalid deployment name; snapshot not updated."
            )

        key = name.casefold()
        properties = item.get("properties")
        if (
            key in deployments
            or not isinstance(properties, dict)
            or not _nonempty_string(properties.get("provisioningState"))
        ):
            raise ValueError(
                f"Azure returned duplicate or invalid metadata for {name}; "
                "snapshot not updated."
            )

        deployments[key] = _deployment_row(name, properties, item.get("sku"))

    return deployments


def _deployment_row(name: str, properties: dict[str, Any], sku: Any) -> Row:
    """Build the snapshot row for one deployment.

    Model details are only recorded for deployments that have succeeded.
    """
    state = properties["provisioningState"]
    row: Row = {"name": name, "state": state}

    deployment_state = properties.get("deploymentState")
    if isinstance(deployment_state, str):
        row["deployment_state"] = deployment_state

    if state != "Succeeded":
        return row

    model = properties.get("model")
    if (
        not isinstance(model, dict)
        or not _nonempty_string(model.get("name"))
        or not _nonempty_string(model.get("format"))
    ):
        raise ValueError(
            f"Azure returned no usable model metadata for {name}; snapshot not updated."
        )

    row.update(
        model=model["name"],
        format=model["format"],
        responses=capability_enabled(properties.get("capabilities"), "responses"),
        limits=azure_rate_limits(properties.get("rateLimits")),
    )

    if isinstance(model.get("version"), str):
        row["version"] = model["version"]

    if isinstance(sku, dict):
        if isinstance(sku.get("name"), str):
            row["sku"] = sku["name"]
        if type(sku.get("capacity")) is int:
            row["capacity"] = sku["capacity"]

    return row


def _nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def capability_enabled(capabilities: Any, key: str) -> bool:
    """Azure reports capabilities as strings such as "true"."""
    value = capabilities.get(key) if isinstance(capabilities, dict) else None

    if isinstance(value, str):
        return value.casefold() == "true"
    return value is True


def azure_rate_limits(rules: Any) -> dict[str, int]:
    """Return the deployment-wide per-minute limits, keeping the lowest of each."""
    limits: dict[str, int] = {}

    for rule in rules if isinstance(rules, list) else ():
        # Rules with match patterns only cover some requests.
        if not isinstance(rule, dict) or rule.get("matchPatterns") not in (None, []):
            continue

        key, count = rule.get("key"), rule.get("count")
        if (
            not isinstance(key, str)
            or key not in LIMITS
            or rule.get("renewalPeriod") != 60
            or isinstance(count, bool)
            or not isinstance(count, int | float)
            or count <= 0
            or count % 1 != 0
        ):
            continue

        unit, count = LIMITS[key], int(count)
        limits[unit] = min(limits.get(unit, count), count)

    return limits


# --- Snapshot files -----------------------------------------------------------


def snapshot_path(root: Path, endpoint: str) -> Path:
    """Return the snapshot file for an endpoint."""
    canonical = responses_endpoint(endpoint)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return root / ".local" / "foundry-deployments" / f"{digest}.json"


def save_snapshot(
    root: Path, endpoint: str, account: object, deployments: dict[str, Row]
) -> None:
    """Write the key-free snapshot the proxy builds its routes from."""
    endpoint = responses_endpoint(endpoint)
    snapshot = {
        "schema": SNAPSHOT_SCHEMA,
        "endpoint": endpoint,
        "account": str(account),
        "synced_at": datetime.now(UTC).isoformat(),
        "deployments": deployments,
    }
    atomic_write(snapshot_path(root, endpoint), json.dumps(snapshot, indent=2) + "\n")


def load_snapshot(root: Path, endpoint: str) -> dict[str, Any] | None:
    """Return the validated snapshot for an endpoint, or None if never synced."""
    path = snapshot_path(root, endpoint)
    try:
        _reject_links(path)
        snapshot = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except ValueError:
        snapshot = None  # Reported as invalid by the check below.

    try:
        _check_snapshot(snapshot, endpoint)
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError(
            "Invalid, outdated, or mismatched deployment snapshot; "
            "rerun 'foundry sync-deployments'."
        ) from None

    checked: dict[str, Any] = snapshot
    return checked


def _check_snapshot(snapshot: Any, endpoint: str) -> None:
    """Raise if the snapshot is malformed or belongs to another endpoint."""
    if (
        snapshot["schema"] != SNAPSHOT_SCHEMA
        or responses_endpoint(snapshot["endpoint"]) != responses_endpoint(endpoint)
        or not _nonempty_string(snapshot["account"])
    ):
        raise ValueError

    synced = datetime.fromisoformat(snapshot["synced_at"])
    if synced.utcoffset() is None:
        raise ValueError

    for key, row in snapshot["deployments"].items():
        _check_row(key, row)


def _check_row(key: str, row: Any) -> None:
    """Raise if a stored deployment row is malformed."""
    if (
        row["name"].casefold() != key
        or not MODEL_NAME.fullmatch(row["name"])
        or not _nonempty_string(row["state"])
        or not isinstance(row.get("deployment_state", ""), str)
    ):
        raise ValueError

    if row["state"] != "Succeeded":
        return

    if (
        not _nonempty_string(row["model"])
        or not _nonempty_string(row["format"])
        or type(row["responses"]) is not bool
        or not valid_limits(row["limits"])
    ):
        raise ValueError


# --- LiteLLM configuration ----------------------------------------------------


def unavailability(row: Row) -> str | None:
    """Explain why a deployment cannot be a route, or return None if it can."""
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


def effective_config(
    path: Path, root: Path, endpoint: str
) -> tuple[dict[str, Any], list[str]]:
    """Combine the policy at ``path`` with the endpoint's deployment snapshot.

    Returns the LiteLLM configuration and the warnings to show the user.
    """
    snapshot = load_snapshot(root, endpoint)
    if snapshot is None:
        raise ValueError(
            "No deployment snapshot for this endpoint. Run "
            "'foundry sync-deployments' for the account used by the proxy."
        )

    config, caps, admission = load_policy(path)
    notes = [
        *_unmatched("foundry_sync.local_caps", caps, snapshot),
        *_unmatched(
            "foundry_admission.deployments",
            deployment_overrides(admission or {}),
            snapshot,
        ),
    ]
    routes = []

    age = datetime.now(UTC) - datetime.fromisoformat(snapshot["synced_at"])
    if age > SNAPSHOT_MAX_AGE:
        notes.append(
            "Deployment snapshot is older than 24 hours; "
            "rerun 'foundry sync-deployments'."
        )

    for key, row in sorted(snapshot["deployments"].items()):
        if reason := unavailability(row):
            notes.append(f"Omitting {row['name']}: {reason} (per deployment snapshot).")
            continue

        route = _route(row, caps.get(key, {}), notes)
        if (settings := settings_for(admission, row["name"])) is not None:
            route["model_info"]["foundry_admission"] = settings.as_dict()
        routes.append(route)

    if not routes:
        raise ValueError(
            "No healthy Azure OpenAI Responses deployments in the snapshot; "
            "check the account and rerun 'foundry sync-deployments'."
        )

    config["model_list"] = routes
    return config, notes


def _unmatched(
    section: str, names: Iterable[str], snapshot: dict[str, Any]
) -> list[str]:
    """Warn about policy entries that apply to no deployment.

    A misspelled name would otherwise drop the limit it was meant to set. It is
    no error, because one policy may serve several accounts.
    """
    return [
        f"{section}: no deployment is named {name!r}, so its settings have no "
        "effect; check the spelling or rerun 'foundry sync-deployments'."
        for name in sorted(names)
        if name not in snapshot["deployments"]
    ]


def _route(row: Row, caps: dict[str, int], notes: list[str]) -> dict[str, Any]:
    """Build one LiteLLM model_list entry, adding a note for each missing limit."""
    name = row["name"]
    parameters = {
        "model": f"azure/{name}",
        "api_base": "os.environ/FOUNDRY_BASE_URL",
        "api_key": "os.environ/AZURE_API_KEY",
        # The admission controller owns retries, so the router must not resend
        # on its own, before or after a stream is returned. This is the route's
        # own budget; see the router policy and docs/admission-control.md.
        "num_retries": 0,
        **row["limits"],
    }

    for unit in LIMITS.values():
        cap = caps.get(unit)
        if cap is not None:
            # A local cap can only lower what Azure reported.
            parameters[unit] = min(parameters.get(unit, cap), cap)
        elif unit not in parameters:
            notes.append(
                f"{name}: no usable Azure {unit.upper()} limit in the snapshot; "
                "no local cap set."
            )

    return {
        "model_name": name,
        "litellm_params": parameters,
        "model_info": {"mode": "responses", "base_model": f"azure/{row['model']}"},
    }
