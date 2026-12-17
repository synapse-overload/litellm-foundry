"""Queue requests per Azure deployment and admit them when they fit.

One ``AdmissionController`` lives in the proxy process. It owns a
``Deployment`` per route, each with its own budget, bounded queue and timer.
Everything that depends on time reads the injected ``Clock``, so tests can run
the scheduler deterministically. See docs/admission-control.md.
"""

import asyncio
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, replace
import hashlib
import json
import logging
import math
import time
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING or __package__:
    from .foundry_budget import Charge, DeploymentBudget, Usage
    from .foundry_estimate import Estimate, EstimatorSettings, TokenEstimator
    from .foundry_ratelimit import RateLimitHeaders, retry_headers
else:
    from foundry_budget import Charge, DeploymentBudget, Usage
    from foundry_estimate import Estimate, EstimatorSettings, TokenEstimator
    from foundry_ratelimit import RateLimitHeaders, retry_headers


log = logging.getLogger("foundry.admission")
# The server entry point adds a stderr handler; a library only adds this one.
log.addHandler(logging.NullHandler())

ANONYMOUS_FLOW = "-"


# --- Time ---------------------------------------------------------------------


class Clock(Protocol):
    """The scheduler's only source of time."""

    def now(self) -> float:
        """Monotonic seconds."""
        ...

    def wall(self) -> float:
        """Seconds since the epoch, for HTTP dates."""
        ...

    async def sleep(self, seconds: float) -> None: ...


