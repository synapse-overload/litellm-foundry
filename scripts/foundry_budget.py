"""Sliding-window TPM and RPM accounting for one Azure deployment.

The budget never reads a clock: every method takes the time it should use, so
the scheduler and the tests decide what "now" is. See docs/admission-control.md
for the model and its limits.
"""

from collections import deque
from collections.abc import Callable, Iterator
from contextlib import suppress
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

# Float slack when a computed admission time is checked against the window.
# Charges are whole tokens, but decaying external usage is not.
SETTLE_SECONDS = 0.001


@dataclass(slots=True, eq=False)
class Charge:
    """Capacity taken from the budget at one instant.

    ``tokens`` can shrink when a request settles below its reservation.
    ``eq=False`` keeps identity semantics, so a charge can be removed from the
    log even when another one has the same values.
    """

    seq: int
    time: float
    tokens: float
    request: bool
    flow: str


@dataclass(frozen=True, slots=True)
class ExternalUsage:
    """Usage Azure counted that this proxy did not charge itself.

    It is the gap between Azure's reported limit and remaining value and the
    charges Azure had seen from this proxy: traffic from other clients, or an
    estimator that undercounts. With a reset time Azure has given, the gap
    lasts until the reset. Without one, the moments of that usage are unknown,
    so it is assumed to leave the window evenly over one minute.
    """

    amount: float
    observed_at: float
    until: float
    decays: bool

    def at(self, time: float) -> float:
        if time >= self.until or self.amount <= 0:
            return 0.0
        if not self.decays:
            return self.amount
        return self.amount * (self.until - time) / (self.until - self.observed_at)

    def first_time_at_most(self, allowance: float, after: float) -> float:
        """The earliest time from ``after`` at which this usage is <= ``allowance``."""
        if allowance < 0:
            return self.until if self.until > after else after
        if self.at(after) <= allowance:
            return after
        if not self.decays:
            return self.until
        # Solve amount * (until - t) / (until - observed_at) = allowance.
        span = self.until - self.observed_at
        return max(after, self.until - allowance * span / self.amount)


