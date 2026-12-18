"""Sliding-window TPM and RPM accounting for one Azure deployment.

The budget never reads a clock: every method takes the time it should use, so
the scheduler and the tests decide what "now" is. See docs/admission-control.md
for the model and its limits.
"""

from bisect import bisect_left, bisect_right
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from itertools import accumulate
import math
from typing import TYPE_CHECKING, Any, Literal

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

# How a forecast counts the requests that are still running: at their whole
# reservation, at their input plus a likely output, or at their input alone.
Assumption = Literal["reserved", "likely", "least"]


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
        # The highest limits Azure has reported: its allocation, as opposed to a
        # temporary reduction, when nothing is configured.
        self.peak_reported_tpm: int | None = None
        self.peak_reported_rpm: int | None = None
        self.latest_observed_seq = 0
        self.last_headers: RateLimitHeaders | None = None
        self.last_observed_at: float | None = None

        self.not_before = -math.inf

    # --- Limits ---------------------------------------------------------------

    @property
    def base_tpm(self) -> int | None:
        """The TPM without a temporary reduction: configured, or else learned.

        A learned limit is the highest one Azure has reported. It may itself
        be a reduction that was already in force, so it bounds reservations
        but never proves that a request cannot fit.
        """
        if self.configured_tpm is not None:
            return self.configured_tpm
        return self.peak_reported_tpm

    @property
    def base_rpm(self) -> int | None:
        """The RPM without a temporary reduction: configured, or else learned."""
        if self.configured_rpm is not None:
            return self.configured_rpm
        return self.peak_reported_rpm

    def effective_tpm(self, at: float) -> int | None:
        return _effective(self.base_tpm, self.tpm_reduction, at)

    def effective_rpm(self, at: float) -> int | None:
        return _effective(self.base_rpm, self.rpm_reduction, at)

    def azure_tpm(self, at: float) -> int | None:
        return _azure_limit(self.effective_tpm(at), self.reported_tpm)

    def azure_rpm(self, at: float) -> int | None:
        return _azure_limit(self.effective_rpm(at), self.reported_rpm)

    @property
    def widths(self) -> tuple[float, ...]:
        """Counted request window widths: the minute first, then short ones."""
        return (self.minute, *(w + self.short_guard for w in self.rpm_intervals))

    def nominal_width(self, index: int) -> float:
        """The documented length of the request window ``widths[index]`` counts."""
        return WINDOW_SECONDS if index == 0 else self.rpm_intervals[index - 1]

    def window_limit(self, index: int, at: float) -> int | None:
        """Requests allowed in the window ``widths[index]`` at ``at``.

        The minute window allows the RPM itself; a short window allows a
        proportional share, but at least one request.
        """
        rpm = self.effective_rpm(at)
        if rpm is None or index == 0:
            return rpm
        return max(1, math.floor(rpm * self.rpm_intervals[index - 1] / WINDOW_SECONDS))

    def request_windows(self, at: float) -> list[RequestWindow]:
        """Every request window in the order of ``widths``.

        Azure evaluates RPM over 1 or 10 seconds, so a burst that fits the
        minute can still be refused; the shorter windows pace it.
        """
        windows = []
        for index, counted in enumerate(self.widths):
            limit = self.window_limit(index, at)
            if limit is not None:
                windows.append(RequestWindow(self.nominal_width(index), counted, limit))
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

        A charge leaves a window at ``time + width``. Every reader computes
        that same sum, so a start that a forecast promises is never refused
        because of float rounding when the moment comes.
        """
        width = self.minute if width is None else width
        for charge in reversed(self.charges):
            if charge.time + width <= at:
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
        """Tokens and request counts in every window at ``at``."""
        return Usage(
            at,
            self.tokens_used(at),
            tuple(self.requests_used(at, width) for width in self.widths),
        )

    def forecast(self, now: float, likely_output: float = 0.0) -> "Forecast":
        """Prepare the windows at ``now`` for any number of questions."""
        return Forecast(self, now, likely_output)

    def blocker(self, cost: float, at: float) -> str | None:
        """Name the first constraint that refuses ``cost`` at ``at``, or None."""
        return self.forecast(at).blocker(cost, at)

    def next_fit_time(self, cost: float, now: float) -> float:
        """The earliest time ``cost`` fits if nothing else changes; inf if never."""
        return self.forecast(now).next_fit(cost)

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
            self.peak_reported_rpm = max(
                self.peak_reported_rpm or 0, headers.limit_requests
            )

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

        A reduction is a limit below the configured one or, when nothing is
        configured, below the highest one Azure has reported. Either way it
        expires unless a newer response confirms it, so a low value reported
        once cannot hold back waiting requests for good.
        """
        started = cleared = False
        for attribute, base, reported in (
            ("tpm_reduction", self.base_tpm, headers.limit_tokens),
            ("rpm_reduction", self.base_rpm, headers.limit_requests),
        ):
            if reported is None or base is None:
                continue
            previous: Reduction | None = getattr(self, attribute)
            active = previous is not None and now < previous.until

            if reported < base:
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
                # What the proxy itself counts: a minute plus the expiry guard.
                "window_seconds": self.minute,
                "tokens_used": round(used_tokens),
                "requests_used": used_requests,
                # The former names of the two counts above. They never covered
                # exactly 60 seconds; kept for scripts that read them.
                "tokens_used_60s": round(used_tokens),
                "requests_used_60s": used_requests,
                "tokens_remaining": remaining(tpm, used_tokens),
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


