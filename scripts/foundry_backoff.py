"""Relay Azure's 429 hints to Copilot and pace retries on this local proxy."""

from datetime import timezone
from email.utils import parsedate_to_datetime
import math
import random
from time import monotonic, time

from fastapi import HTTPException
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.llm_response_utils.get_headers import get_response_headers
from litellm.types.router import RouterRateLimitError


def retry_delay_ms(headers):
    # Even two short or headerless retries must span a full quota minute.
    delay = 31_000
    for key, value in headers.items():
        name = key.lower().removeprefix("llm_provider-")
        if name not in ("retry-after", "retry-after-ms"):
            continue
        value = value.strip()
        if value.isascii() and value.isdecimal():
            delay = max(delay, int(value) * (1000 if name == "retry-after" else 1))
        elif name == "retry-after":
            try:
                date = parsedate_to_datetime(value)
                if date.tzinfo is None:
                    date = date.replace(tzinfo=timezone.utc)
                delay = max(delay, math.ceil((date.timestamp() - time()) * 1000))
            except (ValueError, OverflowError, OSError):
                continue  # An invalid provider hint must not hide the 429.
    return delay


def retry_headers(delay_ms):
    return {"retry-after-ms": str(delay_ms), "retry-after": str((delay_ms + 999) // 1000)}


class _CooldownActive(HTTPException):
    def __init__(self, delay_ms):
        super().__init__(429, detail="Foundry deployment is cooling down.", headers=retry_headers(delay_ms))


class FoundryBackoff(CustomLogger):
    def __init__(self):
        super().__init__()
        self.not_before = {}

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        model = data.get("model")
        if isinstance(model, str) and (deadline := self.not_before.get(model)) is not None:
            remaining = deadline - monotonic()
            if remaining > 0:
                raise _CooldownActive(math.ceil(remaining * 1000))
            self.not_before.pop(model, None)

    async def async_post_call_failure_hook(self, request_data, original_exception,
                                           user_api_key_dict, traceback_str=None):
        error = original_exception
        if isinstance(error, _CooldownActive):
            return  # An early client retry must not extend the cooldown.
        if getattr(error, "status_code", getattr(error, "code", None)) not in (429, "429"):
            return

        # Match the proxy's native error-header mapping; don't expose raw
        # upstream headers or replace the original error body/status.
        raw = (getattr(getattr(error, "response", None), "headers", None)
               or getattr(error, "litellm_response_headers", None))
        headers = dict(getattr(error, "headers", None) or get_response_headers(raw))
        delay = max(retry_delay_ms(headers), retry_delay_ms(raw or {}))
        if isinstance(error, RouterRateLimitError):
            delay = max(delay, math.ceil(error.cooldown_time * 1000))
        delay += random.randint(0, 1000)

        model = request_data.get("model")
        if isinstance(model, str):
            now = monotonic()
            deadline = max(self.not_before.get(model, 0), now + delay / 1000)
            self.not_before[model] = deadline
            delay = max(delay, math.ceil((deadline - now) * 1000))
        # LiteLLM writes the router's cooldown header after failure callbacks.
        if isinstance(error, RouterRateLimitError):
            error.cooldown_time = delay / 1000
        error.headers = {k: v for k, v in headers.items()
                         if k.lower() not in ("retry-after", "retry-after-ms")}
        error.headers.update(retry_headers(delay))


handler = FoundryBackoff()
