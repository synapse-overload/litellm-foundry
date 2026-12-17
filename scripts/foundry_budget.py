"""Sliding-window TPM and RPM accounting for one Azure deployment.

The budget never reads a clock: every method takes the time it should use, so
the scheduler and the tests decide what "now" is. See docs/admission-control.md
for the model and its limits.
"""

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from functools import partial
import math
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING or __package__:
    from .foundry_ratelimit import RateLimitHeaders
else:
    from foundry_ratelimit import RateLimitHeaders


# Azure's TPM and RPM limits are per minute. A sliding window of this length
# that stays within a limit also stays within it in every fixed minute.
WINDOW_SECONDS = 60.0

# A charge is recorded when the proxy admits a request, a little before Azure
# receives it. Keeping charges slightly longer than a minute stops the proxy
# from reusing capacity that Azure still counts, at a cost of about 1/61 of the
# throughput when a deployment is saturated.
EXPIRY_GUARD_SECONDS = 1.0

# The 1- and 10-second request windows get the same kind of guard, scaled down:
# 5% of the minute's guard (50 ms by default). Without one, requests admitted
# exactly a window apart can reach Azure closer together than that, because
# the time between admission and arrival varies. At a saturated RPM limit the
# guard costs up to about 5% of the requests the 1-second window allows.
SHORT_WINDOW_GUARD_FRACTION = 0.05

# Charges stay in the log this much longer than any window, so that headers
# describing an earlier moment, from a slow response, can still be compared
# with what this proxy had sent by then.
HISTORY_SECONDS = 120.0

# Float slack when a computed admission time is checked against the window.
# Charges are whole tokens, but decaying external usage is not.
SETTLE_SECONDS = 0.001

# What the window checks are called when they refuse a request.
LOCAL = "local"
AZURE = "azure"


@dataclass(slots=True, eq=False)
class Charge:
    """Capacity taken from the budget at one instant.

    ``tokens`` can shrink when a request settles below its reservation.
    ``input`` is the part of a reservation Azure counts as soon as the request
    arrives; the rest is reserved output, which Azure counts only as it is
    generated. ``settled`` turns true once the request has ended, and
    ``reported`` once ``tokens`` holds the usage that was reported for it
    rather than a conservative assumption. ``eq=False`` keeps identity
    semantics, so a charge can be removed from the log even when another one
    has the same values.
    """

    seq: int
    time: float
    tokens: float
    request: bool
    flow: str
    input: float | None = None
    settled: bool = False
    reported: bool = False

    def seen_by_azure(self) -> float:
        """Tokens of this charge that Azure has certainly counted.

        With reported usage, that usage. Otherwise, whether the request is
        still running or ended without usage (a timeout, a disconnect), only
        the input is certain; the rest of the reservation is this proxy's own
        caution and must not hide other clients' usage.
        """
        if self.reported or self.input is None:
            return self.tokens
        return min(self.tokens, self.input)


@dataclass(frozen=True, slots=True)
class ExternalUsage:
    """Usage Azure counted that this proxy did not charge itself.

    It is the gap between Azure's reported limit and remaining value and the
    charges Azure had seen from this proxy: traffic from other clients, or an
    estimator that undercounts. It is held until Azure's reset time if Azure
    gave one, and otherwise for one window. Steady traffic from another client
    keeps the window as full as it was, so the gap does not shrink on its own;
    a newer response replaces it, and without one it is dropped after a
    minute, so that the proxy sends a request and learns again.
    """

    amount: float
    observed_at: float
    until: float

    def at(self, time: float) -> float:
        return self.amount if time < self.until and self.amount > 0 else 0.0

    def first_time_at_most(self, allowance: float, after: float) -> float:
        """The earliest time from ``after`` at which this usage is <= ``allowance``."""
        return after if self.at(after) <= allowance else max(after, self.until)


@dataclass(frozen=True, slots=True)
class Usage:
    """Charged tokens and requests in every window at one instant.

    ``requests`` follows the order of ``DeploymentBudget.widths``: the minute
    window first, then each short window.
    """

    at: float
    tokens: float
    requests: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Reduction:
    """A limit Azure reported below the configured one, held until ``until``."""

    limit: int
    since: float
    until: float


@dataclass(frozen=True, slots=True)
class Observation:
    """What one set of headers changed, for logs and counters."""

    stale: bool = False
    external_tokens: float | None = None
    reduction_started: bool = False
    reduction_cleared: bool = False


