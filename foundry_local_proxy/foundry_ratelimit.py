"""Read Azure's rate-limit headers and classify its 429 responses.

Nothing here imports LiteLLM or keeps state, so the rules can be tested alone.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC
from email.utils import parsedate_to_datetime
from enum import StrEnum
import math
import re

# Every header that carries a retry delay, mapped to the milliseconds one unit
# of its value is worth. Azure documents ``retry-after-ms`` in milliseconds and
# the standard ``retry-after`` counts seconds. Azure's client libraries also read
# ``x-ms-retry-after-ms`` as milliseconds; Azure OpenAI does not document it.
_RETRY_UNIT_MS = {
    "retry-after": 1000,
    "retry-after-ms": 1,
    "x-ms-retry-after-ms": 1,
}

# LiteLLM copies every upstream header under this prefix.
_PROVIDER_PREFIX = "llm_provider-"

# Joins the values of a retry header that was seen twice under one name, such as
# a header and its prefixed copy. No number or HTTP date contains it.
_HINT_SEPARATOR = "|"

# Azure's documented token and request windows are one minute long, so a reset
# further away than that is treated as a misreading rather than trusted.
MAXIMUM_RESET_SECONDS = 60.0

# Headers are upstream input. A count with more digits than this cannot be a
# real limit, and Python refuses to convert a string of thousands of digits.
MAXIMUM_COUNT_DIGITS = 15

# Azure's longest documented quota period is a day. A hint beyond a week is a
# malformed value, and honouring it would stop the deployment until a restart.
MAXIMUM_HINT_MS = 7 * 24 * 60 * 60 * 1000

# Exponential backoff for 429s without a usable hint.
BACKOFF_BASE_MS = 2_000
BACKOFF_CAP_MS = 60_000

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")


@dataclass(frozen=True, slots=True)
class RateLimitHeaders:
    """The rate-limit values one upstream response reported.

    Every field is None when its header was missing or unreadable.
    """

    limit_tokens: int | None = None
    remaining_tokens: int | None = None
    reset_tokens: float | None = None  # seconds
    limit_requests: int | None = None
    remaining_requests: int | None = None
    reset_requests: float | None = None  # seconds
    retry_after_ms: int | None = None

    def any_budget(self) -> bool:
        """Whether any limit or remaining value was reported."""
        return any(
            value is not None
            for value in (
                self.limit_tokens,
                self.remaining_tokens,
                self.limit_requests,
                self.remaining_requests,
            )
        )


class ThrottleKind(StrEnum):
    """Why a request was throttled; each kind is counted separately."""

    LOCAL_LIMITER = "local-limiter"  # LiteLLM's own pre-call check
    TOKENS = "tpm"
    REQUESTS = "rpm"
    REDUCED_LIMIT = "reduced-limit"
    CAPACITY = "capacity"
    OTHER = "other"


def header_name(key: str) -> str:
    """A header's name in lower case, without any ``llm_provider-`` prefix."""
    name = key.lower()
    while name.startswith(_PROVIDER_PREFIX):
        name = name.removeprefix(_PROVIDER_PREFIX)
    return name


def is_retry_header(key: object) -> bool:
    """Whether a header carries a retry delay, in any case and with any prefix."""
    return isinstance(key, str) and header_name(key) in _RETRY_UNIT_MS


def normalize_headers(*sources: object) -> dict[str, str]:
    """Lowercase header names and drop LiteLLM's ``llm_provider-`` prefix.

    LiteLLM stores upstream headers twice, once with that prefix, and an error
    can carry them in more than one mapping, so several copies end up under the
    same name. The first value wins, except for retry hints: differing values
    are all kept, so that ``retry_delay_ms`` can still pick the longest valid
    one whichever copy or source it came from.
    """
    headers: dict[str, str] = {}
    for raw in sources:
        items = getattr(raw, "items", None)
        if not callable(items):
            continue

        for key, value in items():
            if not isinstance(key, str) or not isinstance(value, str | int | float):
                continue
            name = header_name(key)
            text = str(value).strip()
            if name in _RETRY_UNIT_MS and name in headers:
                if text not in headers[name].split(_HINT_SEPARATOR):
                    headers[name] += _HINT_SEPARATOR + text
                continue
            headers.setdefault(name, text)
    return headers


def parse_rate_limit_headers(
    headers: Mapping[str, str], wall_now: float
) -> RateLimitHeaders:
    """Read the documented headers; malformed values become None."""
    hint = retry_delay_ms(headers, wall_now)
    return RateLimitHeaders(
        limit_tokens=_count(headers.get("x-ratelimit-limit-tokens"), positive=True),
        remaining_tokens=_count(headers.get("x-ratelimit-remaining-tokens")),
        reset_tokens=parse_duration(headers.get("x-ratelimit-reset-tokens")),
        limit_requests=_count(headers.get("x-ratelimit-limit-requests"), positive=True),
        remaining_requests=_count(headers.get("x-ratelimit-remaining-requests")),
        reset_requests=parse_duration(headers.get("x-ratelimit-reset-requests")),
        retry_after_ms=hint or None,
    )


