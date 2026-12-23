"""Queue requests per Azure deployment and admit them when they fit.

One ``AdmissionController`` lives in the proxy process. It owns a
``Deployment`` per route, each with its own budget, bounded queue and timer.
Everything that depends on time reads the injected ``Clock``, so tests can run
the scheduler deterministically. See docs/admission-control.md.
"""

import asyncio
from collections import Counter, deque
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, fields, replace
import hashlib
import heapq
import json
import logging
import math
import time
from typing import TYPE_CHECKING, Any, Literal, Protocol
import uuid

if TYPE_CHECKING or __package__:
    from . import telemetry
    from .foundry_budget import Assumption, Charge, DeploymentBudget, Forecast
    from .foundry_estimate import Estimate, EstimatorSettings, TokenEstimator
    from .foundry_outcomes import Observation, Seen
    from .foundry_ratelimit import RateLimitHeaders, retry_headers
else:
    from foundry_budget import Assumption, Charge, DeploymentBudget, Forecast
    from foundry_estimate import Estimate, EstimatorSettings, TokenEstimator
    from foundry_outcomes import Observation, Seen
    from foundry_ratelimit import RateLimitHeaders, retry_headers
    import telemetry


log = logging.getLogger("foundry.admission")
# The server entry point adds a stderr handler; a library only adds this one.
log.addHandler(logging.NullHandler())

ANONYMOUS_FLOW = "-"

# A waiter may start before the head of the queue if it, together with those
# that did so before, delays the head in at most this share of the ways the
# running requests are likely to settle. Zero would stop all backfill whenever
# the head's start depends on a settlement.
MAXIMUM_DELAY_RISK = 0.10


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
    max_retries: int = 5  # redispatches after the first send; 0: never replay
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
        if unknown := [key for key in values if key not in known]:
            # YAML keys need not be strings, so they may not sort together.
            names = ", ".join(sorted(map(repr, unknown)))
            raise ValueError(f"Unknown foundry_admission settings: {names}")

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
        case "max_retries":
            # Every retry waits at least a second, and the wait limit ends a
            # request long before this many.
            return integer(0, 100)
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
            # An empty list is valid: it turns the short windows off, so only
            # the per-minute limit paces requests.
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


def deployment_overrides(policy: Mapping[str, object]) -> dict[str, Mapping[Any, Any]]:
    """The policy's per-deployment sections, keyed by casefolded name.

    Azure deployment names ignore case, so two spellings of one name are a
    mistake rather than two deployments. A ``deployments`` key without a value
    counts as absent; any other value must be a map of maps.
    """
    sections = policy.get("deployments")
    if sections is None:
        return {}
    if not isinstance(sections, Mapping):
        raise ValueError("foundry_admission.deployments must map deployment names.")

    overrides: dict[str, Mapping[Any, Any]] = {}
    for name, section in sections.items():
        if not isinstance(name, str) or not name:
            raise ValueError(
                f"foundry_admission.deployments: {name!r} is not a deployment name."
            )
        if not isinstance(section, Mapping):
            raise ValueError(f"foundry_admission.deployments.{name} must be a map.")
        if name.casefold() in overrides:
            raise ValueError(
                f"foundry_admission.deployments names {name} more than once; "
                "deployment names ignore case."
            )
        overrides[name.casefold()] = section
    return overrides


def settings_for(
    policy: Mapping[str, object] | None, deployment: str
) -> AdmissionSettings | None:
    """Merge the policy's defaults with one deployment's overrides.

    Returns None when the policy has no ``foundry_admission`` section.
    """
    if policy is None:
        return None
    if not isinstance(policy, Mapping):
        raise ValueError("foundry_admission must be a map of settings.")

    defaults = {key: value for key, value in policy.items() if key != "deployments"}
    specific = deployment_overrides(policy).get(deployment.casefold(), {})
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


