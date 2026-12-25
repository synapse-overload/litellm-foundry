import asyncio
from dataclasses import replace
from typing import Any, override
import unittest
from unittest.mock import patch

from foundry_local_proxy import foundry_admission as admission
from foundry_local_proxy import foundry_budget
from foundry_local_proxy.foundry_admission import (
    AdmissionController,
    AdmissionRejected,
    AdmissionSettings,
    settings_for,
)
from foundry_local_proxy.foundry_estimate import Estimate
from foundry_local_proxy.foundry_ratelimit import RateLimitHeaders
from tests.fakes import FakeClock, settle


def estimate(
    tokens, *, output=0, prior=0, continuation="none", confidence="calibrated"
):
    return Estimate(
        input_tokens=tokens,
        input_reserved=tokens,
        output_reserved=output,
        max_output_tokens=None,
        prior_context_tokens=prior,
        raw_body_tokens=tokens - prior,
        continuation=continuation,
        confidence=confidence,
        effort="default",
        certain_text_tokens=tokens - prior,
    )


class AdmissionTestCase(unittest.IsolatedAsyncioTestCase):
    @override
    def setUp(self):
        # Exact one-minute windows keep the expected times readable; the guard
        # itself is tested with the budget.
        self.enterContext(patch.object(foundry_budget, "EXPIRY_GUARD_SECONDS", 0.0))
        self.clock = FakeClock()
        self.controller = AdmissionController(self.clock)

    def deployment(self, tpm=100_000, rpm=None, **settings):
        return self.controller.deployment(
            "astra",
            tpm=tpm,
            rpm=rpm,
            settings=AdmissionSettings(**settings),
        )

    def admit(
        self, deployment, tokens, *, output=0, flow="-", wait=180.0, call_id=None
    ):
        """Start one admission as a task; returns the task."""
        requested = estimate(tokens, output=output)
        cost = deployment.admission_cost(requested)
        return asyncio.create_task(
            deployment.admit(
                requested,
                cost,
                flow=flow,
                arrival=self.controller.next_arrival(),
                deadline=self.clock.now() + wait,
                call_id=call_id,
            )
        )

    def window_tokens(self, deployment):
        return deployment.budget.tokens_used(self.clock.now())

    async def admitted(self, d, tokens, **kwargs):
        task = self.admit(d, tokens, **kwargs)
        await settle()
        return task.result()


class SettlementOrderTests(AdmissionTestCase):
    """A completed response is one event: charge, headers, then the queue."""

    async def test_headers_apply_before_a_settlement_wakes_the_queue(self):
        d = self.deployment(tpm=1_000)
        running = await self.admitted(d, 100, output=850)
        queued = self.admit(d, 600)
        await settle()

        d.settle_success(
            running,
            100,
            0,
            None,
            headers=RateLimitHeaders(limit_tokens=1_000, remaining_tokens=100),
        )
        await settle()

        # Azure counted 900 tokens, 800 of them not ours: only 100 are free.
        self.assertFalse(queued.done())
        self.assertEqual(d.budget.external_at(self.clock.now())[0], 800)
        self.assertEqual(self.window_tokens(d), 100)
        # The others' usage is dropped a minute after the request was sent.
        await self.clock.advance(60)
        self.assertEqual(queued.result().admitted_at, 1060.0)

    async def test_headers_of_a_refusal_also_precede_the_queue(self):
        d = self.deployment(tpm=1_000)
        refused = await self.admitted(d, 950)
        queued = self.admit(d, 600)
        await settle()

        d.settle_rejected(
            refused, RateLimitHeaders(limit_tokens=1_000, remaining_tokens=100)
        )
        await settle()

        self.assertFalse(queued.done())
        self.assertEqual(d.budget.external_at(self.clock.now())[0], 900)

    async def test_a_reservation_ends_once_however_often_it_is_reported(self):
        d = self.deployment(tpm=100_000)
        ends = {
            "success": lambda r: d.settle_success(r, 70, 7, None),
            "rejected": d.settle_rejected,
            "failed": lambda r: d.settle_failed(r, azure_may_be_working=False),
            "no usage": d.settle_without_usage,
            "interrupted": lambda r: d.settle_interrupted(r, (9_999, 9_999)),
            "unsent": d.release_unsent,
        }
        for first, end in ends.items():
            with self.subTest(first=first):
                reservation = await self.admitted(d, 100, output=50)
                end(reservation)
                tokens = self.window_tokens(d)
                counters = dict(d.counters)
                for again in ends.values():
                    again(reservation)
                d.abandon(reservation)
                self.assertEqual(self.window_tokens(d), tokens)
                self.assertEqual(d.counters, counters)
                self.assertEqual(self.controller.reservations, {})


