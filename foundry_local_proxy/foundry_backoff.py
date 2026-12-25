"""Admit, dispatch and retry inference requests inside the LiteLLM proxy.

``with_backoff`` wraps LiteLLM's ``route_request``. Every Responses or Chat
Completions request is estimated, waits for capacity in its deployment's queue,
and is retried after an Azure 429, or a 503 proven to precede any stream, until
its stream is handed to LiteLLM. This is the only retry layer: LiteLLM's own
are switched off (see ``own_retries`` and the generated routes). The accounting
itself lives in ``foundry_admission``; this module only connects it to
LiteLLM's objects and callbacks.
"""

import asyncio
from collections.abc import (
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Mapping,
    MutableMapping,
)
from contextlib import nullcontext, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
import logging
import math
import random
from typing import TYPE_CHECKING, Any, override
import weakref

from litellm import RateLimitError, ServiceUnavailableError
from litellm.integrations.custom_logger import CustomLogger
from litellm.litellm_core_utils.add_retry_fallback_headers import get_hidden_params_dict
from litellm.litellm_core_utils.llm_response_utils.get_headers import (
    get_response_headers,
)
from litellm.proxy._types import ProxyException
from litellm.proxy.common_utils.openai_error_payload import openai_error_type_for_status
from litellm.types.router import RouterRateLimitError

from foundry_local_proxy import telemetry
from foundry_local_proxy.foundry_admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionSettings,
    Clock,
    Deployment,
    Reservation,
    SystemClock,
    UsageOrigin,
    event,
    flow_key,
)
from foundry_local_proxy.foundry_counting import COUNTING_WORKERS, CountingPool
from foundry_local_proxy.foundry_estimate import (
    BodyMeasure,
    BodyTooLarge,
    TokenCounter,
    TokenEstimator,
    measure_body,
    measure_bytes,
    reasoning_tokens,
    usage_tokens,
)
from foundry_local_proxy.foundry_outcomes import Observation, Outcome, Seen, Verdict
from foundry_local_proxy.foundry_ratelimit import (
    RateLimitHeaders,
    ThrottleKind,
    backoff_delay_ms,
    classify_throttle,
    is_retry_header,
    normalize_headers,
    parse_rate_limit_headers,
    retry_delay_ms,
    retry_headers,
)
from foundry_local_proxy.foundry_response import (
    MAXIMUM_UNAVAILABLE_RETRIES,
    Context,
    Failure,
    FailureAction,
    chunk_seen,
    classify_result,
    decide_failure,
    delta_seen,
    failure_verdict,
    reconcile,
    redaction_applies,
    rejected_before_stream,
    wrapper_seen,
)

if TYPE_CHECKING:
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.route_llm_request import LitellmRouter, RouteType

# Random extra wait after a server hint, so that clients do not all retry at
# the same moment.
MAXIMUM_JITTER_MS = 1000

# Where LiteLLM's callbacks find the attempt they belong to. LiteLLM passes a
# request's ``model_call_details`` to them, and never sends it to the provider.
TOKEN_KEY = "foundry_admission_token"
# LiteLLM stamps each attempt it makes with the time it was sent. It is the one
# thing in a callback's details that a later attempt does not overwrite in a
# copy taken earlier, and LiteLLM itself tells attempts apart by it.
ATTEMPT_MARKER_KEY = "current_attempt_api_call_start_time"
# Converted Chat may consume the first delta before dispatch returns a stream.
_DISPATCHING: ContextVar[str | None] = ContextVar("dispatching", default=None)

# When a refused retry could start, kept on the Azure error the client gets.
_LOCAL_DELAY = "foundry_retry_after_ms"

# Request keys through which a client, a header or a router override could make
# LiteLLM resend or fall back to another group by itself. They are meaningful
# only to the router, which this proxy keeps from retrying: the controller is
# the one owner of retries for the managed routes.
RETRY_CONTROL_KEYS = (
    "fallbacks",
    "context_window_fallbacks",
    "content_policy_fallbacks",
    "model_group_retry_policy",
    "max_retries",
)

# The same controls inside ``router_settings_override``, which LiteLLM also fills
# from a key's or a team's router settings. Only these are removed from it: the
# rest (a timeout, a routing strategy) is the key's own business. The first four
# are the per-request settings LiteLLM copies into the request; the others only
# matter to a router and are removed so that no source can turn them on.
RETRY_OVERRIDE_KEYS = (
    "num_retries",
    "retry_policy",
    "model_group_retry_policy",
    "fallbacks",
    "context_window_fallbacks",
    "content_policy_fallbacks",
    "default_fallbacks",
    "max_fallbacks",
    "enable_mid_stream_fallback_continuation",
    "fallback_on_saturation",
)


