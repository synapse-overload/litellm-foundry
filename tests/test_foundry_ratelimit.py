from dataclasses import replace
from datetime import UTC, datetime
from email.utils import format_datetime
import unittest

from foundry_local_proxy import foundry_ratelimit as ratelimit
from foundry_local_proxy.foundry_ratelimit import RateLimitHeaders, ThrottleKind

WALL = 1_800_000_000.0


class HeaderParsingTests(unittest.TestCase):
    def test_reads_every_documented_header_through_litellm_prefixes(self):
        raw = {
            "llm_provider-x-ratelimit-limit-tokens": "150000",
            "X-RateLimit-Remaining-Tokens": "149984",
            "x-ratelimit-reset-tokens": "12",
            "x-ratelimit-limit-requests": "60",
            "x-ratelimit-remaining-requests": "59",
            "x-ratelimit-reset-requests": "6m0s",
            "retry-after-ms": "2000",
            "Retry-After": "3",
        }

        parsed = ratelimit.parse_rate_limit_headers(
            ratelimit.normalize_headers(raw), WALL
        )

        self.assertEqual(
            parsed,
            RateLimitHeaders(
                limit_tokens=150000,
                remaining_tokens=149984,
                reset_tokens=12.0,
                limit_requests=60,
                remaining_requests=59,
                reset_requests=60.0,  # Six minutes is capped at one window.
                retry_after_ms=3000,  # The longer hint wins.
            ),
        )

    def test_missing_and_malformed_headers_become_none(self):
        raw = {
            "x-ratelimit-limit-tokens": "0",  # A zero limit is not a limit.
            "x-ratelimit-remaining-tokens": "-5",
            "x-ratelimit-reset-tokens": "soon",
            "x-ratelimit-remaining-requests": "1e3",
            "x-ratelimit-reset-requests": "nan",
            "retry-after-ms": "later",
            "retry-after": "Thu, 99 Foo 2026",
        }

        parsed = ratelimit.parse_rate_limit_headers(raw, WALL)

        self.assertEqual(parsed, RateLimitHeaders())
        self.assertFalse(parsed.any_budget())
        self.assertEqual(
            ratelimit.parse_rate_limit_headers({}, WALL), RateLimitHeaders()
        )
        self.assertEqual(ratelimit.normalize_headers(None), {})
        self.assertEqual(ratelimit.normalize_headers({"x": object()}), {})

    def test_durations_accept_bare_seconds_and_unit_strings(self):
        cases = {
            "1": 1.0,
            "1.5": 1.5,
            "20ms": 0.02,
            "1m30s": 60.0,
            "45s": 45.0,
            " 7 ": 7.0,
        }
        for text, seconds in cases.items():
            with self.subTest(text=text):
                parsed = ratelimit.parse_duration(text)
                assert parsed is not None
                self.assertAlmostEqual(parsed, seconds)

        for text in ("", "-1", "inf", "5x", "s", "1m30"):
            with self.subTest(text=text):
                self.assertIsNone(ratelimit.parse_duration(text))

    def test_http_date_hint_is_relative_to_the_injected_wall_clock(self):
        date = format_datetime(datetime.fromtimestamp(1101, tz=UTC), usegmt=True)

        self.assertEqual(
            ratelimit.retry_delay_ms({"Retry-After": date}, 1000.5), 100500
        )
        self.assertEqual(ratelimit.retry_delay_ms({"Retry-After": date}, 2000), 0)

    def test_retry_headers_round_seconds_up(self):
        self.assertEqual(
            ratelimit.retry_headers(1001),
            {"retry-after-ms": "1001", "retry-after": "2"},
        )