# Who counted the usage reported for a stream: Azure; LiteLLM, because the client
# did not ask Azure for it; or LiteLLM, because Azure unexpectedly left it out.
UsageOrigin = Literal["azure", "litellm", "missing"]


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
    # Names this attempt in LiteLLM's callbacks. The call id cannot: a client
    # may choose it, and two live requests may then share it.
    token: str = field(default_factory=lambda: uuid.uuid4().hex)
    # Whether LiteLLM's callbacks for this attempt carry ``token``.
    tagged: bool = False
    # Whether another live reservation has had the same call id.
    call_id_shared: bool = False
    # The 429s and 503s that this request's earlier attempts already handled.
    earlier_errors: tuple[BaseException, ...] = ()
    # Tells who counted a stream's usage, once it has ended; None if unknown.
    usage_origin: Callable[[], UsageOrigin] | None = None
    trace: telemetry.Trace | None = None
    # What this attempt relayed, by kind and never by content, and the one
    # result of the logical request it belongs to (shared by its attempts).
    seen: Seen = Seen.NONE
    observation: Observation | None = None
    # Whether ``seen`` is complete: LiteLLM reports every chunk of this stream to
    # the hook. A native Chat stream reports only its final chunk.
    relay_complete: bool = False
    # Reads what the stream's own wrapper kept about what it relayed, when
    # asked; None if there is no such wrapper.
    progress: Callable[[], Seen] | None = None
    # LiteLLM's marker of each earlier attempt, to tell a late report of it.
    earlier_markers: tuple[object, ...] = ()

    def relayed(self) -> Seen:
        """The kinds of output relayed so far, as far as anything can tell."""
        seen = self.seen
        if self.progress is not None:
            with suppress(Exception):  # Observation never costs a request.
                seen |= self.progress()
        return seen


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