class SharedBudgetTests(AdmissionTestCase):
    async def test_concurrent_sessions_share_one_coherent_budget(self):
        d = self.deployment(tpm=100_000)
        tasks = [self.admit(d, 30_000, flow=f"session-{n}") for n in range(5)]
        await settle()

        done = [t for t in tasks if t.done()]
        self.assertEqual(len(done), 3)
        self.assertEqual(self.window_tokens(d), 90_000)
        self.assertEqual(len(d.waiters), 2)

        await self.clock.advance(60)
        self.assertTrue(all(t.done() for t in tasks))
        self.assertEqual(self.window_tokens(d), 60_000)

    async def test_waiting_uses_one_timer_instead_of_polling(self):
        d = self.deployment(tpm=10_000)
        first = self.admit(d, 10_000)
        waiting = [self.admit(d, 1_000) for _ in range(10)]
        await settle()

        self.assertTrue(first.done())
        self.assertEqual(self.clock.pending_sleepers, 1)
        self.assertEqual(self.clock.sleeps, [60.0])

        await self.clock.advance(60)
        self.assertTrue(all(t.done() for t in waiting))
        self.assertEqual(len(self.clock.sleeps), 1)

    async def test_settling_below_the_reservation_admits_waiters_at_once(self):
        d = self.deployment(tpm=100_000)
        running = self.admit(d, 60_000)
        waiting = self.admit(d, 50_000)
        await settle()
        self.assertFalse(waiting.done())

        d.settle_success(running.result(), 9_000, 1_000, None)
        await settle()

        self.assertTrue(waiting.done())
        self.assertEqual(self.window_tokens(d), 60_000)

    async def test_input_counts_from_admission_and_output_from_the_response(self):
        d = self.deployment(tpm=100_000)
        task = self.admit(d, 10_000)
        await settle()

        await self.clock.advance(30)
        d.settle_success(task.result(), 40_000, 5_000, "resp_1")

        # The input counts from admission, the output from the response, as
        # Azure counts them.
        self.assertEqual(self.window_tokens(d), 45_000)
        await self.clock.advance(31)  # The input has aged out.
        self.assertEqual(self.window_tokens(d), 5_000)
        self.assertEqual(
            self.controller.estimator.estimate(
                "astra", {"previous_response_id": "resp_1"}, d.settings.estimator()
            ).prior_context_tokens,
            45_000,
        )

    async def test_requests_arriving_in_a_burst_are_paced_by_short_rpm_windows(self):
        d = self.deployment(tpm=None, rpm=60, rpm_intervals_seconds=[1.0, 10.0])
        tasks = [self.admit(d, 10) for _ in range(12)]
        await settle()
        self.assertEqual(sum(t.done() for t in tasks), 1)  # 1 per second, 10 per 10 s

        for _ in range(9):
            await self.clock.advance(1)
        self.assertEqual(sum(t.done() for t in tasks), 10)

        await self.clock.advance(1)  # The 10-second window is still full.
        self.assertEqual(sum(t.done() for t in tasks), 11)


