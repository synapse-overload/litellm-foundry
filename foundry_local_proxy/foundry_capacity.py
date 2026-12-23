"""Resolve the largest deployable Global Standard capacities for a new model set."""

from collections.abc import Callable
import json
from math import floor, isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING or __package__:
    from .foundry_azure import AzureError, FoundryError
    from .foundry_diagnostics import (
        Finding,
        Problem,
        Reason,
        describe,
        findings,
        recovery_steps,
    )
else:
    # Run directly from the package directory, without the package.
    from foundry_azure import AzureError, FoundryError
    from foundry_diagnostics import (
        Finding,
        Problem,
        Reason,
        describe,
        findings,
        recovery_steps,
    )


SKU = "GlobalStandard"
FORMAT = "OpenAI"

# The Azure CLI runner, foundry_azure.az, passed in by the caller.
AzureCli = Callable[..., Any]


def maximum_capacities(
    az: AzureCli, root: Path, subscription: str, region: str
) -> dict[str, int]:
    """Return the largest capacity each model in foundry-models.json can use.

    Every model is checked before failing, so the error lists all problems.
    """
    models = json.loads((root / "foundry-models.json").read_text(encoding="utf-8"))

    location = ["--location", region]
    catalog = entries(
        az(["cognitiveservices", "model", "list", *location], subscription),
        "catalog",
    )
    usage = entries(
        az(["cognitiveservices", "usage", "list", *location], subscription),
        "quota",
    )

    capacities: dict[str, int] = {}
    meters: set[str] = set()
    errors = []
    found: list[Finding] = []

    for model in models:
        try:
            sku = deployment_sku(catalog, model)
            meter = _claim_meter(sku, model, meters)
            free = _unallocated_quota(usage, meter)

            available = regional_capacity(az, subscription, region, model)
            if available <= 0:
                raise Problem("no Azure-reported regional capacity", Reason.NO_CAPACITY)

            ceiling = min(free, available)
            capacities[model["alias"]] = largest_allowed(ceiling, sku.get("capacity"))
        except (ValueError, TypeError, FoundryError) as error:
            label = f"{model['alias']} ({model['name']} {model['version']})"
            errors.append(f"{label}: {_failure_text(error)}")
            found.extend(findings(error))

    if errors:
        raise FoundryError(_preflight_failure(region, errors, found))
    return capacities


def _failure_text(error: Exception) -> str:
    """The reason for one model's failure, without Azure's raw output."""
    if isinstance(error, AzureError) and (cause := describe(error)):
        return f"Azure reported {cause}"
    return str(error)


def _preflight_failure(region: str, errors: list[str], found: list[Finding]) -> str:
    """The failure message: every problem, then what to do about each reason."""
    message = (
        f"No resources were changed. Max-quota preflight failed in {region}:\n  "
        + "\n  ".join(errors)
    )

    if steps := recovery_steps(found, region):
        message += "\nWhat to do:\n  " + "\n  ".join(steps)
    return message


def field(data: Any, key: str, default: Any = None) -> Any:
    """Read ``key`` if ``data`` is a dictionary, else return the default."""
    return data.get(key, default) if isinstance(data, dict) else default


def text(value: Any) -> str:
    """Casefold a string for comparison; anything else becomes empty."""
    return value.casefold() if isinstance(value, str) else ""


def entries(data: Any, source: str) -> list[dict[str, Any]]:
    """Require a list of dictionaries from Azure."""
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise FoundryError(f"Azure returned invalid {source} data.")
    return data


def whole(value: Any) -> int:
    """Require a non-negative whole number; booleans and strings are rejected."""
    if type(value) is int or (type(value) is float and value.is_integer()):
        number = int(value)
        if number >= 0:
            return number

    raise Problem("invalid capacity or quota value", Reason.MISSING_DATA)


def model_matches(row: Any, model: dict[str, str]) -> bool:
    """Whether an Azure model record is exactly the pinned name and version."""
    return (
        text(field(row, "format")) == FORMAT.casefold()
        and text(field(row, "name")) == model["name"].casefold()
        and field(row, "version") == model["version"]
    )


def deployment_sku(
    catalog: list[dict[str, Any]], model: dict[str, str]
) -> dict[str, Any]:
    """Find the model's Global Standard SKU, preferring AIServices entries."""
    by_kind: dict[str, list[dict[str, Any]]] = {"aiservices": [], "openai": []}

    for row in catalog:
        kind = text(row.get("kind"))
        if kind not in by_kind or not model_matches(row.get("model"), model):
            continue

        for sku in row["model"].get("skus") or []:
            if text(field(sku, "name")) == SKU.casefold():
                by_kind[kind].append(sku)

    skus = by_kind["aiservices"] or by_kind["openai"]
    if not skus:
        raise Problem(
            f"pinned version is not listed for {SKU} in this region", Reason.NO_CAPACITY
        )
    if any(sku != skus[0] for sku in skus[1:]):
        raise Problem(f"conflicting {SKU} catalog entries", Reason.MISSING_DATA)
    return skus[0]


