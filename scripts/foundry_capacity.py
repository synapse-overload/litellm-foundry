"""Resolve the largest deployable Global Standard capacities for a new model set."""

import json
from math import floor, isfinite
from urllib.parse import urlsplit

if __package__:
    from .foundry_azure import FoundryError
else:
    from foundry_azure import FoundryError


SKU = "GlobalStandard"
FORMAT = "OpenAI"


def field(data, key, default=None):
    return data.get(key, default) if isinstance(data, dict) else default


def text(value):
    return value.casefold() if isinstance(value, str) else ""


def entries(data, source):
    if not isinstance(data, list) or not all(isinstance(row, dict) for row in data):
        raise FoundryError(f"Azure returned invalid {source} data.")
    return data


def whole(value):
    if type(value) is int or (type(value) is float and value.is_integer()):
        value = int(value)
        if value >= 0:
            return value
    raise ValueError("invalid capacity or quota value")


def model_matches(row, model):
    return (text(field(row, "format")) == FORMAT.casefold()
            and text(field(row, "name")) == model["name"].casefold()
            and field(row, "version") == model["version"])


def deployment_sku(catalog, model):
    by_kind = {"aiservices": [], "openai": []}
    for row in catalog:
        kind = text(row.get("kind"))
        if kind in by_kind and model_matches(row.get("model"), model):
            by_kind[kind].extend(sku for sku in (row["model"].get("skus") or [])
                                 if text(field(sku, "name")) == SKU.casefold())
    skus = by_kind["aiservices"] or by_kind["openai"]
    if not skus:
        raise ValueError(f"pinned version is not listed for {SKU} in this region")
    if any(sku != skus[0] for sku in skus[1:]):
        raise ValueError(f"conflicting {SKU} catalog entries")
    return skus[0]


def regional_capacity(az, subscription, region, model):
    endpoint = f"/subscriptions/{subscription}/providers/Microsoft.CognitiveServices/modelCapacities"
    url = endpoint
    parameters = ["--url-parameters", "api-version=2024-10-01", f"modelFormat={FORMAT}",
                  f"modelName={model['name']}", f"modelVersion={model['version']}"]
    capacities, seen = [], set()
    while url:
        if url in seen:
            raise ValueError("regional capacity response contains a repeated page")
        seen.add(url)
        result = az(["rest", "--method", "get", "--url", url, *parameters], subscription)
        for row in entries(field(result, "value"), "regional capacity"):
            props = row.get("properties")
            if (text(row.get("location")) == region.casefold()
                    and text(field(props, "skuName")) == SKU.casefold()
                    and model_matches(field(props, "model"), model)):
                value = props.get("availableCapacity")
                if type(value) not in (int, float) or not isfinite(value) or value < 0:
                    raise ValueError("invalid Azure regional capacity")
                capacities.append(floor(value))
        link = field(result, "nextLink")
        if not link:
            break
        parts = urlsplit(link)
        if (parts.scheme != "https" or parts.netloc.casefold() != "management.azure.com"
                or parts.path.casefold() != endpoint.casefold() or not parts.query):
            raise ValueError("unexpected next page URL for regional capacity")
        url = f"{endpoint}?{parts.query}"
        parameters = []
    return min(capacities, default=0)


def largest_allowed(ceiling, config):
    if not isinstance(config, dict):
        raise ValueError("Azure did not report SKU capacity constraints")
    minimum = max(1, whole(config.get("minimum", 1)))
    ceiling = min(ceiling, whole(config.get("maximum", ceiling)))
    step = whole(config.get("step", 1)) or 1
    if allowed := config.get("allowedValues"):
        capacity = max((value for raw in allowed if minimum <= (value := whole(raw)) <= ceiling), default=0)
    else:
        capacity = minimum + (ceiling - minimum) // step * step if ceiling >= minimum else 0
    if not capacity:
        raise ValueError(f"no valid capacity fits the quota and regional limit ({ceiling} units available)")
    return capacity


def maximum_capacities(az, root, subscription, region):
    models = json.loads((root / "foundry-models.json").read_text(encoding="utf-8"))
    catalog = entries(az(["cognitiveservices", "model", "list", "--location", region], subscription), "catalog")
    usage = entries(az(["cognitiveservices", "usage", "list", "--location", region], subscription), "quota")
    capacities, meters, errors = {}, set(), []
    for model in models:
        try:
            sku = deployment_sku(catalog, model)
            meter = text(sku.get("usageName")) or f"{FORMAT}.{SKU}.{model['name']}".casefold()
            if meter in meters:
                raise ValueError("shares a quota meter with another requested model; no unambiguous per-model maximum")
            meters.add(meter)
            matches = [row for row in usage if text(field(row.get("name"), "value")) == meter]
            if len(matches) != 1 or text(matches[0].get("status")) == "blocked":
                raise ValueError(f"quota meter {meter} is missing, ambiguous, or blocked")
            free = whole(matches[0].get("limit")) - whole(matches[0].get("currentValue"))
            if free <= 0:
                raise ValueError("no unallocated quota")
            available = regional_capacity(az, subscription, region, model)
            if available <= 0:
                raise ValueError("no Azure-reported regional capacity")
            capacities[model["alias"]] = largest_allowed(min(free, available), sku.get("capacity"))
        except (ValueError, TypeError, FoundryError) as error:
            errors.append(f"{model['alias']} ({model['name']} {model['version']}): {error}")
    if errors:
        raise FoundryError(f"No resources were changed. Max-quota preflight failed in {region}:\n  "
                           + "\n  ".join(errors))
    return capacities