class FairnessTests(AdmissionTestCase):
    async def test_a_new_session_is_not_stuck_behind_a_long_running_one(self):
        d = self.deployment(tpm=10_000)
        agent = [self.admit(d, 2_000, flow="agent") for _ in range(10)]
        await settle()
        self.assertEqual(sum(t.done() for t in agent), 5)

        newcomer = self.admit(d, 2_000, flow="newcomer")
        await settle()
        await self.clock.advance(60)

        # The newcomer used nothing in the last minute, so it goes first.
        self.assertTrue(newcomer.done())
        self.assertEqual(sum(t.done() for t in agent), 9)

    async def test_sustained_competition_shares_capacity_evenly(self):
        d = self.deployment(tpm=12_000)
        served = {"a": 0, "b": 0, "c": 0}

        async def client(flow):
            while True:
                await d.admit(
                    estimate(1_000),
                    1_000,
                    flow=flow,
                    arrival=self.controller.next_arrival(),
                    deadline=self.clock.now() + 1_000,
                    call_id=None,
                )
                served[flow] += 1
                await self.clock.sleep(5)  # The request itself takes time.

        # Flow "a" starts first and would take everything under plain FIFO.
        clients = [asyncio.create_task(client(flow)) for flow in ("a", "b", "c")]
        for _ in range(10):
            await self.clock.advance(60)
        for task in clients:
            task.cancel()
        await settle()

        counts = sorted(served.values())
        self.assertGreater(counts[0], 30)
        self.assertLessEqual(counts[-1] - counts[0], 12)

    async def test_small_requests_backfill_without_delaying_the_head(self):
        d = self.deployment(tpm=100_000)
        early = self.admit(d, 50_000)
        await settle()
        await self.clock.advance(30)
        late = self.admit(d, 20_000)
        await settle()

        # 30,000 tokens are free. The head needs 60,000, which it gets when the
        # early charge leaves at t=60, leaving 20,000 + 60,000 in the window.
        big = self.admit(d, 60_000)
        await settle()
        # Fits now, and 20,000 + 15,000 + 60,000 still fits at t=60.
        small = self.admit(d, 15_000)
        # Fits now too, but 20,000 + 15,000 + 10,000 + 60,000 would not.
        delayer = self.admit(d, 10_000)
        await settle()

        self.assertTrue(early.done() and late.done() and small.done())
        self.assertFalse(big.done())
        self.assertFalse(delayer.done())

        await self.clock.advance(30)
        self.assertTrue(big.done())
        self.assertFalse(delayer.done())
        self.assertLessEqual(self.window_tokens(d), 100_000)

    async def test_a_large_request_is_not_starved_by_a_stream_of_small_ones(self):
        """Capacity frees a slice at a time while small requests keep coming.

        Greedy backfill would hand every freed slice to a small request, and
        the large one would never find 40,000 tokens free at once.
        """
        d = self.deployment(tpm=50_000)
        for _ in range(10):  # 5,000 tokens a second, leaving from t=60 to t=69.
            self.admit(d, 5_000)
            await self.clock.advance(1)
        large = self.admit(d, 40_000)
        await settle()

        smalls = []
        while self.clock.now() < 1075:
            smalls.append(self.admit(d, 5_000, flow="chatty"))
            await self.clock.advance(1)

        self.assertTrue(large.done())
        self.assertEqual(large.result().admitted_at, 1067.0)
        self.assertLessEqual(self.window_tokens(d), 50_000)
        for task in smalls:
            task.cancel()
        await settle()

    async def test_a_large_request_reaches_the_head_despite_steady_small_ones(self):
        """Seven sessions keep 40,000-token requests queued all the time.

        Without aging, the 100,000-token request's rank never improves while
        the small sessions' usage keeps leaving the window, and it waits
        forever. With it, it becomes the head within about two minutes.
        """
        d = self.deployment(tpm=250_000)
        stop = False

        async def session(name):
            while not stop:
                requested = estimate(40_000)
                try:
                    running = await d.admit(
                        requested,
                        d.admission_cost(requested),
                        flow=name,
                        arrival=self.controller.next_arrival(),
                        deadline=self.clock.now() + 1_000,
                        call_id=None,
                    )
                except AdmissionRejected:
                    continue
                await self.clock.sleep(5)
                d.settle_success(running, 40_000, 0, None)

        sessions = [asyncio.create_task(session(f"s{n}")) for n in range(7)]
        await self.clock.advance(30)
        large = self.admit(d, 100_000, wait=1_000)
        for _ in range(150):
            await self.clock.advance(1)

        self.assertTrue(large.done())
        self.assertLess(large.result().admitted_at - 1030.0, 150)
        stop = True
        for task in sessions:
            task.cancel()
        await settle()

    async def test_a_head_that_cannot_start_in_time_does_not_hold_others_back(self):
        d = self.deployment(tpm=50_000)
        self.admit(d, 45_000)
        await settle()
        # Needs the filler to leave at t=60, but gives up at t=10.
        doomed = self.admit(d, 46_000, wait=10)
        await settle()
        await self.clock.advance(1)

        # Fits now. It would delay the head at t=60, but the head expires first.
        small = self.admit(d, 5_000)
        await settle()

        self.assertTrue(small.done())
        self.assertEqual(small.result().admitted_at, 1001.0)
        await self.clock.advance(10)
        with self.assertRaises(AdmissionRejected):
            doomed.result()

    async def test_a_head_waiting_for_settlement_keeps_what_it_frees(self):
        """A running request reserves 45,000 but will use 6,000.

        The head needs 40,000 and may wait ten seconds. Small requests that
        fit beside it at its pessimistic start would take the room the
        settlement frees at t=5, and the head would expire.
        """
        d = self.deployment(tpm=50_000)
        running = await self.admitted(d, 5_000, output=40_000)
        head = self.admit(d, 40_000, wait=10)
        await settle()

        smalls = []
        for second in range(1, 8):
            smalls.append(self.admit(d, 5_000, flow="chatty", wait=0.5))
            await self.clock.advance(1)
            if second == 5:
                d.settle_success(running, 5_000, 1_000, None)

        self.assertEqual(head.result().admitted_at, 1005.0)
        for small in smalls:
            self.assertTrue(small.done())
            with self.assertRaises(AdmissionRejected) as caught:
                await small
            self.assertEqual(caught.exception.code, "queue_timeout")

    async def test_a_waiter_that_cannot_delay_the_head_starts_at_once(self):
        """Backfill does not stop just because the head awaits a settlement.

        The head needs 100,000 of 250,000. A settled 50,000 leaves at t=60; a
        running request holds 10,000 of input and 100,000 of reserved output.
        A 30,000 request fits beside the head whether the running one settles
        at its typical output or at its whole reservation.
        """
        d = self.deployment(tpm=250_000)
        done = await self.admitted(d, 50_000)
        d.settle_success(done, 50_000, 0, None)
        await self.clock.advance(30)
        await self.admitted(d, 10_000, output=100_000, flow="running")
        head = self.admit(d, 100_000, flow="head")
        small = self.admit(d, 30_000, flow="small")
        await settle()

        self.assertEqual(small.result().admitted_at, 1030.0)
        await self.clock.advance(30)
        self.assertEqual(head.result().admitted_at, 1060.0)

    async def test_a_waiter_starts_when_time_alone_makes_room(self):
        """No event happens at t=60; the timer must wake the small request."""
        d = self.deployment(tpm=100_000)
        await self.admitted(d, 15_000)
        await self.clock.advance(10)
        await self.admitted(d, 50_000)
        await self.clock.advance(10)
        await self.admitted(d, 30_000)
        await self.clock.advance(10)

        head = self.admit(d, 60_000)  # Fits when the 50,000 leave at t=70.
        await settle()
        small = self.admit(d, 10_000)  # Fits at t=60 without delaying it.
        await settle()

        await self.clock.advance(30)
        self.assertEqual(small.result().admitted_at, 1060.0)
        await self.clock.advance(10)
        self.assertEqual(head.result().admitted_at, 1070.0)

    async def test_a_head_keeps_every_chance_a_small_settlement_gives_it(self):
        """The running request may produce less than is typical.

        The head fits beside up to 3,000 tokens of output, less than the 4,096
        expected, so it depends on a small settlement. A 5,000-token request
        would leave it no chance at all, and it would expire.
        """
        for wait in (10, 100):
            with self.subTest(wait=wait):
                self.controller.deployments.clear()
                d = self.deployment(tpm=50_000)
                running = await self.admitted(d, 5_000, output=40_000)
                head = self.admit(d, 42_000, wait=wait)
                await settle()
                follower = self.admit(d, 5_000)
                await self.clock.advance(5)
                self.assertFalse(follower.done())

                d.settle_success(running, 5_000, 1_000, None)
                await settle()

                # 48,000 fits; with the follower it would have been 53,000.
                head.result()
                self.assertEqual(d.queue_wait.longest, 5.0)
                self.assertFalse(follower.done())
                follower.cancel()
                await settle()

    async def test_requests_too_small_to_matter_still_pass_such_a_head(self):
        """Holding everything back for an uncertain start would waste capacity."""
        d = self.deployment(tpm=50_000)
        await self.admitted(d, 5_000, output=40_000)
        self.admit(d, 42_000, wait=10)
        await settle()
        small = [self.admit(d, 100, flow=f"s{n}") for n in range(20)]
        await settle()

        # Each spoils 100 of 4,096 possible outputs. Together they may spoil a
        # tenth, so four pass and the rest wait.
        self.assertEqual(sum(t.done() for t in small), 4)
        for task in small:
            task.cancel()
        await settle()

    async def test_a_head_keeps_its_start_if_nothing_settles(self):
        """The running request outlives its likely output and keeps 30,000."""
        d = self.deployment(tpm=100_000)
        done = await self.admitted(d, 40_000)
        d.settle_success(done, 40_000, 0, None)
        await self.clock.advance(30)
        await self.admitted(d, 10_000, output=30_000)
        head = self.admit(d, 60_000)
        await settle()
        # Fits now, and beside the head at t=60 if the output is as expected.
        follower = self.admit(d, 5_000)
        await self.clock.advance(30)

        self.assertEqual(head.result().admitted_at, 1060.0)
        self.assertFalse(follower.done())
        follower.cancel()
        await settle()

    async def several_small_runs(self, d):
        """13 requests that may add up to 52,000 tokens of output by t=60."""
        for _ in range(13):
            await self.admitted(d, 150, output=4_000)
        await self.clock.advance(30)
        done = await self.admitted(d, 13_000)
        d.settle_success(done, 13_000, 0, None)

    async def test_a_head_keeps_its_start_if_outputs_are_as_expected(self):
        """At t=60 the head fits with the one remaining request, but only just."""
        d = self.deployment(tpm=100_000)
        await self.several_small_runs(d)
        running = await self.admitted(d, 1_000, output=10_000)
        head = self.admit(d, 80_000)
        await settle()
        follower = self.admit(d, 2_000)
        await self.clock.advance(10)
        d.settle_success(running, 1_000, 4_090, None)
        await self.clock.advance(20)

        # 13,000 + 5,090 + 80,000 fits; another 2,000 would not.
        self.assertEqual(head.result().admitted_at, 1060.0)
        self.assertFalse(follower.done())
        follower.cancel()
        await settle()

    async def test_a_head_keeps_its_last_chance_before_its_deadline(self):
        """Now a follower hardly matters, but by the deadline it would."""
        d = self.deployment(tpm=100_000)
        await self.several_small_runs(d)
        running = [await self.admitted(d, 1_000, output=10_000) for _ in range(2)]
        head = self.admit(d, 80_000, wait=40)
        await settle()
        follower = self.admit(d, 2_000)
        await self.clock.advance(10)
        for reservation in running:
            d.settle_success(reservation, 1_000, 2_000, None)
        await self.clock.advance(20)

        # 13,000 + 6,000 + 80,000 fits; with 2,000 more only at t=90, too late.
        self.assertEqual(head.result().admitted_at, 1060.0)
        self.assertFalse(follower.done())
        follower.cancel()
        await settle()

    async def test_a_head_keeps_the_last_request_slot_it_needs(self):
        """The follower costs one token, but also one of three requests."""
        d = self.deployment(tpm=50_000, rpm=3, rpm_intervals_seconds=[])
        await self.admitted(d, 0)
        running = await self.admitted(d, 5_000, output=40_000)
        head = self.admit(d, 42_000, wait=10)
        await settle()
        follower = self.admit(d, 1)
        await self.clock.advance(5)
        d.settle_success(running, 5_000, 1_000, None)
        await settle()

        self.assertEqual(head.result().admitted_at, 1005.0)
        self.assertFalse(follower.done())
        follower.cancel()
        await settle()

    async def test_a_flow_falls_back_as_soon_as_it_is_served(self):
        """Both of A's requests are smaller than B's, but A just had a turn."""
        d = self.deployment(tpm=1_000)
        await self.admitted(d, 1_000, flow="filler")
        head, first, second, other = (
            self.admit(d, cost, flow=flow)
            for cost, flow in ((100, "h"), (300, "a"), (320, "a"), (350, "b"))
        )
        await self.clock.advance(60)

        self.assertTrue(head.done() and first.done() and other.done())
        self.assertFalse(second.done())
        second.cancel()
        await settle()

    async def test_requests_of_one_flow_keep_their_order_whatever_they_cost(self):
        d = self.deployment(tpm=1_000)
        await self.admitted(d, 1_000)
        head, large, small = (self.admit(d, cost) for cost in (1_000, 900, 200))
        await settle()

        await self.clock.advance(60)
        self.assertTrue(head.done())
        await self.clock.advance(60)

        # Both fit now, but not together: the older one goes first.
        self.assertTrue(large.done())
        self.assertFalse(small.done())
        await self.clock.advance(60)
        self.assertTrue(small.done())

    async def test_equal_requests_of_different_flows_go_in_order_of_arrival(self):
        d = self.deployment(tpm=1_000)
        await self.admitted(d, 1_000)
        tasks = [self.admit(d, 600, flow=flow) for flow in ("x", "b", "a")]
        await settle()

        for done in (1, 2, 3):
            await self.clock.advance(60)
            self.assertEqual([t.done() for t in tasks], [n < done for n in range(3)])

    async def test_a_held_back_request_starts_when_time_alone_makes_it_safe(self):
        """Nothing settles; a charge leaving the window makes room for both."""
        d = self.deployment(tpm=50_000)
        done = await self.admitted(d, 6_000)
        d.settle_success(done, 6_000, 0, None)
        await self.clock.advance(20)
        await self.admitted(d, 5_000, output=38_000)
        head = self.admit(d, 38_000)  # Fits beside up to 1,000 of output.
        await settle()
        follower = self.admit(d, 1_000)
        await settle()
        self.assertFalse(follower.done())

        await self.clock.advance(40)  # The 6,000 leave; both fit beside 4,096.
        self.assertEqual(follower.result().admitted_at, 1060.0)
        self.assertFalse(head.done())
        await self.clock.advance(20)
        self.assertEqual(head.result().admitted_at, 1080.0)

    async def test_retry_hints_count_the_requests_queued_ahead(self):
        d = self.deployment(tpm=100_000, max_queue=2)
        await self.admitted(d, 100_000)
        self.admit(d, 50_000)
        self.admit(d, 50_000)
        await settle()

        with self.assertRaises(AdmissionRejected) as caught:
            await self.admit(d, 50_000)

        # 150,000 tokens of queued work need at least 90 s of a 100,000 TPM.
        self.assertEqual(caught.exception.code, "queue_full")
        hint = caught.exception.retry_after_ms
        assert hint is not None
        self.assertGreaterEqual(hint, 90_000)


