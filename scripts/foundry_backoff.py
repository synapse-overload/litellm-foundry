"""Admit, dispatch and retry inference requests inside the LiteLLM proxy.

``with_backoff`` wraps LiteLLM's ``route_request``. Every Responses or Chat
Completions request is estimated, waits for capacity in its deployment's queue,
and is retried after an Azure 429 until its stream is handed to LiteLLM. The
accounting itself lives in ``foundry_admission``; this module only connects it
to LiteLLM's objects and callbacks.
"""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import replace
import logging
import math
import random
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException
from litellm import RateLimitError
from litellm.exceptions import RateLimitType
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.add_retry_fallback_headers import get_hidden_params_dict
from litellm.litellm_core_utils.llm_response_utils.get_headers import (
    get_response_headers,
)
from litellm.types.router import RouterRateLimitError

from scripts.foundry_admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionSettings,
    Clock,
    Deployment,
    Reservation,
    SystemClock,
    event,
    flow_key,
)
from scripts.foundry_estimate import (
    BodyMeasure,
    TokenCounter,
    TokenEstimator,
    measure_body,
    reasoning_tokens,
    usage_tokens,
)
from scripts.foundry_ratelimit import (
    RETRY_HEADER_NAMES,
    ThrottleKind,
    backoff_delay_ms,
    classify_throttle,
    normalize_headers,
    parse_rate_limit_headers,
    retry_delay_ms,
    retry_headers,
)

if TYPE_CHECKING:
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.route_llm_request import LitellmRouter, RouteType

# Random extra wait after a server hint, so that clients do not all retry at
# the same moment.
MAXIMUM_JITTER_MS = 1000

# LiteLLM's own pre-call limiter keys usage by UTC minute; its errors carry this
# pseudo method. The policy no longer enables it, but it can be re-enabled.
_LOCAL_LIMITER_METHOD = "MODEL_RATE_LIMIT_CHECK"


class AdmissionError(HTTPException):
    """A refusal this proxy sends without calling Azure."""

    def __init__(self, rejected: AdmissionRejected) -> None:
        super().__init__(
            rejected.status,
            detail=rejected.body()["error"],
            headers=rejected.headers() or None,
        )
        self.rejected = rejected


# Bodies with more text than this are tokenized in a worker thread, which
# tiktoken allows because it releases the GIL; smaller ones, at about 10 MB/s,
# take under 7 ms on the event loop.
OFFLOAD_TEXT_BYTES = 64 * 1024


def load_o200k() -> TokenCounter | None:
    """The ``o200k_base`` token counter LiteLLM bundles, or None if unavailable.

    Importing LiteLLM points tiktoken's cache at the bundled vocabulary, so
    this works offline. A failure falls back to byte estimates.
    """
    try:
        import tiktoken

        encoding = tiktoken.get_encoding("o200k_base")
    except Exception as error:  # Any failure only costs estimate quality.
        event(logging.WARNING, "tokenizer_unavailable", error=type(error).__name__)
        return None

    def count(text: str) -> int:
        return len(encoding.encode_ordinary(text))

    return count


