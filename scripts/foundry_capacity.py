"""Resolve the largest deployable Global Standard capacities for a new model set."""

from collections.abc import Callable
import json
from math import floor, isfinite
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

if TYPE_CHECKING or __package__:
    from .foundry_azure import FoundryError
else:
    # Run directly from the scripts directory, without the package.
    from foundry_azure import FoundryError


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

    for model in models:
        try:
            sku = deployment_sku(catalog, model)
            meter = _claim_meter(sku, model, meters)
            free = _unallocated_quota(usage, meter)

            available = regional_capacity(az, subscription, region, model)
            if available <= 0:
                raise ValueError("no Azure-reported regional capacity")

            ceiling = min(free, available)
            capacities[model["alias"]] = largest_allowed(ceiling, sku.get("capacity"))
        except (ValueError, TypeError, FoundryError) as error:
            label = f"{model['alias']} ({model['name']} {model['version']})"
            errors.append(f"{label}: {error}")

    if errors:
        raise FoundryError(
            f"No resources were changed. Max-quota preflight failed in {region}:\n  "
            + "\n  ".join(errors)
        )
    return capacities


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

    raise ValueError("invalid capacity or quota value")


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
        raise ValueError(f"pinned version is not listed for {SKU} in this region")
    if any(sku != skus[0] for sku in skus[1:]):
        raise ValueError(f"conflicting {SKU} catalog entries")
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
        raise ValueError(f"quota meter {meter} is missing, ambiguous, or blocked")

    limit = whole(matches[0].get("limit"))
    allocated = whole(matches[0].get("currentValue"))
    if limit <= allocated:
        raise ValueError("no unallocated quota")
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
            raise ValueError("regional capacity response contains a repeated page")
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
            raise ValueError("invalid Azure regional capacity")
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
        raise ValueError("unexpected next page URL for regional capacity")

    return f"{endpoint}?{parts.query}"


def largest_allowed(ceiling: int, config: Any) -> int:
    """Return the largest capacity up to ``ceiling`` that the SKU accepts."""
    if not isinstance(config, dict):
        raise ValueError("Azure did not report SKU capacity constraints")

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
        raise ValueError(
            "no valid capacity fits the quota and regional limit "
            f"({ceiling} units available)"
        )
    return capacity