class RetryHintTests(AdmissionTestCase):
    def hint(self, d, cost):
        return d._retry_after_ms(cost, d._forecast(self.clock.now())) / 1000

    async def test_a_hint_never_waits_for_work_that_will_have_given_up(self):
        d = self.deployment(tpm=1_000)
        await self.admitted(d, 1_000)
        for _ in range(64):
            self.admit(d, 1_000, wait=180)
        await settle()

        # Serving all of them would take 65 minutes; they leave after three.
        self.assertEqual(self.hint(d, 1_000), 180)

    async def test_a_hint_respects_the_request_limit_and_its_backlog(self):
        d = self.deployment(tpm=None, rpm=2, rpm_intervals_seconds=[])
        for _ in range(2):
            await self.admitted(d, 1)
        self.assertEqual(self.hint(d, 1), 60)
        for _ in range(3):
            self.admit(d, 1, wait=600)
        await settle()
        # Two start after a minute, the third and this one after two.
        self.assertEqual(self.hint(d, 1), 120)

    async def test_a_hint_covers_a_cooldown_and_what_follows_it(self):
        d = self.deployment(tpm=1_000)
        running = await self.admitted(d, 10)
        d.observe(
            RateLimitHeaders(limit_tokens=1_000, remaining_tokens=0, reset_tokens=50.0),
            running,
        )
        d.cooldown(5_000)
        self.assertEqual(self.hint(d, 500), 50)  # Azure's reset, not the cooldown.
        d.cooldown(90_000)
        self.assertEqual(self.hint(d, 500), 90)

        with self.assertRaises(AdmissionRejected) as caught:
            await self.admit(d, 500, wait=10)
        self.assertEqual(caught.exception.code, "deployment_cooling_down")
        self.assertEqual(caught.exception.retry_after_ms, 90_000)