def own_retries(body: MutableMapping[str, object], *, routed: bool = True) -> list[str]:
    """Make one request's retry controls the proxy's, not the client's.

    LiteLLM lets a request set its own retry budget (``num_retries``, also
    from a header) and its own fallbacks, directly or inside
    ``router_settings_override``, and a positive request budget beats the
    deployment's. Left alone, such a request would be resent or sent to a
    second group by the router, behind the controller's back. The budget is
    therefore pinned to zero, which also keeps the router's own policy from
    being switched off by a client, and the other keys are removed. From
    ``router_settings_override`` only the retry and fallback keys go.

    ``disable_fallbacks`` is also set, as a second barrier: the router reads it
    as its own routing key, stops its fallback walk and mid-stream replay when
    it is true, and strips it before the deployment call, so Azure never
    receives it. It is left out when there is no router, because the request
    would then go straight to LiteLLM's client, which would send it on.

    Only managed Responses and Chat requests are changed. Returns the removed
    key names, never their values, for diagnostics.
    """
    removed = [key for key in RETRY_CONTROL_KEYS if key in body]
    for key in removed:
        del body[key]

    override = body.get("router_settings_override")
    if isinstance(override, Mapping):
        present = [key for key in RETRY_OVERRIDE_KEYS if key in override]
        if present:
            body["router_settings_override"] = {
                key: value
                for key, value in override.items()
                if key not in RETRY_OVERRIDE_KEYS
            }
            removed += [
                f"router_settings_override.{key}"
                for key in present
                if not (key == "num_retries" and override[key] == 0)
            ]

    if "num_retries" in body and body["num_retries"] != 0:
        removed.append("num_retries")
    body["num_retries"] = 0

    if routed:
        if "disable_fallbacks" in body and body["disable_fallbacks"] is not True:
            removed.append("disable_fallbacks")
        body["disable_fallbacks"] = True
    return removed


class AdmissionError(ProxyException):
    """A refusal this proxy sends without calling Azure.

    It is LiteLLM's own proxy error, because that is the only kind whose body
    can carry a ``code`` other than the HTTP status. OpenAI-compatible clients
    read the reason there, such as ``context_length_exceeded``.
    """

    def __init__(self, rejected: AdmissionRejected) -> None:
        details = rejected.body()["error"]
        assert isinstance(details, dict)
        super().__init__(
            message=rejected.message,
            type=openai_error_type_for_status(rejected.status),
            param=None,
            code=rejected.status,
            openai_code=rejected.code,
            headers=rejected.headers(),
            provider_specific_fields=details,
        )
        self.status_code = rejected.status
        # LiteLLM reads this when it has to report the error inside a stream.
        self.detail = details
        self.rejected = rejected

    @override
    def to_dict(self) -> dict[str, Any]:
        return {**super().to_dict(), "code": self.rejected.code}


# Bodies with more material than this are measured in a worker thread, which
# tiktoken allows because it releases the GIL; smaller ones take a few
# milliseconds on the event loop. The limit covers everything that is walked or
# tokenized: text, schemas, reasoning and the number of elements.
OFFLOAD_BYTES = 32 * 1024


class TokenizerCrashed(Exception):
    """The tokenizer panicked on a text; see ``load_o200k``."""


def load_o200k() -> TokenCounter | None:
    """The ``o200k_base`` token counter LiteLLM bundles, or None if unavailable.

    Importing LiteLLM points tiktoken's cache at the bundled vocabulary, so
    this works offline. A failure falls back to byte estimates.

    tiktoken is written in Rust, and a text it cannot handle, such as a million
    spaces in a row, makes it panic. That arrives as a ``BaseException``, which
    no ordinary handler catches, so the counter raises ``TokenizerCrashed``
    instead and its callers need only expect an ``Exception``.
    """
    try:
        import tiktoken

        encoding = tiktoken.get_encoding("o200k_base")
    except Exception as error:  # Any failure only costs estimate quality.
        event(logging.WARNING, "tokenizer_unavailable", error=type(error).__name__)
        return None

    def count(text: str) -> int:
        try:
            return len(encoding.encode_ordinary(text))
        except (Exception, KeyboardInterrupt, SystemExit):
            raise
        except BaseException as error:
            raise TokenizerCrashed(type(error).__name__) from error

    return count


def _count_failed(error: Exception) -> None:
    event(logging.ERROR, "count_failed", error=type(error).__name__)