@dataclass(frozen=True, slots=True)
class Usage:
    """Charged tokens and requests in every window at one instant.

    ``requests`` follows the order of ``DeploymentBudget.request_limits``: the
    minute window first, then each short window.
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


class DeploymentBudget:
    """Configured limits, temporary reductions, and the log of recent charges."""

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
        self.latest_observed_seq = 0
        self.last_headers: RateLimitHeaders | None = None
        self.last_observed_at: float | None = None

        self.not_before = -math.inf

    # --- Limits ---------------------------------------------------------------

    def effective_tpm(self, at: float) -> int | None:
        return _effective(self.configured_tpm, self.tpm_reduction, at)

    def effective_rpm(self, at: float) -> int | None:
        return _effective(self.configured_rpm, self.rpm_reduction, at)

    def request_limits(self, at: float) -> list[tuple[float, int]]:
        """(window seconds, request limit) pairs, the minute window first.

        Azure evaluates RPM over 1 or 10 seconds, so a burst that fits the
        minute can still be refused; the shorter windows pace it.
        """
        rpm = self.effective_rpm(at)
        if rpm is None:
            return []

        return [
            (width, _window_limit(rpm, width, self.minute)) for width in self.widths
        ]

    # --- Reading the log ------------------------------------------------------

    def prune(self, now: float) -> None:
        """Forget charges that no longer count in any window."""
        while self.charges and self.charges[0].time + self.minute <= now:
            self.charges.popleft()

    def _recent(self, at: float, width: float | None = None) -> Iterator[Charge]:
        """Charges inside ``(at - width, at]``, newest first; a minute by default."""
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
        """Tokens and request counts in every window at ``at``, in one pass."""
        widths = self.widths
        requests = [0] * len(widths)
        tokens = 0.0

        for charge in reversed(self.charges):
            age = at - charge.time
            if age >= self.minute:
                break
            tokens += charge.tokens
            if charge.request:
                for index, width in enumerate(widths):
                    if age < width:
                        requests[index] += 1

        return Usage(at, tokens, tuple(requests))

    @property
    def widths(self) -> tuple[float, ...]:
        """Request window widths, in the order of ``request_limits``."""
        return (self.minute, *self.rpm_intervals)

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

        tpm = self.effective_tpm(at)
        if tpm is not None:
            used = usage.tokens
            if extra is not None and counts_extra(self.minute):
                used += extra.tokens
            if used + cost > tpm:
                return "tpm"
            if used + external_tokens + cost > tpm:
                return "azure-tpm"

        for index, (width, limit) in enumerate(self.request_limits(at)):
            used_requests = usage.requests[index]
            if extra is not None and extra.request and counts_extra(width):
                used_requests += 1
            if used_requests + 1 > limit:
                return f"rpm-{width:g}s"
            if width == self.minute and used_requests + external_requests + 1 > limit:
                return "azure-rpm"

        return None

    def next_fit_time(self, cost: float, now: float) -> float:
        """The earliest time ``cost`` fits if nothing else changes; inf if never.

        Each constraint, once satisfied, stays satisfied while no new charge is
        added: charges only leave the windows, external usage only decays, and
        a temporary reduction only expires. So the earliest time all of them
        hold is the latest of the times each one starts to hold, and each of
        those comes from one pass over the charges.
        """
        if self.blocker(cost, now) is None:
            return now

        times = [now, self.not_before]
        times.append(
            self._earliest(
                self.configured_tpm,
                self.tpm_reduction,
                now,
                lambda tpm: self._tokens_fit(cost, tpm, now),
            )
        )
        for width in self.widths:
            times.append(
                self._earliest(
                    self.configured_rpm,
                    self.rpm_reduction,
                    now,
                    partial(self._requests_fit_rpm, width, now),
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

    def _earliest(
        self,
        configured: int | None,
        reduction: "Reduction | None",
        now: float,
        solve: Callable[[int], float],
    ) -> float:
        """Apply ``solve`` to the limit in force, which can rise once.

        A temporary reduction lowers the limit until it expires; after that
        the configured limit applies again.
        """
        if reduction is not None and now < reduction.until:
            reduced = (
                reduction.limit
                if configured is None
                else min(configured, reduction.limit)
            )
            during = solve(reduced)
            if during < reduction.until:
                return during
            if configured is None:
                return reduction.until
            return max(reduction.until, solve(configured))

        return now if configured is None else solve(configured)

    def _tokens_fit(self, cost: float, tpm: int, now: float) -> float:
        """When this proxy's and Azure's token usage leave room for ``cost``."""
        expiries = [
            (charge.time + self.minute, charge.tokens)
            for charge in self.charges
            if charge.time + self.minute > now
        ]
        return _sweep(now, expiries, tpm - cost, self.external_tokens)

    def _requests_fit_rpm(self, width: float, now: float, rpm: int) -> float:
        return self._requests_fit(width, _window_limit(rpm, width, self.minute), now)

    def _requests_fit(self, width: float, limit: int, now: float) -> float:
        """When one more request fits the ``width`` window."""
        expiries = [
            (charge.time + width, 1.0)
            for charge in self.charges
            if charge.request and charge.time + width > now
        ]
        # Azure's remaining requests describe its minute, not the short windows.
        external = self.external_requests if width == self.minute else None
        return _sweep(now, expiries, limit - 1, external)

    # --- Changing the log -----------------------------------------------------

    def charge(
        self, tokens: float, now: float, flow: str, *, request: bool = True
    ) -> Charge:
        """Record capacity taken at ``now``."""
        entry = Charge(self._next_seq, now, max(0.0, tokens), request, flow)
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

    def observe(self, headers: RateLimitHeaders, seq: int, now: float) -> Observation:
        """Apply Azure's headers from the response to the request charged as ``seq``.

        An observation older than the newest one applied is ignored, so a slow
        response cannot undo what a newer one reported.
        """
        if not headers.any_budget():
            return Observation()
        if seq < self.latest_observed_seq:
            return Observation(stale=True)

        self.latest_observed_seq = seq
        self.last_headers = headers
        self.last_observed_at = now

        started, cleared = self._apply_limits(headers, now)

        seen_tokens, seen_requests = self._seen_by_azure(seq, now)
        if headers.remaining_tokens is not None:
            limit = headers.limit_tokens or self.effective_tpm(now)
            if limit is not None:
                gap = limit - seen_tokens - headers.remaining_tokens
                self.external_tokens = _external(gap, now, headers.reset_tokens)

        if headers.remaining_requests is not None:
            limit = headers.limit_requests or self.effective_rpm(now)
            if limit is not None:
                gap = limit - seen_requests - headers.remaining_requests
                self.external_requests = _external(gap, now, headers.reset_requests)

        return Observation(
            external_tokens=self.external_tokens.amount
            if self.external_tokens
            else None,
            reduction_started=started,
            reduction_cleared=cleared,
        )

    def _seen_by_azure(self, seq: int, now: float) -> tuple[float, int]:
        """Tokens and requests this proxy charged up to and including ``seq``.

        Azure answered the request charged as ``seq`` after receiving it and
        everything admitted before it, but not what was admitted afterwards.
        """
        tokens, requests = 0.0, 0
        for charge in self._recent(now):
            if charge.seq <= seq:
                tokens += charge.tokens
                requests += charge.request
        return tokens, requests

    def _apply_limits(self, headers: RateLimitHeaders, now: float) -> tuple[bool, bool]:
        """Record or clear temporary reductions; returns (started, cleared)."""
        started = cleared = False
        for attribute, configured, reported in (
            ("tpm_reduction", self.configured_tpm, headers.limit_tokens),
            ("rpm_reduction", self.configured_rpm, headers.limit_requests),
        ):
            if reported is None:
                continue
            previous: Reduction | None = getattr(self, attribute)
            active = previous is not None and now < previous.until

            if configured is None or reported < configured:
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
                    f"{width:g}s": {
                        "used": self.requests_used(now, width),
                        "limit": limit,
                    }
                    for width, limit in self.request_limits(now)[1:]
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
                "tokens_available_now": remaining(tpm, used_tokens, external_tokens),
                "requests_available_now": remaining(
                    rpm, used_requests, external_requests
                ),
            },
            "cooldown_seconds": max(0.0, round(self.not_before - now, 3)),
        }


def _window_limit(rpm: int, width: float, minute: float) -> int:
    """Requests allowed in a window: the RPM itself for the minute window,
    and a proportional share, at least one, for a short window."""
    if width == minute:
        return rpm
    return max(1, math.floor(rpm * width / WINDOW_SECONDS))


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


def _external(gap: float, now: float, reset: float | None) -> ExternalUsage:
    """Usage outside this proxy, held until Azure's reset or decaying over a minute."""
    if reset is not None:
        return ExternalUsage(max(0.0, gap), now, now + reset, decays=False)
    return ExternalUsage(max(0.0, gap), now, now + WINDOW_SECONDS, decays=True)