class LearnedLimitTests(AdmissionTestCase):
    async def test_a_waiter_outlives_a_reduction_without_another_response(self):
        d = self.deployment(tpm=None)
        first = await self.admitted(d, 10)
        d.observe(RateLimitHeaders(limit_tokens=5_000), first)
        second = await self.admitted(d, 10)
        d.observe(RateLimitHeaders(limit_tokens=1_000), second)

        waiting = self.admit(d, 1_200, wait=600)
        await self.clock.advance(119)
        self.assertFalse(waiting.done())
        await self.clock.advance(1)
        self.assertEqual(waiting.result().admitted_at, 1120.0)

    async def test_a_limit_learned_while_waiting_reprices_the_queue(self):
        d = self.deployment(tpm=None, rpm=1, rpm_intervals_seconds=[])
        running = await self.admitted(d, 10)
        queued = self.admit(d, 5, output=4_096)  # No limit known: 4,101 tokens.
        await settle()

        d.observe(RateLimitHeaders(limit_tokens=1_000), running)
        self.assertEqual(d.waiters[0].cost, 1_000)
        await self.clock.advance(60)
        self.assertEqual(queued.result().charge.tokens, 1_000)

        # A higher limit restores the full estimate.
        later = self.admit(d, 5, output=4_096)
        await settle()
        d.observe(RateLimitHeaders(limit_tokens=50_000), queued.result())
        self.assertEqual(d.waiters[0].cost, 4_101)
        later.cancel()
        await settle()


class LateWakeupTests(AdmissionTestCase):
    """The timer and the event loop can both be late."""

    async def test_overdue_work_is_refused_even_if_it_fits_by_then(self):
        d = self.deployment(tpm=1_000)
        await self.admitted(d, 1_000)
        overdue = self.admit(d, 200, wait=59)
        patient = self.admit(d, 900, wait=100)
        await settle()

        self.clock.time += 61  # A stall: no timer ran at 59 or 60 seconds.
        d._pump()
        await settle()

        with self.assertRaises(AdmissionRejected) as caught:
            overdue.result()
        self.assertEqual(caught.exception.code, "queue_timeout")
        self.assertEqual(patient.result().admitted_at, 1061.0)

    async def test_work_that_fits_exactly_at_its_deadline_starts(self):
        d = self.deployment(tpm=1_000)
        await self.admitted(d, 1_000)
        waiting = self.admit(d, 1_000, wait=60)
        await self.clock.advance(60)
        waiting.result()
        self.assertEqual(d.queue_wait.longest, 60.0)

    async def test_a_grant_that_is_noticed_too_late_is_returned(self):
        d = self.deployment(tpm=1_000)
        running = await self.admitted(d, 1_000)
        waiting = self.admit(d, 600, wait=5)
        await settle()

        d.settle_success(running, 100, 0, None)  # Grants it, in time.
        self.clock.time += 6  # The loop stalls before the request resumes.
        await settle()

        with self.assertRaises(AdmissionRejected) as caught:
            waiting.result()
        self.assertEqual(caught.exception.code, "queue_timeout")
        self.assertEqual(self.window_tokens(d), 100)
        self.assertEqual(self.controller.reservations, {})

    async def test_an_attempt_after_the_deadline_never_starts(self):
        d = self.deployment(tpm=1_000)
        late = self.admit(d, 10, wait=-0.001)
        await settle()
        with self.assertRaises(AdmissionRejected):
            late.result()
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 0)


