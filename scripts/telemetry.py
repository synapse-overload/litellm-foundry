"""Numeric observations only. Never retain a body, stream, exception or client id."""

import asyncio
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
import math
from typing import TYPE_CHECKING
from uuid import uuid4

if TYPE_CHECKING or __package__:
    from . import telemetry_writer as writer
else:
    import telemetry_writer as writer

if TYPE_CHECKING:
    from .foundry_admission import Deployment, Reservation
    from .foundry_estimate import BodyMeasure, Estimate
    from .foundry_ratelimit import RateLimitHeaders


def _value(item: object, key: str) -> object:
    return item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)


def measure_worker(
    work: Callable[[], "BodyMeasure"], now: Callable[[], float], queued: float
) -> "BodyMeasure":
    start = now()
    measure = work()
    measure.worker_wait_ms = round((start - queued) * 1000, 3)
    measure.worker_count_ms = round((now() - start) * 1000, 3)
    return measure


class Trace:
    def __init__(self, deployment: "Deployment", stream: bool) -> None:
        self.clock = deployment.clock
        self.sampler = deployment.sampler
        self.start = self.clock.now()
        self.attempt = 0
        self.queue_ms = self.retry_wait_ms = 0.0
        self.done = False
        self.first: float | None = None
        self.last: float | None = None
        self.fields: dict[str, object] = {
            "request_id": uuid4().hex,
            "deployment": deployment.name,
            "stream": stream,
            "configured_tpm": deployment.budget.configured_tpm,
            "configured_rpm": deployment.budget.configured_rpm,
            "output_policy": deployment.settings.output_reservation,
            "safety_margin": deployment.settings.input_safety_margin,
        }
        self.emit("request_received")

    def elapsed(self) -> float:
        return round((self.clock.now() - self.start) * 1000, 3)

    def emit(self, event: str, **extra: object) -> None:
        writer.emit(event, **self.fields, attempt=self.attempt, **extra)

    def measured(self, measure: "BodyMeasure") -> None:
        self.counted = self.elapsed()
        self.fields.update(
            counting_ms=self.counted,
            worker_wait_ms=measure.worker_wait_ms,
            worker_count_ms=measure.worker_count_ms,
            text_bytes=measure.text_bytes,
            tokenized=measure.text_tokens is not None,
        )

    def estimated(self, estimate: "Estimate") -> None:
        self.fields.update(
            estimation_ms=round(self.elapsed() - self.counted, 3),
            estimated_input=estimate.input_tokens,
            reserved_input=estimate.input_reserved,
            reserved_output=estimate.output_reserved,
            continuation=estimate.continuation,
            confidence=estimate.confidence,
        )

    @contextmanager
    def waiting(self) -> Iterator[None]:
        start = self.elapsed()
        try:
            yield
        finally:
            delay = self.elapsed() - start
            self.queue_ms += delay
            if self.attempt:
                self.retry_wait_ms += delay

    def dispatch(self, reservation: "Reservation") -> None:
        self.attempt += 1
        self.sent = self.elapsed()
        self.expires = reservation.admitted_at + reservation.deployment.budget.minute
        self.queued_at_dispatch = self.sampler.busy_seconds(self.clock.now())
        self.fields.update(dispatch_ms=self.sent, cost=reservation.charge.tokens)
        self.emit("request_dispatched", queue_ms=round(self.queue_ms, 3))

    def observed(self, headers: "RateLimitHeaders", streaming: bool) -> None:
        if streaming:
            self.fields["upstream_headers_ms"] = round(self.elapsed() - self.sent, 3)
        self.emit(
            "upstream_observed",
            azure_limit=headers.limit_tokens,
            azure_remaining=headers.remaining_tokens,
            reset_s=headers.reset_tokens,
            request_limit=headers.limit_requests,
            requests_left=headers.remaining_requests,
            request_reset_s=headers.reset_requests,
        )

    def content(self, chunk: object) -> None:
        with suppress(Exception):
            choices = _value(chunk, "choices")
            if isinstance(choices, list) and choices:
                delta = _value(choices[0], "delta")
                if not (_value(delta, "content") or _value(delta, "tool_calls")):
                    return
            elif _value(chunk, "type") not in (
                "response.output_text.delta",
                "response.function_call_arguments.delta",
            ) or not _value(chunk, "delta"):
                return
            self.last = self.elapsed()
            if self.first is None:
                self.first = self.last

    def cached(self, usage: object) -> None:
        with suppress(Exception):
            for key in ("input_tokens_details", "prompt_tokens_details"):
                count = _value(_value(usage, key), "cached_tokens")
                if type(count) is int and count >= 0:
                    self.fields["cached_input"] = count
                    return

    def result(self, outcome: str, failure: str | None, partial: bool) -> None:
        """The semantic result, which ``finish`` carries beside the settlement.

        Only bounded labels: it is not how usage was counted (``source``) or how
        the reservation ended (``outcome``).
        """
        self.fields["result"] = outcome
        if failure is not None:
            self.fields["failure"] = failure
        if partial:
            self.fields["partial_output"] = True

    def finish(self, outcome: str, source: str = "unknown", **counts: object) -> None:
        if self.done:
            return
        self.done = True
        generation = None
        if self.first is not None and self.last is not None and self.last > self.first:
            generation = round(self.last - self.first, 3)
        # Once the charge has aged out, later queue time is unrelated to it.
        if self.attempt and self.clock.now() <= self.expires:
            self.fields["queued_overlap_s"] = round(
                max(
                    0,
                    self.sampler.busy_seconds(self.clock.now())
                    - self.queued_at_dispatch,
                ),
                4,
            )
        self.emit(
            "request_completed",
            outcome=outcome,
            source=source,
            queue_ms=round(self.queue_ms, 3),
            retry_wait_ms=round(self.retry_wait_ms, 3),
            first_content_ms=self.first,
            generation_ms=generation,
            total_ms=self.elapsed(),
            **counts,
        )


