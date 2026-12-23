import math
import random
import unittest

from foundry_local_proxy import foundry_budget
from foundry_local_proxy.foundry_budget import DeploymentBudget
from foundry_local_proxy.foundry_ratelimit import RateLimitHeaders

FLOW = "-"


def budget(tpm=100_000, rpm=600, **options):
    """A budget with exact one-minute windows, so the arithmetic stays readable."""
    options.setdefault("expiry_guard", 0.0)
    return DeploymentBudget(tpm=tpm, rpm=rpm, **options)


class WindowTests(unittest.TestCase):
    def test_capacity_returns_sixty_seconds_after_each_charge_not_at_a_utc_minute(self):
        b = budget(rpm=None)
        # 59.5 s past a UTC minute boundary, then just after it.
        first = b.charge(60_000, 119.5, FLOW)
        b.charge(40_000, 120.5, FLOW)

        self.assertEqual(b.blocker(1, 121.0), "tpm")
        # The UTC boundary at 180 s is irrelevant; each charge ages out on its own.
        self.assertEqual(b.next_fit_time(1, 121.0), first.time + 60)
        self.assertEqual(b.next_fit_time(50_000, 121.0), 179.5)
        self.assertEqual(b.next_fit_time(60_001, 121.0), 180.5)
        self.assertIsNone(b.blocker(60_000, 179.5))

    def test_charges_outlive_the_minute_by_a_guard_for_network_delay(self):
        b = DeploymentBudget(tpm=10_000, rpm=60)  # The default guard.
        b.charge(10_000, 0.0, FLOW)

        self.assertEqual(b.blocker(1, 60.5), "tpm")
        self.assertEqual(b.next_fit_time(1, 30.0), 61.0)
        self.assertEqual(b.request_limits(0.0)[0], (60.0, 60))
        self.assertEqual(b.widths[0], 61.0)

    def test_short_windows_keep_a_proportional_guard(self):
        b = DeploymentBudget(tpm=None, rpm=600)  # 10 per second, guard 50 ms.
        for index in range(10):
            b.charge(1, index * 0.1, FLOW)

        # Ten requests sit in the first second; the eleventh waits 1.05 s
        # after the first, not 1.0 s.
        self.assertEqual(b.blocker(1, 1.0), "rpm-1s")
        self.assertAlmostEqual(b.next_fit_time(1, 0.95), 1.05)

    def test_tpm_exhaustion_does_not_consume_request_capacity(self):
        b = budget(tpm=10_000, rpm=600)
        b.charge(10_000, 0.0, FLOW)

        self.assertEqual(b.blocker(1, 5.0), "tpm")
        self.assertIsNone(b.blocker(0, 5.0))  # A request with no token cost still fits.
        self.assertEqual(b.requests_used(5.0, 60), 1)

    def test_rpm_exhaustion_is_independent_of_tokens(self):
        b = budget(tpm=10_000_000, rpm=60, rpm_intervals=())
        for second in range(60):
            b.charge(1, float(second), FLOW)

        self.assertEqual(b.tokens_used(59.5), 60)
        self.assertEqual(b.blocker(1, 59.5), "rpm-60s")
        self.assertEqual(b.next_fit_time(1, 59.5), 60.0)

    def test_bursts_are_paced_by_one_and_ten_second_windows(self):
        b = budget(tpm=None, rpm=600)  # 10 per second, 100 per 10 seconds.
        limits = dict(b.request_limits(0.0))
        self.assertEqual(limits, {60.0: 600, 1.0: 10, 10.0: 100})

        admitted_at = []
        now = 0.0
        for _ in range(130):
            now = b.next_fit_time(1, now)
            b.charge(1, now, FLOW)
            admitted_at.append(now)

        per_second = [sum(1 for t in admitted_at if s <= t < s + 1) for s in range(13)]
        self.assertTrue(all(count <= 10 for count in per_second), per_second)
        for start in range(4):
            window = [t for t in admitted_at if start <= t < start + 10]
            self.assertLessEqual(len(window), 100)
        # The eleventh request waits for the first second to pass.
        self.assertEqual(admitted_at[10], 1.0)

    def test_a_promised_start_survives_float_rounding(self):
        """1134.4 + 1.05 is 1135.45, yet a charge at 1134.4 is younger than
        1.05 s then, in floating point: the promised time must really fit."""
        b = DeploymentBudget(tpm=None, rpm=600)  # 10 per second, 50 ms guard.
        for _ in range(10):
            b.charge(1, 1134.4, FLOW)

        promised = b.next_fit_time(1, 1134.5)

        self.assertIsNone(b.blocker(1, promised))
        self.assertLess(promised, 1135.46)

    def test_reported_usage_ends_at_the_promised_moment_too(self):
        """(t + 60) - t is often just below 60 in floating point."""
        rng = random.Random(5)
        for _ in range(500):
            b = budget(tpm=100, rpm=10, rpm_intervals=())
            charge = b.charge(100, rng.random() * 10_000, FLOW)
            promised = b.next_fit_time(100, charge.time)
            self.assertEqual(b.tokens_used(promised), 0)
            self.assertEqual(b.requests_used(promised, b.minute), 0)

    def test_short_windows_allow_at_least_one_request(self):
        b = budget(tpm=None, rpm=6)
        self.assertEqual(dict(b.request_limits(0.0)), {60.0: 6, 1.0: 1, 10.0: 1})

        b.charge(1, 0.0, FLOW)
        self.assertEqual(b.blocker(1, 5.0), "rpm-10s")
        self.assertEqual(b.next_fit_time(1, 5.0), 10.0)

    def test_refunds_and_settlement_change_future_capacity(self):
        b = budget(tpm=10_000, rpm=None)
        held = b.charge(8_000, 0.0, FLOW)
        self.assertEqual(b.blocker(5_000, 1.0), "tpm")

        held.tokens = 1_000  # Settled below its reservation.
        self.assertIsNone(b.blocker(5_000, 1.0))

        b.remove(held)
        self.assertEqual(b.tokens_used(1.0), 0)
        b.remove(held)  # Removing twice is harmless.

    def test_cooldown_blocks_everything_and_a_later_one_wins(self):
        b = budget()
        b.cooldown(30.0)
        b.cooldown(10.0)
        self.assertEqual(b.blocker(1, 29.0), "cooldown")
        self.assertEqual(b.next_fit_time(1, 0.0), 30.0)

    def test_unknown_limits_do_not_restrict(self):
        b = budget(tpm=None, rpm=None)
        b.charge(10**9, 0.0, FLOW)
        self.assertIsNone(b.blocker(10**9, 0.0))

    def test_a_cost_above_the_limit_never_fits(self):
        b = budget(tpm=1_000, rpm=None)
        self.assertEqual(b.next_fit_time(1_001, 0.0), math.inf)