class CancellationAndExpiryTests(AdmissionTestCase):
    async def test_client_cancellation_while_queued_leaves_no_trace(self):
        d = self.deployment(tpm=10_000)
        self.admit(d, 10_000)
        queued = self.admit(d, 5_000)
        await settle()

        queued.cancel()
        await settle()

        self.assertTrue(queued.cancelled())
        self.assertEqual(d.waiters, [])
        self.assertEqual(self.window_tokens(d), 10_000)
        self.assertEqual(d.counters["cancelled_in_queue"], 1)

    async def test_cancellation_after_admission_but_before_dispatch_refunds(self):
        d = self.deployment(tpm=10_000)
        running = self.admit(d, 10_000)
        queued = self.admit(d, 5_000)
        await settle()

        # Free capacity and cancel in the same step, before the waiter resumes.
        d.settle_success(running.result(), 1_000, 0, None)
        queued.cancel()
        await settle()

        self.assertTrue(queued.cancelled())
        self.assertEqual(self.window_tokens(d), 1_000)
        self.assertEqual(self.controller.reservations, {})

    async def test_a_zero_wait_admits_what_fits_and_refuses_the_rest(self):
        d = self.deployment(tpm=10_000)

        idle = self.admit(d, 6_000, wait=0)
        await settle()
        busy = self.admit(d, 6_000, wait=0)
        await settle()

        self.assertIsNotNone(idle.result())
        with self.assertRaises(AdmissionRejected) as caught:
            busy.result()
        self.assertEqual(caught.exception.code, "queue_timeout")
        self.assertEqual(d.waiters, [])

    async def test_waiters_behind_an_expired_head_start_at_once(self):
        d = self.deployment(tpm=50_000)
        self.admit(d, 45_000)
        await settle()
        head = self.admit(d, 46_000, wait=10)
        await settle()
        # Would delay a head that could start in time; this one cannot, so it
        # is not protected and the small request is admitted at once.
        behind = self.admit(d, 4_000, wait=100)
        await settle()

        await self.clock.advance(10)
        self.assertTrue(head.done())
        with self.assertRaises(AdmissionRejected) as caught:
            await head
        self.assertEqual(caught.exception.code, "queue_timeout")
        self.assertEqual(behind.result().admitted_at, 1000.0)
        self.assertEqual(d.waiters, [])

    async def test_a_waiter_held_back_by_a_head_starts_when_that_expires(self):
        """The head could start in time, so it is protected until it gives up."""
        d = self.deployment(tpm=50_000)
        await self.admitted(d, 5_000, output=40_000)
        head = self.admit(d, 42_000, wait=10)
        await settle()
        follower = self.admit(d, 5_000, wait=100)
        await self.clock.advance(9.9)
        self.assertFalse(head.done() or follower.done())

        await self.clock.advance(0.1)  # Nothing else happens at this moment.
        with self.assertRaises(AdmissionRejected):
            head.result()
        self.assertEqual(follower.result().admitted_at, 1010.0)

    async def test_maximum_wait_returns_429_with_retry_hints_and_diagnostics(self):
        d = self.deployment(tpm=10_000)
        self.admit(d, 10_000)
        queued = self.admit(d, 6_000, wait=20)
        await settle()

        await self.clock.advance(20)

        with self.assertRaises(AdmissionRejected) as caught:
            queued.result()
        rejected = caught.exception
        self.assertEqual((rejected.status, rejected.code), (429, "queue_timeout"))
        self.assertEqual(
            rejected.headers(), {"retry-after-ms": "40000", "retry-after": "40"}
        )
        self.assertEqual(rejected.diagnostics["reason"], "tpm")
        self.assertEqual(rejected.diagnostics["effective_tpm"], 10_000)
        self.assertEqual(d.waiters, [])
        self.assertEqual(d.counters["expired_in_queue"], 1)

    async def test_a_full_queue_refuses_immediately(self):
        d = self.deployment(tpm=10_000, max_queue=2)
        self.admit(d, 10_000)
        first, second = self.admit(d, 1), self.admit(d, 1)
        third = self.admit(d, 1)
        await settle()

        with self.assertRaises(AdmissionRejected) as caught:
            third.result()
        self.assertEqual(caught.exception.code, "queue_full")
        self.assertFalse(first.done() or second.done())

    async def test_cooldown_past_the_deadline_refuses_without_queueing(self):
        d = self.deployment()
        d.cooldown(300_000)
        task = self.admit(d, 1, wait=180)
        await settle()

        with self.assertRaises(AdmissionRejected) as caught:
            task.result()
        self.assertEqual(caught.exception.code, "deployment_cooling_down")
        self.assertEqual(caught.exception.retry_after_ms, 300_000)

    async def test_a_temporarily_reduced_limit_is_reported_when_waiting_fails(self):
        d = self.deployment(tpm=100_000, reduction_hold_seconds=600)
        first = self.admit(d, 10_000)
        await settle()
        d.observe(RateLimitHeaders(limit_tokens=20_000), first.result())

        queued = self.admit(d, 15_000, wait=30)
        await settle()
        await self.clock.advance(30)

        with self.assertRaises(AdmissionRejected) as caught:
            queued.result()
        self.assertEqual(
            caught.exception.diagnostics["reason"], "tpm_temporarily_reduced"
        )
        self.assertEqual(caught.exception.diagnostics["effective_tpm"], 20_000)
        self.assertEqual(d.counters["reductions_detected"], 1)

    async def test_a_waiter_resumes_when_the_reduction_expires(self):
        d = self.deployment(tpm=100_000, reduction_hold_seconds=30)
        first = self.admit(d, 0)
        await settle()
        d.observe(RateLimitHeaders(limit_tokens=20_000), first.result())

        queued = self.admit(d, 50_000)
        await settle()
        self.assertFalse(queued.done())

        await self.clock.advance(30)
        self.assertTrue(queued.done())