class MalformedHeaderTests(unittest.TestCase):
    def test_an_oversized_number_does_not_hide_its_valid_siblings(self):
        """Python refuses to convert 4,400 digits; upstream input may hold them."""
        huge = "9" * 4_400
        valid = {
            "x-ratelimit-limit-tokens": "1000",
            "x-ratelimit-remaining-tokens": "400",
            "x-ratelimit-reset-tokens": "5",
            "x-ratelimit-limit-requests": "60",
            "x-ratelimit-remaining-requests": "59",
            "x-ratelimit-reset-requests": "1",
            "retry-after-ms": "1500",
        }
        fields = {
            "x-ratelimit-limit-tokens": "limit_tokens",
            "x-ratelimit-remaining-tokens": "remaining_tokens",
            "x-ratelimit-reset-tokens": "reset_tokens",
            "x-ratelimit-limit-requests": "limit_requests",
            "x-ratelimit-remaining-requests": "remaining_requests",
            "x-ratelimit-reset-requests": "reset_requests",
            "retry-after-ms": "retry_after_ms",
        }
        whole = ratelimit.parse_rate_limit_headers(valid, 0.0)
        for name, field in fields.items():
            with self.subTest(name):
                parsed = ratelimit.parse_rate_limit_headers({**valid, name: huge}, 0.0)
                self.assertEqual(parsed, replace(whole, **{field: None}))

    def test_an_absurd_hint_is_ignored_and_a_long_one_is_kept(self):
        day = 24 * 60 * 60
        hints = {
            str(day): day * 1000,  # Azure documents daily quotas.
            "9" * 4_400: 0,
            "9" * 14: 0,
            "Fri, 31 Dec 9999 23:59:59 GMT": 0,
        }
        for value, expected in hints.items():
            with self.subTest(value=value[:20]):
                delay = ratelimit.retry_delay_ms({"retry-after": value}, 0.0)
                self.assertEqual(delay, expected)
        # The longer of two usable hints still wins over an unusable one.
        both = {"retry-after": "9" * 4_400, "retry-after-ms": "2500"}
        self.assertEqual(ratelimit.retry_delay_ms(both, 0.0), 2_500)


class MillisecondHintTests(unittest.TestCase):
    """``x-ms-retry-after-ms`` counts milliseconds, like ``retry-after-ms``."""

    def test_the_azure_header_is_read_in_milliseconds_in_any_spelling(self):
        for name in (
            "x-ms-retry-after-ms",
            "X-MS-Retry-After-MS",
            "llm_provider-x-ms-retry-after-ms",
            "LLM_Provider-X-Ms-Retry-After-Ms",
        ):
            with self.subTest(name=name):
                self.assertEqual(ratelimit.retry_delay_ms({name: "2500"}, WALL), 2500)

    def test_the_longest_valid_hint_wins_across_names_and_prefixes(self):
        raw = {
            "retry-after": "2",
            "llm_provider-retry-after": "9",
            "retry-after-ms": "1500",
            "x-ms-retry-after-ms": "4000",
            "llm_provider-x-ms-retry-after-ms": "3000",
        }
        self.assertEqual(ratelimit.retry_delay_ms(raw, WALL), 9000)

    def test_normalizing_headers_keeps_conflicting_hints(self):
        """The prefixed copy of a hint must not hide a longer one."""
        raw = {"Retry-After": "2", "llm_provider-retry-after": "30", "x": "1"}

        headers = ratelimit.normalize_headers(raw)

        self.assertEqual(headers["x"], "1")
        self.assertEqual(ratelimit.retry_delay_ms(headers, WALL), 30_000)
        # Identical copies stay one value.
        same = ratelimit.normalize_headers({"retry-after": "2", "Retry-After": "2"})
        self.assertEqual(same["retry-after"], "2")

    def test_malformed_millisecond_hints_count_as_none(self):
        for value in ("1.5", "-5", "soon", "", "1e3", "9" * 4_400, "604800001"):
            for name in ("retry-after-ms", "x-ms-retry-after-ms"):
                with self.subTest(name=name, value=value[:12]):
                    self.assertEqual(ratelimit.retry_delay_ms({name: value}, WALL), 0)
        # A date is only meaningful for retry-after.
        date = format_datetime(datetime.fromtimestamp(WALL + 5, tz=UTC), usegmt=True)
        self.assertEqual(
            ratelimit.retry_delay_ms({"x-ms-retry-after-ms": date}, WALL), 0
        )
        # The longest valid hint survives an unreadable one.
        mixed = {"x-ms-retry-after-ms": "nonsense", "retry-after": "3"}
        self.assertEqual(ratelimit.retry_delay_ms(mixed, WALL), 3000)

    def test_the_hint_reaches_the_parsed_headers(self):
        parsed = ratelimit.parse_rate_limit_headers(
            ratelimit.normalize_headers({"X-Ms-Retry-After-Ms": "1234"}), WALL
        )
        self.assertEqual(parsed.retry_after_ms, 1234)

    def test_retry_headers_are_recognized_in_any_case_and_with_any_prefix(self):
        for name in (
            "Retry-After",
            "llm_provider-retry-after-ms",
            "LLM_PROVIDER-X-MS-RETRY-AFTER-MS",
        ):
            self.assertTrue(ratelimit.is_retry_header(name), name)
        for other in ("x-ratelimit-reset-tokens", "retry-after-x", 5, None):
            self.assertFalse(ratelimit.is_retry_header(other), other)