class FoundryBackoff(CustomLogger):
    """The admission controller, its retry loop, and LiteLLM's callbacks."""

    def __init__(
        self,
        clock: Clock | None = None,
        *,
        uniform: Callable[[], float] = random.random,
        jitter_ms: Callable[[], int] = lambda: random.randint(0, MAXIMUM_JITTER_MS),
        tokenizer: Callable[[], TokenCounter | None] = load_o200k,
        offload_text_bytes: float = OFFLOAD_BYTES,
        counting_workers: int = COUNTING_WORKERS,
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
        self.counting = CountingPool(counting_workers)
        # A stream that no callback ends gets its verdict when its lease does.
        self.controller.on_expire = self._expired

    def token_counter(self) -> TokenCounter | None:
        """Load the tokenizer once, on first use or at startup."""
        if self._load_tokenizer is not None:
            self.controller.estimator.counter = self._load_tokenizer()
            self._load_tokenizer = None
        return self.controller.estimator.counter

    async def measure(
        self, body: Mapping[str, object], deployment: Deployment, deadline: float
    ) -> BodyMeasure:
        """Measure a body, a large one in a worker thread.

        Raises ``AdmissionRejected`` when no worker finishes by ``deadline`` or
        too many requests wait for one. With a zero wait limit there is no time
        to wait for a worker, so a large body is estimated from its bytes. So is
        any body that cannot be counted: the estimate is not worth the request.
        """
        counter = self.token_counter()
        try:
            return measure_body(body, counter, limit=self.offload_text_bytes)
        except BodyTooLarge:
            offload = deployment.settings.max_wait_seconds > 0
        except Exception as error:
            _count_failed(error)
            offload = False

        if offload:
            work = partial(measure_body, body, counter)
            if telemetry.writer.enabled():
                work = partial(
                    telemetry.measure_worker, work, self.clock.now, self.clock.now()
                )
            try:
                return await self.counting.measure(deployment, deadline, work)
            except AdmissionRejected:
                raise
            except Exception as error:
                _count_failed(error)

        return measure_bytes(body)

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
        details = _callback_details(body.get("litellm_logging_obj"))
        _tag(details, "")  # Until a reservation exists, callbacks concern none.

        if "," in model:
            # LiteLLM sends a comma-separated list of models to every listed
            # deployment at once (``abatch_completion``), around this wrapper.
            raise self._refuse_model_list()

        deployment = self.deployment_for(model, router)
        if deployment is None:
            # The router knows no single route by this name, so LiteLLM rejects
            # it, or the lookup failed and the router may still serve it. In
            # the second case its retries and fallbacks must be off as well.
            event(logging.WARNING, "unadmitted", reason="no single route")
            self.controller.count("unadmitted")
            if isinstance(data, MutableMapping) and (
                removed := own_retries(data, routed=router is not None)
            ):
                self.controller.count("client_retry_controls_removed_unadmitted")
                event(
                    logging.WARNING,
                    "client_retry_controls_removed",
                    deployment=None,
                    keys=removed,
                )
            return await dispatch()

        # Only requests the controller admits; unmanaged ones pass untouched.
        if isinstance(data, MutableMapping) and (
            removed := own_retries(data, routed=router is not None)
        ):
            deployment.count("client_retry_controls_removed")
            event(
                logging.WARNING,
                "client_retry_controls_removed",
                deployment=deployment.name,
                keys=removed,
            )

        trace = (
            telemetry.Trace(deployment, body.get("stream") is True)
            if telemetry.writer.enabled()
            else None
        )
        # One result for the request, however many attempts and late reports.
        observation = Observation()
        try:
            return await self._attempts(
                model, deployment, body, details, dispatch, trace, observation
            )
        except BaseException as error:
            self._record(
                deployment,
                observation,
                trace,
                partial(_error_verdict, error, observation.seen),
            )
            if trace:
                if isinstance(error, AdmissionError):
                    trace.finish("refused", reason=error.rejected.code)
                elif isinstance(error, asyncio.CancelledError):
                    trace.finish("cancelled")
                elif isinstance(error, (RateLimitError, RouterRateLimitError)):
                    trace.finish("throttled")
                elif rejected_before_stream(error):
                    trace.finish("unavailable")
                else:
                    trace.finish("failed")
            raise

    def _refuse_model_list(self) -> AdmissionError:
        """The 400 for a comma-separated ``model``, which is never admitted."""
        self.controller.count("rejected_unsupported_model_list")
        event(logging.WARNING, "rejected", code="unsupported_model_list")
        return AdmissionError(
            AdmissionRejected(
                status=400,
                code="unsupported_model_list",
                message=(
                    "A list of models in one request is not supported: send one "
                    "request for each model."
                ),
                diagnostics={"reason": "unsupported_model_list"},
            )
        )

    async def _attempts(
        self,
        model: str,
        deployment: Deployment,
        body: Mapping[str, object],
        details: MutableMapping[str, object] | None,
        dispatch: Callable[[], Awaitable[object]],
        trace: telemetry.Trace | None,
        observation: Observation,
    ) -> object:
        # The wait starts now: measuring a large body is part of it.
        started = self.clock.now()
        arrival = self.controller.next_arrival()
        wait = deployment.settings.max_wait_seconds
        deadline = started + wait
        try:
            measure = await self.measure(body, deployment, deadline)
            if trace:
                trace.measured(measure)
            estimate = self.controller.estimator.estimate(
                model, body, deployment.settings.estimator(), measure
            )
            if trace:
                trace.estimated(estimate)
            if estimate.continuation != "none":
                # Shows whether clients chain requests with previous_response_id.
                deployment.count(f"continuation_{estimate.continuation}")
            deployment.check_size(estimate)
        except AdmissionRejected as rejected:
            raise AdmissionError(rejected) from None

        flow = flow_key(body)
        call_id = body.get("litellm_call_id")
        errors: list[Failure] = []
        markers: list[object] = []
        # One count for the whole request, whatever the errors were: the first
        # send is not a retry, and a change of error type never starts it over.
        # The 503 count is a part of it, never a second allowance.
        retries = 0
        retries_503 = 0
        max_retries = deployment.settings.max_retries
        last_reached_azure = False
        last_unavailable = False

        while True:
            reservation: Reservation | None = None
            try:
                with trace.waiting() if trace else nullcontext():
                    reservation = await deployment.admit(
                        estimate,
                        # Azure's headers may have revealed or restored a limit.
                        deployment.reservation_cost(estimate),
                        flow=flow,
                        arrival=arrival,
                        # A zero wait means "now or not at all" for the first
                        # attempt, and no second one.
                        deadline=None if wait == 0 and not errors else deadline,
                        call_id=call_id if isinstance(call_id, str) else None,
                        since=started,
                    )
            except AdmissionRejected as rejected:
                if not errors:
                    raise AdmissionError(rejected) from None
                # After an upstream error, the client should see that error, with
                # the time this proxy needs if that is longer.
                setattr(errors[-1], _LOCAL_DELAY, rejected.retry_after_ms)

            if reservation is None:
                # Raised in the handler above, it would lose the causes that prove
                # a 503 to be Azure's own, and with them its retry headers.
                raise errors[-1]

            if errors:
                # Counted here, where the request is actually sent again.
                retries += 1
                deployment.count("retries")
                deployment.count(
                    "retries_azure" if last_reached_azure else "retries_unsent"
                )
                if last_unavailable:
                    retries_503 += 1
                    deployment.count("retries_503")
            if trace:
                reservation.trace = trace
                trace.dispatch(reservation)
            reservation.observation = observation
            observation.seen = Seen.NONE
            reservation.earlier_errors = tuple(errors)
            reservation.earlier_markers = tuple(markers)
            reservation.tagged = _tag(details, reservation.token)
            reservation.state = "dispatched"
            try:
                # Converted Chat may relay output before dispatch returns, and
                # observation must not depend on telemetry being enabled.
                context = _DISPATCHING.set(reservation.token)
                try:
                    result = await dispatch()
                finally:
                    _DISPATCHING.reset(context)
            except (
                RateLimitError,
                RouterRateLimitError,
                ServiceUnavailableError,
            ) as error:
                action = decide_failure(error)
                if action is FailureAction.RERAISE:
                    deployment.release_unsent(reservation)
                    raise
                if action is FailureAction.PASS_THROUGH:
                    # Not a failure the registry may replay, such as a 503
                    # that could have started to run: settle like any other.
                    deployment.settle_failed(
                        reservation, azure_may_be_working=_may_still_run(error)
                    )
                    raise
                errors.append(error)
                markers.append(details.get(ATTEMPT_MARKER_KEY) if details else None)
                # Whatever that attempt relayed never reached the client.
                observation.seen = Seen.NONE
                last_unavailable = action is FailureAction.RETRY_UNAVAILABLE
                try:
                    if last_unavailable:
                        self._unavailable(deployment, reservation, error)
                    else:
                        self._throttled(deployment, reservation, error, action)
                except Exception as bookkeeping:
                    # The client gets Azure's error, not this one, and the
                    # reservation must not wait for its lease to end.
                    event(
                        logging.ERROR,
                        "retry_bookkeeping_failed",
                        deployment=deployment.name,
                        error=type(bookkeeping).__name__,
                        upstream=type(error).__name__,
                    )
                    bookkeeping_failed = True
                else:
                    bookkeeping_failed = False
                if bookkeeping_failed:
                    self._settle_conservatively(deployment, reservation)
                    raise
                last_reached_azure = action in (
                    FailureAction.RETRY_AZURE,
                    FailureAction.RETRY_UNAVAILABLE,
                )
                if retries >= max_retries or (
                    last_unavailable and retries_503 >= MAXIMUM_UNAVAILABLE_RETRIES
                ):
                    # The cooldown is set and the attempt settled; the client
                    # gets this error, with the time the failure hook computes
                    # from that cooldown. No more sleeping or admission.
                    deployment.count("retries_exhausted")
                    event(
                        logging.WARNING,
                        "retries_exhausted",
                        deployment=deployment.name,
                        retries=retries,
                        retries_503=retries_503,
                        azure=last_reached_azure,
                    )
                    raise
                continue
            except asyncio.CancelledError:
                deployment.abandon(reservation)
                raise
            except BaseException as error:
                deployment.settle_failed(
                    reservation, azure_may_be_working=_may_still_run(error)
                )
                raise

            try:
                self._dispatched(deployment, reservation, result)
            except Exception as error:
                # Azure has answered. Whatever is wrong with the accounting, the
                # client gets the response and the reservation is not lost.
                name = type(error).__name__
                event(logging.ERROR, "settlement_failed", error=name)
                if not _is_stream(result):
                    deployment.settle_without_usage(reservation)
            return result

    def _settle_conservatively(
        self, deployment: Deployment, reservation: Reservation
    ) -> None:
        """End a reservation whose failure bookkeeping broke, charge kept whole.

        Nothing is known about what the failed attempt used, so, as for any
        failure that may have run, the whole reservation stays in the window.
        """
        try:
            deployment.settle_failed(reservation, azure_may_be_working=True)
        except Exception as error:  # The lease ends the reservation otherwise.
            name = type(error).__name__
            event(logging.ERROR, "settlement_failed", error=name)

    def _throttled(
        self,
        deployment: Deployment,
        reservation: Reservation,
        error: Failure,
        action: FailureAction,
    ) -> None:
        """Record a 429, set the shared cooldown, then settle the reservation.

        The cooldown comes first: settling refunds capacity and wakes the
        queue, which must not send other requests into the same throttle.
        """
        raw = _error_headers(error)
        headers = self._read_headers(raw)
        reached_azure = action is FailureAction.RETRY_AZURE

        if not reached_azure:
            kind = ThrottleKind.LOCAL_LIMITER
            if action is FailureAction.RETRY_ROUTER:
                assert isinstance(error, RouterRateLimitError)
                hint = retry_delay_ms(raw, self.clock.wall())
                delay = max(1000, hint, math.ceil(error.cooldown_time * 1000))
            else:
                # LiteLLM keys usage by UTC minute despite advertising 60s.
                wall = self.clock.wall()
                delay = math.ceil((60 - wall % 60) * 1000) + self.jitter_ms()
        else:
            budget = deployment.budget
            message = str(getattr(error, "message", "") or error)
            kind = classify_throttle(
                message,
                headers,
                configured_tpm=budget.configured_tpm,
                configured_rpm=budget.configured_rpm,
            )
            if headers.retry_after_ms:
                deployment.reset_backoff()
                delay = max(1000, headers.retry_after_ms) + self.jitter_ms()
            else:
                step = deployment.hintless_backoff_step(self.clock.now())
                delay = backoff_delay_ms(step, self.uniform)

        if reservation.trace:
            reservation.trace.emit(
                "throttled",
                kind=str(kind),
                azure=reached_azure,
                retry_in_ms=delay,
                hinted_ms=headers.retry_after_ms,
                azure_remaining=headers.remaining_tokens,
                queue_depth=len(deployment.waiters),
            )
        deployment.cooldown(delay)
        if reached_azure:
            # Azure counts rejected requests against RPM, not their tokens.
            deployment.settle_rejected(reservation, headers)
        else:
            deployment.release_unsent(reservation)

        deployment.count(f"upstream_429_{kind}")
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

    def _unavailable(
        self, deployment: Deployment, reservation: Reservation, error: Failure
    ) -> None:
        """Record a 503 that Azure answered before any stream, and cool down.

        A 503 is a capacity signal for the deployment, as a 429 is, so the
        cooldown is shared: requests waiting in the queue must not be sent
        into the same unavailable backend. It is never classified as token
        exhaustion. Azure answered, so the reservation's tokens return, but
        the request slot stays, as for a 429; whatever Azure counted shows in
        the next response's headers.
        """
        headers = self._read_headers(_error_headers(error))
        if headers.retry_after_ms:
            # Any of Retry-After, retry-after-ms and x-ms-retry-after-ms.
            deployment.reset_backoff()
            delay = max(1000, headers.retry_after_ms) + self.jitter_ms()
        else:
            step = deployment.hintless_backoff_step(self.clock.now())
            delay = backoff_delay_ms(step, self.uniform)

        if reservation.trace:
            reservation.trace.emit(
                "throttled",
                kind=str(ThrottleKind.CAPACITY),
                azure=True,
                status=503,
                retry_in_ms=delay,
                hinted_ms=headers.retry_after_ms,
                queue_depth=len(deployment.waiters),
            )
        deployment.cooldown(delay)
        deployment.settle_rejected(reservation, headers)

        deployment.count("upstream_503")
        event(
            logging.WARNING,
            "upstream_503",
            deployment=deployment.name,
            retry_in_ms=delay,
            hinted=headers.retry_after_ms is not None,
        )

    def _read_headers(self, raw: Mapping[str, str]) -> RateLimitHeaders:
        """Parse upstream headers; nothing they contain may fail the request."""
        try:
            return parse_rate_limit_headers(raw, self.clock.wall())
        except Exception as error:
            name = type(error).__name__
            event(logging.WARNING, "unreadable_headers", error=name)
            return RateLimitHeaders()

    def _dispatched(
        self, deployment: Deployment, reservation: Reservation, result: object
    ) -> None:
        """Read Azure's headers and, for a complete response, its usage."""
        streaming = _is_stream(result)
        if streaming:
            # The success or failure callback settles it.
            reservation.state = "streaming"
            reservation.relay_complete = _reports_every_chunk(result)
            reservation.progress = _native_progress(result)
            own_details = _callback_details(getattr(result, "logging_obj", None))
            reservation.tagged |= _tag(own_details, reservation.token)
            reservation.usage_origin = _usage_origin(result)
            # The streaming hook finds the attempt through this mark. It serves
            # the observation of outcomes as well as telemetry.
            for layer in _stream_layers(result):
                request = getattr(layer, "request_data", None)
                if isinstance(request, MutableMapping) and isinstance(
                    mark := request.get(_ESTIMATE_KEY), _EstimateMark
                ):
                    mark.token = reservation.token

        deployment.reset_backoff()
        headers = self._read_headers(upstream_headers(result))
        if reservation.trace:
            reservation.trace.observed(headers, streaming)
        if streaming:
            deployment.observe(headers, reservation)
            return

        # Before settlement: the verdict is part of what the trace's end reports.
        self._record(
            deployment,
            reservation.observation,
            reservation.trace,
            lambda: classify_result(result),
        )
        usage_source = getattr(result, "usage", None)
        usage = usage_tokens(usage_source)
        is_chat = str(getattr(result, "object", "")).startswith("chat.completion")
        if usage is None or (is_chat and usage == NO_USAGE):
            # Azure may have left usage out, or may still be generating a
            # background response. Either way nothing says what it used.
            deployment.settle_without_usage(reservation, headers)
            return

        if reservation.trace:
            reservation.trace.cached(usage_source)
        response_id = getattr(result, "id", None)
        deployment.settle_success(
            reservation,
            *usage,
            response_id=response_id if isinstance(response_id, str) else None,
            reasoning_tokens=reasoning_tokens(usage_source),
            headers=headers,
        )

    # --- LiteLLM callbacks ----------------------------------------------------

    @override
    async def async_post_call_streaming_deployment_hook(
        self,
        request_data: Mapping[str, object],
        response_chunk: object,
        call_type: object,
    ) -> None:
        """Note, per attempt, which kinds of output pass; keep nothing of them.

        Cheap and independent of telemetry: a few field lookups on the chunk,
        no copy, no buffer. It never changes the chunk. LiteLLM must not be
        given ``async_post_call_streaming_hook`` instead: that turns on its slow
        relay path for every stream.
        """
        mark = request_data.get(_ESTIMATE_KEY)
        token = (
            mark.token
            if isinstance(mark, _EstimateMark)
            else request_data.get(TOKEN_KEY)
        )
        reservation = self.controller.find(token or _DISPATCHING.get(), None)
        if reservation is None:
            return
        with suppress(Exception):
            kinds = chunk_seen(response_chunk)
            if not reservation.relay_complete and reservation.progress is not None:
                # Native Chat reports its final chunk only, and the wrapper may
                # be gone by the time the success callback runs, so what it
                # relayed is read now, while it is still the one asking.
                kinds |= reservation.progress()
            reservation.seen |= kinds
            if reservation.observation is not None:
                reservation.observation.seen |= kinds
        if reservation.trace:
            # Not ``kinds``, which also holds items and earlier progress.
            with suppress(Exception):
                if delta_seen(response_chunk):
                    reservation.trace.content()

    @override
    async def async_log_success_event(
        self, kwargs: Any, response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        """Settle a streamed response once LiteLLM has read all of it."""
        reservation = self._awaiting_usage(kwargs)
        if reservation is None:
            return

        deployment = reservation.deployment
        disconnected = _client_disconnected(kwargs)

        # The client leaving is not a failure, nor a finished response.
        def verdict() -> Verdict:
            if disconnected:
                return Verdict(Outcome.DISCONNECTED)
            relayed = reservation.relayed()
            # With message logging off, the object's text is a constant: only
            # its structure and what was relayed can say what it held.
            context = Context(
                redacted=redaction_applies(kwargs, response_obj),
                relayed=relayed,
                exact=reservation.relay_complete,
            )
            return reconcile(classify_result(response_obj, context), relayed)

        self._record(deployment, reservation.observation, reservation.trace, verdict)

        usage_source = _field(response_obj, "usage")
        usage = usage_tokens(usage_source)
        if disconnected:
            deployment.settle_interrupted(reservation, usage)
            return
        if reservation.usage_origin is not None:
            origin = reservation.usage_origin()
        else:
            origin = "litellm" if _usage_counted_by_litellm(kwargs) else "azure"
        if usage is None or usage == NO_USAGE or origin == "missing":
            deployment.settle_without_usage(reservation)
            return

        if reservation.trace:
            reservation.trace.cached(usage_source)
        response_id = _field(response_obj, "id")
        deployment.settle_success(
            reservation,
            *usage,
            response_id=response_id if isinstance(response_id, str) else None,
            reasoning_tokens=reasoning_tokens(usage_source),
            from_azure=origin == "azure",
        )

    @override
    async def async_log_failure_event(
        self, kwargs: Any, response_obj: Any, start_time: Any, end_time: Any
    ) -> None:
        """A stream that failed after it started keeps its whole charge."""
        reservation = self._awaiting_usage(kwargs)
        if reservation is None:
            return
        if _reports_earlier_attempt(kwargs, reservation):
            return  # A late report of a 429 that was handled before this attempt.
        self._record(
            reservation.deployment,
            reservation.observation,
            reservation.trace,
            lambda: _failure_verdict(kwargs, reservation.relayed()),
        )
        if reservation.trace:
            reservation.trace.finish("failed")
        reservation.deployment.count("stream_failed")
        reservation.deployment.settle_without_usage(reservation)

    def _record(
        self,
        deployment: Deployment,
        observation: Observation | None,
        trace: telemetry.Trace | None,
        read: Callable[[], Verdict | None],
    ) -> None:
        """Count one request's result, once; nothing here can fail the request.

        The counters show on the status route with telemetry off. The labels
        are fixed sets, so the counters stay bounded whatever Azure sends. A
        failure after output was relayed is also counted on its own, because
        that partial output may be all a client has. A verdict says so itself.
        """
        if observation is None or observation.verdict is not None:
            return
        try:
            verdict = read()
            if verdict is None or not observation.record(verdict):
                return
            deployment.count(f"outcome_{verdict.outcome}")
            if verdict.failure is not None:
                deployment.count(f"failure_{verdict.failure}")
            partial = verdict.after_output
            if partial:
                deployment.count("failed_after_output")
            if trace:
                failure = verdict.failure
                trace.result(
                    str(verdict.outcome),
                    None if failure is None else str(failure),
                    partial,
                )
        except Exception as error:  # Observation never costs a request.
            event(logging.ERROR, "outcome_failed", error=type(error).__name__)

    def _expired(self, reservation: Reservation) -> None:
        """A stream no callback ever ended: its result is not known.

        LiteLLM reports nothing when the client leaves before the first chunk
        (the proxy only closes the stream), nor when a stream is dropped
        unread. The lease ends such a reservation; without this it would also
        be the one request with no result at all. A request that already has
        one, such as a cancelled one, keeps it.
        """
        self._record(
            reservation.deployment,
            reservation.observation,
            reservation.trace,
            lambda: Verdict(Outcome.UNKNOWN),
        )

    def _awaiting_usage(self, kwargs: Any) -> Reservation | None:
        """The reservation a callback settles; None when ``run`` handles it."""
        if not isinstance(kwargs, Mapping):
            return None
        reservation = self.controller.find(
            kwargs.get(TOKEN_KEY), kwargs.get("litellm_call_id")
        )
        if reservation is None or reservation.state not in ("streaming", "abandoned"):
            return None
        return reservation

    @override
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
        if status not in (429, "429") and not rejected_before_stream(error):
            return

        headers = _forwardable_headers(error)
        delay = 0
        model = request_data.get("model")
        deployment = (
            self.controller.deployments.get(model) if isinstance(model, str) else None
        )
        # A deployment that was never cooled down has no finite end to wait for.
        not_before = (
            deployment.budget.not_before if deployment is not None else -math.inf
        )
        if math.isfinite(not_before):
            delay = math.ceil((not_before - self.clock.now()) * 1000)
        delay = max(delay, getattr(error, _LOCAL_DELAY, None) or 0)
        if delay <= 0:
            hint = retry_delay_ms(_error_headers(error), self.clock.wall())
            delay = max(1000, hint) + self.jitter_ms()

        # LiteLLM writes the router's cooldown header after failure callbacks.
        if isinstance(error, RouterRateLimitError):
            error.cooldown_time = delay / 1000

        # Replace every retry header with ours, whatever its case or prefix: a
        # copy of Azure's own hint would contradict the delay computed here.
        error.headers = {
            name: value for name, value in headers.items() if not is_retry_header(name)
        }
        error.headers.update(retry_headers(delay))


# What LiteLLM reports when the provider sent no usage. Azure cannot have meant
# it: no request has an empty input.
NO_USAGE = (0, 0)


def _callback_details(logging_obj: object) -> MutableMapping[str, object] | None:
    """The dictionary LiteLLM passes to the callbacks of one request."""
    details = getattr(logging_obj, "model_call_details", None)
    return details if isinstance(details, MutableMapping) else None


def _tag(details: MutableMapping[str, object] | None, token: str) -> bool:
    if details is None:
        return False
    details[TOKEN_KEY] = token
    return True


def _is_stream(result: object) -> bool:
    """Whether a result still has to be read; a missing usage does not tell."""
    return hasattr(result, "__aiter__")


def _may_still_run(error: BaseException) -> bool:
    """Whether Azure may still be generating after ``error``.

    A timeout, a dropped connection or a server error can leave the request
    running upstream. An answer with a 4xx status means Azure refused it
    before generating anything.
    """
    status = getattr(error, "status_code", None)
    refused = isinstance(status, int) and 400 <= status < 500 and status != 408
    return not refused


@dataclass(slots=True)
class _EstimateMark:
    """Set when LiteLLM estimated the usage of one Responses stream itself."""

    estimated: bool = False
    token: str | None = None


_ESTIMATE_KEY = "foundry_usage_estimate"


def with_estimate_mark(estimate: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap LiteLLM's usage estimator so that its results can be recognized.

    When a Responses stream ends without usage, LiteLLM estimates it from the
    text and puts the result where Azure's would be. Nothing in it tells the
    two apart, and it leaves out tools and reasoning. The estimator receives the
    stream's own request data, which is where the mark goes.
    """

    def estimate_usage(
        model: str,
        request_input: object,
        responses_api_request: object,
        *args: object,
        **options: object,
    ) -> object:
        if isinstance(responses_api_request, MutableMapping):
            mark = responses_api_request.setdefault(_ESTIMATE_KEY, _EstimateMark())
            mark.estimated = True
        return estimate(model, request_input, responses_api_request, *args, **options)

    return estimate_usage


def _reports_every_chunk(result: object) -> bool:
    """Whether LiteLLM reports each chunk of this stream to the streaming hook.

    A Responses stream does, and so does a Chat stream converted from one,
    which wraps it. A native Chat stream reports its final chunk only.
    """
    return any(
        hasattr(layer, "completed_response")
        and isinstance(getattr(layer, "request_data", None), MutableMapping)
        for layer in _stream_layers(result)
    )


def _native_progress(result: object) -> Callable[[], Seen] | None:
    """A way to read what the Chat stream wrappers have relayed, once it is asked.

    A stream served through the router is a wrapper around the one that does the
    reading (``_source_stream``), and only the inner one accumulates what was
    relayed, so every layer that has LiteLLM's ``response_uptil_now`` is asked
    and the answers are joined. They are held weakly, so a stream whose end is
    never reported is not kept alive by its reservation.
    """
    references: list[weakref.ref[object]] = []
    for layer in _stream_layers(result):
        if hasattr(layer, "response_uptil_now") and hasattr(layer, "sent_first_chunk"):
            try:
                references.append(weakref.ref(layer))
            except TypeError:
                continue
    if not references:
        return None

    def read() -> Seen:
        seen = Seen.NONE
        for reference in references:
            if (alive := reference()) is not None:
                seen |= wrapper_seen(alive)
        return seen

    return read


def _usage_origin(stream: object) -> Callable[[], UsageOrigin] | None:
    """A way to tell, once ``stream`` has ended, who counted its usage.

    It holds on to a mark or to the chunks, not to the stream, so a stream whose
    end is never reported is not kept alive. The Responses API always reports
    usage, so an estimate there means that something is missing. A Chat
    Completions stream reports it in a chunk, but only on request.
    """
    for layer in _stream_layers(stream):
        request = getattr(layer, "request_data", None)
        if hasattr(layer, "completed_response") and isinstance(request, MutableMapping):
            # LiteLLM may have read ahead to the end and left its mark already.
            mark = request.setdefault(_ESTIMATE_KEY, _EstimateMark())
            return lambda: "missing" if mark.estimated else "azure"

    chunks = getattr(stream, "chunks", None)
    if not isinstance(chunks, list):
        return None

    def from_chunks() -> UsageOrigin:
        reported = any(getattr(chunk, "usage", None) is not None for chunk in chunks)
        return "azure" if reported else "litellm"

    return from_chunks


def _usage_counted_by_litellm(kwargs: Mapping[str, object]) -> bool:
    """Whether a streamed Chat Completion's usage is LiteLLM's own count.

    Only used for a stream that ``_usage_origin`` cannot see into. Azure reports
    usage in a Chat Completions stream only when the request asks for it with
    ``stream_options.include_usage``. LiteLLM adds that by default where the
    model supports it; otherwise it counts the relayed tokens itself. The
    Responses API always reports usage.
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


# How the pinned LiteLLM nests a Chat Completions stream that it converts from the
# Responses API: router wrapper, chat wrapper, converter, Responses stream.
_STREAM_LAYERS = ("_source_stream", "completion_stream", "streaming_response")


def upstream_headers(result: object) -> dict[str, str]:
    """Azure's rate-limit headers for a result, wherever LiteLLM kept them.

    Converting a Responses stream to a Chat Completions stream drops the
    provider's headers from the outer object, and the router then fills in its
    own. The original stream is still inside and has the real ones.
    """
    for layer in _stream_layers(result):
        hidden = get_hidden_params_dict(layer)
        headers = provider_headers(hidden.get("additional_headers"))
        if any(name.startswith("x-ratelimit-") for name in headers):
            return headers
    return {}


def _stream_layers(result: object) -> Iterator[object]:
    """A result and, from the outside in, the streams it wraps."""
    layer: object = result
    for _ in range(len(_STREAM_LAYERS) + 1):
        yield layer
        inner = (getattr(layer, name, None) for name in _STREAM_LAYERS)
        layer = next((value for value in inner if value is not None), None)
        if layer is None:
            return


def _error_verdict(error: BaseException, seen: Seen = Seen.NONE) -> Verdict | None:
    """The verdict on an error that ended a request before any stream existed.

    A local refusal is not a result from Azure, and an interpreter exit is not
    one at all: both are left to their own counters.
    """
    if isinstance(error, AdmissionError):
        return None
    if isinstance(error, asyncio.CancelledError):
        return Verdict(Outcome.CANCELLED)
    if isinstance(error, Exception):
        return failure_verdict(error, seen)
    return None


def _failure_verdict(kwargs: Mapping[str, object], seen: Seen) -> Verdict:
    """The verdict on a stream that failed after LiteLLM handed it over."""
    if _client_disconnected(kwargs):
        return Verdict(Outcome.DISCONNECTED)
    return failure_verdict(kwargs.get("exception"), seen)


def _causes(error: object) -> Iterator[object]:
    """An error and what it wraps: its explicit cause and LiteLLM's original."""
    seen: set[int] = set()
    pending = [error]
    while pending and len(seen) < 16:
        link = pending.pop()
        if link is None or id(link) in seen:
            continue
        seen.add(id(link))
        yield link
        pending += [
            getattr(link, "__cause__", None),
            getattr(link, "original_exception", None),
        ]


def _reports_earlier_attempt(
    kwargs: Mapping[str, object], current: Reservation
) -> bool:
    """Whether a failure callback is the late report of an attempt already handled.

    LiteLLM hands every callback of one request the same details, and this
    proxy retags them with each new attempt's token, so a callback that runs
    late for an earlier attempt can carry the current token. Two things still
    say whose it is: the error, which is the very object dispatch raised, or
    the one it was mapped from or wrapped around; and LiteLLM's own marker of
    the attempt. A failure callback of a stream's own attempt copies the
    details when it is raised, so it carries its own marker and token.
    """
    error = kwargs.get("exception")
    if error is not None:
        chain = list(_causes(error))
        for earlier in current.earlier_errors:
            if any(link is earlier for link in chain) or any(
                link is error for link in _causes(earlier)
            ):
                return True
    marker = kwargs.get(ATTEMPT_MARKER_KEY)
    return marker is not None and any(
        marker == earlier for earlier in current.earlier_markers if earlier is not None
    )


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
        # Typed as str, but checked: a LiteLLM upgrade must not corrupt the id.
        decoded: object = decode(response_id)
    except Exception:  # Not a LiteLLM-encoded id.
        return response_id
    return decoded if isinstance(decoded, str) and decoded else response_id


def _error_headers(error: object) -> dict[str, str]:
    """Upstream headers of a LiteLLM error, normalized."""
    response = getattr(error, "response", None)
    raw = getattr(response, "headers", None) or getattr(
        error, "litellm_response_headers", None
    )
    # Normalized together, so that a longer retry hint in either source survives.
    return normalize_headers(raw, getattr(error, "headers", None))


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
    if policy is not None:
        try:
            if not isinstance(policy, Mapping):
                raise ValueError("foundry_admission must be a map of settings.")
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
    snapshot = handler.controller.snapshot()
    if telemetry.writer.enabled():
        snapshot["telemetry"] = {"dropped": telemetry.writer.dropped()}
    return snapshot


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