@dataclass(frozen=True, slots=True)
class RequestWindow:
    """One request window: its nominal width, the width counted, its limit."""

    nominal: float
    counted: float
    limit: int


class DeploymentBudget:
    """Configured limits, temporary reductions, and the log of recent charges.

    Two limits are kept apart. The *effective* limit is what this proxy may
    use: the configured value (Azure's deployment limit, or a lower local cap),
    lowered while Azure reports a temporary reduction. *Azure's* limit is what
    the deployment allows all of its clients together. This proxy's own usage
    is checked against the first; its usage plus everyone else's, as Azure's
    remaining-capacity headers reveal it, is checked against the second.
    """

    def __init__(
        self,
        *,
        tpm: int | None,
        rpm: int | None,
        rpm_intervals: tuple[float, ...] = (1.0, 10.0),
        reduction_hold: float = 120.0,
        expiry_guard: float | None = None,
    ) -> None:
        guard = EXPIRY_GUARD_SECONDS if expiry_guard is None else expiry_guard
        # The accounting window for TPM and per-minute RPM.
        self.minute = WINDOW_SECONDS + guard
        self.short_guard = guard * SHORT_WINDOW_GUARD_FRACTION
        self.configured_tpm = tpm
        self.configured_rpm = rpm
        self.rpm_intervals = tuple(sorted(w for w in rpm_intervals if w < 60))
        self.reduction_hold = reduction_hold

        # Ordered by both sequence number and time, because charges are only
        # ever appended with the current time.
        self.charges: deque[Charge] = deque()
        self._next_seq = 1

        self.external_tokens: ExternalUsage | None = None
        self.external_requests: ExternalUsage | None = None
        self.tpm_reduction: Reduction | None = None
        self.rpm_reduction: Reduction | None = None
        # The limits in Azure's newest applied headers, if it sent them.
        self.reported_tpm: int | None = None
        self.reported_rpm: int | None = None
        # The highest TPM Azure has reported: its allocation, as opposed to a
        # temporary reduction, when nothing is configured.
        self.peak_reported_tpm: int | None = None
        self.latest_observed_seq = 0
        self.last_headers: RateLimitHeaders | None = None
        self.last_observed_at: float | None = None

        self.not_before = -math.inf

    # --- Limits ---------------------------------------------------------------

    def effective_tpm(self, at: float) -> int | None:
        return _effective(self.configured_tpm, self.tpm_reduction, at)

    def effective_rpm(self, at: float) -> int | None:
        return _effective(self.configured_rpm, self.rpm_reduction, at)

    def azure_tpm(self, at: float) -> int | None:
        return _azure_limit(self.effective_tpm(at), self.reported_tpm)

    def azure_rpm(self, at: float) -> int | None:
        return _azure_limit(self.effective_rpm(at), self.reported_rpm)

    def _pacing_rpm(self, at: float) -> int | None:
        """The RPM the request windows pace to.

        Without a configured RPM, Azure's reported one still paces bursts.
        """
        effective = self.effective_rpm(at)
        return self.reported_rpm if effective is None else effective

    @property
    def widths(self) -> tuple[float, ...]:
        """Counted request window widths: the minute first, then short ones."""
        return (self.minute, *(w + self.short_guard for w in self.rpm_intervals))

    def request_windows(self, at: float) -> list[RequestWindow]:
        """Every request window in the order of ``widths``.

        Azure evaluates RPM over 1 or 10 seconds, so a burst that fits the
        minute can still be refused; the shorter windows pace it.
        """
        rpm = self._pacing_rpm(at)
        if rpm is None:
            return []
        windows = [RequestWindow(WINDOW_SECONDS, self.minute, rpm)]
        for nominal in self.rpm_intervals:
            limit = max(1, math.floor(rpm * nominal / WINDOW_SECONDS))
            windows.append(RequestWindow(nominal, nominal + self.short_guard, limit))
        return windows

    def request_limits(self, at: float) -> list[tuple[float, int]]:
        """(nominal window seconds, request limit) pairs, the minute first."""
        return [(w.nominal, w.limit) for w in self.request_windows(at)]

    # --- Reading the log ------------------------------------------------------

    def prune(self, now: float) -> None:
        """Forget charges that no window or pending observation can need."""
        horizon = self.minute + HISTORY_SECONDS
        while self.charges and now - self.charges[0].time >= horizon:
            self.charges.popleft()

    def _recent(self, at: float, width: float | None = None) -> Iterator[Charge]:
        """Charges younger than ``width`` at ``at``, newest first; a minute by default.

        Every window uses the same test, ``at - time < width``, so a charge
        leaves all of them at exactly the same instant.
        """
        width = self.minute if width is None else width
        for charge in reversed(self.charges):
            if at - charge.time >= width:
                return
            yield charge

    def tokens_used(self, at: float) -> float:
        return sum(charge.tokens for charge in self._recent(at))

    def requests_used(self, at: float, width: float) -> int:
        return sum(1 for charge in self._recent(at, width) if charge.request)

    def flow_tokens(self, at: float) -> dict[str, float]:
        """Tokens each fairness flow used in the current window."""
        usage: dict[str, float] = {}
        for charge in self._recent(at):
            usage[charge.flow] = usage.get(charge.flow, 0.0) + charge.tokens
        return usage

    def external_at(self, at: float) -> tuple[float, float]:
        """External (tokens, requests) still counted by Azure at ``at``."""
        tokens = self.external_tokens.at(at) if self.external_tokens else 0.0
        requests = self.external_requests.at(at) if self.external_requests else 0.0
        return tokens, requests

    # --- Admission ------------------------------------------------------------

    def usage(self, at: float) -> Usage:
        """Tokens and request counts in every window at ``at``, in one pass."""
        widths = self.widths
        requests = [0] * len(widths)
        tokens = 0.0

        for charge in self._recent(at):
            age = at - charge.time
            tokens += charge.tokens
            if charge.request:
                for index, width in enumerate(widths):
                    if age < width:
                        requests[index] += 1

        return Usage(at, tokens, tuple(requests))

    def blocker(
        self,
        cost: float,
        at: float,
        extra: Charge | None = None,
        usage: Usage | None = None,
    ) -> str | None:
        """Name the first constraint that refuses ``cost`` at ``at``, or None.

        ``extra`` is a hypothetical charge, used to ask whether admitting
        another request now would delay a waiting one. ``usage`` may be passed
        when the caller already measured the windows at ``at``.
        """
        if at < self.not_before:
            return "cooldown"
        if usage is None or usage.at != at:
            usage = self.usage(at)

        def counts_extra(width: float) -> bool:
            return extra is not None and at - extra.time < width

        external_tokens, external_requests = self.external_at(at)

        used = usage.tokens
        if extra is not None and counts_extra(self.minute):
            used += extra.tokens
        if not _within(self.effective_tpm(at), used + cost):
            return "tpm"
        if not _within(self.azure_tpm(at), used + external_tokens + cost):
            return "azure-tpm"

        for index, window in enumerate(self.request_windows(at)):
            used_requests = usage.requests[index]
            if extra is not None and extra.request and counts_extra(window.counted):
                used_requests += 1
            if used_requests + 1 > window.limit:
                return f"rpm-{window.nominal:g}s"

        if not _within(self.azure_rpm(at), usage.requests[0] + external_requests + 1):
            return "azure-rpm"

        return None

    def next_fit_time(self, cost: float, now: float) -> float:
        """The earliest time ``cost`` fits if nothing else changes; inf if never.

        Each constraint, once satisfied, stays satisfied while no new charge is
        added: charges only leave the windows, external usage only expires, and
        a temporary reduction only expires. So the earliest time all of them
        hold is the latest of the times each one starts to hold, and each of
        those comes from one pass over the charges.
        """
        if self.blocker(cost, now) is None:
            return now

        times = [now, self.not_before]
        tokens = self._expiries(now, self.minute, requests_only=False)
        minute_requests = self._expiries(now, self.minute, requests_only=True)

        # This proxy's tokens against its effective limit.
        times.append(
            self._earliest(
                now,
                self.configured_tpm,
                self.tpm_reduction,
                partial(_allowance_fit, now, tokens, cost, None),
            )
        )
        # Everyone's tokens against Azure's limit.
        times.append(
            self._earliest(
                now,
                self.configured_tpm,
                self.tpm_reduction,
                partial(_allowance_fit, now, tokens, cost, self.external_tokens),
                lift=partial(_azure_limit, reported=self.reported_tpm),
            )
        )
        # This proxy's requests in each window, paced to its RPM.
        for index, width in enumerate(self.widths):
            nominal = WINDOW_SECONDS if index == 0 else self.rpm_intervals[index - 1]
            expiries = self._expiries(now, width, requests_only=True)
            times.append(
                self._earliest(
                    now,
                    self.configured_rpm,
                    self.rpm_reduction,
                    partial(_allowance_fit, now, expiries, 1, None),
                    lift=partial(self._window_limit_at, nominal),
                )
            )
        # Everyone's requests in the minute against Azure's limit.
        times.append(
            self._earliest(
                now,
                self.configured_rpm,
                self.rpm_reduction,
                partial(
                    _allowance_fit, now, minute_requests, 1, self.external_requests
                ),
                lift=partial(_azure_limit, reported=self.reported_rpm),
            )
        )
        result = max(times)

        # Guard against float rounding at the crossing, so that the scheduler
        # never wakes to find the request still refused at the time promised.
        for _ in range(3):
            if not math.isfinite(result) or self.blocker(cost, result) is None:
                return result
            result += SETTLE_SECONDS
        return result

    @contextmanager
    def optimistic(self, output: float = 0.0) -> Iterator[None]:
        """Count each running request at its input plus ``output``, while inside.

        Running requests usually settle well below their reservation, whose
        output part is a high percentile. With ``output`` zero this is the
        best case for anyone waiting; with a typical output, the likely case.
        No charge grows, and every charge is restored on leaving.
        """
        trimmed = [
            (charge, charge.tokens)
            for charge in self.charges
            if not charge.settled and charge.input is not None
        ]
        for charge, tokens in trimmed:
            charge.tokens = min(tokens, (charge.input or 0.0) + output)
        try:
            yield
        finally:
            for charge, tokens in trimmed:
                charge.tokens = tokens

    def earliest_possible_fit(
        self, cost: float, now: float, output: float = 0.0
    ) -> float:
        """The earliest time ``cost`` fits if running requests add ``output``.

        With no output this is the best case: a request that cannot fit by
        some time even then certainly cannot.
        """
        with self.optimistic(output):
            return self.next_fit_time(cost, now)

    def optimistic_usage(self, at: float, output: float = 0.0) -> Usage:
        """The windows at ``at`` with running requests adding ``output``."""
        with self.optimistic(output):
            return self.usage(at)

    def _window_limit_at(self, nominal: float, effective: int | None) -> int | None:
        """A request window's limit for an effective RPM, as ``request_windows``."""
        return _window_limit(
            self.reported_rpm if effective is None else effective, nominal
        )

    def _expiries(
        self, now: float, width: float, *, requests_only: bool
    ) -> list[tuple[float, float]]:
        """(time, amount) at which each charge leaves a ``width`` window, in order."""
        return [
            (charge.time + width, 1.0 if requests_only else charge.tokens)
            for charge in self._oldest_first(now, width)
            if charge.request or not requests_only
        ]

    def _oldest_first(self, now: float, width: float) -> list[Charge]:
        return list(reversed(list(self._recent(now, width))))

    def _earliest(
        self,
        now: float,
        configured: int | None,
        reduction: Reduction | None,
        solve: Callable[[int], float],
        lift: Callable[[int | None], int | None] = lambda effective: effective,
    ) -> float:
        """Apply ``solve`` to the limit in force, which can rise once.

        A temporary reduction lowers the effective limit until it expires;
        after that the configured limit applies again. ``lift`` turns the
        effective limit into the one the constraint uses; None means no limit.
        """

        def solved(effective: int | None) -> float:
            limit = lift(effective)
            return now if limit is None else solve(limit)

        if reduction is not None and now < reduction.until:
            during = solved(_effective(configured, reduction, now))
            if during < reduction.until:
                return during
            return max(reduction.until, solved(configured))

        return solved(configured)

    # --- Changing the log -----------------------------------------------------

    def charge(
        self,
        tokens: float,
        now: float,
        flow: str,
        *,
        request: bool = True,
        input_tokens: float | None = None,
    ) -> Charge:
        """Record capacity taken at ``now``.

        ``input_tokens`` is the part Azure counts on arrival; None means all.
        """
        entry = Charge(
            self._next_seq, now, max(0.0, tokens), request, flow, input_tokens
        )
        self._next_seq += 1
        self.charges.append(entry)
        return entry

    def remove(self, charge: Charge) -> None:
        """Refund a charge completely, as if the request had never been admitted."""
        # ValueError: the charge has already left the window.
        with suppress(ValueError):
            self.charges.remove(charge)

    def cooldown(self, until: float) -> None:
        """Refuse every request until ``until``; a later cooldown wins."""
        self.not_before = max(self.not_before, until)

    def observe(
        self,
        headers: RateLimitHeaders,
        seq: int,
        now: float,
        sent_at: float | None = None,
    ) -> Observation:
        """Apply Azure's headers from the response to the request charged as ``seq``.

        The headers describe Azure's counter when it received that request, at
        about ``sent_at`` (its admission), which can be well before ``now``
        for a response that took long. They are compared with what this proxy
        had sent by then, and the usage they reveal is dated from then.

        An observation older than the newest one applied is ignored, so a slow
        response cannot undo what a newer one reported.
        """
        sent_at = now if sent_at is None else min(sent_at, now)
        if not headers.any_budget():
            return Observation()
        if seq < self.latest_observed_seq:
            return Observation(stale=True)

        self.latest_observed_seq = seq
        self.last_headers = headers
        self.last_observed_at = now
        if headers.limit_tokens is not None:
            self.reported_tpm = headers.limit_tokens
            self.peak_reported_tpm = max(
                self.peak_reported_tpm or 0, headers.limit_tokens
            )
        if headers.limit_requests is not None:
            self.reported_rpm = headers.limit_requests

        started, cleared = self._apply_limits(headers, now)

        seen_tokens, seen_requests = self._seen_by_azure(seq, sent_at)
        if headers.remaining_tokens is not None:
            limit = self.azure_tpm(now)
            if limit is not None:
                gap = limit - seen_tokens - headers.remaining_tokens
                self.external_tokens = _external(gap, sent_at, headers.reset_tokens)

        if headers.remaining_requests is not None:
            limit = self.azure_rpm(now)
            if limit is not None:
                gap = limit - seen_requests - headers.remaining_requests
                self.external_requests = _external(gap, sent_at, headers.reset_requests)

        return Observation(
            external_tokens=self.external_tokens.amount
            if self.external_tokens
            else None,
            reduction_started=started,
            reduction_cleared=cleared,
        )

    def _seen_by_azure(self, seq: int, sent_at: float) -> tuple[float, int]:
        """Tokens and requests of this proxy that Azure had counted at ``seq``.

        Azure answered the request charged as ``seq`` after receiving it and
        everything admitted before it, but not what was admitted afterwards.
        Of a request still in flight it has counted only the input. Its own
        window then covered the minute before ``sent_at``.
        """
        tokens, requests = 0.0, 0
        for charge in self._recent(sent_at, WINDOW_SECONDS):
            if charge.seq <= seq:
                tokens += charge.seen_by_azure()
                requests += charge.request
        return tokens, requests

    def _apply_limits(self, headers: RateLimitHeaders, now: float) -> tuple[bool, bool]:
        """Record or clear temporary reductions; returns (started, cleared).

        Only a limit below a configured one is a reduction. Without a
        configured limit, Azure's reported one is used directly instead.
        """
        started = cleared = False
        for attribute, configured, reported in (
            ("tpm_reduction", self.configured_tpm, headers.limit_tokens),
            ("rpm_reduction", self.configured_rpm, headers.limit_requests),
        ):
            if reported is None or configured is None:
                continue
            previous: Reduction | None = getattr(self, attribute)
            active = previous is not None and now < previous.until

            if reported < configured:
                since = previous.since if active and previous else now
                reduction = Reduction(reported, since, now + self.reduction_hold)
                setattr(self, attribute, reduction)
                started = started or not active
            elif previous is not None:
                setattr(self, attribute, None)
                cleared = cleared or active
        return started, cleared

    # --- Reporting ------------------------------------------------------------

    def snapshot(self, now: float) -> dict[str, Any]:
        """Current limits and usage, for the diagnostics endpoint."""
        tpm, rpm = self.effective_tpm(now), self.effective_rpm(now)
        used_tokens = self.tokens_used(now)
        used_requests = self.requests_used(now, self.minute)
        external_tokens, external_requests = self.external_at(now)
        headers = self.last_headers

        def remaining(limit: int | None, *used: float) -> int | None:
            return None if limit is None else round(limit - sum(used))

        return {
            "configured": {"tpm": self.configured_tpm, "rpm": self.configured_rpm},
            "effective": {"tpm": tpm, "rpm": rpm},
            "reductions": {
                name: {
                    "limit": reduction.limit,
                    "active_seconds": round(now - reduction.since, 1),
                    "expires_in_seconds": round(reduction.until - now, 1),
                }
                for name, reduction in (
                    ("tpm", self.tpm_reduction),
                    ("rpm", self.rpm_reduction),
                )
                if reduction is not None and now < reduction.until
            },
            "local": {
                "tokens_used_60s": round(used_tokens),
                "tokens_remaining": remaining(tpm, used_tokens),
                "requests_used_60s": used_requests,
                "requests_remaining": remaining(rpm, used_requests),
                "short_windows": {
                    f"{window.nominal:g}s": {
                        "used": self.requests_used(now, window.counted),
                        "limit": window.limit,
                    }
                    for window in self.request_windows(now)[1:]
                },
            },
            "azure": {
                "limit_tokens": headers.limit_tokens if headers else None,
                "remaining_tokens": headers.remaining_tokens if headers else None,
                "limit_requests": headers.limit_requests if headers else None,
                "remaining_requests": headers.remaining_requests if headers else None,
                "observed_seconds_ago": (
                    None
                    if self.last_observed_at is None
                    else round(now - self.last_observed_at, 1)
                ),
                "unexplained_tokens": round(external_tokens),
                "unexplained_requests": round(external_requests),
                "tokens_available_now": remaining(
                    self.azure_tpm(now), used_tokens, external_tokens
                ),
                "requests_available_now": remaining(
                    self.azure_rpm(now), used_requests, external_requests
                ),
            },
            "cooldown_seconds": max(0.0, round(self.not_before - now, 3)),
        }