class AzureObservationTests(unittest.TestCase):
    def test_remaining_tokens_include_charges_azure_had_not_seen(self):
        b = budget(tpm=100_000, rpm=None)
        observed = b.charge(1_000, 0.0, FLOW)
        b.charge(30_000, 0.5, FLOW)  # Admitted after the observed request.

        b.observe(
            RateLimitHeaders(remaining_tokens=50_000, reset_tokens=20.0),
            observed.seq,
            1.0,
        )

        # Locally 69,000 tokens remain, but Azure leaves 50,000 - 30,000.
        self.assertEqual(b.blocker(20_001, 1.0), "azure-tpm")
        self.assertIsNone(b.blocker(20_000, 1.0))
        # At Azure's reset only the local window applies.
        self.assertEqual(b.next_fit_time(60_000, 1.0), 21.0)

    def test_without_a_reset_unexplained_usage_is_held_for_a_window(self):
        b = budget(tpm=60_000, rpm=None)
        observed = b.charge(0, 0.0, FLOW)
        # Azure counted 60,000 tokens this proxy never sent.
        b.observe(RateLimitHeaders(remaining_tokens=0), observed.seq, 0.0)

        # Steady outside traffic keeps the window as full as it was.
        self.assertEqual(b.blocker(5_000, 59.0), "azure-tpm")
        self.assertIsNone(b.blocker(5_000, 60.0))
        self.assertEqual(b.next_fit_time(5_000, 0.0), 60.0)

    def test_headers_are_compared_with_the_window_when_azure_saw_them(self):
        """A slow response describes Azure's counter when the request arrived."""
        b = budget(tpm=100_000, rpm=None)
        early = b.charge(30_000, 0.0, FLOW)
        early.settled = True
        slow = b.charge(10_000, 50.0, FLOW, input_tokens=10_000)

        # Read at t=70, but Azure answered at t=50, with the early charge
        # still in its window: 40,000 of ours, nobody else's.
        b.observe(
            RateLimitHeaders(limit_tokens=100_000, remaining_tokens=60_000),
            slow.seq,
            70.0,
            sent_at=50.0,
        )

        self.assertEqual(b.external_at(70.0)[0], 0)

    def test_own_charges_leave_on_schedule_when_azure_saw_all_of_them(self):
        """Azure's "0 remaining" must not delay capacity this proxy can account for."""
        b = budget(tpm=60_000, rpm=None)
        for _ in range(5):
            b.charge(10_200, 0.5, FLOW)
        newest = b.charge(10_200, 60.4, FLOW)
        b.observe(
            RateLimitHeaders(limit_tokens=60_000, remaining_tokens=0), newest.seq, 60.4
        )

        self.assertEqual(b.external_at(60.4), (0.0, 0.0))
        # When the five early charges leave at 60.5, four more requests fit.
        self.assertEqual(b.next_fit_time(4 * 11_000, 60.4), 60.5)

    def test_external_traffic_lowers_admission_and_is_reported(self):
        b = budget(tpm=100_000, rpm=None)
        mine = b.charge(10_000, 0.0, FLOW)

        # Azure has counted 70,000 tokens; this proxy sent only 10,000.
        b.observe(
            RateLimitHeaders(limit_tokens=100_000, remaining_tokens=30_000),
            mine.seq,
            0.2,
        )

        self.assertEqual(b.external_at(0.2)[0], 60_000)
        self.assertEqual(b.blocker(40_000, 0.2), "azure-tpm")
        snapshot = b.snapshot(0.2)
        self.assertEqual(snapshot["azure"]["unexplained_tokens"], 60_000)
        self.assertEqual(snapshot["local"]["tokens_remaining"], 90_000)
        self.assertEqual(snapshot["azure"]["tokens_available_now"], 30_000)

    def test_an_older_response_does_not_overwrite_a_newer_observation(self):
        b = budget(tpm=100_000, rpm=100)
        old = b.charge(1_000, 0.0, FLOW)
        new = b.charge(1_000, 0.1, FLOW)

        b.observe(
            RateLimitHeaders(
                remaining_tokens=5_000, remaining_requests=1, reset_tokens=30
            ),
            new.seq,
            1.0,
        )
        result = b.observe(
            RateLimitHeaders(remaining_tokens=90_000, remaining_requests=90),
            old.seq,
            1.1,
        )

        self.assertTrue(result.stale)
        # Azure had seen 2,000 tokens of ours and left 5,000 of 100,000.
        self.assertEqual(b.external_at(1.1)[0], 93_000)
        self.assertEqual(b.blocker(6_000, 1.1), "azure-tpm")

    def test_missing_headers_leave_the_model_unchanged(self):
        b = budget()
        charge = b.charge(10, 0.0, FLOW)
        result = b.observe(RateLimitHeaders(retry_after_ms=500), charge.seq, 0.0)

        self.assertFalse(result.stale)
        self.assertIsNone(b.external_tokens)
        self.assertEqual(b.latest_observed_seq, 0)

    def test_request_bound_from_remaining_requests(self):
        b = budget(tpm=None, rpm=100, rpm_intervals=())
        charge = b.charge(0, 0.0, FLOW)
        b.observe(
            RateLimitHeaders(remaining_requests=0, reset_requests=2.0), charge.seq, 0.0
        )
        self.assertEqual(b.blocker(0, 1.0), "azure-rpm")
        self.assertEqual(b.next_fit_time(0, 0.0), 2.0)


