"""Random mixed workloads, checked against the scheduler's invariants.

The expected outcome of a random schedule cannot be written down, but some
things must hold at every step of every schedule: nothing starts against a
known limit or after its deadline, no waiter is left without a wakeup, and
every reservation ends.
"""

import asyncio
from collections import Counter
import random
from typing import override
import unittest

from foundry_local_proxy.foundry_admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionSettings,
    Deployment,
)
from foundry_local_proxy.foundry_ratelimit import RateLimitHeaders
from tests.fakes import FakeClock, settle
from tests.test_foundry_admission import estimate

TPM = 10_000
MAX_QUEUE = 10


class WatchedDeployment(Deployment):
    """Checks every grant and every scheduling pass as it happens."""

    grants = 0
    passes_at: tuple[float, int] = (0.0, 0)

    @override
    def _grant(self, waiter, forecast):
        now = self.clock.now()
        # A fresh look at the budget, not the forecast the scheduler used.
        assert self.budget.blocker(waiter.cost, now) is None, "grant over a limit"
        assert now <= waiter.deadline, "grant after the deadline"
        self.grants += 1
        super()._grant(waiter, forecast)

    @override
    def _pump(self, now=None):
        super()._pump(now)
        at, count = self.passes_at
        now = self.clock.now()
        self.passes_at = (now, count + 1 if at == now else 0)
        assert self.passes_at[1] < 500, "the scheduler spins"
        if self.waiters:
            assert self._timer is not None and not self._timer.done(), "no wakeup"
            assert all(w.deadline > now for w in self.waiters), "overdue waiter"


class StressTests(unittest.TestCase):
    def test_random_workloads_keep_the_invariants(self):
        totals: Counter[str] = Counter()
        for seed in range(6):
            with self.subTest(seed=seed):
                totals += asyncio.run(self.workload(seed))

        # The workloads really exercised every path.
        for path in (
            "settled above",
            "settled below",
            "throttled",
            "reduced",
            "late headers",
            "cancelled",
            "queue_timeout",
            "queue_full",
        ):
            self.assertGreater(totals[path], 5, path)
        self.assertGreater(totals["grants"], 200)

    async def workload(self, seed: int) -> Counter[str]:
        rng = random.Random(seed)
        seen: Counter[str] = Counter()
        clock = FakeClock()
        controller = AdmissionController(clock)
        d = WatchedDeployment(
            "astra",
            tpm=None if seed % 3 == 2 else TPM,
            rpm=rng.choice([60, 120, 600]),
            settings=AdmissionSettings(expected_output_tokens=500, max_queue=MAX_QUEUE),
            controller=controller,
        )
        controller.deployments["astra"] = d

        def headers() -> RateLimitHeaders:
            limit = TPM
            if rng.random() < 0.1:
                limit = 4_000
                seen["reduced"] += 1
            return RateLimitHeaders(
                limit_tokens=limit,
                remaining_tokens=rng.choice([0, limit // 4, limit // 2, limit]),
                reset_tokens=rng.choice([None, 1.0, 5.0, 30.0]),
            )

        async def request(number: int) -> None:
            since, arrival = clock.now(), controller.next_arrival()
            deadline = since + rng.choice([0, 1, 8, 45, 180])
            output = rng.choice([0, 200, 650, 1_200, 2_100])
            size = rng.choice([50, 250, 500, 1_300, 2_700, 5_000, 7_600])
            needed = estimate(size, output=output)
            for _ in range(3):
                try:
                    reservation = await d.admit(
                        needed,
                        d.reservation_cost(needed),
                        flow=rng.choice(["-", "a", "b", "c"]),
                        arrival=arrival,
                        deadline=deadline,
                        call_id=str(number % 7),  # Often shared.
                        since=since,
                    )
                except AdmissionRejected as rejected:
                    seen[rejected.code] += 1
                    hint = rejected.retry_after_ms
                    assert hint is not None and 1_000 <= hint <= 300_000, hint
                    return

                reservation.state = "dispatched"
                if rng.random() < 0.3:
                    d.observe(headers(), reservation)
                try:
                    # Long and short ones overlap, so headers arrive out of order.
                    await clock.sleep(rng.choice([0.2, 1, 4, 10, 70]))
                except asyncio.CancelledError:
                    d.abandon(reservation)
                    raise

                if rng.random() < 0.12:
                    seen["throttled"] += 1
                    d.cooldown(rng.choice([1_000, 2_000, 8_000]))
                    d.settle_rejected(reservation, headers())
                    continue
                actual = rng.choice([0, 100, 500, output * 2 + 100])
                seen["settled above" if actual > output else "settled below"] += 1
                late = headers() if rng.random() < 0.5 else None
                seen["late headers"] += late is not None
                d.settle_success(reservation, size, actual, None, headers=late)
                return

        tasks = []
        for number in range(250):
            await clock.advance(rng.choice([0, 0.25, 0.75, 2, 3, 6]))
            tasks.append(asyncio.create_task(request(number)))
            if rng.random() < 0.15:
                victim = rng.choice(tasks[-30:])
                seen["cancelled"] += victim.cancel()
            await settle()
            self.assertLessEqual(len(d.waiters), MAX_QUEUE)

        await clock.advance(600)
        for result in await asyncio.gather(*tasks, return_exceptions=True):
            if result is not None and not isinstance(result, asyncio.CancelledError):
                raise AssertionError(f"seed {seed}: {result!r}") from result

        # Only abandoned requests are left, and their leases end them.
        self.assertEqual(
            {r.state for r in controller.reservations.values()} - {"abandoned"}, set()
        )
        self.assertEqual(d.waiters, [])
        await clock.advance(1_801)
        controller.snapshot()
        self.assertEqual((controller.reservations, controller.by_call_id), ({}, {}))
        self.assertEqual(len(d.budget.charges), 0)
        seen["grants"] += d.grants
        return seen


if __name__ == "__main__":
    unittest.main()