def _within(limit: int | None, amount: float) -> bool:
    return limit is None or amount <= limit


def _window_limit(rpm: int | None, nominal: float) -> int | None:
    """Requests allowed in a window of ``nominal`` seconds at ``rpm``.

    The minute window allows the RPM itself; a short window a proportional
    share, at least one.
    """
    if rpm is None:
        return None
    if nominal >= WINDOW_SECONDS:
        return rpm
    return max(1, math.floor(rpm * nominal / WINDOW_SECONDS))


def _allowance_fit(
    now: float,
    expiries: list[tuple[float, float]],
    cost: float,
    external: ExternalUsage | None,
    limit: int,
) -> float:
    """When ``cost`` more fits under ``limit``, given the charges' expiries."""
    return _sweep(now, expiries, limit - cost, external)


def _sweep(
    now: float,
    expiries: list[tuple[float, float]],
    allowance: float,
    external: ExternalUsage | None,
) -> float:
    """The earliest time at which usage plus external usage <= ``allowance``.

    ``expiries`` lists (time, amount) in time order: the moment each charged
    amount leaves the window. Between two expiries the charged usage is
    constant and only the external usage can fall.
    """
    if allowance < 0:
        return math.inf

    used = sum(amount for _, amount in expiries)
    start = now
    for when, amount in [*expiries, (math.inf, 0.0)]:
        if used <= allowance:
            fits = (
                start
                if external is None
                else external.first_time_at_most(allowance - used, start)
            )
            if fits < when:
                return fits
        used -= amount
        start = max(start, when)

    return math.inf


def _effective(
    configured: int | None, reduction: Reduction | None, at: float
) -> int | None:
    if reduction is None or at >= reduction.until:
        return configured
    if configured is None:
        return reduction.limit
    return min(configured, reduction.limit)


def _azure_limit(effective: int | None, reported: int | None) -> int | None:
    """The limit Azure applies to all clients together.

    Azure's reported limit when it is higher than what this proxy may use
    (a local cap), and the effective limit otherwise: a reduction lowers both,
    and once it expires the configured limit overrides a stale reported one.
    """
    if effective is None:
        return reported
    if reported is None:
        return effective
    return max(effective, reported)


def _external(gap: float, since: float, reset: float | None) -> ExternalUsage:
    """Usage outside this proxy, held until Azure's reset or for one window."""
    hold = WINDOW_SECONDS if reset is None else reset
    return ExternalUsage(max(0.0, gap), since, since + hold)