class AzureLimitTests(unittest.TestCase):
    def test_a_local_cap_is_not_charged_for_other_clients_usage(self):
        """Other clients use Azure's limit, not this proxy's lower cap."""
        b = budget(tpm=100_000, rpm=None)  # Local cap below Azure's 1M.
        mine = b.charge(1_000, 0.0, FLOW)
        b.observe(
            RateLimitHeaders(limit_tokens=1_000_000, remaining_tokens=399_000),
            mine.seq,
            0.5,
        )

        self.assertEqual(b.external_at(0.5)[0], 600_000)
        self.assertIsNone(b.blocker(10_000, 0.5))
        self.assertEqual(b.blocker(99_001, 0.5), "tpm")  # The cap still binds.
        # Only when Azure itself runs short does the external usage matter.
        self.assertEqual(b.blocker(99_000, 0.5), None)
        self.assertEqual(b.azure_tpm(0.5), 1_000_000)

    def test_external_usage_binds_once_azure_is_nearly_full(self):
        b = budget(tpm=100_000, rpm=None)
        mine = b.charge(1_000, 0.0, FLOW)
        b.observe(
            RateLimitHeaders(limit_tokens=1_000_000, remaining_tokens=50_000),
            mine.seq,
            0.5,
        )

        # 949,000 tokens of others plus 1,000 of ours leave 50,000.
        self.assertEqual(b.blocker(50_001, 0.5), "azure-tpm")
        self.assertIsNone(b.blocker(49_000, 0.5))

    def test_in_flight_output_reservations_do_not_hide_other_clients(self):
        """Azure has counted only the input of a request still running."""
        b = budget(tpm=100_000, rpm=None)
        running = b.charge(30_000, 0.0, FLOW, input_tokens=10_000)
        # Azure counted our 10k input and 20k from someone else.
        b.observe(
            RateLimitHeaders(limit_tokens=100_000, remaining_tokens=70_000),
            running.seq,
            0.5,
        )
        self.assertEqual(b.external_at(0.5)[0], 20_000)

        # The stream ends with 2k of output.
        running.tokens, running.settled = 12_000, True
        # Azure has 68k left, so an 80k request must not be admitted.
        self.assertEqual(b.blocker(80_000, 1.0), "azure-tpm")
        self.assertIsNone(b.blocker(68_000, 1.0))

    def test_without_configured_limits_azure_reports_them(self):
        b = budget(tpm=None, rpm=None, rpm_intervals=())
        charge = b.charge(5_000, 0.0, FLOW)
        result = b.observe(
            RateLimitHeaders(
                limit_tokens=40_000,
                remaining_tokens=35_000,
                limit_requests=6,
                remaining_requests=5,
            ),
            charge.seq,
            0.0,
        )

        # Not a "reduction": there was nothing configured to reduce.
        self.assertFalse(result.reduction_started)
        self.assertIsNone(b.tpm_reduction)
        self.assertEqual(b.blocker(35_001, 0.0), "azure-tpm")
        self.assertEqual(b.next_fit_time(35_001, 0.0), 60.0)
        self.assertEqual(b.request_limits(0.0), [(60.0, 6)])

    def test_every_window_drops_a_charge_at_the_same_instant(self):
        b = budget(tpm=100, rpm=600)
        b.charge(100, 0.1, FLOW)
        edge = 0.1 + 60.0

        self.assertEqual(b.tokens_used(edge), 0)
        self.assertEqual(b.usage(edge).tokens, 0)
        self.assertEqual(b.usage(edge).requests[0], 0)
        self.assertIsNone(b.blocker(100, edge))
        # The log keeps it a little longer for late observations.
        b.prune(edge)
        self.assertEqual(len(b.charges), 1)
        b.prune(edge + foundry_budget.HISTORY_SECONDS)
        self.assertEqual(len(b.charges), 0)