@dataclass(slots=True, eq=False)
class Preparation:
    """A request whose body is being counted, before it can join the queue."""

    deadline: float
    future: "asyncio.Future[Any]"
    # True until a worker takes the body; the request holds a queue slot then.
    waiting: bool = True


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

        self.sampler = telemetry.Sampler()
        self.waiters: list[_Waiter] = []
        self.preparations: list[Preparation] = []
        self._head: _Waiter | None = None
        self._head_at = math.inf
        # Tokens admitted ahead of the current head while it waited.
        self._head_passed = 0.0
        self._timer: asyncio.Task[None] | None = None
        self._timer_at = math.inf

        self.counters: Counter[str] = Counter()
        self.queue_wait = _WaitStats()
        self.hintless_429s = 0

    @property
    def clock(self) -> Clock:
        return self.controller.clock

    # --- Size checks ----------------------------------------------------------

    def check_size(self, estimate: Estimate) -> None:
        """Raise if waiting cannot help, because the request is too large.

        A request whose input alone exceeds the context window or the whole
        TPM can never run. A refusal is final, so it needs a configured limit:
        one learned from Azure's headers may be a temporary reduction.
        """
        context = self.settings.context_tokens
        lower = estimate.input_lower_bound()
        size = (
            f"Estimated input of at least {lower:,} tokens "
            f"(about {estimate.input_tokens:,})"
        )
        if context is not None and lower > context:
            raise self._rejection(
                400,
                "context_length_exceeded",
                f"{size} exceeds the {context:,}-token context limit of "
                f"{self.name}. The proxy does not shorten conversations.",
                estimate,
            )

        tpm = self.budget.configured_tpm
        if tpm is not None and lower > tpm:
            raise self._rejection(
                413,
                "request_exceeds_tpm_budget",
                f"{size} exceeds the whole {tpm:,} TPM budget of {self.name}, so "
                "waiting cannot help under the proxy's admission model. Azure's "
                "own enforcement may differ.",
                estimate,
            )

    def reservation_cost(self, estimate: Estimate) -> int:
        """The tokens to reserve: the estimate, but never more than one minute's.

        A request that only fails to fit with its output reservation or its
        uncertain parts can still run once the window is empty. The limit can
        become known, or rise, while a request waits; its cost follows.
        """
        tpm = self.budget.base_tpm
        return estimate.cost if tpm is None else min(estimate.cost, tpm)

    def admission_cost(self, estimate: Estimate) -> int:
        """Return the cost to reserve, or raise if waiting cannot help."""
        self.check_size(estimate)
        return self.reservation_cost(estimate)

    def _rejection(
        self,
        status: int,
        code: str,
        message: str,
        estimate: Estimate | None,
        *,
        reason: str | None = None,
        counter: str | None = None,
        retry_after_ms: int | None = None,
    ) -> AdmissionRejected:
        """Count, log and build one refusal."""
        self.counters[counter or f"rejected_{code}"] += 1
        diagnostics = self.diagnostics(estimate, reason=reason or code)
        event(
            logging.WARNING, "rejected", deployment=self.name, code=code, **diagnostics
        )
        return AdmissionRejected(
            status=status,
            code=code,
            message=message,
            diagnostics=diagnostics,
            retry_after_ms=retry_after_ms,
        )

    def diagnostics(
        self, estimate: Estimate | None, *, reason: str
    ) -> dict[str, object]:
        now = self.clock.now()
        return {
            **(estimate.describe() if estimate is not None else {}),
            "configured_tpm": self.budget.configured_tpm,
            "effective_tpm": self.budget.effective_tpm(now),
            "effective_rpm": self.budget.effective_rpm(now),
            "context_tokens": self.settings.context_tokens,
            "reason": reason,
        }

    # --- Counting bodies ------------------------------------------------------

    def prepare(self, deadline: float) -> Preparation:
        """Track a body being counted, so that its wait ends at ``deadline``."""
        entry = Preparation(deadline, asyncio.get_running_loop().create_future())
        self.preparations.append(entry)
        self._pump()
        return entry

    def finish_preparation(self, entry: Preparation) -> None:
        if entry in self.preparations:
            self.preparations.remove(entry)

    def occupancy(self) -> int:
        """Requests holding a queue slot: waiting for capacity or for a worker."""
        return len(self.waiters) + sum(p.waiting for p in self.preparations)

    def queue_full(self, estimate: Estimate | None, cost: float) -> AdmissionRejected:
        return self._rejection(
            429,
            "queue_full",
            f"The admission queue for {self.name} is full.",
            estimate,
            retry_after_ms=self._retry_after_ms(cost, self._forecast(self.clock.now())),
        )

    # --- Waiting --------------------------------------------------------------

    async def admit(
        self,
        estimate: Estimate,
        cost: int,
        *,
        flow: str,
        arrival: int,
        deadline: float | None,
        call_id: str | None,
        since: float | None = None,
    ) -> Reservation:
        """Wait until ``cost`` fits, then return the reservation that holds it.

        ``deadline`` None admits the request now or refuses it. ``since`` is
        when the request first asked to start, if earlier: a retried request
        keeps the priority it had earned by waiting.
        """
        now = self.clock.now()
        self.controller.expire_leases(now)
        deadline = now if deadline is None else deadline

        if self.budget.not_before > deadline:
            raise self._rejection(
                429,
                "deployment_cooling_down",
                f"{self.name} is cooling down after an Azure 429.",
                estimate,
                reason="cooldown",
                counter="rejected_cooldown_exceeds_wait",
                retry_after_ms=self._retry_after_ms(cost, self._forecast(now)),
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
        self._pump(now)

        if not waiter.future.done():
            if self.occupancy() > self.settings.max_queue:
                self._remove(waiter)
                if telemetry.writer.enabled():
                    self.sampler.sample(self)
                raise self.queue_full(estimate, cost)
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
            reservation = await waiter.future
        except BaseException as error:
            self._abandon(waiter, cancelled=isinstance(error, asyncio.CancelledError))
            raise

        # The event loop may have been busy between the grant and this moment.
        resumed = self.clock.now()
        if waiter.queued and resumed > deadline:
            self.release_unsent(reservation)
            raise self._timeout(estimate, "queue", self._forecast(resumed), cost)
        return reservation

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

    def _timeout(
        self, estimate: Estimate | None, reason: str, forecast: Forecast, cost: float
    ) -> AdmissionRejected:
        """The refusal of a request whose wait has ended."""
        return self._rejection(
            429,
            "queue_timeout",
            f"{self.name} had no capacity for this request within "
            f"{self.settings.max_wait_seconds:g} seconds.",
            estimate,
            reason=reason,
            counter="expired_in_queue",
            retry_after_ms=self._retry_after_ms(cost, forecast),
        )

    def _retry_after_ms(self, cost: float, forecast: Forecast) -> int:
        """How long a refused client should wait before trying again.

        At least until the request alone would fit, whatever holds it back:
        tokens, requests, a cooldown or Azure's reset. With requests queued
        ahead, also until those could have been served, but not beyond the last
        of their deadlines, because by then every one of them has left.
        """
        now = forecast.now
        at = forecast.next_fit(cost)
        if not math.isfinite(at):
            at = now + self.settings.max_wait_seconds

        ahead = [w for w in self.waiters if w.deadline > now]
        if ahead:
            tokens = cost + sum(w.cost for w in ahead)
            served = self._drained(tokens, len(ahead) + 1, forecast)
            at = max(at, min(served, max(w.deadline for w in ahead)))
        return max(1000, math.ceil((at - now) * 1000))

    def _drained(self, tokens: float, requests: int, forecast: Forecast) -> float:
        """When the deployment could have admitted this much work, at best."""
        now = forecast.now
        tpm, rpm = self.budget.effective_tpm(now), self.budget.effective_rpm(now)
        token_minutes = 0 if not tpm else max(0, math.ceil(tokens / tpm) - 1)
        request_minutes = 0 if not rpm else max(0, math.ceil(requests / rpm) - 1)

        # Full windows follow one another; the first starts once it is free.
        first = forecast.next_fit(tpm if tpm and token_minutes else tokens)
        return first + max(token_minutes, request_minutes) * self.budget.minute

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

    def _forecast(self, now: float) -> Forecast:
        likely = self.controller.estimator.likely_output(
            self.name, self.settings.estimator()
        )
        return self.budget.forecast(now, likely)

    def _pump(self, now: float | None = None) -> None:
        """Admit every waiter that may start now, then arm the timer.

        Waiters whose wait is already over leave first: the timer, or the event
        loop, may be late, and they must not be sent. A request whose wait ends
        at this very moment still starts if it fits. When one of those leaves
        instead, the others are considered again, because it may have been the
        head that held them back.

        The whole pass runs without yielding, on one forecast of the budget.
        """
        now = self.clock.now() if now is None else now
        self.budget.prune(now)
        self._expire_preparations(now)

        # A waiter whose task was cancelled has a cancelled future.
        for stale in [w for w in self.waiters if w.future.done()]:
            self._remove(stale)

        forecast = None
        if self.waiters:
            forecast = self._forecast(now)
            expired = self._take([w for w in self.waiters if w.deadline < now])
            while True:
                self._grant_ready(forecast)
                due = self._take([w for w in self.waiters if w.deadline <= now])
                if not due:
                    break
                expired += due
            for waiter in expired:
                self._refuse_expired(waiter, forecast)

        self._arm_timer(now, forecast)
        if telemetry.writer.enabled():
            self.sampler.sample(self)

    def _take(self, waiters: list[_Waiter]) -> list[_Waiter]:
        for waiter in waiters:
            self._remove(waiter)
        return waiters

    def _grant_ready(self, forecast: Forecast) -> None:
        """Grant the head while it fits, and backfill around it when it does not."""
        line = _Line(self.waiters, forecast.flows, self._aging_rate(forecast.now))

        while (head := self._head or line.next()) is not None:
            if forecast.blocker(head.cost) is not None:
                if self._head is not head:
                    self._head = head
                    self._head_passed = 0.0
                self._head_at = forecast.next_fit(head.cost)
                self._backfill(head, line, forecast)
                return
            self._grant(head, forecast)

    def _aging_rate(self, now: float) -> float | None:
        """Tokens of priority a waiter earns per second: a second of the TPM.

        None without a TPM limit: cost and usage cannot then be weighed
        against time, and the queue is first come, first served.
        """
        tpm = self.budget.effective_tpm(now)
        return None if tpm is None else tpm / 60

    def _backfill(self, head: _Waiter, line: "_Line", forecast: Forecast) -> None:
        """Start the waiters that can go now without delaying the head.

        One walk over the line is enough. Grants only use capacity up, so a
        waiter refused once in this pass would be refused again.
        """
        others = [w.cost for w in self.waiters if w is not head]
        # Fitting is monotone in cost: if the cheapest cannot start, none can.
        if not others or forecast.blocker(min(others)) is not None:
            return

        protected = self._protection(head, forecast)
        while (waiter := line.next()) is not None:
            if waiter is head or forecast.blocker(waiter.cost) is not None:
                continue
            if protected is None or protected(waiter.cost):
                self._grant(waiter, forecast)
                self._head_passed += waiter.cost

    def _protection(
        self, head: _Waiter, forecast: Forecast
    ) -> Callable[[float], bool] | None:
        """A test whether another cost may start now without delaying ``head``.

        Running requests settle at an unknown moment with an unknown output.
        Usage only falls until the next grant, so the head starts by a given
        time exactly if it fits at that time. Two starts are therefore
        guaranteed, with every window counted: the one if the running requests
        produce their likely output, and the one if they use their whole
        reservation.

        They may also produce less, and the head then starts sooner, as early
        as the moment it would fit if they produced nothing. That whole range
        is covered by ``Forecast.delay_risk``, for a start at that moment and
        for one by the head's deadline, after which it would be refused.

        None means that the head needs no protection: it cannot start before
        its deadline even at best, so holding capacity for it would waste it.
        """
        soonest = forecast.next_fit(head.cost, assume="least")
        if soonest > head.deadline:
            return None

        starts: list[tuple[float, Assumption]] = [
            (head.deadline, "least"),
            (forecast.next_fit(head.cost, assume="likely"), "likely"),
            (self._head_at, "reserved"),
        ]
        starts = [(at, assume) for at, assume in starts if at <= head.deadline]

        def harmless(cost: float) -> bool:
            return all(
                forecast.blocker(head.cost, at, assume=assume, beside=cost) is None
                for at, assume in starts
            ) and all(
                forecast.delay_risk(head.cost, at, cost, self._head_passed)
                <= MAXIMUM_DELAY_RISK
                for at in (soonest, head.deadline)
            )

        return harmless

    def _grant(self, waiter: _Waiter, forecast: Forecast) -> None:
        now = forecast.now
        self._remove(waiter)

        # Azure counts the input on arrival and the output as it is generated.
        # The input part is the best estimate, without the safety margin: the
        # margin is this proxy's caution, and taking it as counted by Azure
        # would hide that much of other clients' usage.
        input_part = min(waiter.cost, waiter.estimate.input_tokens)
        charge = self.budget.charge(
            waiter.cost, now, waiter.flow, input_tokens=input_part
        )
        forecast.add(charge)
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

    def _refuse_expired(self, waiter: _Waiter, forecast: Forecast) -> None:
        reason = forecast.blocker(waiter.cost) or "queue"
        if reason == "tpm" and self.budget.tpm_reduction is not None:
            reason = "tpm_temporarily_reduced"
        waiter.future.set_exception(
            self._timeout(waiter.estimate, reason, forecast, waiter.cost)
        )

    def _expire_preparations(self, now: float) -> None:
        """Refuse the requests whose body was not counted in time."""
        for entry in [p for p in self.preparations if p.deadline <= now]:
            self.preparations.remove(entry)
            if not entry.future.done():
                rejected = self._timeout(None, "token_count", self._forecast(now), 0)
                entry.future.set_exception(rejected)

    def _arm_timer(self, now: float, forecast: Forecast | None) -> None:
        """Sleep until the next deadline or the next time a waiter may fit.

        A single task per deployment does this, so waiting never polls.
        """
        times = [w.deadline for w in self.waiters]
        times += [p.deadline for p in self.preparations]

        head = self._head
        if forecast is not None and head is not None:
            times.append(self._head_at)
            # Fitting is monotone in cost, so no other waiter can start before
            # the cheapest one; one calculation covers them all. It starts when
            # it fits, or, if it was held back to protect the head, once both
            # would fit whatever the running requests are likely to produce.
            others = [w.cost for w in self.waiters if w is not head]
            if others:
                cheapest = min(others)
                both = head.cost + cheapest
                times.append(forecast.next_fit(cheapest))
                times.append(forecast.next_fit(both, assume="likely", requests=2))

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
        headers: RateLimitHeaders | None = None,
    ) -> None:
        """Replace the reservation with the reported usage.

        ``from_azure`` is false when LiteLLM counted the tokens itself; the
        charge still follows that count, but the estimator does not learn.
        ``headers`` are those of the same response, if not yet observed.
        """
        if reservation.state == "settled":
            return
        now = self.clock.now()

        # Azure counts the input when the request arrives and the output as it
        # is generated, so the output leaves the window a minute after the
        # response, not after the admission.
        reservation.charge.tokens = input_tokens
        reservation.charge.reported = from_azure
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
        if reservation.trace:
            reservation.trace.finish(
                "success",
                "azure" if from_azure else "litellm",
                actual_input=input_tokens,
                actual_output=output_tokens,
                reasoning_tokens=reasoning_tokens,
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
        self._finish(reservation, headers)

    def settle_rejected(
        self, reservation: Reservation, headers: RateLimitHeaders | None = None
    ) -> None:
        """Azure refused the request: its tokens return, its request slot does not."""
        if reservation.state == "settled":
            return
        reservation.charge.tokens = 0
        reservation.charge.reported = True
        self._finish(reservation, headers)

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
        if reservation.state == "settled":
            return
        charge = reservation.charge
        if not azure_may_be_working:
            charge.tokens = min(charge.tokens, reservation.estimate.input_reserved)
        self.counters["settled_failed"] += 1
        self._finish(reservation)

    def settle_without_usage(
        self, reservation: Reservation, headers: RateLimitHeaders | None = None
    ) -> None:
        """No usage will arrive: a stream failed, or a response did not report it.

        The charge stays as reserved, which is the conservative assumption.
        """
        if reservation.state == "settled":
            return
        if reservation.trace:
            reservation.trace.finish("missing_usage")
        self.counters["settled_without_usage"] += 1
        self._finish(reservation, headers)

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
        if reservation.trace:
            reservation.trace.finish("interrupted")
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
        if reservation.state == "settled":
            return
        self.budget.remove(reservation.charge)
        self._finish(reservation)

    def _finish(
        self, reservation: Reservation, headers: RateLimitHeaders | None = None
    ) -> None:
        """End a reservation and wake the queue, once.

        The response's headers are applied in between. They are compared with
        what Azure counted, so they need the settled charge; and what they
        reveal must be known before the freed capacity is given away.
        """
        reservation.state = "settled"
        reservation.charge.settled = True
        self.controller.unregister(reservation)
        if headers is not None:
            self._apply(headers, reservation)
        self._pump()

    # --- Azure feedback -------------------------------------------------------

    def observe(self, headers: RateLimitHeaders, reservation: Reservation) -> None:
        """Apply the headers of a response that is still running."""
        self._apply(headers, reservation)
        self._pump()

    def _apply(self, headers: RateLimitHeaders, reservation: Reservation) -> None:
        now = self.clock.now()
        charge = reservation.charge
        base_tpm = self.budget.base_tpm
        result = self.budget.observe(headers, charge.seq, now, sent_at=charge.time)

        if self.budget.base_tpm != base_tpm:
            for waiter in self.waiters:
                waiter.cost = self.reservation_cost(waiter.estimate)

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
                "counting": len(self.preparations),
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
    """Serve the flow that would have used least, allowing for waiting.

    The key is the flow's usage in the last minute plus the request's cost,
    as in weighted fair queueing, less ``rate`` tokens for every second the
    request has waited. Every waiter ages at the same rate, so this orders
    waiters as ``usage + cost + rate * since`` would: a virtual start tag. With
    ``rate`` at a minute's share of the TPM and both terms at most one TPM, a
    request that arrives more than about two minutes after another ranks behind
    it. Without aging, a large request could wait forever behind a steady
    stream of small ones whose usage keeps leaving the window. Aging bounds
    which later arrivals can overtake a request, not how long it waits: that
    also depends on the work already queued ahead. Ties go to the oldest.
    """
    if rate is None:
        return waiter.since, waiter.arrival
    key = usage.get(waiter.flow, 0.0) + waiter.cost + rate * waiter.since
    return key, waiter.arrival


class _Line:
    """The waiters in the order the scheduler considers them.

    Flows compete by ``_fairness``, but within a flow requests keep their order
    of arrival, whatever they cost: only a flow's oldest waiter competes, and
    the next one takes its place. ``usage`` grows as the pass grants requests,
    which can only move a flow back, so a key is checked again when it is drawn.
    """

    def __init__(
        self, waiters: Iterable[_Waiter], usage: Mapping[str, float], rate: float | None
    ) -> None:
        self._usage = usage
        self._rate = rate
        self._flows: dict[str, deque[_Waiter]] = {}
        for waiter in sorted(waiters, key=lambda w: (w.since, w.arrival)):
            self._flows.setdefault(waiter.flow, deque()).append(waiter)

        self._heap = [
            (_fairness(queue[0], usage, rate), flow)
            for flow, queue in self._flows.items()
        ]
        heapq.heapify(self._heap)

    def next(self) -> _Waiter | None:
        """Draw the next waiter that has not been granted already."""
        while self._heap:
            key, flow = self._heap[0]
            queue = self._flows[flow]
            current = _fairness(queue[0], self._usage, self._rate)
            if current > key:
                heapq.heapreplace(self._heap, (current, flow))
                continue

            waiter = queue.popleft()
            if queue:
                key = _fairness(queue[0], self._usage, self._rate)
                heapq.heapreplace(self._heap, (key, flow))
            else:
                heapq.heappop(self._heap)
            if not waiter.future.done():
                return waiter
        return None


# --- The process-wide controller ----------------------------------------------


@dataclass(slots=True)
class AdmissionController:
    """All deployments and active reservations of this proxy process."""

    clock: Clock = field(default_factory=SystemClock)
    estimator: TokenEstimator = field(default_factory=TokenEstimator)
    deployments: dict[str, Deployment] = field(default_factory=dict)
    # By token, which is unique to one attempt.
    reservations: dict[str, Reservation] = field(default_factory=dict)
    by_call_id: dict[str, Reservation] = field(default_factory=dict)
    # Requests no deployment owns, such as a refused list of models.
    counters: Counter[str] = field(default_factory=Counter)
    # Told of each reservation whose lease ends without a report, before it ends.
    on_expire: Callable[[Reservation], None] | None = None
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

    def count(self, name: str) -> None:
        """Add one to a counter of requests that belong to no deployment."""
        self.counters[name] += 1

    def next_arrival(self) -> int:
        self._arrivals += 1
        return self._arrivals

    def register(self, reservation: Reservation) -> None:
        self.reservations[reservation.token] = reservation
        if not reservation.call_id:
            return
        holder = self.by_call_id.setdefault(reservation.call_id, reservation)
        if holder is not reservation:
            # The id no longer tells the two apart, for as long as either lives.
            holder.call_id_shared = reservation.call_id_shared = True
            reservation.deployment.count("shared_call_ids")

    def unregister(self, reservation: Reservation) -> None:
        self.reservations.pop(reservation.token, None)
        call_id = reservation.call_id
        if call_id and self.by_call_id.get(call_id) is reservation:
            del self.by_call_id[call_id]

    def find(self, token: object, call_id: object) -> Reservation | None:
        """The live reservation a LiteLLM callback belongs to, if certain.

        A callback that carries a token belongs to that attempt and to no
        other. The call id is only used for an attempt that could not be
        tagged, and only while no other live request has used the same id.
        """
        if isinstance(token, str):
            return self.reservations.get(token)
        if not isinstance(call_id, str):
            return None
        reservation = self.by_call_id.get(call_id)
        if reservation is None or reservation.tagged or reservation.call_id_shared:
            return None
        return reservation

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
            if self.on_expire is not None:
                with suppress(Exception):  # Nothing may stop a lease from ending.
                    self.on_expire(reservation)
            if reservation.trace:
                reservation.trace.finish("expired")
            deployment.count("lease_expired")
            event(logging.INFO, "lease_expired", deployment=deployment.name)
            reservation.state = "settled"
            reservation.charge.settled = True
            self.unregister(reservation)

    def snapshot(self) -> dict[str, Any]:
        self.expire_leases(self.clock.now())
        return {
            "process_model": "single process; accounting is not shared between proxies",
            "counters": dict(sorted(self.counters.items())),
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