class Forecast:
    """One deployment's windows at ``now``, prepared for many questions.

    One pass over the charges sums them by the moment they leave the window.
    Each question then needs a few binary searches instead of another pass,
    which matters because the scheduler asks several for every waiting request
    and all of them hold up the event loop.

    Running requests can settle below their reservation, so every total is
    kept under three assumptions (see ``Assumption``). A request admitted
    during the pass is added with ``add``; nothing else may change the budget
    while a forecast is in use.
    """

    __slots__ = (
        "_added",
        "_added_requests",
        "_budget",
        "_flows",
        "_leaves",
        "_likely_output",
        "_recent",
        "_request_leaves",
        "_totals",
        "_widths",
        "now",
    )

    def __init__(
        self, budget: DeploymentBudget, now: float, likely_output: float = 0.0
    ) -> None:
        self.now = now
        self._budget = budget
        self._widths = budget.widths
        self._likely_output = likely_output
        self._flows: dict[str, float] | None = None

        recent = list(budget._recent(now))  # Newest first.
        self._recent = recent
        # When each charge leaves the minute window, oldest first.
        self._leaves = [c.time + budget.minute for c in reversed(recent)]

        # ``_totals[assumption][k]`` is the sum over the k newest charges.
        reserved = [c.tokens for c in recent]
        likely, least = reserved, reserved
        if any(not c.settled and c.input is not None for c in recent):
            likely = [_running_tokens(c, likely_output) for c in recent]
            least = [_running_tokens(c, 0.0) for c in recent]
        self._totals: dict[Assumption, list[float]] = {
            "reserved": list(accumulate(reserved, initial=0.0)),
            "likely": list(accumulate(likely, initial=0.0)),
            "least": list(accumulate(least, initial=0.0)),
        }

        requests = [c.time for c in reversed(recent) if c.request]
        self._request_leaves: list[list[float]] = []
        for width in self._widths:
            leaves = [time + width for time in _newer_than(requests, width, now)]
            self._request_leaves.append(leaves)

        # What was admitted at ``now`` during this pass.
        self._added: dict[Assumption, float] = {
            "reserved": 0.0,
            "likely": 0.0,
            "least": 0.0,
        }
        self._added_requests = 0

    @property
    def flows(self) -> dict[str, float]:
        """Tokens each fairness flow used in the current window."""
        if self._flows is None:
            self._flows = {}
            for charge in self._recent:
                used = self._flows.get(charge.flow, 0.0)
                self._flows[charge.flow] = used + charge.tokens
        return self._flows

    def add(self, charge: Charge) -> None:
        """Count a request admitted at ``now``."""
        self.flows[charge.flow] = self.flows.get(charge.flow, 0.0) + charge.tokens
        self._added["reserved"] += charge.tokens
        self._added["likely"] += _running_tokens(charge, self._likely_output)
        self._added["least"] += _running_tokens(charge, 0.0)
        self._added_requests += 1

    def blocker(
        self,
        cost: float,
        at: float | None = None,
        *,
        assume: Assumption = "reserved",
        beside: float | None = None,
        requests: int = 1,
    ) -> str | None:
        """Name the first constraint that refuses ``cost`` at ``at``, or None.

        ``beside`` asks the same with another request of that cost admitted at
        ``now``. ``requests`` is how many requests ``cost`` covers.
        """
        budget = self._budget
        at = self.now if at is None else at
        if at < budget.not_before:
            return "cooldown"

        used = self._used(at, assume)
        if self.now + budget.minute > at:
            used += beside or 0.0
        external_tokens, external_requests = budget.external_at(at)

        # Without a configured limit there is no local one to enforce; Azure's
        # own, as it reports it, is checked below.
        effective = budget.effective_tpm(at)
        if budget.configured_tpm is not None and not _within(effective, used + cost):
            return "tpm"
        if not _within(budget.azure_tpm(at), used + external_tokens + cost):
            return "azure-tpm"

        companions = self._added_requests + (beside is not None)
        minute_requests = 0
        for index, width in enumerate(self._widths):
            leaves = self._request_leaves[index]
            count = len(leaves) - bisect_right(leaves, at)
            if self.now + width > at:
                count += companions
            if index == 0:
                minute_requests = count
            limit = budget.window_limit(index, at)
            if limit is not None and count + requests > limit:
                return f"rpm-{budget.nominal_width(index):g}s"

        others = external_requests + requests
        if not _within(budget.azure_rpm(at), minute_requests + others):
            return "azure-rpm"
        return None

    def _used(self, at: float, assume: Assumption) -> float:
        totals = self._totals[assume]
        used = totals[len(self._leaves) - bisect_right(self._leaves, at)]
        if self.now + self._budget.minute > at:
            used += self._added[assume]
        return used

    def delay_risk(
        self, cost: float, at: float, beside: float, passed: float = 0.0
    ) -> float:
        """The share of likely settlements in which ``beside`` delays ``cost``.

        Usage at ``at`` depends on what the running requests produce: at least
        nothing, at most their likely output, with every total in between
        taken as equally likely. ``cost`` is delayed by a request of ``beside``
        tokens, admitted now, when that total leaves room for ``cost`` alone
        but not for both. ``passed`` is what was admitted ahead of ``cost``
        before; it counts too, so that many small requests cannot add up to a
        delay that none of them causes alone.
        """
        budget = self._budget
        if self.now + budget.minute <= at:
            return 0.0  # The other request has left the window by then.

        room = math.inf
        effective, azure = budget.effective_tpm(at), budget.azure_tpm(at)
        if budget.configured_tpm is not None and effective is not None:
            room = effective - cost
        if azure is not None:
            room = min(room, azure - budget.external_at(at)[0] - cost)

        low, high = self._used(at, "least"), self._used(at, "likely")
        if low == high:
            return float(room - beside < low <= room + passed)
        spoiled = min(high, room + passed) - max(low, room - beside)
        return max(0.0, spoiled) / (high - low)

    def next_fit(
        self, cost: float, *, assume: Assumption = "reserved", requests: int = 1
    ) -> float:
        """The earliest time ``cost`` fits if nothing else changes; inf if never.

        Every constraint, once satisfied, stays satisfied while no request is
        admitted: charges leave the windows, other clients' usage expires, and
        so do reductions and cooldowns. The answer is therefore the first such
        event after which ``cost`` fits, and a binary search finds it.
        """

        def fits(at: float) -> bool:
            return self.blocker(cost, at, assume=assume, requests=requests) is None

        if fits(self.now):
            return self.now

        earliest = math.inf
        for events in (self._expiries(), self._leaves, *self._request_leaves[1:]):
            # Only an event before the best one so far can improve on it.
            end = bisect_left(events, earliest)
            index = bisect_left(events, True, hi=end, key=fits)
            if index < end:
                earliest = events[index]
        return earliest

    def _expiries(self) -> list[float]:
        """When everything that is not a logged charge ends, in order."""
        budget = self._budget
        times = [budget.not_before]
        for reduction in (budget.tpm_reduction, budget.rpm_reduction):
            if reduction is not None:
                times.append(reduction.until)
        for external in (budget.external_tokens, budget.external_requests):
            if external is not None:
                times.append(external.until)
        if self._added_requests:
            times.extend(self.now + width for width in self._widths)
        return sorted(time for time in times if time > self.now)


def _running_tokens(charge: Charge, output: float) -> float:
    """Tokens of ``charge`` if a running request produces ``output`` tokens."""
    if charge.settled or charge.input is None:
        return charge.tokens
    return min(charge.tokens, charge.input + output)


def _newer_than(times: Sequence[float], width: float, now: float) -> Sequence[float]:
    """The tail of ``times``, oldest first, still inside a ``width`` window."""
    return times[bisect_right(times, now, key=lambda time: time + width) :]


def _within(limit: int | None, amount: float) -> bool:
    return limit is None or amount <= limit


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
