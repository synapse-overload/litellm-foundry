"""Explain why a Foundry preflight or deployment failed, and what to do next.

Azure CLI reports a failure as text, often with the real cause nested inside a
wrapper such as ``DeploymentFailed``. ``foundry_azure.error_entries`` reads the
stable service codes out of it; the small handlers here turn a code into one
reason and one recovery step. Only fixed wording is ever shown, never Azure's
own output, which can carry resource names and request details.

A failure no handler recognises is left exactly as it was, so the existing
message and exit behaviour remain the fallback.

Quota link: Foundry's portal has a quota page, but its address cannot be
built from the saved selection (subscription, group, account) in a way that is
verified offline, so no link is generated. The advice gives navigation steps.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, override

if TYPE_CHECKING or __package__:
    from .foundry_azure import AzureError, ErrorEntry, FoundryError
else:
    # Run directly from the scripts directory, without the package.
    from foundry_azure import AzureError, ErrorEntry, FoundryError


class Reason(Enum):
    """Why a deployment cannot proceed; the value is the label shown to users."""

    EXHAUSTED_QUOTA = "quota exhausted"
    NO_CAPACITY = "model or capacity not available here"
    INVALID_SIZING = "capacity not allowed"
    MISSING_DATA = "Azure data missing or inconsistent"


class Problem(ValueError):
    """A preflight finding whose reasons are known without reading Azure output.

    It is a ValueError so that existing handling of preflight failures applies.
    """

    def __init__(self, message: str, *reasons: Reason) -> None:
        super().__init__(message)
        self.reasons = reasons


@dataclass(frozen=True)
class Finding:
    """One recognised cause. ``code`` is empty when the check ran locally."""

    reason: Reason
    code: str = ""

    @override
    def __str__(self) -> str:
        label = self.reason.value
        return f"{self.code} ({label})" if self.code else label


@dataclass(frozen=True)
class Handler:
    """Recognises one reason by its Azure service codes.

    ``message_contains`` is for a broad code such as InvalidResourceProperties,
    which covers many unrelated property errors. It narrows the code and never
    replaces it: text alone, however suggestive, matches nothing.
    """

    reason: Reason
    codes: frozenset[str]
    advice: Callable[[str | None], str]
    message_contains: str = ""

    def matches(self, entry: ErrorEntry) -> bool:
        if entry.code not in self.codes:
            return False
        return self.message_contains.casefold() in entry.message.casefold()


def _quota_advice(region: str | None) -> str:
    where = f" for {region}" if region else ""
    return (
        "Free quota by lowering the capacity of other deployments, or request an "
        "increase in the Azure AI Foundry portal under Management center > Quota"
        f"{where}. 'uv run foundry quotas --deployment-type GlobalStandard' "
        "shows the unallocated quota."
    )


def _capacity_advice(region: str | None) -> str:
    return (
        "Deploy in another region with --location, or choose another model or "
        "version in foundry-models.json; availability differs by region."
    )


def _sizing_advice(region: str | None) -> str:
    return (
        "Use a capacity inside the model's allowed minimum, maximum and step. "
        "--max-quota picks the largest valid capacity; with --capacity N, N must "
        "satisfy those limits."
    )


def _data_advice(region: str | None) -> str:
    return (
        "Check that Azure CLI is signed in with access to the subscription, that "
        "the region name is right, and run the command again."
    )


# The codes this code path can see, with the reason each one means. A code
# not listed here is not guessed at: it takes the unknown path.
#   InsufficientQuota, QuotaExceeded   quota of the subscription is used up
#   SkuNotAvailable                    SKU is not offered in the region
#   DeploymentModelNotSupported        model or version is not offered here
#   InvalidResourceProperties          only when its message names a capacity
HANDLERS = (
    Handler(
        Reason.EXHAUSTED_QUOTA,
        frozenset({"InsufficientQuota", "QuotaExceeded"}),
        _quota_advice,
    ),
    Handler(
        Reason.NO_CAPACITY,
        frozenset({"SkuNotAvailable", "DeploymentModelNotSupported"}),
        _capacity_advice,
    ),
    Handler(
        Reason.INVALID_SIZING,
        frozenset({"InvalidResourceProperties"}),
        _sizing_advice,
        message_contains="capacity",
    ),
)
ADVICE = {
    **{handler.reason: handler.advice for handler in HANDLERS},
    Reason.MISSING_DATA: _data_advice,
}


def findings(error: BaseException) -> list[Finding]:
    """Return every recognised cause of ``error``, in the order Azure listed them."""
    if isinstance(error, Problem):
        return [Finding(reason) for reason in error.reasons]

    if not isinstance(error, AzureError):
        return []

    found = []
    for entry in error.entries:
        for handler in HANDLERS:
            if handler.matches(entry):
                found.append(Finding(handler.reason, entry.code))
                break
    return found


def recovery_steps(found: Iterable[Finding], region: str | None) -> list[str]:
    """One line of advice per distinct reason, in the order first seen."""
    reasons = dict.fromkeys(finding.reason for finding in found)
    return [ADVICE[reason](region) for reason in reasons]


def describe(error: BaseException) -> str | None:
    """A safe one-line cause for ``error``, or None if it is not recognised."""
    found = findings(error)
    return ", ".join(str(finding) for finding in found) if found else None


def deployment_failure(error: FoundryError, region: str | None) -> FoundryError:
    """Replace a recognised deployment failure with an actionable message.

    An unrecognised failure is returned unchanged.
    """
    found = findings(error)
    if not found:
        return error

    causes = ", ".join(str(finding) for finding in found)
    steps = "\n  ".join(recovery_steps(found, region))
    return FoundryError(
        f"Deployment failed: Azure reported {causes}.\n  {steps}\n"
        "Azure's own output is not shown; the failed deployment's details are in "
        "the Azure portal under the resource group's Deployments. After fixing "
        "the cause, rerun the same deploy command; 'foundry firewall' covers an "
        "interrupted deployment."
    )