class SizeTests(AdmissionTestCase):
    def test_input_larger_than_the_whole_tpm_budget_is_refused_at_once(self):
        d = self.deployment(tpm=100_000)

        with self.assertRaises(AdmissionRejected) as caught:
            d.admission_cost(estimate(120_000, output=4_000))

        rejected = caught.exception
        self.assertEqual(
            (rejected.status, rejected.code), (413, "request_exceeds_tpm_budget")
        )
        self.assertEqual(
            {
                key: rejected.diagnostics[key]
                for key in (
                    "input_tokens",
                    "output_reserved",
                    "admission_cost",
                    "effective_tpm",
                    "context_tokens",
                    "reason",
                )
            },
            {
                "input_tokens": 120_000,
                "output_reserved": 4_000,
                "admission_cost": 124_000,
                "effective_tpm": 100_000,
                "context_tokens": None,
                "reason": "request_exceeds_tpm_budget",
            },
        )
        self.assertIn("admission model", rejected.message)
        self.assertIsNone(rejected.retry_after_ms)

    async def test_without_a_configured_tpm_azure_s_reported_limit_applies(self):
        d = self.deployment(tpm=None)
        running = await self.admitted(d, 1_000)
        d.observe(RateLimitHeaders(limit_tokens=10_000), running)

        # 7,000 of input and 4,096 of output: clamped, so it can still run.
        self.assertEqual(d.admission_cost(estimate(7_000, output=4_096)), 10_000)
        # The first report may already be a temporary reduction. It limits what
        # is reserved, but it cannot prove that 12,000 tokens will never fit.
        self.assertEqual(d.admission_cost(estimate(12_000)), 10_000)
        # A configured limit can.
        known = self.controller.deployment(
            "known", tpm=10_000, rpm=None, settings=AdmissionSettings()
        )
        with self.assertRaises(AdmissionRejected) as caught:
            known.admission_cost(estimate(12_000))
        self.assertEqual(caught.exception.code, "request_exceeds_tpm_budget")
        self.assertEqual(caught.exception.diagnostics["input_lower_bound"], 10_800)

        # A later, temporarily reduced limit does not become the whole budget.
        later = await self.admitted(d, 1_000)
        d.observe(RateLimitHeaders(limit_tokens=5_000), later)
        self.assertEqual(d.admission_cost(estimate(7_000)), 7_000)

    def test_only_the_output_reservation_is_clamped_to_the_budget(self):
        d = self.deployment(tpm=100_000)
        self.assertEqual(d.admission_cost(estimate(90_000, output=30_000)), 100_000)

    def test_an_uncertain_estimate_gets_a_tolerance_before_refusal(self):
        d = self.deployment(tpm=100_000)
        uncertain = estimate(110_000, confidence="default")
        # 110,000 less 10% is below the budget, so the request may still run.
        self.assertEqual(d.admission_cost(uncertain), 100_000)

    def test_context_window_overflow_is_a_separate_error(self):
        d = self.deployment(tpm=10_000_000, context_tokens=400_000)

        with self.assertRaises(AdmissionRejected) as caught:
            d.admission_cost(estimate(500_000))

        rejected = caught.exception
        self.assertEqual(
            (rejected.status, rejected.code), (400, "context_length_exceeded")
        )
        self.assertEqual(rejected.diagnostics["context_tokens"], 400_000)
        self.assertIn("does not shorten", rejected.message)
        self.assertEqual(d.admission_cost(estimate(390_000)), 390_000)

    def test_remembered_context_alone_never_refuses_a_request(self):
        """Azure may compact it, so only the request's own text is certain."""
        d = self.deployment(tpm=100_000, context_tokens=120_000)
        continued = estimate(151_000, prior=150_000, continuation="known")

        self.assertEqual(d.admission_cost(continued), 100_000)
        # The same size in the request itself is refused.
        with self.assertRaises(AdmissionRejected) as caught:
            d.admission_cost(estimate(151_000))
        self.assertEqual(caught.exception.code, "context_length_exceeded")

    def test_server_side_truncation_is_not_refused_for_its_length(self):
        d = self.deployment(tpm=10_000_000, context_tokens=400_000)
        truncating = replace(estimate(500_000), server_truncation=True)

        self.assertEqual(d.admission_cost(truncating), 500_000)


class MarginTests(AdmissionTestCase):
    async def test_the_safety_margin_is_not_taken_as_counted_by_azure(self):
        d = self.deployment(tpm=100_000)
        margined = replace(estimate(20_000), input_reserved=22_000)
        running = await d.admit(
            margined,
            d.admission_cost(margined),
            flow="-",
            arrival=self.controller.next_arrival(),
            deadline=self.clock.now() + 60,
            call_id=None,
        )

        # Azure counted our 20,000 and 30,000 of another client's.
        d.observe(
            RateLimitHeaders(limit_tokens=100_000, remaining_tokens=50_000), running
        )

        self.assertEqual(d.budget.external_at(self.clock.now())[0], 30_000)


class ReservationTests(AdmissionTestCase):
    async def test_failure_outcomes_release_what_azure_did_not_use(self):
        d = self.deployment(tpm=100_000, rpm=1_000, rpm_intervals_seconds=[])
        now = self.clock.now

        rejected = await self.admitted(d, 10_000)
        d.settle_rejected(rejected)
        self.assertEqual(
            (d.budget.tokens_used(now()), d.budget.requests_used(now(), 60)), (0, 1)
        )

        unsent = await self.admitted(d, 10_000)
        d.release_unsent(unsent)
        # Only the rejected request reached Azure and keeps its request slot.
        self.assertEqual(d.budget.requests_used(now(), 60), 1)
        self.assertEqual(d.budget.tokens_used(now()), 0)

        self.assertEqual(self.controller.reservations, {})

    async def test_settle_failed_keeps_the_input_reservation(self):
        d = self.deployment(tpm=100_000)
        reservation = await self.admitted(d, 8_000)
        reservation.charge.tokens = 12_000  # input 8,000 plus output 4,000
        d.settle_failed(reservation, azure_may_be_working=False)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 8_000)

    async def test_abandoned_requests_keep_their_charge_until_usage_or_lease(self):
        d = self.deployment(tpm=100_000, reservation_lease_seconds=600)
        abandoned = await self.admitted(d, 20_000, call_id="call-1")
        d.abandon(abandoned)

        self.assertIs(self.controller.by_call_id["call-1"], abandoned)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 20_000)

        # Usage that arrives later still settles it.
        d.settle_success(abandoned, 5_000, 1_000, None)
        self.assertNotIn("call-1", self.controller.by_call_id)
        self.assertEqual(d.counters["cancelled_in_flight"], 1)

        forgotten = await self.admitted(d, 1_000, call_id="call-2")
        forgotten.state = "streaming"
        await self.clock.advance(601)
        self.controller.expire_leases(self.clock.now())
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["lease_expired"], 1)

    async def test_settling_twice_has_no_effect(self):
        d = self.deployment(tpm=100_000)
        reservation = await self.admitted(d, 10_000)
        d.settle_success(reservation, 1_000, 0, None)
        d.settle_success(reservation, 50_000, 0, None)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1_000)