class Sampler:
    """Sample on scheduler transitions and while busy, never wake the scheduler."""

    def __init__(self) -> None:
        self.timer: asyncio.TimerHandle | None = None
        self.previous: tuple[int, str | None] = (0, None)
        self.busy = 0.0
        self.since = 0.0

    def busy_seconds(self, now: float) -> float:
        return self.busy + (now - self.since if self.previous[0] else 0.0)

    def sample(self, deployment: "Deployment") -> None:
        with suppress(Exception):
            self._sample(deployment)

    def _sample(self, d: "Deployment") -> None:
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if not writer.enabled():
            return
        now = d.clock.now()
        budget = d.budget
        state = budget.snapshot(now)
        azure = state["azure"]
        active = sum(r.lease_until > now for r in d.controller.reservations_for(d))
        smallest = min((w.cost for w in d.waiters), default=None)
        blocker = None
        if smallest is not None:
            blocker = budget.blocker(smallest, now) or "protection"
        current = (len(d.waiters), blocker)
        if current != self.previous and d.waiters:
            writer.emit(
                "admission_wait",
                deployment=d.name,
                queue_depth=current[0],
                blocker=blocker,
                smallest_cost=smallest,
            )
        self.busy = self.busy_seconds(now)
        self.since = now
        self.previous = current
        writer.emit(
            "budget_snapshot",
            deployment=d.name,
            queue_depth=current[0],
            blocker=blocker,
            smallest_cost=smallest,
            head_cost=d._head.cost if d._head else None,
            next_fit_s=max(0, d._head_at - now)
            if d._head and math.isfinite(d._head_at)
            else None,
            configured_tpm=budget.configured_tpm,
            effective_tpm=state["effective"]["tpm"],
            configured_rpm=budget.configured_rpm,
            effective_rpm=state["effective"]["rpm"],
            local_used=state["local"]["tokens_used"],
            requests_used=state["local"]["requests_used"],
            azure_remaining=azure["remaining_tokens"],
            azure_age_s=azure["observed_seconds_ago"],
            external_tokens=azure["unexplained_tokens"],
            in_flight=active,
            dropped=writer.dropped(),
        )
        if active or d.waiters:
            self.timer = asyncio.get_running_loop().call_later(5, self.sample, d)
