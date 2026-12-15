"""Wait for temporary quota limits before starting an inference response."""

from asyncio import sleep
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from datetime import UTC
from email.utils import parsedate_to_datetime
import math
import random
from time import monotonic, time
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from litellm import RateLimitError
from litellm.exceptions import RateLimitType
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.llm_response_utils.get_headers import (
    get_response_headers,
)
from litellm.types.router import RouterRateLimitError

if TYPE_CHECKING:
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.route_llm_request import LitellmRouter, RouteType


MAX_WAIT_SECONDS = 180
HEADERLESS_DELAY_MS = 31_000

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
    """Share a cooldown between requests for the same deployment."""

    def __init__(self) -> None:
        super().__init__()
        # Model name to the monotonic() time when its cooldown ends.
        self.not_before: dict[str, float] = {}

    async def run(
        self,
        model: str,
        dispatch: Callable[[], Awaitable[object]],
    ) -> object:
        """Retry before any stream is sent, or return 429 when waiting is too long."""
        stop_waiting = monotonic() + MAX_WAIT_SECONDS
        last_error: RateLimitError | RouterRateLimitError | None = None

        while True:
            deadline = self.not_before.get(model, 0)
            remaining = deadline - monotonic()
            if remaining > 0:
                if deadline > stop_waiting:
                    if last_error is not None:
                        raise last_error
                    raise _CooldownActive(math.ceil(remaining * 1000))
                await sleep(remaining)
                continue

            self.not_before.pop(model, None)
            try:
                return await dispatch()
            except (RateLimitError, RouterRateLimitError) as error:
                if isinstance(error, RateLimitError) and error.rate_limit_type in (
                    RateLimitType.BUDGET,
                    RateLimitType.MAX_ITERATIONS,
                ):
                    raise
                last_error = error
                _, delay = _headers_and_delay(error)
                self.not_before[model] = max(
                    self.not_before.get(model, 0), monotonic() + delay / 1000
                )

    async def async_post_call_failure_hook(
        self,
        request_data: dict[str, object],
        original_exception: Exception,
        user_api_key_dict: "UserAPIKeyAuth",
        traceback_str: str | None = None,
    ) -> None:
        """Give the client retry hints when this request can no longer wait."""
        # LiteLLM's error classes carry attributes that Exception does not declare.
        error: Any = original_exception

        if isinstance(error, _CooldownActive):
            return  # An early client retry must not extend the cooldown.

        status = getattr(error, "status_code", getattr(error, "code", None))
        if status not in (429, "429"):
            return

        model = request_data.get("model")
        deadline = self.not_before.get(model, 0) if isinstance(model, str) else 0
        delay = math.ceil((deadline - monotonic()) * 1000)
        headers, suggested = _headers_and_delay(error)
        if delay <= 0:
            delay = suggested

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


def _headers_and_delay(error: Any) -> tuple[dict[str, str], int]:
    """Return the headers to send back and how long the client should wait."""
    # Match the proxy's native error-header mapping; don't expose raw
    # upstream headers or replace the original error body/status.
    response = getattr(error, "response", None)
    raw = getattr(response, "headers", None) or getattr(
        error, "litellm_response_headers", None
    )
    headers = dict(getattr(error, "headers", None) or get_response_headers(raw))

    if (
        isinstance(error, RateLimitError)
        and error.request.method == "MODEL_RATE_LIMIT_CHECK"
        and error.message.removeprefix("litellm.RateLimitError: ").startswith(
            (
                "Model rate limit exceeded. TPM limit=",
                "Model rate limit exceeded. RPM limit=",
            )
        )
    ):
        # The pinned local limiter advertises 60s but keys usage by UTC minute.
        now = time()
        delay = math.ceil((60 - now % 60) * 1000)
    else:
        delay = max(retry_delay_ms(headers), retry_delay_ms(raw or {}))
        if isinstance(error, RouterRateLimitError):
            delay = max(delay, math.ceil(error.cooldown_time * 1000))
        delay = max(1000, delay) if delay > 0 else HEADERLESS_DELAY_MS
    delay += random.randint(0, MAXIMUM_JITTER_MS)

    return headers, delay


def retry_delay_ms(headers: Mapping[str, str]) -> int:
    """Return the longest valid retry hint, or zero if none applies."""
    delay = 0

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

type Route = Callable[..., Coroutine[Any, Any, Awaitable[object]]]


def with_backoff(route: Route) -> Route:
    """Wrap LiteLLM's common HTTP inference dispatch, not its stream iterator."""

    async def route_request(
        data: dict[str, object],
        llm_router: "LitellmRouter | None",
        user_model: str | None,
        route_type: "RouteType",
        user_api_key_dict: "UserAPIKeyAuth | None" = None,
    ) -> Awaitable[object]:
        async def dispatch() -> object:
            call = await route(
                data, llm_router, user_model, route_type, user_api_key_dict
            )
            return await call

        model = data.get("model")
        if route_type in ("aresponses", "acompletion") and isinstance(model, str):
            return handler.run(model, dispatch)
        return await route(data, llm_router, user_model, route_type, user_api_key_dict)

    return route_request