class SystemClock:
    def now(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


# --- Settings -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AdmissionSettings:
    """Policy for one deployment, from ``foundry_admission`` in the policy file."""

    max_wait_seconds: float = 180.0
    max_queue: int = 64
    output_reservation: Literal["observed", "maximum", "none"] = "observed"
    expected_output_tokens: int = 4096
    input_safety_margin: float = 0.10
    image_tokens: int = 1536
    rpm_intervals_seconds: tuple[float, ...] = (1.0, 10.0)
    context_tokens: int | None = None
    reduction_hold_seconds: float = 120.0
    reservation_lease_seconds: float = 1800.0

    @classmethod
    def from_mapping(cls, values: Mapping[str, object]) -> "AdmissionSettings":
        """Validate settings read from YAML; raise ValueError naming the key."""
        known = {item.name for item in fields(cls)}
        if unknown := set(values) - known:
            raise ValueError(f"Unknown foundry_admission settings: {sorted(unknown)}")

        checked: dict[str, Any] = {
            key: _setting(key, value) for key, value in values.items()
        }
        return replace(cls(), **checked)

    def as_dict(self) -> dict[str, object]:
        result: dict[str, object] = {}
        for item in fields(self):
            value = getattr(self, item.name)
            result[item.name] = list(value) if isinstance(value, tuple) else value
        return result

    def estimator(self) -> EstimatorSettings:
        return EstimatorSettings(
            output_reservation=self.output_reservation,
            expected_output_tokens=self.expected_output_tokens,
            input_safety_margin=self.input_safety_margin,
            image_tokens=self.image_tokens,
        )


def _setting(key: str, value: object) -> object:
    """Check one setting's type and range."""
    is_number = isinstance(value, int | float) and not isinstance(value, bool)

    def number(low: float, high: float) -> float:
        if not is_number or not low <= float(value) <= high:  # type: ignore[arg-type]
            raise ValueError(
                f"foundry_admission.{key} must be between {low} and {high}."
            )
        return float(value)  # type: ignore[arg-type]

    def integer(low: int, high: int) -> int:
        if type(value) is not int or not low <= value <= high:
            raise ValueError(
                f"foundry_admission.{key} must be an integer {low}-{high}."
            )
        return value

    match key:
        case "max_wait_seconds":
            return number(0, 3600)
        case "max_queue":
            return integer(1, 10_000)
        case "output_reservation":
            if value not in ("observed", "maximum", "none"):
                raise ValueError(
                    "foundry_admission.output_reservation must be observed, "
                    "maximum or none."
                )
            return value
        case "expected_output_tokens" | "image_tokens":
            return integer(0, 10_000_000)
        case "input_safety_margin":
            return number(0, 1)
        case "rpm_intervals_seconds":
            if not isinstance(value, list) or not all(
                isinstance(v, int | float) and not isinstance(v, bool) and 0 < v < 60
                for v in value
            ):
                raise ValueError(
                    "foundry_admission.rpm_intervals_seconds must list seconds "
                    "between 0 and 60."
                )
            return tuple(float(v) for v in value)
        case "context_tokens":
            return None if value is None else integer(1, 100_000_000)
        case "reduction_hold_seconds" | "reservation_lease_seconds":
            return number(1, 86_400)
    raise AssertionError(key)  # from_mapping rejects unknown keys first.


def settings_for(
    policy: Mapping[str, object] | None, deployment: str
) -> AdmissionSettings | None:
    """Merge the policy's defaults with one deployment's overrides.

    Returns None when the policy has no ``foundry_admission`` section.
    """
    if policy is None:
        return None

    defaults = {key: value for key, value in policy.items() if key != "deployments"}
    overrides = policy.get("deployments") or {}
    if not isinstance(overrides, Mapping):
        raise ValueError("foundry_admission.deployments must map deployment names.")

    by_name = {str(name).casefold(): value for name, value in overrides.items()}
    specific = by_name.get(deployment.casefold(), {})
    if not isinstance(specific, Mapping):
        raise ValueError(f"foundry_admission.deployments.{deployment} must be a map.")

    return AdmissionSettings.from_mapping({**defaults, **specific})


# --- Outcomes -----------------------------------------------------------------


class AdmissionRejected(Exception):
    """The controller refused a request; carries the HTTP response to send."""

    def __init__(
        self,
        *,
        status: int,
        code: str,
        message: str,
        diagnostics: Mapping[str, object],
        retry_after_ms: int | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.diagnostics = dict(diagnostics)
        self.retry_after_ms = retry_after_ms

    def headers(self) -> dict[str, str]:
        return {} if self.retry_after_ms is None else retry_headers(self.retry_after_ms)

    def body(self) -> dict[str, object]:
        return {
            "error": {
                "message": self.message,
                "type": "foundry_admission",
                "code": self.code,
                "diagnostics": self.diagnostics,
            }
        }


ReservationState = Literal[
    "admitted", "dispatched", "streaming", "abandoned", "settled"
]


@dataclass(slots=True, eq=False)
class Reservation:
    """Capacity held for one admitted request until its usage is known."""

    deployment: "Deployment"
    charge: Charge
    estimate: Estimate
    flow: str
    call_id: str | None
    admitted_at: float
    waited: float
    lease_until: float
    state: ReservationState = "admitted"


@dataclass(slots=True, eq=False)
class _Waiter:
    arrival: int
    flow: str
    cost: int
    estimate: Estimate
    call_id: str | None
    enqueued_at: float
    deadline: float
    future: "asyncio.Future[Reservation]"
    # When the request first asked to start; a retry keeps it, for fairness.
    since: float = 0.0
    # Set once the request could not start at once; only then did it wait.
    queued: bool = False


@dataclass(slots=True)
class _WaitStats:
    count: int = 0
    total: float = 0.0
    longest: float = 0.0

    def add(self, seconds: float) -> None:
        self.count += 1
        self.total += seconds
        self.longest = max(self.longest, seconds)


# --- One deployment -----------------------------------------------------------


class Deployment:
    """A deployment's budget, its waiting requests, and the timer that serves them."""

    def __init__(
        self,
        name: str,
        *,
        tpm: int | None,
        rpm: int | None,
        settings: AdmissionSettings,
        controller: "AdmissionController",
    ) -> None:
        self.name = name
        self.settings = settings
        self.controller = controller
        self.budget = DeploymentBudget(
            tpm=tpm,
            rpm=rpm,
            rpm_intervals=settings.rpm_intervals_seconds,
            reduction_hold=settings.reduction_hold_seconds,
        )

        self.waiters: list[_Waiter] = []
        self._head: _Waiter | None = None
        self._head_at = math.inf
        self._timer: asyncio.Task[None] | None = None
        self._timer_at = math.inf

        self.counters: Counter[str] = Counter()
        self.queue_wait = _WaitStats()
        self.hintless_429s = 0

    @property
    def clock(self) -> Clock:
        return self.controller.clock

    # --- Size checks ----------------------------------------------------------

    def admission_cost(self, estimate: Estimate) -> int:
        """Return the cost to reserve, or raise if waiting cannot help.

        A request whose input alone certainly exceeds the TPM limit can never
        fit this model. One that only fails to fit with its output reservation
        is clamped to the limit, so that it runs once the window is empty.
        Without a configured TPM, the highest TPM Azure has reported is the
        limit, so that a temporary reduction does not become permanent.
        """
        context = self.settings.context_tokens
        lower = estimate.input_lower_bound()
        size = (
            f"Estimated input of at least {lower:,} tokens "
            f"(about {estimate.input_tokens:,})"
        )
        # With truncation "auto" Azure shortens the context instead of failing.
        if context is not None and lower > context and not estimate.server_truncation:
            raise self._rejection(
                400,
                "context_length_exceeded",
                f"{size} exceeds the {context:,}-token context limit of "
                f"{self.name}. The proxy does not shorten conversations.",
                estimate,
            )

        tpm = self.budget.configured_tpm
        if tpm is None:
            tpm = self.budget.peak_reported_tpm
        if tpm is not None and lower > tpm:
            raise self._rejection(
                413,
                "request_exceeds_tpm_budget",
                f"{size} exceeds the whole {tpm:,} TPM budget of {self.name}, so "
                "waiting cannot help under the proxy's admission model. Azure's "
                "own enforcement may differ.",
                estimate,
            )

        return estimate.cost if tpm is None else min(estimate.cost, tpm)

    def _rejection(
        self, status: int, code: str, message: str, estimate: Estimate
    ) -> AdmissionRejected:
        self.counters[f"rejected_{code}"] += 1
        diagnostics = self.diagnostics(estimate, reason=code)
        event(logging.WARNING, "rejected", deployment=self.name, **diagnostics)
        return AdmissionRejected(
            status=status, code=code, message=message, diagnostics=diagnostics
        )

    def diagnostics(self, estimate: Estimate, *, reason: str) -> dict[str, object]:
        now = self.clock.now()
        return {
            **estimate.describe(),
            "configured_tpm": self.budget.configured_tpm,
            "effective_tpm": self.budget.effective_tpm(now),
            "effective_rpm": self.budget.effective_rpm(now),
            "context_tokens": self.settings.context_tokens,
            "reason": reason,
        }

    # --- Waiting --------------------------------------------------------------

    async def admit(
        self,
        estimate: Estimate,
        cost: int,
        *,
        flow: str,
        arrival: int,
        deadline: float,
        call_id: str | None,
        since: float | None = None,
    ) -> Reservation:
        """Wait until ``cost`` fits, then return the reservation that holds it.

        ``since`` is when the request first asked to start, if earlier: a
        retried request keeps the priority it had earned by waiting.
        """
        now = self.clock.now()
        self.controller.expire_leases(now)

        if self.budget.not_before > deadline:
            delay = math.ceil((self.budget.not_before - now) * 1000)
            self.counters["rejected_cooldown_exceeds_wait"] += 1
            raise AdmissionRejected(
                status=429,
                code="deployment_cooling_down",
                message=f"{self.name} is cooling down after an Azure 429.",
                diagnostics=self.diagnostics(estimate, reason="cooldown"),
                retry_after_ms=delay,
            )

        waiter = _Waiter(
            arrival,
            flow,
            cost,
            estimate,
            call_id,
            now,
            deadline,
            asyncio.get_running_loop().create_future(),
            since=now if since is None else min(since, now),
        )
        self.waiters.append(waiter)
        self._pump()

        if not waiter.future.done():
            if len(self.waiters) > self.settings.max_queue:
                self._remove(waiter)
                self.counters["rejected_queue_full"] += 1
                raise AdmissionRejected(
                    status=429,
                    code="queue_full",
                    message=f"The admission queue for {self.name} is full.",
                    diagnostics=self.diagnostics(estimate, reason="queue_full"),
                    retry_after_ms=self._retry_after_ms(cost, now),
                )
            waiter.queued = True
            self.counters["queued"] += 1
            event(
                logging.INFO,
                "queued",
                deployment=self.name,
                cost=cost,
                depth=len(self.waiters),
                blocked_by=self.budget.blocker(cost, now),
            )

        try:
            return await waiter.future
        except BaseException as error:
            self._abandon(waiter, cancelled=isinstance(error, asyncio.CancelledError))
            raise

    def _abandon(self, waiter: _Waiter, *, cancelled: bool) -> None:
        """Clean up after a waiter that will not dispatch."""
        self._remove(waiter)

        future = waiter.future
        if future.done() and not future.cancelled() and future.exception() is None:
            # Admitted, but cancelled before the request could be sent.
            self.release_unsent(future.result())

        if cancelled:
            self.counters["cancelled_in_queue"] += 1
            event(logging.INFO, "cancelled_in_queue", deployment=self.name)
        self._pump()

    def _remove(self, waiter: _Waiter) -> None:
        if waiter in self.waiters:
            self.waiters.remove(waiter)
        if self._head is waiter:
            self._head = None

    def _retry_after_ms(self, cost: int, now: float) -> int:
        """How long a refused client should wait before trying again.

        At least until the request alone would fit, and, with requests still
        queued ahead, until the deployment's TPM could have served them all.
        """
        at = self.budget.next_fit_time(cost, now)
        if not math.isfinite(at):
            at = now + self.settings.max_wait_seconds

        tpm = self.budget.effective_tpm(now)
        queued = sum(w.cost for w in self.waiters)
        if tpm and queued:
            at = max(at, now + (queued + cost) / tpm * 60)
        return max(1000, math.ceil((at - now) * 1000))

    # --- Counters -------------------------------------------------------------

    def count(self, name: str) -> None:
        """Add one to a counter shown by the status endpoint."""
        self.counters[name] += 1

    def hintless_backoff_step(self, now: float) -> int:
        """The backoff step for a 429 without a retry hint.

        429s from one burst arrive while its cooldown is still running; they
        share one step instead of escalating it.
        """
        if now >= self.budget.not_before:
            self.hintless_429s += 1
        return self.hintless_429s

    def reset_backoff(self) -> None:
        """A hinted 429 or a response ends a run of hint-less 429s."""
        self.hintless_429s = 0

    # --- Scheduling -----------------------------------------------------------

    def _pump(self) -> None:
        """Admit every waiter that may start now, then arm the timer.

        Granting comes before expiry, so that a request whose wait ends now
        still starts if it fits now, and a zero wait admits what fits. When a
        waiter expires, the others are considered again: the expired one may
        have been the head that held them back.
        """
        now = self.clock.now()
        self.budget.prune(now)

        while True:
            self._grant_ready(now)
            if not self._expire(now):
                break

        self._arm_timer(now)

    def _grant_ready(self, now: float) -> None:
        """Grant the head while it fits, and backfill around it when it does not."""
        while self.waiters:
            # A waiter whose task was cancelled has a cancelled future.
            for stale in [w for w in self.waiters if w.future.done()]:
                self._remove(stale)
            if not self.waiters:
                return

            usage = self.budget.flow_tokens(now)
            rate = self._aging_rate(now)
            head = self._head or min(
                self.waiters, key=lambda w: _fairness(w, usage, rate)
            )

            if self.budget.blocker(head.cost, now) is None:
                self._grant(head, now)
                continue

            self._head = head
            self._head_at = self.budget.next_fit_time(head.cost, now)
            if (other := self._backfill(head, usage, now)) is not None:
                self._grant(other, now)
                continue
            return

    def _aging_rate(self, now: float) -> float | None:
        """Tokens of priority a waiter earns per second: a second of the TPM.

        None without a TPM limit: cost and usage cannot then be weighed
        against time, and the queue is first come, first served.
        """
        tpm = self.budget.effective_tpm(now)
        return None if tpm is None else tpm / 60

    def _backfill(
        self, head: _Waiter, usage: Mapping[str, float], now: float
    ) -> _Waiter | None:
        """Find a waiter that can start now without delaying the head.

        The windows are measured once at ``now`` and once at the head's start,
        so each candidate costs a few comparisons rather than a pass over the
        charge log.
        """
        others = sorted(
            (w for w in self.waiters if w is not head),
            key=lambda w: _fairness(w, usage, self._aging_rate(now)),
        )
        if not others:
            return None

        # Fitting is monotone in cost: if the cheapest waiter cannot start, none can.
        if self.budget.blocker(min(w.cost for w in others), now) is not None:
            return None

        windows_now = self.budget.usage(now)
        # The head's start is checked at two moments. Its pessimistic start
        # counts every reservation in full. Running requests usually settle
        # far below theirs, though, whose output part is a high percentile, so
        # the head is likely to start sooner: when they settle at their input
        # plus a typical output. A waiter may go first only if the head still
        # fits beside it at both moments.
        checks: list[tuple[float, Usage]] = []
        head_at = self._head_at
        # A head that misses its deadline even if running requests produce no
        # output at all will expire; holding capacity back for it wastes it.
        if (
            math.isfinite(head_at)
            and self.budget.earliest_possible_fit(head.cost, now) <= head.deadline
        ):
            checks.append((head_at, self.budget.usage(head_at)))
            typical = self.controller.estimator.typical_output(
                self.name, self.settings.estimator()
            )
            likely = self.budget.earliest_possible_fit(head.cost, now, typical)
            if likely < head_at:
                checks.append((likely, self.budget.optimistic_usage(likely, typical)))

        for waiter in others:
            if self.budget.blocker(waiter.cost, now, usage=windows_now) is not None:
                continue
            hypothetical = Charge(0, now, waiter.cost, True, waiter.flow)
            if all(
                self.budget.blocker(head.cost, at, hypothetical, usage=windows) is None
                for at, windows in checks
            ):
                return waiter
        return None

    def _grant(self, waiter: _Waiter, now: float) -> None:
        self._remove(waiter)

        # Azure counts the input on arrival and the output as it is generated.
        # The input part is the best estimate, without the safety margin: the
        # margin is this proxy's caution, and taking it as counted by Azure
        # would hide that much of other clients' usage.
        input_part = min(waiter.cost, waiter.estimate.input_tokens)
        charge = self.budget.charge(
            waiter.cost, now, waiter.flow, input_tokens=input_part
        )
        waited = now - waiter.enqueued_at if waiter.queued else 0.0
        reservation = Reservation(
            deployment=self,
            charge=charge,
            estimate=waiter.estimate,
            flow=waiter.flow,
            call_id=waiter.call_id,
            admitted_at=now,
            waited=waited,
            lease_until=now + self.settings.reservation_lease_seconds,
        )
        self.controller.register(reservation)

        self.counters["admitted"] += 1
        if waited > 0:
            self.counters["admitted_after_wait"] += 1
            self.queue_wait.add(waited)
        event(
            logging.DEBUG if waited == 0 else logging.INFO,
            "admitted",
            deployment=self.name,
            cost=waiter.cost,
            waited_seconds=round(waited, 3),
            **waiter.estimate.describe(),
        )
        waiter.future.set_result(reservation)

    def _expire(self, now: float) -> int:
        """Refuse the waiters whose wait has ended; returns how many."""
        expired = [w for w in self.waiters if w.deadline <= now]
        for waiter in expired:
            self._remove(waiter)
            if waiter.future.done():
                continue

            self.counters["expired_in_queue"] += 1
            reason = self.budget.blocker(waiter.cost, now) or "queue"
            if reason == "tpm" and self.budget.tpm_reduction is not None:
                reason = "tpm_temporarily_reduced"
            diagnostics = self.diagnostics(waiter.estimate, reason=reason)
            event(
                logging.WARNING, "expired_in_queue", deployment=self.name, **diagnostics
            )
            waiter.future.set_exception(
                AdmissionRejected(
                    status=429,
                    code="queue_timeout",
                    message=(
                        f"{self.name} had no capacity for this request within "
                        f"{self.settings.max_wait_seconds:g} seconds."
                    ),
                    diagnostics=diagnostics,
                    retry_after_ms=self._retry_after_ms(waiter.cost, now),
                )
            )
        return len(expired)

    def _arm_timer(self, now: float) -> None:
        """Sleep until the next deadline or the next time a waiter may fit.

        A single task per deployment does this, so waiting never polls.
        """
        times = [w.deadline for w in self.waiters]
        if self._head is not None:
            times.append(self._head_at)

        # Fitting is monotone in cost, so no other waiter can start before the
        # cheapest one; one calculation covers them all.
        others = [w.cost for w in self.waiters if w is not self._head]
        if others:
            times.append(self.budget.next_fit_time(min(others), now))

        wake = min((t for t in times if t > now), default=math.inf)
        if not math.isfinite(wake):
            return
        if (
            self._timer is not None
            and not self._timer.done()
            and self._timer_at <= wake
        ):
            return

        if self._timer is not None:
            self._timer.cancel()
        self._timer_at = wake
        self._timer = asyncio.get_running_loop().create_task(self._sleep_until(wake))

    async def _sleep_until(self, wake: float) -> None:
        await self.clock.sleep(max(0.0, wake - self.clock.now()))
        self._timer = None
        self._timer_at = math.inf
        self._pump()

    # --- Settlement -----------------------------------------------------------

    def settle_success(
        self,
        reservation: Reservation,
        input_tokens: int,
        output_tokens: int,
        response_id: str | None,
        reasoning_tokens: int = 0,
        *,
        from_azure: bool = True,
    ) -> None:
        """Replace the reservation with the reported usage.

        ``from_azure`` is false when LiteLLM counted the tokens itself; the
        charge still follows that count, but the estimator does not learn.
        """
        if reservation.state == "settled":
            return
        now = self.clock.now()

        # Azure counts the input when the request arrives and the output as it
        # is generated, so the output leaves the window a minute after the
        # response, not after the admission.
        reservation.charge.tokens = input_tokens
        reservation.charge.reported = True
        if output_tokens > 0:
            output = self.budget.charge(
                output_tokens, now, reservation.flow, request=False
            )
            output.settled = output.reported = True

        error = self.controller.estimator.reconcile(
            self.name,
            reservation.estimate,
            input_tokens,
            output_tokens,
            response_id,
            reasoning_tokens=reasoning_tokens,
            learn=from_azure,
        )
        self.counters["settled_success"] += 1
        if not from_azure:
            self.counters["settled_with_litellm_count"] += 1
        event(
            logging.DEBUG,
            "settled",
            deployment=self.name,
            estimated_input=reservation.estimate.input_tokens,
            actual_input=input_tokens,
            reserved_output=reservation.estimate.output_reserved,
            actual_output=output_tokens,
            input_error=None if error is None else round(error, 3),
        )
        self._finish(reservation)

    def settle_rejected(self, reservation: Reservation) -> None:
        """Azure refused the request: its tokens return, its request slot does not."""
        reservation.charge.tokens = 0
        reservation.charge.reported = True
        self._finish(reservation)

    def settle_failed(
        self, reservation: Reservation, *, azure_may_be_working: bool
    ) -> None:
        """The request failed before its response started.

        If Azure may still be generating, after a timeout, a dropped
        connection or a server error, the whole reservation stays. If Azure
        refused it, it may have read the input but generated nothing. An error
        that never reached Azure is charged too, because it cannot be told
        apart reliably; that only overstates usage for one window.
        """
        charge = reservation.charge
        if not azure_may_be_working:
            charge.tokens = min(charge.tokens, reservation.estimate.input_reserved)
        self.counters["settled_failed"] += 1
        self._finish(reservation)

    def settle_without_usage(self, reservation: Reservation) -> None:
        """No usage will arrive, because a stream failed or ended without it.

        The charge stays as reserved, which is the conservative assumption.
        """
        self.counters["settled_without_usage"] += 1
        self._finish(reservation)

    def settle_interrupted(
        self, reservation: Reservation, reported: tuple[int, int] | None
    ) -> None:
        """The client left mid-stream; LiteLLM's usage then is its own count.

        That count covers only what reached the proxy, while Azure may have
        read the whole input and kept generating. The charge therefore never
        drops below the reservation, and the estimator does not learn from it.
        """
        if reservation.state == "settled":
            return
        if reported is not None:
            charge = reservation.charge
            charge.tokens = max(charge.tokens, sum(reported))
        self.counters["cancelled_during_stream"] += 1
        event(logging.INFO, "cancelled_during_stream", deployment=self.name)
        self._finish(reservation)

    def abandon(self, reservation: Reservation) -> None:
        """The client left while Azure may still be working: keep the charge.

        The reservation stays registered, so that usage reported later still
        settles it; its lease ends it otherwise.
        """
        if reservation.state != "settled":
            reservation.state = "abandoned"
            self.counters["cancelled_in_flight"] += 1
            event(logging.INFO, "cancelled_in_flight", deployment=self.name)

    def release_unsent(self, reservation: Reservation) -> None:
        """Refund a reservation whose request never reached Azure."""
        self.budget.remove(reservation.charge)
        self._finish(reservation)

    def _finish(self, reservation: Reservation) -> None:
        reservation.state = "settled"
        reservation.charge.settled = True
        self.controller.unregister(reservation)
        self._pump()

    # --- Azure feedback -------------------------------------------------------

    def observe(self, headers: RateLimitHeaders, reservation: Reservation) -> None:
        """Apply the rate-limit headers Azure returned for ``reservation``."""
        now = self.clock.now()
        charge = reservation.charge
        result = self.budget.observe(headers, charge.seq, now, sent_at=charge.time)

        if result.stale:
            self.counters["stale_observations"] += 1
        if result.reduction_started:
            self.counters["reductions_detected"] += 1
            event(
                logging.WARNING,
                "azure_limit_reduced",
                deployment=self.name,
                configured_tpm=self.budget.configured_tpm,
                reported_tpm=headers.limit_tokens,
                configured_rpm=self.budget.configured_rpm,
                reported_rpm=headers.limit_requests,
            )
        if result.reduction_cleared:
            self.counters["reductions_cleared"] += 1
            event(logging.WARNING, "azure_limit_restored", deployment=self.name)
        self._pump()

    def cooldown(self, delay_ms: int) -> None:
        self.budget.cooldown(self.clock.now() + delay_ms / 1000)
        self._pump()

    # --- Reporting ------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        now = self.clock.now()
        self.budget.prune(now)
        head = self._head
        reservations = self.controller.reservations_for(self)

        return {
            **self.budget.snapshot(now),
            "queue": {
                "depth": len(self.waiters),
                "limit": self.settings.max_queue,
                "flows": len({w.flow for w in self.waiters}),
                "head_cost": None if head is None else head.cost,
                "head_waited_seconds": (
                    None if head is None else round(now - head.enqueued_at, 3)
                ),
                "head_blocked_by": None
                if head is None
                else self.budget.blocker(head.cost, now),
                "next_admission_in_seconds": (
                    None
                    if head is None or not math.isfinite(self._head_at)
                    else round(max(0.0, self._head_at - now), 3)
                ),
            },
            "queue_wait": {
                "count": self.queue_wait.count,
                "mean_seconds": (
                    round(self.queue_wait.total / self.queue_wait.count, 3)
                    if self.queue_wait.count
                    else None
                ),
                "max_seconds": round(self.queue_wait.longest, 3),
            },
            "reservations": {
                "active": len(reservations),
                "tokens": round(sum(r.charge.tokens for r in reservations)),
                "abandoned": sum(r.state == "abandoned" for r in reservations),
            },
            "estimator": self.controller.estimator.describe(
                self.name, self.settings.estimator()
            ),
            "counters": dict(sorted(self.counters.items())),
            "settings": self.settings.as_dict(),
        }


def _fairness(
    waiter: _Waiter, usage: Mapping[str, float], rate: float | None
) -> tuple[float, int]:
    """Serve the request whose flow would have used least, allowing for waiting.

    The key is the flow's usage in the last minute plus the request's cost,
    as in weighted fair queueing, less ``rate`` tokens for every second the
    request has waited. Every waiter ages at the same rate, so this orders
    waiters as ``usage + cost + rate * since`` would: a virtual start tag. A
    request that arrives more than ``(usage + cost) / rate`` seconds after
    another ranks behind it, and with ``rate`` at a minute's share of the TPM
    and both terms at most one TPM, that is at most about two minutes. Without
    aging, a large request could wait forever behind a steady stream of small
    ones whose usage keeps leaving the window. Ties go to the oldest.
    """
    if rate is None:
        return waiter.since, waiter.arrival
    key = usage.get(waiter.flow, 0.0) + waiter.cost + rate * waiter.since
    return key, waiter.arrival


# --- The process-wide controller ----------------------------------------------


@dataclass(slots=True)
class AdmissionController:
    """All deployments and active reservations of this proxy process."""

    clock: Clock = field(default_factory=SystemClock)
    estimator: TokenEstimator = field(default_factory=TokenEstimator)
    deployments: dict[str, Deployment] = field(default_factory=dict)
    reservations: dict[int, Reservation] = field(default_factory=dict)
    by_call_id: dict[str, Reservation] = field(default_factory=dict)
    _arrivals: int = 0
    _leases_checked: float = -math.inf

    def deployment(
        self,
        name: str,
        *,
        tpm: int | None,
        rpm: int | None,
        settings: AdmissionSettings,
    ) -> Deployment:
        """Return the deployment, creating it from its configured limits."""
        existing = self.deployments.get(name)
        if existing is not None:
            return existing

        created = Deployment(name, tpm=tpm, rpm=rpm, settings=settings, controller=self)
        self.deployments[name] = created
        return created

    def next_arrival(self) -> int:
        self._arrivals += 1
        return self._arrivals

    def register(self, reservation: Reservation) -> None:
        self.reservations[id(reservation)] = reservation
        if reservation.call_id:
            self.by_call_id[reservation.call_id] = reservation

    def unregister(self, reservation: Reservation) -> None:
        self.reservations.pop(id(reservation), None)
        call_id = reservation.call_id
        if call_id and self.by_call_id.get(call_id) is reservation:
            del self.by_call_id[call_id]

    def reservations_for(self, deployment: Deployment) -> list[Reservation]:
        return [r for r in self.reservations.values() if r.deployment is deployment]

    def expire_leases(self, now: float) -> None:
        """End reservations that never received usage, at most once a second.

        Their charges stay as they are, which is the conservative assumption,
        and leave the window after a minute in any case.
        """
        if now - self._leases_checked < 1:
            return
        self._leases_checked = now

        for reservation in [
            r for r in self.reservations.values() if r.lease_until <= now
        ]:
            deployment = reservation.deployment
            deployment.counters["lease_expired"] += 1
            event(logging.INFO, "lease_expired", deployment=deployment.name)
            reservation.state = "settled"
            reservation.charge.settled = True
            self.unregister(reservation)

    def snapshot(self) -> dict[str, Any]:
        self.expire_leases(self.clock.now())
        return {
            "process_model": "single process; accounting is not shared between proxies",
            "deployments": {
                name: deployment.snapshot()
                for name, deployment in sorted(self.deployments.items())
            },
        }


def flow_key(body: Mapping[str, object]) -> str:
    """The fairness flow of a request, from what the client actually sent.

    ``prompt_cache_key`` is the only per-conversation identifier the Responses
    API defines. Requests without one share a single first-in-first-out flow.
    The key is hashed, so logs and diagnostics never show it.
    """
    key = body.get("prompt_cache_key")
    if not isinstance(key, str) or not key:
        return ANONYMOUS_FLOW
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def event(level: int, name: str, **fields: object) -> None:
    """Log one structured admission event as a JSON object.

    Callers pass only numbers, names and codes; request contents never reach
    this function.
    """
    if log.isEnabledFor(level):
        log.log(level, "%s", json.dumps({"event": name, **fields}, default=str))