class ObservationWindowTests(unittest.TestCase):
    def test_azure_s_own_window_is_one_minute(self):
        """The proxy keeps 61 s for itself, but Azure forgot the charge at 60 s."""
        b = DeploymentBudget(tpm=100_000, rpm=None)  # The default 1 s guard.
        old = b.charge(30_000, 0.0, FLOW)
        old.settled = old.reported = True
        mine = b.charge(10_000, 60.5, FLOW, input_tokens=10_000)

        # Azure counted 30,000: our 10,000 and 20,000 of someone else's.
        b.observe(
            RateLimitHeaders(limit_tokens=100_000, remaining_tokens=70_000),
            mine.seq,
            60.5,
        )

        self.assertEqual(b.external_at(60.5)[0], 20_000)

    def test_a_failed_request_s_reservation_does_not_hide_others(self):
        b = budget(tpm=100_000, rpm=None)
        timed_out = b.charge(40_000, 0.0, FLOW, input_tokens=10_000)
        # Ended without usage: the whole reservation stays charged.
        timed_out.settled = True
        probe = b.charge(1_000, 1.0, FLOW, input_tokens=1_000)

        # Azure counted 36,000: 11,000 certainly ours, 25,000 not.
        b.observe(
            RateLimitHeaders(limit_tokens=100_000, remaining_tokens=64_000),
            probe.seq,
            1.0,
        )

        self.assertEqual(b.external_at(1.0)[0], 25_000)

    def test_what_headers_reveal_is_dated_from_when_the_request_was_sent(self):
        """A slow response describes the past, so its usage also ends sooner."""
        b = budget(tpm=100_000, rpm=600, rpm_intervals=())
        slow = b.charge(0, 100.0, FLOW)

        b.observe(
            RateLimitHeaders(
                remaining_tokens=0,
                reset_tokens=30.0,
                remaining_requests=0,
                reset_requests=30.0,
            ),
            slow.seq,
            120.0,
            sent_at=100.0,
        )

        assert b.external_tokens is not None and b.external_requests is not None
        self.assertEqual(b.external_tokens.until, 130.0)
        self.assertEqual(b.external_requests.until, 130.0)
        self.assertEqual(b.external_at(129.9), (100_000, 599))
        self.assertEqual(b.external_at(130.0), (0.0, 0.0))


