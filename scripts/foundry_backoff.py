"""Relay Azure's 429 hints to Copilot and pace retries on this local proxy."""

from collections.abc import Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
import math
import random
from time import monotonic, time
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.llm_response_utils.get_headers import (
    get_response_headers,
)
from litellm.types.router import RouterRateLimitError

if TYPE_CHECKING:
    from litellm.caching.caching import DualCache
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.types.utils import CallTypesLiteral


# Even two short or headerless retries must span a full quota minute.
MINIMUM_DELAY_MS = 31_000

# Random extra wait, so that clients do not all retry at the same moment.
MAXIMUM_JITTER_MS = 1000

RETRY_HEADER_NAMES = ("retry-after", "retry-after-ms")


class _CooldownActive(HTTPException):
    """A 429 this proxy raises itself, without calling Azure."""

    def __init__(self, delay_ms: int) -> None:
        super().__init__(
            429,
            detail="Foundry deployment is cooling down.",
            headers=retry_headers(delay_ms),
        )


class FoundryBackoff(CustomLogger):
    """Hold back requests to a deployment that Azure has just throttled."""

    def __init__(self) -> None:
        super().__init__()
        # Model name to the monotonic() time when its cooldown ends.
        self.not_before: dict[str, float] = {}

    async def async_pre_call_hook(
        self,
        user_api_key_dict: "UserAPIKeyAuth",
        cache: "DualCache",
        data: dict[Any, Any],
        call_type: "CallTypesLiteral",
    ) -> None:
        """Reject a request made while its deployment is still cooling down."""
        model = data.get("model")
        if not isinstance(model, str):
            return

        deadline = self.not_before.get(model)
        if deadline is None:
            return

        remaining = deadline - monotonic()
        if remaining > 0:
            raise _CooldownActive(math.ceil(remaining * 1000))
        self.not_before.pop(model, None)

    async def async_post_call_failure_hook(
        self,
        request_data: dict[str, object],
        original_exception: Exception,
        user_api_key_dict: "UserAPIKeyAuth",
        traceback_str: str | None = None,
    ) -> None:
        """Start a cooldown on a 429 and add retry headers to the error."""
        # LiteLLM's error classes carry attributes that Exception does not declare.
        error: Any = original_exception

        if isinstance(error, _CooldownActive):
            return  # An early client retry must not extend the cooldown.

        status = getattr(error, "status_code", getattr(error, "code", None))
        if status not in (429, "429"):
            return

        headers, delay = _headers_and_delay(error)

        model = request_data.get("model")
        if isinstance(model, str):
            delay = self._start_cooldown(model, delay)

        # LiteLLM writes the router's cooldown header after failure callbacks.
        if isinstance(error, RouterRateLimitError):
            error.cooldown_time = delay / 1000

        # Replace any retry headers, whatever their case, with ours.
        error.headers = {
            name: value
            for name, value in headers.items()
            if name.lower() not in RETRY_HEADER_NAMES
        }
        error.headers.update(retry_headers(delay))

    def _start_cooldown(self, model: str, delay_ms: int) -> int:
        """Extend the model's cooldown and return the wait it now requires."""
        now = monotonic()
        deadline = max(self.not_before.get(model, 0), now + delay_ms / 1000)
        self.not_before[model] = deadline

        # An earlier, longer cooldown still applies.
        return max(delay_ms, math.ceil((deadline - now) * 1000))


def _headers_and_delay(error: Any) -> tuple[dict[str, str], int]:
    """Return the headers to send back and how long the client should wait."""
    # Match the proxy's native error-header mapping; don't expose raw
    # upstream headers or replace the original error body/status.
    response = getattr(error, "response", None)
    raw = getattr(response, "headers", None) or getattr(
        error, "litellm_response_headers", None
    )
    headers = dict(getattr(error, "headers", None) or get_response_headers(raw))

    delay = max(retry_delay_ms(headers), retry_delay_ms(raw or {}))
    if isinstance(error, RouterRateLimitError):
        delay = max(delay, math.ceil(error.cooldown_time * 1000))
    delay += random.randint(0, MAXIMUM_JITTER_MS)

    return headers, delay


def retry_delay_ms(headers: Mapping[str, str]) -> int:
    """Return the longest valid retry hint, never below the minimum delay."""
    delay = MINIMUM_DELAY_MS

    for key, value in headers.items():
        name = key.lower().removeprefix("llm_provider-")
        if name in RETRY_HEADER_NAMES:
            delay = max(delay, _hint_ms(name, value.strip()))

    return delay


def _hint_ms(name: str, value: str) -> int:
    """Convert one retry header to milliseconds; 0 when it cannot be read."""
    if value.isascii() and value.isdecimal():
        # retry-after counts seconds, retry-after-ms counts milliseconds.
        return int(value) * (1000 if name == "retry-after" else 1)

    if name != "retry-after":
        return 0

    # retry-after may also be an HTTP date.
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=UTC)
        return math.ceil((date.timestamp() - time()) * 1000)
    except (ValueError, OverflowError, OSError):
        return 0  # An invalid provider hint must not hide the 429.


def retry_headers(delay_ms: int) -> dict[str, str]:
    """Express one delay in both headers, rounding seconds up."""
    return {
        "retry-after-ms": str(delay_ms),
        "retry-after": str((delay_ms + 999) // 1000),
    }


handler = FoundryBackoff()