class FoundryBackoff(CustomLogger):
    """The admission controller, its retry loop, and LiteLLM's callbacks."""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        uniform: Callable[[], float] = random.random,
        jitter_ms: Callable[[], int] = lambda: random.randint(0, MAXIMUM_JITTER_MS),
        tokenizer: Callable[[], TokenCounter | None] = load_o200k,
        offload_text_bytes: float = OFFLOAD_TEXT_BYTES,
    ) -> None:
        super().__init__()
        self.controller = AdmissionController(
            clock or SystemClock(),
            estimator=TokenEstimator(canonical_id=canonical_response_id),
        )
        self.uniform = uniform
        self.jitter_ms = jitter_ms
        self._load_tokenizer: Callable[[], TokenCounter | None] | None = tokenizer
        self.offload_text_bytes = offload_text_bytes

    def token_counter(self) -> TokenCounter | None:
        """Load the tokenizer once, on first use or at startup."""
        if self._load_tokenizer is not None:
            self.controller.estimator.counter = self._load_tokenizer()
            self._load_tokenizer = None
        return self.controller.estimator.counter

    async def measure(self, body: Mapping[str, object]) -> BodyMeasure:
        """Measure a body, tokenizing a large one in a worker thread."""
        measure = measure_body(body)
        counter = self.token_counter()
        if counter is not None and measure.text_bytes > self.offload_text_bytes:
            await asyncio.to_thread(measure.count, counter)
        else:
            measure.count(counter)
        return measure

    @property
    def clock(self) -> Clock:
        return self.controller.clock

    def deployment_for(self, model: str, router: object = None) -> Deployment | None:
        """The model's deployment, configured from the router on first use.

        Returns None when the router knows no single deployment by that name:
        an unknown model, which LiteLLM rejects itself, or a lookup that
        failed. Nothing is cached then, so a client cannot fill the table with
        made-up names and a failed lookup is retried by the next request.
        Without a router there is nothing to look up, and the deployment runs
        without configured limits.
        """
        existing = self.controller.deployments.get(model)
        if existing is not None:
            return existing

        if router is None:
            return self.controller.deployment(
                model, tpm=None, rpm=None, settings=AdmissionSettings()
            )

        found = route_limits(router, model)
        if found is None:
            return None
        tpm, rpm, settings = found
        return self.controller.deployment(model, tpm=tpm, rpm=rpm, settings=settings)

    async def run(
        self,
        model: str,
        dispatch: Callable[[], Awaitable[object]],
        data: Mapping[str, object] | None = None,
        router: object = None,
    ) -> object:
        """Admit, dispatch and retry one request until its response starts.

        Retries stop once ``dispatch`` returns, because a returned stream may
        already be on its way to the client.
        """
        body: Mapping[str, object] = data or {}
        deployment = self.deployment_for(model, router)
        if deployment is None:
            event(logging.WARNING, "unadmitted", reason="no single route")
            return await dispatch()

        estimate = self.controller.estimator.estimate(
            model, body, deployment.settings.estimator(), await self.measure(body)
        )
        if estimate.continuation != "none":
            # Shows whether clients chain requests with previous_response_id.
            deployment.counters[f"continuation_{estimate.continuation}"] += 1
        try:
            cost = deployment.admission_cost(estimate)
        except AdmissionRejected as rejected:
            raise AdmissionError(rejected) from None

        deadline = self.clock.now() + deployment.settings.max_wait_seconds
        arrival = self.controller.next_arrival()
        call_id = body.get("litellm_call_id")
        last_error: RateLimitError | RouterRateLimitError | None = None

        while True:
            try:
                reservation = await deployment.admit(
                    estimate,
                    cost,
                    flow=flow_key(body),
                    arrival=arrival,
                    deadline=deadline,
                    call_id=call_id if isinstance(call_id, str) else None,
                )
            except AdmissionRejected as rejected:
                # After an upstream 429, the client should see Azure's error.
                if last_error is not None:
                    raise last_error from None
                raise AdmissionError(rejected) from None

            reservation.state = "dispatched"
            try:
                result = await dispatch()
            except (RateLimitError, RouterRateLimitError) as error:
                if _is_final(error):
                    deployment.release_unsent(reservation)
                    raise
                last_error = error
                self._throttled(deployment, reservation, error)
                continue
            except asyncio.CancelledError:
                deployment.abandon(reservation)
                raise
            except BaseException as error:
                deployment.settle_failed(
                    reservation, azure_may_be_working=_may_still_run(error)
                )
                raise

            self._dispatched(deployment, reservation, result)
            return result

    def _throttled(
        self,
        deployment: Deployment,
        reservation: Reservation,
        error: RateLimitError | RouterRateLimitError,
    ) -> None:
        """Record a 429, set the shared cooldown, then settle the reservation.

        The cooldown comes first: settling refunds capacity and wakes the
        queue, which must not send other requests into the same throttle.
        """
        raw = _error_headers(error)
        headers = parse_rate_limit_headers(raw, self.clock.wall())
        message = str(getattr(error, "message", "") or error)
        reached_azure = not _never_reached_azure(error)

        if not reached_azure:
            kind = ThrottleKind.LOCAL_LIMITER
            delay = self._local_delay_ms(error, raw)
        else:
            budget = deployment.budget
            kind = classify_throttle(
                message,
                headers,
                configured_tpm=budget.configured_tpm,
                configured_rpm=budget.configured_rpm,
            )
            if headers.retry_after_ms:
                deployment.hintless_429s = 0
                delay = max(1000, headers.retry_after_ms) + self.jitter_ms()
            else:
                # 429s from one burst arrive while its cooldown is running;
                # they share one backoff step instead of escalating it.
                if self.clock.now() >= deployment.budget.not_before:
                    deployment.hintless_429s += 1
                delay = backoff_delay_ms(deployment.hintless_429s, self.uniform)

        deployment.cooldown(delay)
        if reached_azure:
            # Azure counts rejected requests against RPM, not their tokens.
            # Refund first, so the headers are compared with what Azure counted.
            deployment.settle_rejected(reservation)
            deployment.observe(headers, reservation)
        else:
            deployment.release_unsent(reservation)

        deployment.counters[f"upstream_429_{kind}"] += 1
        deployment.counters["retries"] += 1
        event(
            logging.WARNING,
            "upstream_429",
            deployment=deployment.name,
            kind=str(kind),
            retry_in_ms=delay,
            hinted=headers.retry_after_ms is not None,
            azure_remaining_tokens=headers.remaining_tokens,
            azure_remaining_requests=headers.remaining_requests,
            azure_limit_tokens=headers.limit_tokens,
        )

    def _local_delay_ms(
        self, error: RateLimitError | RouterRateLimitError, raw: Mapping[str, str]
    ) -> int:
        """Delay for a 429 that LiteLLM raised before calling Azure."""
        if isinstance(error, RouterRateLimitError):
            delay = max(retry_delay_ms(raw, self.clock.wall()), 0)
            return max(1000, delay, math.ceil(error.cooldown_time * 1000))

        # LiteLLM's local limiter advertises 60s but keys usage by UTC minute.
        wall = self.clock.wall()
        return math.ceil((60 - wall % 60) * 1000) + self.jitter_ms()

    def _dispatched(
        self, deployment: Deployment, reservation: Reservation, result: object
    ) -> None:
        """Read Azure's headers and, for a complete response, its usage.

        A complete response is settled before its headers are applied, so that
        they are compared with Azure's reported usage rather than the
        reservation.
        """
        hidden = get_hidden_params_dict(result)
        headers = parse_rate_limit_headers(
            provider_headers(hidden.get("additional_headers")), self.clock.wall()
        )
        deployment.hintless_429s = 0

        usage_source = getattr(result, "usage", None)
        usage = usage_tokens(usage_source)
        if usage is None:
            # A stream: the success or failure callback settles it.
            reservation.state = "streaming"
            deployment.observe(headers, reservation)
            return

        response_id = getattr(result, "id", None)
        deployment.settle_success(
            reservation,
            *usage,
            response_id=response_id if isinstance(response_id, str) else None,
            reasoning_tokens=reasoning_tokens(usage_source),
        )
        deployment.observe(headers, reservation)

    # --- LiteLLM callbacks ----------------------------------------------------

    async def async_log_success_event(
        self, kwargs: Any, response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        """Settle a streamed response once LiteLLM has read all of it."""
        reservation = self._awaiting_usage(kwargs)
        if reservation is None:
            return

        usage_source = (
            response_obj.get("usage")
            if isinstance(response_obj, Mapping)
            else getattr(response_obj, "usage", None)
        )
        usage = usage_tokens(usage_source)
        deployment = reservation.deployment
        if _client_disconnected(kwargs):
            deployment.settle_interrupted(reservation, usage)
            return
        if usage is None:
            deployment.settle_without_usage(reservation)
            return

        response_id = (
            response_obj.get("id")
            if isinstance(response_obj, Mapping)
            else getattr(response_obj, "id", None)
        )
        deployment.settle_success(
            reservation,
            *usage,
            response_id=response_id if isinstance(response_id, str) else None,
            reasoning_tokens=reasoning_tokens(usage_source),
            from_azure=not _usage_counted_by_litellm(kwargs),
        )

    async def async_log_failure_event(
        self, kwargs: Any, response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        """A stream that failed after it started keeps its whole charge."""
        reservation = self._awaiting_usage(kwargs)
        if reservation is not None:
            reservation.deployment.counters["stream_failed"] += 1
            reservation.deployment.settle_without_usage(reservation)

    def _awaiting_usage(self, kwargs: Any) -> Reservation | None:
        """The reservation a callback settles; None when ``run`` handles it."""
        call_id = kwargs.get("litellm_call_id") if isinstance(kwargs, Mapping) else None
        if not isinstance(call_id, str):
            return None
        reservation = self.controller.by_call_id.get(call_id)
        if reservation is None or reservation.state not in ("streaming", "abandoned"):
            return None
        return reservation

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

        if isinstance(error, AdmissionError):
            return  # Its headers are already set, and must not extend a cooldown.

        status = getattr(error, "status_code", getattr(error, "code", None))
        if status not in (429, "429"):
            return

        headers = _forwardable_headers(error)
        delay = 0
        model = request_data.get("model")
        deployment = (
            self.controller.deployments.get(model) if isinstance(model, str) else None
        )
        if deployment is not None:
            delay = math.ceil((deployment.budget.not_before - self.clock.now()) * 1000)
        if delay <= 0:
            hint = retry_delay_ms(_error_headers(error), self.clock.wall())
            delay = max(1000, hint) + self.jitter_ms()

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


def _may_still_run(error: BaseException) -> bool:
    """Whether Azure may still be generating after ``error``.

    A timeout, a dropped connection or a server error can leave the request
    running upstream. An answer with a 4xx status means Azure refused it
    before generating anything.
    """
    status = getattr(error, "status_code", None)
    refused = isinstance(status, int) and 400 <= status < 500 and status != 408
    return not refused


def _usage_counted_by_litellm(kwargs: Mapping[str, object]) -> bool:
    """Whether a streamed Chat Completion's usage is LiteLLM's own count.

    Azure reports usage in a Chat Completions stream only when the request
    asks for it with ``stream_options.include_usage``. LiteLLM adds that by
    default where the model supports it; otherwise it counts the relayed
    tokens itself. The Responses API always reports usage.
    """
    if kwargs.get("call_type") not in ("acompletion", "completion"):
        return False
    if kwargs.get("stream") is not True:
        return False
    options = kwargs.get("stream_options")
    return not (isinstance(options, Mapping) and options.get("include_usage") is True)


def provider_headers(raw: object) -> dict[str, str]:
    """Azure's own headers among a response's ``additional_headers``.

    LiteLLM copies every upstream header under an ``llm_provider-`` prefix.
    The unprefixed ``x-ratelimit-*`` names can instead come from LiteLLM's
    router, which fills them from its own per-minute counter when Azure sent
    none, so only the prefixed copies describe Azure.
    """
    items = getattr(raw, "items", None)
    if not callable(items):
        return {}

    prefixed = {
        str(key): value
        for key, value in items()
        if isinstance(key, str) and key.lower().startswith("llm_provider-")
    }
    return normalize_headers(prefixed)


def _client_disconnected(kwargs: Mapping[str, object]) -> bool:
    """Whether LiteLLM ended this stream because the client went away.

    LiteLLM still reports such a stream as a success, with usage it counted
    itself from the part it relayed, and marks the disconnect in the standard
    logging payload's error information as ``ClientDisconnected`` / 499.
    """
    payload = kwargs.get("standard_logging_object")
    info = payload.get("error_information") if isinstance(payload, Mapping) else None
    if not isinstance(info, Mapping):
        return False
    return (
        info.get("error_class") == "ClientDisconnected"
        or str(info.get("error_code")) == "499"
    )


def canonical_response_id(response_id: str) -> str:
    """The upstream Azure id behind an id LiteLLM handed to a client.

    The proxy encrypts response ids with a fresh nonce on every encoding, so
    the same response reaches the client and the logging callback under
    different strings. Both decode to one upstream id. Any id LiteLLM cannot
    decode is returned unchanged.
    """
    try:
        from litellm.proxy.hooks.responses_id_security import decrypted_response_id

        response_id = decrypted_response_id(response_id) or response_id
    except Exception:  # Not encrypted, or no signing key: keep the id.
        pass

    try:
        from litellm.responses.utils import ResponsesAPIRequestUtils as Utils

        decode = Utils.decode_previous_response_id_to_original_previous_response_id
        decoded = decode(response_id)
    except Exception:  # Not a LiteLLM-encoded id.
        return response_id
    return decoded if isinstance(decoded, str) and decoded else response_id


def _is_final(error: RateLimitError | RouterRateLimitError) -> bool:
    """LiteLLM budget and iteration limits are not solved by waiting."""
    return isinstance(error, RateLimitError) and error.rate_limit_type in (
        RateLimitType.BUDGET,
        RateLimitType.MAX_ITERATIONS,
    )


def _never_reached_azure(error: RateLimitError | RouterRateLimitError) -> bool:
    """Whether LiteLLM refused the request itself, before calling Azure."""
    if isinstance(error, RouterRateLimitError):
        return True
    request = getattr(error, "request", None)
    method = getattr(request, "method", "")
    return isinstance(method, str) and method.upper() == _LOCAL_LIMITER_METHOD


def _error_headers(error: object) -> dict[str, str]:
    """Upstream headers of a LiteLLM error, normalized."""
    response = getattr(error, "response", None)
    raw = getattr(response, "headers", None) or getattr(
        error, "litellm_response_headers", None
    )
    combined = normalize_headers(raw)
    for name, value in normalize_headers(getattr(error, "headers", None)).items():
        combined.setdefault(name, value)
    return combined


def _forwardable_headers(error: object) -> dict[str, str]:
    """The headers LiteLLM would send for this error itself.

    This matches the proxy's native error-header mapping, without exposing raw
    upstream headers or replacing the original error body or status.
    """
    response = getattr(error, "response", None)
    raw = getattr(response, "headers", None) or getattr(
        error, "litellm_response_headers", None
    )
    return dict(getattr(error, "headers", None) or get_response_headers(raw))


# --- Deployment configuration -------------------------------------------------


def route_limits(
    router: object, model: str
) -> tuple[int | None, int | None, AdmissionSettings] | None:
    """Read a route's TPM, RPM and admission settings from LiteLLM's router.

    The generated configuration stores the Azure limits (lowered by local caps)
    in ``litellm_params`` and the admission policy in ``model_info``. Returns
    None unless exactly one deployment serves the name.
    """
    deployments = _router_deployments(router, model)
    if len(deployments) != 1:
        return None

    entry = deployments[0]
    params = _field(entry, "litellm_params")
    info = _field(entry, "model_info")
    tpm, rpm = _limit(_field(params, "tpm")), _limit(_field(params, "rpm"))

    settings = AdmissionSettings()
    policy = _field(info, "foundry_admission")
    if isinstance(policy, Mapping):
        try:
            settings = AdmissionSettings.from_mapping(policy)
        except ValueError as error:
            event(logging.ERROR, "invalid_settings", deployment=model, error=str(error))

    if settings.context_tokens is None:
        context = _litellm_context_limit(_field(info, "base_model"))
        if context is not None:
            settings = replace(settings, context_tokens=context)

    return tpm, rpm, settings


def _router_deployments(router: object, model: str) -> list[object]:
    if router is None:
        return []
    try:
        registry = getattr(router, "registry", None)
        if callable(registry):
            found = registry().deployments(model)
        else:
            found = router.get_model_list(model_name=model)  # type: ignore[attr-defined]
    except Exception:  # A diagnostic lookup must not fail the request.
        return []
    return list(found) if isinstance(found, list) else []


def _field(value: object, name: str) -> object:
    if isinstance(value, Mapping):
        return value.get(name)
    return getattr(value, name, None)


def _limit(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _litellm_context_limit(base_model: object) -> int | None:
    """LiteLLM's documented input limit for the base model, if it knows one."""
    if not isinstance(base_model, str):
        return None
    try:
        import litellm

        info = litellm.get_model_info(base_model)
    except Exception:  # Unknown models raise; that only means "not known".
        return None
    limit = info.get("max_input_tokens")
    return limit if type(limit) is int and limit > 0 else None


# --- Wiring -------------------------------------------------------------------


handler = FoundryBackoff()


async def admission_status() -> dict[str, Any]:
    """Per-deployment limits, usage, queue state and counters."""
    return handler.controller.snapshot()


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
            return handler.run(model, dispatch, data=data, router=llm_router)
        return await route(data, llm_router, user_model, route_type, user_api_key_dict)

    return route_request