class ReportingTests(AdmissionTestCase):
    async def test_snapshot_shows_limits_queue_reservations_and_estimator(self):
        d = self.deployment(tpm=10_000, rpm=100)
        running = self.admit(d, 10_000, call_id="c")
        self.admit(d, 5_000, flow="other")
        await settle()
        d.observe(
            RateLimitHeaders(
                limit_tokens=10_000, remaining_tokens=0, remaining_requests=99
            ),
            running.result(),
        )

        snapshot = self.controller.snapshot()["deployments"]["astra"]

        self.assertEqual(snapshot["configured"], {"tpm": 10_000, "rpm": 100})
        self.assertEqual(snapshot["local"]["tokens_used"], 10_000)
        self.assertEqual(snapshot["local"]["tokens_used_60s"], 10_000)
        self.assertEqual(snapshot["local"]["window_seconds"], 60.0)
        self.assertEqual(snapshot["azure"]["remaining_tokens"], 0)
        self.assertEqual(snapshot["queue"]["depth"], 1)
        self.assertEqual(snapshot["queue"]["head_blocked_by"], "tpm")
        self.assertEqual(snapshot["queue"]["next_admission_in_seconds"], 60.0)
        self.assertEqual(snapshot["reservations"]["active"], 1)
        self.assertEqual(snapshot["counters"]["queued"], 1)
        self.assertIn("input_ratio", snapshot["estimator"])
        self.assertEqual(snapshot["settings"]["max_queue"], 64)

    def test_flow_keys_are_hashed_and_default_to_one_shared_flow(self):
        key = admission.flow_key({"prompt_cache_key": "conversation-123"})
        self.assertEqual(len(key), 12)
        self.assertNotIn("conversation", key)
        self.assertEqual(admission.flow_key({}), admission.ANONYMOUS_FLOW)
        self.assertEqual(admission.flow_key({"prompt_cache_key": ""}), "-")

    async def test_every_refusal_is_logged_with_its_code(self):
        d = self.deployment(tpm=1_000, max_queue=1)
        with self.assertLogs("foundry.admission", "WARNING") as logs:
            with self.assertRaises(AdmissionRejected):
                d.admission_cost(estimate(5_000))
            await self.admitted(d, 1_000)
            tasks = [self.admit(d, 1_000, wait=1) for _ in range(2)]
            await self.clock.advance(1)
            d.cooldown(60_000)
            tasks.append(self.admit(d, 1, wait=1))
            await asyncio.gather(*tasks, return_exceptions=True)

        for code in (
            "request_exceeds_tpm_budget",
            "queue_full",
            "queue_timeout",
            "deployment_cooling_down",
        ):
            self.assertEqual(sum(f'"{code}"' in line for line in logs.output), 1, code)

    def test_events_are_json_without_request_contents(self):
        with self.assertLogs("foundry.admission", "WARNING") as logs:
            admission.event(30, "upstream_429", deployment="astra", kind="tpm")
        self.assertIn('"event": "upstream_429"', logs.output[0])


class SettingsTests(unittest.TestCase):
    def test_policy_defaults_merge_with_deployment_overrides(self):
        policy = {
            "max_wait_seconds": 60,
            "rpm_intervals_seconds": [10],
            "deployments": {"Astra": {"context_tokens": 400_000, "max_queue": 8}},
        }

        astra = settings_for(policy, "astra")
        sol = settings_for(policy, "sol")

        assert astra is not None and sol is not None
        self.assertEqual(
            (astra.max_wait_seconds, astra.context_tokens, astra.max_queue),
            (60.0, 400_000, 8),
        )
        self.assertEqual(astra.rpm_intervals_seconds, (10.0,))
        self.assertEqual((sol.context_tokens, sol.max_queue), (None, 64))
        self.assertIsNone(settings_for(None, "astra"))
        self.assertEqual(
            AdmissionSettings.from_mapping(astra.as_dict()), astra
        )  # Round-trips through the generated configuration.

    def test_retries_default_to_five_and_can_be_zero_per_deployment(self):
        policy = {
            "deployments": {"Astra": {"max_retries": 0}, "sol": {"max_retries": 100}}
        }

        astra = settings_for(policy, "astra")
        sol = settings_for(policy, "sol")
        other = settings_for(policy, "other")

        assert astra is not None and sol is not None and other is not None
        self.assertEqual(
            (astra.max_retries, sol.max_retries, other.max_retries), (0, 100, 5)
        )
        self.assertEqual(AdmissionSettings().as_dict()["max_retries"], 5)

    def test_valid_zeros_and_empty_sections_are_kept(self):
        policy = {
            "max_wait_seconds": 0,
            "expected_output_tokens": 0,
            "image_tokens": 0,
            "input_safety_margin": 0,
            "rpm_intervals_seconds": [],
            "deployments": None,  # The key with nothing under it.
        }
        settings = settings_for(policy, "astra")
        assert settings is not None
        self.assertEqual(
            (
                settings.max_wait_seconds,
                settings.expected_output_tokens,
                settings.image_tokens,
                settings.input_safety_margin,
            ),
            (0, 0, 0, 0),
        )
        # No short windows: only the minute limits requests.
        budget = foundry_budget.DeploymentBudget(
            tpm=None, rpm=60, rpm_intervals=settings.rpm_intervals_seconds
        )
        self.assertEqual(budget.request_limits(0.0), [(60.0, 60)])

    def test_the_merged_policy_rejects_what_the_startup_check_does(self):
        policies: list[Any] = [
            [],
            {"deployments": []},
            {"deployments": ""},
            {"deployments": 0},
            {"deployments": {"A": {}, "a": {}}},
            {"deployments": {"a": []}},
            {"deployments": {None: {}}},
            {1: 2, "x": 3},
        ]
        for policy in policies:
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                settings_for(policy, "unrelated")

    def test_invalid_settings_name_the_key(self):
        for values, fragment in (
            ({"max_queue": 0}, "max_queue"),
            ({"max_queue": True}, "max_queue"),
            ({"max_wait_seconds": "soon"}, "max_wait_seconds"),
            ({"max_retries": -1}, "max_retries"),
            ({"max_retries": 101}, "max_retries"),
            ({"max_retries": True}, "max_retries"),
            ({"max_retries": False}, "max_retries"),
            ({"max_retries": 2.0}, "max_retries"),
            ({"max_retries": "3"}, "max_retries"),
            ({"max_retries": None}, "max_retries"),
            ({"output_reservation": "all"}, "output_reservation"),
            ({"rpm_intervals_seconds": [60]}, "rpm_intervals_seconds"),
            ({"input_safety_margin": 2}, "input_safety_margin"),
            ({"surprise": 1}, "Unknown"),
        ):
            with (
                self.subTest(values=values),
                self.assertRaisesRegex(ValueError, fragment),
            ):
                AdmissionSettings.from_mapping(values)