def _claim_meter(sku: dict[str, Any], model: dict[str, str], meters: set[str]) -> str:
    """Return the model's quota meter and record it as taken."""
    default = f"{FORMAT}.{SKU}.{model['name']}".casefold()
    meter = text(sku.get("usageName")) or default

    if meter in meters:
        raise ValueError(
            "shares a quota meter with another requested model; no unambiguous "
            "per-model maximum"
        )
    meters.add(meter)
    return meter


def _unallocated_quota(usage: list[dict[str, Any]], meter: str) -> int:
    """Return the quota on ``meter`` that no deployment has claimed yet."""
    matches = [row for row in usage if text(field(row.get("name"), "value")) == meter]
    if len(matches) != 1 or text(matches[0].get("status")) == "blocked":
        raise Problem(
            f"quota meter {meter} is missing, ambiguous, or blocked",
            Reason.MISSING_DATA,
        )

    limit = whole(matches[0].get("limit"))
    allocated = whole(matches[0].get("currentValue"))
    if limit <= allocated:
        raise Problem("no unallocated quota", Reason.EXHAUSTED_QUOTA)
    return limit - allocated


def regional_capacity(
    az: AzureCli, subscription: str, region: str, model: dict[str, str]
) -> int:
    """Return the smallest capacity Azure reports for the model in the region."""
    endpoint = (
        f"/subscriptions/{subscription}/providers/"
        "Microsoft.CognitiveServices/modelCapacities"
    )
    url: str | None = endpoint
    parameters = [
        "--url-parameters",
        "api-version=2024-10-01",
        f"modelFormat={FORMAT}",
        f"modelName={model['name']}",
        f"modelVersion={model['version']}",
    ]
    capacities: list[int] = []
    seen: set[str] = set()

    while url:
        if url in seen:
            raise Problem(
                "regional capacity response contains a repeated page",
                Reason.MISSING_DATA,
            )
        seen.add(url)

        result = az(
            ["rest", "--method", "get", "--url", url, *parameters], subscription
        )
        capacities.extend(_page_capacities(result, region, model))

        url = _next_page(field(result, "nextLink"), endpoint)
        parameters = []  # A next-page link already carries its query string.

    return min(capacities, default=0)


def _page_capacities(result: Any, region: str, model: dict[str, str]) -> list[int]:
    """Pick this region, SKU and model out of one page of capacity rows."""
    capacities = []

    for row in entries(field(result, "value"), "regional capacity"):
        properties = row.get("properties")
        if (
            text(row.get("location")) != region.casefold()
            or text(field(properties, "skuName")) != SKU.casefold()
            or not model_matches(field(properties, "model"), model)
        ):
            continue

        value = field(properties, "availableCapacity")
        if type(value) not in (int, float) or not isfinite(value) or value < 0:
            raise Problem("invalid Azure regional capacity", Reason.MISSING_DATA)
        capacities.append(floor(value))

    return capacities


def _next_page(link: Any, endpoint: str) -> str | None:
    """Turn an Azure nextLink into a relative URL, refusing to go elsewhere."""
    if not link:
        return None

    parts = urlsplit(link)
    if (
        parts.scheme != "https"
        or parts.netloc.casefold() != "management.azure.com"
        or parts.path.casefold() != endpoint.casefold()
        or not parts.query
    ):
        raise Problem(
            "unexpected next page URL for regional capacity", Reason.MISSING_DATA
        )

    return f"{endpoint}?{parts.query}"


def largest_allowed(ceiling: int, config: Any) -> int:
    """Return the largest capacity up to ``ceiling`` that the SKU accepts."""
    if not isinstance(config, dict):
        raise Problem(
            "Azure did not report SKU capacity constraints", Reason.MISSING_DATA
        )

    minimum = max(1, whole(config.get("minimum", 1)))
    ceiling = min(ceiling, whole(config.get("maximum", ceiling)))
    step = whole(config.get("step", 1)) or 1

    if allowed := config.get("allowedValues"):
        choices = [whole(raw) for raw in allowed]
        capacity = max(
            (value for value in choices if minimum <= value <= ceiling), default=0
        )
    elif ceiling >= minimum:
        capacity = minimum + (ceiling - minimum) // step * step
    else:
        capacity = 0

    if not capacity:
        # Below the minimum, quota or regional capacity is what runs short;
        # otherwise the allowed values or step leave no valid size.
        reasons = (
            (Reason.EXHAUSTED_QUOTA, Reason.NO_CAPACITY)
            if ceiling < minimum
            else (Reason.INVALID_SIZING,)
        )
        raise Problem(
            "no valid capacity fits the quota and regional limit "
            f"({ceiling} units available)",
            *reasons,
        )
    return capacity