def _count(value: str | None, *, positive: bool = False) -> int | None:
    """A non-negative decimal integer of a plausible size, or None."""
    number = _decimal(value)
    if positive and number == 0:
        return None
    return number


def _decimal(value: str | None) -> int | None:
    if value is None or not value.isascii() or not value.isdecimal():
        return None
    return int(value) if len(value) <= MAXIMUM_COUNT_DIGITS else None


def parse_duration(value: str | None) -> float | None:
    """Seconds from ``12``, ``1.5``, ``20ms`` or ``6m0s``, capped at one minute.

    Azure documents bare numbers without a unit; they are read as seconds.
    """
    if value is None:
        return None
    text = value.strip().lower()

    try:
        seconds = float(text)
    except ValueError:
        parts = _DURATION_PART.findall(text)
        if not parts or "".join(number + unit for number, unit in parts) != text:
            return None
        scale = {"h": 3600.0, "m": 60.0, "s": 1.0, "ms": 0.001}
        seconds = sum(float(number) * scale[unit] for number, unit in parts)

    if not math.isfinite(seconds) or seconds < 0:
        return None
    return min(seconds, MAXIMUM_RESET_SECONDS)


def retry_delay_ms(headers: Mapping[str, str], wall_now: float) -> int:
    """Return the longest valid retry hint in milliseconds, or zero if none.

    Header names may have any case and a ``llm_provider-`` prefix. A hint that
    cannot be read counts as none, so it never hides another one or the 429.
    """
    delay = 0

    for key, value in headers.items():
        if not is_retry_header(key) or not isinstance(value, str):
            continue
        name = header_name(key)
        for candidate in value.split(_HINT_SEPARATOR):
            delay = max(delay, _hint_ms(name, candidate.strip(), wall_now))

    return delay


def _hint_ms(name: str, value: str, wall_now: float) -> int:
    """Convert one retry header to milliseconds; 0 when it cannot be used."""
    if value.isascii() and value.isdecimal():
        hint = (_decimal(value) or 0) * _RETRY_UNIT_MS[name]
        return hint if hint <= MAXIMUM_HINT_MS else 0

    if name != "retry-after":
        return 0

    # Only retry-after may also be an HTTP date.
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        hint = max(0, math.ceil((date.timestamp() - wall_now) * 1000))
        return hint if hint <= MAXIMUM_HINT_MS else 0
    except (ValueError, OverflowError, OSError):
        return 0  # An invalid provider hint must not hide the 429.


def retry_headers(delay_ms: int) -> dict[str, str]:
    """Express one delay in both headers, rounding seconds up."""
    delay_ms = max(0, delay_ms)
    return {
        "retry-after-ms": str(delay_ms),
        "retry-after": str((delay_ms + 999) // 1000),
    }


# Message fragments, matched case-insensitively. Azure's wording is not a
# contract, so headers take part in the decision too. "System is experiencing
# high demand" and "The service is temporarily unable to process your request"
# are the documented backend-capacity messages; the bare word "capacity" is only a
# fallback because quota messages can mention capacity as well.
_CAPACITY_WORDS = (
    "high demand",
    "temporarily unable to process",
    "overloaded",
    "server is busy",
)
_TOKEN_WORDS = ("token rate limit", "tokens per min")
_REQUEST_WORDS = ("call rate limit", "request rate limit", "requests per min")


def classify_throttle(
    message: str,
    headers: RateLimitHeaders,
    *,
    configured_tpm: int | None,
    configured_rpm: int | None,
) -> ThrottleKind:
    """Decide why Azure returned a 429.

    A reported limit below the configured one wins, because it explains why a
    budget ran out. Capacity comes next, as it is unrelated to this deployment's
    quota.
    """
    text = message.lower()

    reduced_tokens = (
        configured_tpm is not None
        and headers.limit_tokens is not None
        and headers.limit_tokens < configured_tpm
    )
    reduced_requests = (
        configured_rpm is not None
        and headers.limit_requests is not None
        and headers.limit_requests < configured_rpm
    )
    if reduced_tokens or reduced_requests:
        return ThrottleKind.REDUCED_LIMIT

    if any(word in text for word in _CAPACITY_WORDS):
        return ThrottleKind.CAPACITY
    if any(word in text for word in _TOKEN_WORDS):
        return ThrottleKind.TOKENS
    if any(word in text for word in _REQUEST_WORDS):
        return ThrottleKind.REQUESTS
    if "capacity" in text:
        return ThrottleKind.CAPACITY
    if headers.remaining_tokens == 0:
        return ThrottleKind.TOKENS
    if headers.remaining_requests == 0:
        return ThrottleKind.REQUESTS
    return ThrottleKind.OTHER


def backoff_delay_ms(consecutive: int, uniform: Callable[[], float]) -> int:
    """Exponential backoff with "equal jitter" for the n-th hint-less 429.

    Half of the delay is fixed and half random, so that waiting clients spread
    out without any of them retrying almost at once.
    """
    # Bounded, so that many failures cannot build an enormous integer.
    exponent = min(max(0, consecutive - 1), 16)
    ceiling = min(BACKOFF_CAP_MS, BACKOFF_BASE_MS << exponent)
    half = ceiling / 2
    return math.ceil(half + half * uniform())