class LearnedLimitTests(unittest.TestCase):
    """Without configuration, Azure's own reports are all there is to go by."""

    def test_a_reduction_of_a_learned_limit_expires_like_any_other(self):
        b = budget(tpm=None, rpm=None, rpm_intervals=(), reduction_hold=120.0)
        b.observe(RateLimitHeaders(limit_tokens=5_000, limit_requests=300), 1, 0.0)
        reduced = RateLimitHeaders(limit_tokens=1_000, limit_requests=60)
        result = b.observe(reduced, 2, 0.0)

        self.assertTrue(result.reduction_started)
        self.assertEqual((b.effective_tpm(0.0), b.effective_rpm(0.0)), (1_000, 60))
        self.assertEqual(b.blocker(1_200, 119.0), "azure-tpm")
        # No further response is needed to recover.
        self.assertEqual(b.next_fit_time(1_200, 0.0), 120.0)
        self.assertEqual((b.effective_tpm(120.0), b.effective_rpm(120.0)), (5_000, 300))
        self.assertIsNone(b.blocker(5_000, 120.0))

    def test_a_confirmed_reduction_is_held_longer(self):
        b = budget(tpm=None, rpm=None, reduction_hold=120.0)
        for seq, tpm, at in ((1, 5_000, 0.0), (2, 1_000, 0.0), (3, 1_000, 100.0)):
            b.observe(RateLimitHeaders(limit_tokens=tpm), seq, at)
        self.assertEqual(b.effective_tpm(200.0), 1_000)
        self.assertEqual(b.effective_tpm(220.0), 5_000)