class ClassificationTests(unittest.TestCase):
    def classify(self, message="", **headers):
        return ratelimit.classify_throttle(
            message,
            RateLimitHeaders(**headers),
            configured_tpm=100_000,
            configured_rpm=100,
        )

    def test_distinguishes_tokens_requests_capacity_and_reductions(self):
        self.assertEqual(
            self.classify("Requests have exceeded token rate limit of your tier."),
            ThrottleKind.TOKENS,
        )
        self.assertEqual(
            self.classify("Requests have exceeded call rate limit of your tier."),
            ThrottleKind.REQUESTS,
        )
        self.assertEqual(
            self.classify("System is experiencing high demand."), ThrottleKind.CAPACITY
        )
        self.assertEqual(
            self.classify("The service is temporarily unable to process your request."),
            ThrottleKind.CAPACITY,
        )
        # Azure's generic wording carries no kind; the headers decide.
        self.assertEqual(
            self.classify("Rate limit is exceeded.", remaining_tokens=0),
            ThrottleKind.TOKENS,
        )
        self.assertEqual(
            self.classify("throttled", remaining_tokens=0), ThrottleKind.TOKENS
        )
        self.assertEqual(
            self.classify("throttled", remaining_requests=0), ThrottleKind.REQUESTS
        )
        self.assertEqual(self.classify("throttled"), ThrottleKind.OTHER)

    def test_reported_limit_below_configuration_is_a_reduction(self):
        self.assertEqual(
            self.classify("exceeded token rate limit", limit_tokens=40_000),
            ThrottleKind.REDUCED_LIMIT,
        )
        self.assertEqual(
            self.classify("x", limit_requests=10), ThrottleKind.REDUCED_LIMIT
        )
        # The configured limit itself is not a reduction.
        self.assertEqual(
            self.classify("exceeded token rate limit", limit_tokens=100_000),
            ThrottleKind.TOKENS,
        )

    def test_quota_wording_that_mentions_capacity_stays_a_token_limit(self):
        self.assertEqual(
            self.classify("Exceeded token rate limit; request more capacity."),
            ThrottleKind.TOKENS,
        )


class BackoffTests(unittest.TestCase):
    def test_exponential_with_equal_jitter_and_a_cap(self):
        def delay(attempt, uniform):
            return ratelimit.backoff_delay_ms(attempt, lambda: uniform)

        self.assertEqual(
            [delay(n, 0.0) for n in (1, 2, 3, 4)], [1000, 2000, 4000, 8000]
        )
        self.assertEqual([delay(n, 1.0) for n in (1, 2, 3)], [2000, 4000, 8000])
        self.assertEqual(delay(10, 0.0), 30_000)
        self.assertEqual(delay(10, 1.0), 60_000)
        self.assertEqual(delay(10_000, 1.0), 60_000)