class ForecastTests(unittest.TestCase):
    def test_a_forecast_agrees_with_a_scan_of_the_windows(self):
        """Random budgets against the definition, at every moment that matters."""
        rng = random.Random(301)
        for _ in range(400):
            b = DeploymentBudget(tpm=1_000, rpm=rng.choice([60, 120, 180, 600]))
            now = 1_000.0
            for at in sorted(now - rng.random() * 75 for _ in range(rng.randrange(16))):
                tokens = rng.randrange(210)
                b.charge(tokens, at, FLOW, input_tokens=rng.randrange(tokens + 1))
            b.observe(
                RateLimitHeaders(
                    limit_tokens=rng.choice([800, 1_000, 1_500]),
                    remaining_tokens=rng.randrange(1_000),
                    reset_tokens=rng.random() * 60,
                ),
                len(b.charges) + 1,
                now,
            )
            forecast = b.forecast(now)
            cost = rng.randrange(1, 1_001)
            fit = forecast.next_fit(cost)

            moments = {now, *(c.time + w for c in b.charges for w in b.widths)}
            moments |= {b.external_tokens.until} if b.external_tokens else set()
            moments |= {b.tpm_reduction.until} if b.tpm_reduction else set()
            for at in sorted(t for t in moments if t >= now):
                # A forecast for later equals a fresh look at that time, and
                # the first moment without a blocker is the promised one.
                self.assertEqual(forecast.blocker(cost, at), b.blocker(cost, at))
                self.assertEqual(forecast.blocker(cost, at) is None, at >= fit)

    def test_running_requests_count_by_assumption(self):
        b = budget(tpm=1_000, rpm=None)
        b.charge(600, 0.0, FLOW, input_tokens=100)
        done = b.charge(50, 0.0, FLOW, input_tokens=10)
        done.settled = True
        forecast = b.forecast(1.0, likely_output=200)

        fits = {"least": 850, "likely": 650, "reserved": 350}
        for assume, cost in fits.items():
            with self.subTest(assume):
                self.assertIsNone(forecast.blocker(cost, assume=assume))
                self.assertEqual(forecast.blocker(cost + 1, assume=assume), "tpm")

    def test_delay_risk_is_the_share_of_settlements_that_would_be_spoiled(self):
        b = budget(tpm=50_000, rpm=None)
        b.charge(45_000, 0.0, FLOW, input_tokens=5_000)
        forecast = b.forecast(0.0, likely_output=4_000)  # 5,000 to 9,000 in use.

        # 42,000 fits while usage is at most 8,000; beside 1,000, at most 7,000.
        self.assertEqual(forecast.delay_risk(42_000, 0.0, 1_000), 0.25)
        # Beside 5,000, only below 3,000: every chance the head had is gone.
        self.assertEqual(forecast.delay_risk(42_000, 0.0, 5_000), 0.75)
        # What was let past earlier counts as well.
        self.assertEqual(forecast.delay_risk(42_000, 0.0, 1_000, 1_000), 0.5)
        # Nothing to spoil: the cost fits beside any likely output.
        self.assertEqual(forecast.delay_risk(30_000, 0.0, 5_000), 0.0)
        # The other request has left the window again by then.
        self.assertEqual(forecast.delay_risk(42_000, 60.0, 5_000), 0.0)


class ReductionTests(unittest.TestCase):
    def test_temporary_reduction_is_applied_refreshed_and_restored(self):
        b = budget(tpm=100_000, rpm=600, reduction_hold=120.0)
        first = b.charge(0, 0.0, FLOW)

        result = b.observe(RateLimitHeaders(limit_tokens=40_000), first.seq, 0.0)
        self.assertTrue(result.reduction_started)
        self.assertEqual(b.effective_tpm(0.0), 40_000)
        self.assertEqual(b.blocker(40_001, 0.0), "tpm")

        # A newer response confirms the reduction and extends it.
        second = b.charge(0, 100.0, FLOW)
        again = b.observe(RateLimitHeaders(limit_tokens=40_000), second.seq, 100.0)
        self.assertFalse(again.reduction_started)
        self.assertEqual(b.effective_tpm(200.0), 40_000)

        # Without confirmation it expires and the configured limit returns.
        self.assertEqual(b.effective_tpm(220.0), 100_000)
        self.assertEqual(b.next_fit_time(60_000, 150.0), 220.0)

    def test_azure_reporting_the_full_limit_restores_immediately(self):
        b = budget(tpm=100_000)
        first = b.charge(0, 0.0, FLOW)
        b.observe(RateLimitHeaders(limit_tokens=40_000), first.seq, 0.0)

        second = b.charge(0, 1.0, FLOW)
        result = b.observe(RateLimitHeaders(limit_tokens=100_000), second.seq, 1.0)

        self.assertTrue(result.reduction_cleared)
        self.assertEqual(b.effective_tpm(1.0), 100_000)

    def test_a_reported_limit_never_raises_the_configured_one(self):
        b = budget(tpm=100_000, rpm=600)
        charge = b.charge(0, 0.0, FLOW)
        b.observe(
            RateLimitHeaders(limit_tokens=500_000, limit_requests=5_000),
            charge.seq,
            0.0,
        )
        self.assertEqual(b.effective_tpm(0.0), 100_000)
        self.assertEqual(b.effective_rpm(0.0), 600)

    def test_rpm_reduction_tightens_short_windows(self):
        b = budget(tpm=None, rpm=600)
        charge = b.charge(0, 0.0, FLOW)
        b.observe(RateLimitHeaders(limit_requests=60), charge.seq, 0.0)
        self.assertEqual(dict(b.request_limits(0.0)), {60.0: 60, 1.0: 1, 10.0: 10})
