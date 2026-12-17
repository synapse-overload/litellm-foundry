import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any
import unittest
from unittest.mock import AsyncMock, patch

import httpx

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    import litellm
    from litellm.proxy import common_request_processing, proxy_server
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
    from litellm.router_utils.pre_call_checks.model_rate_limit_check import (
        ModelRateLimitingCheck,
    )
    from litellm.types.router import RouterRateLimitError

    from scripts import foundry_backoff as backoff
    from scripts import foundry_budget, foundry_proxy_server
    from scripts.foundry_admission import AdmissionSettings

from tests.fakes import FakeClock, settle

RATE_LIMIT_HEADERS = {
    "x-ratelimit-limit-tokens": "100000",
    "x-ratelimit-remaining-tokens": "90000",
    "x-ratelimit-reset-tokens": "30",
    "x-ratelimit-limit-requests": "600",
    "x-ratelimit-remaining-requests": "590",
}


def throttle(headers=None, message="throttled"):
    return litellm.RateLimitError(
        message,
        "azure",
        "astra",
        response=httpx.Response(
            429,
            request=httpx.Request("POST", "https://azure.example/openai/v1/responses"),
            headers=headers,
        ),
    )


def no_tokenizer():
    return None


class Completed:
    """A non-streamed Responses result, as LiteLLM returns it."""

    def __init__(self, response_id="resp_1", input_tokens=900, output_tokens=100):
        self.id = response_id
        self.usage = {"input_tokens": input_tokens, "output_tokens": output_tokens}
        self._hidden_params = {
            "additional_headers": {
                f"llm_provider-{k}": v for k, v in RATE_LIMIT_HEADERS.items()
            }
        }


class Stream:
    """A stream wrapper: headers are known, usage is not."""

    def __init__(self, headers=None):
        self._hidden_params = {
            "additional_headers": {
                f"llm_provider-{k}": v
                for k, v in (headers or RATE_LIMIT_HEADERS).items()
            }
        }


class BackoffTestCase(unittest.IsolatedAsyncioTestCase):
    auto_clock = True

    def setUp(self):
        self.enterContext(patch.object(foundry_budget, "EXPIRY_GUARD_SECONDS", 0.0))
        self.clock = FakeClock(auto=self.auto_clock)
        # Byte estimates keep the arithmetic of these tests readable; the
        # tokenizer has its own tests.
        self.handler = backoff.FoundryBackoff(
            self.clock, uniform=lambda: 0.0, jitter_ms=lambda: 0, tokenizer=no_tokenizer
        )
        self.enterContext(patch.object(backoff, "handler", self.handler))
        self.controller = self.handler.controller

    def use_real_tokenizer(self):
        """Refusals rely on counted text, so these tests need o200k_base."""
        self.handler = backoff.FoundryBackoff(
            self.clock, uniform=lambda: 0.0, jitter_ms=lambda: 0
        )
        self.enterContext(patch.object(backoff, "handler", self.handler))
        self.controller = self.handler.controller

    def configure(self, model="astra", tpm=100_000, rpm=600, **settings):
        return self.controller.deployment(
            model, tpm=tpm, rpm=rpm, settings=AdmissionSettings(**settings)
        )

    async def callback(self, call_id, response):
        await self.handler.async_log_success_event(
            {"litellm_call_id": call_id}, response, None, None
        )


class RetryTests(BackoffTestCase):
    async def test_azure_hint_delays_only_the_throttled_model(self):
        self.clock.auto = False
        azure = AsyncMock(
            side_effect=[throttle({"retry-after-ms": "2500", "Retry-After": "2"}), "ok"]
        )
        other = AsyncMock(return_value="other")

        first = asyncio.create_task(self.handler.run("astra", azure))
        await settle()
        self.assertEqual(await self.handler.run("sol", other), "other")
        self.assertEqual(azure.await_count, 1)

        second_call = AsyncMock(return_value="queued")
        second = asyncio.create_task(self.handler.run("astra", second_call))
        await settle()
        second_call.assert_not_awaited()

        await self.clock.advance(2.5)
        self.assertEqual(await first, "ok")
        self.assertEqual(await second, "queued")
        self.assertEqual(self.clock.sleeps, [2.5])

    async def test_wait_budget_keeps_last_error_and_retry_headers(self):
        last = throttle({"retry-after-ms": "300000"})
        azure = AsyncMock(side_effect=[throttle({"retry-after": "90"}), last])

        with self.assertRaises(litellm.RateLimitError) as result:
            await self.handler.run("astra", azure)

        self.assertIs(result.exception, last)
        self.assertEqual(self.clock.sleeps, [90])
        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, last, UserAPIKeyAuth()
        )
        assert last.headers is not None
        self.assertEqual(last.headers["retry-after"], "300")
        self.assertEqual(last.headers["retry-after-ms"], "300000")

    async def test_headerless_429s_back_off_exponentially_then_reset(self):
        azure = AsyncMock(side_effect=[throttle(), throttle(), throttle(), "ok"])

        self.assertEqual(await self.handler.run("astra", azure), "ok")

        self.assertEqual(self.clock.sleeps, [1.0, 2.0, 4.0])
        deployment = self.controller.deployments["astra"]
        self.assertEqual(deployment.hintless_429s, 0)
        self.assertEqual(deployment.counters["upstream_429_other"], 3)

    async def test_429_kinds_are_counted_and_inform_the_budget(self):
        d = self.configure(tpm=100_000, rpm=600)
        reduced = throttle(
            {
                "x-ratelimit-limit-tokens": "30000",
                "x-ratelimit-remaining-tokens": "0",
                "x-ratelimit-reset-tokens": "1",
                "retry-after-ms": "1000",
            },
            "Requests have exceeded token rate limit.",
        )
        capacity = throttle({"retry-after": "1"}, "System is experiencing high demand.")
        rpm = throttle({"retry-after": "1"}, "exceeded call rate limit")
        azure = AsyncMock(side_effect=[reduced, capacity, rpm, Completed()])

        await self.handler.run("astra", azure, data={"input": "hi"})

        counters = d.counters
        self.assertEqual(counters["upstream_429_reduced-limit"], 1)
        self.assertEqual(counters["upstream_429_capacity"], 1)
        self.assertEqual(counters["upstream_429_rpm"], 1)
        self.assertEqual(counters["retries"], 3)
        # A successful response reported the full limit again.
        self.assertEqual(d.budget.effective_tpm(self.clock.now()), 100_000)
        self.assertEqual(counters["reductions_detected"], 1)
        self.assertEqual(counters["reductions_cleared"], 1)
        # Rejected attempts keep their request slots and return their tokens.
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 4)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1_000)
        self.assertEqual(self.controller.reservations, {})

    async def test_a_429_sets_the_cooldown_before_waiters_can_start(self):
        """Refunding the throttled attempt must not admit others into the 429."""
        self.clock.auto = False
        # Two reservations of about 60,000 tokens do not fit together.
        self.configure(tpm=100_000, expected_output_tokens=60_000)
        release = asyncio.Event()
        attempts = []

        async def first_call():
            attempts.append(self.clock.now())
            if len(attempts) == 1:
                await release.wait()
                raise throttle({"retry-after-ms": "5000"})
            return Completed()

        started = []

        async def second_call():
            started.append(self.clock.now())
            return Completed("resp_2")

        first = asyncio.create_task(
            self.handler.run("astra", first_call, data={"input": "a"})
        )
        await settle()
        second = asyncio.create_task(
            self.handler.run("astra", second_call, data={"input": "b"})
        )
        await settle()
        self.assertEqual(started, [])  # Both reservations do not fit together.

        release.set()
        await settle()
        self.assertEqual(started, [])  # Still cooling down after the 429.

        await self.clock.advance(5.0)
        await first
        await second
        self.assertEqual(attempts, [1000.0, 1005.0])
        self.assertEqual(started, [1005.0])

    async def test_a_rejected_attempt_does_not_hide_other_clients(self):
        """Azure did not count the refused request, so neither does the gap."""
        self.clock.auto = False
        d = self.configure(tpm=100_000)
        others = throttle(
            {
                "x-ratelimit-limit-tokens": "100000",
                "x-ratelimit-remaining-tokens": "60000",
                "retry-after-ms": "1000",
            }
        )
        task = asyncio.create_task(
            self.handler.run(
                "astra",
                AsyncMock(side_effect=[others, "ok"]),
                {"input": "x" * 30_000},  # 10,000 tokens of input
            )
        )
        await settle()

        # Azure refused our 10,000: all 40,000 counted belong to others.
        assert d.budget.external_tokens is not None
        self.assertEqual(d.budget.external_tokens.amount, 40_000)
        await self.clock.advance(1.0)
        await task

    async def test_a_complete_response_settles_before_its_headers_apply(self):
        """The headers are compared with Azure's usage, not the estimate."""
        d = self.configure(tpm=100_000)
        result = Completed("resp_1", input_tokens=900, output_tokens=100)
        result._hidden_params = {
            "additional_headers": {
                "llm_provider-x-ratelimit-limit-tokens": "100000",
                "llm_provider-x-ratelimit-remaining-tokens": "90000",
            }
        }

        # Estimated at 1,000 tokens of input; Azure reports 900.
        await self.handler.run(
            "astra", AsyncMock(return_value=result), {"input": "x" * 3_000}
        )

        # Azure counted 10,000: our 900 and 9,100 of other clients'.
        assert d.budget.external_tokens is not None
        self.assertEqual(d.budget.external_tokens.amount, 9_100)

    async def test_rate_limit_headers_the_router_made_up_are_ignored(self):
        d = self.configure()
        result = Completed()
        # Only unprefixed copies: LiteLLM's router fills these from its own
        # per-minute counter when Azure sent none.
        result._hidden_params = {
            "additional_headers": {
                "x-ratelimit-limit-tokens": "100000",
                "x-ratelimit-remaining-tokens": "0",
            }
        }

        await self.handler.run("astra", AsyncMock(return_value=result))

        self.assertIsNone(d.budget.last_headers)
        self.assertIsNone(d.budget.external_tokens)

    async def test_a_burst_of_hintless_429s_is_one_backoff_step(self):
        self.clock.auto = False
        d = self.configure()
        release = asyncio.Event()

        async def burst():
            await release.wait()
            raise throttle()

        tasks = [
            asyncio.create_task(self.handler.run("astra", burst)) for _ in range(6)
        ]
        await settle()
        release.set()
        await settle()

        self.assertEqual(d.hintless_429s, 1)
        self.assertEqual(d.budget.not_before - self.clock.now(), 1.0)
        for task in tasks:
            task.cancel()
        await settle()

    async def test_a_timeout_keeps_the_whole_reservation(self):
        d = self.configure()
        timeout = litellm.Timeout("slow", "astra", "azure")

        with self.assertRaises(litellm.Timeout):
            await self.handler.run(
                "astra", AsyncMock(side_effect=timeout), {"input": "x" * 3_000}
            )

        # Azure may still be generating: input and output stay reserved.
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1_000 * 1.1 + 4_096)

    async def test_an_azure_refusal_keeps_only_the_input(self):
        d = self.configure()
        refused = litellm.BadRequestError("bad", "astra", "azure")

        with self.assertRaises(litellm.BadRequestError):
            await self.handler.run(
                "astra", AsyncMock(side_effect=refused), {"input": "x" * 3_000}
            )

        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1_100)

    async def test_router_cooldown_is_not_shortened_and_never_reached_azure(self):
        route = AsyncMock(
            side_effect=[RouterRateLimitError("astra", 80.5, True, []), "ok"]
        )
        d = self.configure()

        self.assertEqual(await self.handler.run("astra", route), "ok")

        self.assertEqual(self.clock.sleeps, [80.5])
        self.assertEqual(d.counters["upstream_429_local-limiter"], 1)
        # Only the successful attempt counts against Azure's RPM.
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 1)

    async def test_budget_errors_are_final_and_release_the_reservation(self):
        d = self.configure()
        budget = throttle()
        budget.rate_limit_type = litellm.exceptions.RateLimitType.BUDGET

        with self.assertRaises(litellm.RateLimitError):
            await self.handler.run("astra", AsyncMock(side_effect=budget))

        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 0)
        self.assertEqual(self.controller.reservations, {})

    async def test_requests_too_large_for_the_tpm_budget_are_never_dispatched(self):
        self.use_real_tokenizer()
        self.configure(tpm=1_000)
        azure = AsyncMock()

        with self.assertRaises(backoff.AdmissionError) as caught:
            await self.handler.run("astra", azure, data={"input": "x" * 60_000})

        self.assertEqual(caught.exception.status_code, 413)
        self.assertEqual(caught.exception.rejected.code, "request_exceeds_tpm_budget")
        azure.assert_not_awaited()


class SettlementTests(BackoffTestCase):
    async def test_non_streamed_usage_settles_and_calibrates_immediately(self):
        d = self.configure()
        body = {"input": "x" * 3_000, "litellm_call_id": "call-1"}

        result = await self.handler.run(
            "astra", AsyncMock(return_value=Completed()), body
        )

        self.assertIsInstance(result, Completed)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1_000)
        self.assertEqual(self.controller.estimator.calibration("astra").samples, 1)
        self.assertEqual(self.controller.by_call_id, {})
        # LiteLLM's later success callback finds nothing left to settle.
        await self.callback("call-1", Completed())
        self.assertEqual(d.counters["settled_success"], 1)

    async def test_streams_are_settled_by_the_callback_and_never_retried(self):
        d = self.configure()
        body = {"input": "hello", "litellm_call_id": "call-s"}
        dispatch = AsyncMock(return_value=Stream())

        stream = await self.handler.run("astra", dispatch, body)

        self.assertIsInstance(stream, Stream)
        reservation = self.controller.by_call_id["call-s"]
        self.assertEqual(reservation.state, "streaming")
        self.assertEqual(d.budget.last_headers.remaining_tokens, 90_000)

        # An error inside the started stream reaches only the failure callback.
        await self.handler.async_log_failure_event(
            {"litellm_call_id": "call-s"}, None, None, None
        )
        dispatch.assert_awaited_once()
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["stream_failed"], 1)
        self.assertEqual(
            d.budget.tokens_used(self.clock.now()), reservation.charge.tokens
        )

    async def test_stream_usage_and_continuation_context(self):
        d = self.configure()
        first = {"input": "start", "litellm_call_id": "call-1"}
        await self.handler.run("astra", AsyncMock(return_value=Stream()), first)
        await self.callback("call-1", Completed("resp_A", 120_000, 2_000))

        estimate = self.controller.estimator.estimate(
            "astra",
            {"previous_response_id": "resp_A", "input": "next"},
            d.settings.estimator(),
        )
        self.assertEqual(
            (estimate.continuation, estimate.prior_context_tokens), ("known", 122_000)
        )

    async def test_client_cancellation_during_the_upstream_call_keeps_the_charge(self):
        self.clock.auto = False
        d = self.configure()
        upstream_started = asyncio.Event()

        async def slow_azure():
            upstream_started.set()
            await asyncio.Future()

        task = asyncio.create_task(
            self.handler.run(
                "astra", slow_azure, {"input": "y" * 3_000, "litellm_call_id": "call-c"}
            )
        )
        await upstream_started.wait()
        charged = d.budget.tokens_used(self.clock.now())
        task.cancel()
        await settle()

        self.assertTrue(task.cancelled())
        self.assertEqual(d.budget.tokens_used(self.clock.now()), charged)
        self.assertEqual(self.controller.by_call_id["call-c"].state, "abandoned")

        # Azure finished anyway, and LiteLLM logged its usage.
        await self.callback("call-c", Completed("resp_c", 700, 50))
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 750)
        self.assertEqual(self.controller.reservations, {})

    async def test_a_client_disconnect_mid_stream_keeps_the_reservation(self):
        """LiteLLM logs a disconnected stream as a success with its own count."""
        d = self.configure()
        body = {"input": "hello", "litellm_call_id": "call-d"}
        await self.handler.run("astra", AsyncMock(return_value=Stream()), body)
        reserved = self.controller.by_call_id["call-d"].charge.tokens

        disconnected = {
            "litellm_call_id": "call-d",
            "standard_logging_object": {
                "error_information": {
                    "error_class": "ClientDisconnected",
                    "error_code": "499",
                }
            },
        }
        await self.handler.async_log_success_event(
            disconnected, Completed("resp_d", 8, 1), None, None
        )

        # Azure may still be generating: the charge does not shrink to 9 tokens.
        self.assertEqual(d.budget.tokens_used(self.clock.now()), reserved)
        self.assertEqual(d.counters["cancelled_during_stream"], 1)
        self.assertEqual(self.controller.reservations, {})
        # LiteLLM's partial count is not Azure's usage, so nothing is learned.
        self.assertEqual(self.controller.estimator.calibration("astra").samples, 0)

    async def test_chat_streams_without_azure_usage_teach_nothing(self):
        d = self.configure()
        body = {
            "messages": [{"role": "user", "content": "hello " * 200}],
            "litellm_call_id": "call-chat",
        }
        await self.handler.run("astra", AsyncMock(return_value=Stream()), body)

        await self.handler.async_log_success_event(
            {
                "litellm_call_id": "call-chat",
                "call_type": "acompletion",
                "stream": True,
            },
            Completed("chatcmpl-1", 400, 60),
            None,
            None,
        )

        # The charge follows LiteLLM's count, but nothing is learned from it,
        # although the body had text a calibration could have used.
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 460)
        self.assertEqual(self.controller.estimator.calibration("astra").ratio, 1.0)
        self.assertEqual(d.counters["settled_with_litellm_count"], 1)
        self.assertEqual(self.controller.estimator.calibration("astra").samples, 0)

    async def test_chat_streams_with_azure_usage_still_calibrate(self):
        self.configure()
        body = {
            "messages": [{"role": "user", "content": "hello " * 200}],
            "litellm_call_id": "call-chat",
        }
        await self.handler.run("astra", AsyncMock(return_value=Stream()), body)

        await self.handler.async_log_success_event(
            {
                "litellm_call_id": "call-chat",
                "call_type": "acompletion",
                "stream": True,
                "stream_options": {"include_usage": True},
            },
            Completed("chatcmpl-1", 400, 60),
            None,
            None,
        )

        self.assertEqual(self.controller.estimator.calibration("astra").samples, 1)

    async def test_continuations_match_through_litellm_encrypted_ids(self):
        """The client and the logging callback see different encryptions."""
        from litellm.proxy.hooks.responses_id_security import ResponsesIDSecurity
        from litellm.responses.utils import ResponsesAPIRequestUtils

        self.enterContext(patch.dict("os.environ", {"LITELLM_SALT_KEY": "sk-test"}))
        managed = ResponsesAPIRequestUtils._build_responses_api_response_id(
            "azure", "model-1", "resp_upstream"
        )
        encrypt = ResponsesIDSecurity()._response_id_encrypter(UserAPIKeyAuth(), None)
        assert encrypt is not None
        logged, sent = encrypt(managed), encrypt(managed)
        self.assertNotEqual(logged, sent)

        d = self.configure()
        first = {"input": "start", "litellm_call_id": "call-1"}
        await self.handler.run("astra", AsyncMock(return_value=Stream()), first)
        await self.callback("call-1", Completed(logged, 50_000, 1_000))

        estimate = self.controller.estimator.estimate(
            "astra",
            {"previous_response_id": sent, "input": "next"},
            d.settings.estimator(),
        )
        self.assertEqual(estimate.continuation, "known")
        self.assertEqual(estimate.prior_context_tokens, 51_000)
        self.assertEqual(backoff.canonical_response_id(sent), "resp_upstream")
        self.assertEqual(backoff.canonical_response_id("resp_plain"), "resp_plain")

    async def test_continuations_are_counted(self):
        d = self.configure()
        await self.handler.run(
            "astra",
            AsyncMock(return_value=Completed()),
            {"previous_response_id": "resp_never_seen", "input": "x"},
        )
        self.assertEqual(d.counters["continuation_unknown"], 1)

    async def test_cancellation_while_waiting_for_a_retry_dispatches_nothing(self):
        self.clock.auto = False
        azure = AsyncMock(side_effect=throttle())
        task = asyncio.create_task(self.handler.run("astra", azure))
        await settle()

        task.cancel()
        await settle()

        self.assertTrue(task.cancelled())
        azure.assert_awaited_once()
        self.assertEqual(self.controller.deployments["astra"].waiters, [])

    async def test_other_errors_pass_through_without_leaking(self):
        d = self.configure()
        with self.assertRaisesRegex(ValueError, "not retryable"):
            await self.handler.run(
                "astra",
                AsyncMock(side_effect=ValueError("not retryable")),
                {"input": "x"},
            )
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["settled_failed"], 1)


class TokenizerTests(unittest.IsolatedAsyncioTestCase):
    """The bundled o200k_base vocabulary, through the proxy's own loader."""

    def setUp(self):
        count = backoff.load_o200k()
        assert count is not None
        self.count = count

    async def test_repetitive_text_is_not_refused_for_its_bytes(self):
        """400 KB of separator lines is about 10,000 tokens, not 135,000."""
        handler = backoff.FoundryBackoff(FakeClock(auto=True))
        handler.controller.deployment(
            "astra", tpm=100_000, rpm=None, settings=AdmissionSettings()
        )
        log = ("=" * 80 + "\n") * 5_000
        body = {
            "input": [{"type": "function_call_output", "call_id": "c", "output": log}]
        }

        result = await handler.run("astra", AsyncMock(return_value="sent"), body)

        self.assertEqual(result, "sent")
        self.assertEqual(self.count(log), 10_000)

    async def test_large_bodies_are_counted_in_a_worker_thread(self):
        threads = []

        def counter(text):
            import threading

            threads.append(threading.current_thread() is threading.main_thread())
            return len(text) // 4

        handler = backoff.FoundryBackoff(
            FakeClock(auto=True), tokenizer=lambda: counter, offload_text_bytes=1_000
        )
        small = await handler.measure({"input": "x" * 100})
        large = await handler.measure({"input": "x" * 10_000})

        self.assertEqual((small.text_tokens, large.text_tokens), (25, 2_500))
        # Four counts each (text, instructions, schemas, uncertain text):
        # inline, then in a worker thread.
        self.assertEqual(threads, [True] * 4 + [False] * 4)

    def test_a_tokenizer_that_fails_to_load_falls_back_to_bytes(self):
        with patch("tiktoken.get_encoding", side_effect=OSError("offline")):
            self.assertIsNone(backoff.load_o200k())


class RouteLimitTests(unittest.IsolatedAsyncioTestCase):
    def test_limits_and_settings_come_from_the_generated_route(self):
        entry = {
            "model_name": "astra",
            "litellm_params": {"model": "azure/astra", "tpm": 80_000, "rpm": 80},
            "model_info": {
                "base_model": "azure/gpt-unknown",
                "foundry_admission": {"max_queue": 4, "context_tokens": 300_000},
            },
        }

        class Registry:
            def deployments(self, name):
                return [entry] if name == "astra" else None

        class Router:
            def registry(self):
                return Registry()

        found = backoff.route_limits(Router(), "astra")
        assert found is not None
        tpm, rpm, settings = found
        self.assertEqual((tpm, rpm), (80_000, 80))
        self.assertEqual((settings.max_queue, settings.context_tokens), (4, 300_000))

        self.assertIsNone(backoff.route_limits(Router(), "sol"))
        self.assertIsNone(backoff.route_limits(None, "astra"))

    async def test_unknown_routes_are_not_admitted_or_remembered(self):
        handler = backoff.FoundryBackoff(FakeClock(auto=True))
        lookups = []

        class Registry:
            def deployments(self, name):
                lookups.append(name)
                if len(lookups) == 1:
                    raise RuntimeError("registry not ready")
                return [{"litellm_params": {"tpm": 1_000}, "model_info": {}}]

        class Router:
            def registry(self):
                return Registry()

        # An unknown name or a failed lookup passes through untouched.
        first = await handler.run("astra", AsyncMock(return_value="sent"), {}, Router())
        self.assertEqual(first, "sent")
        self.assertEqual(handler.controller.deployments, {})

        # The next request looks again and finds the route.
        await handler.run("astra", AsyncMock(return_value="sent"), {}, Router())
        self.assertEqual(lookups, ["astra", "astra"])
        self.assertEqual(
            handler.controller.deployments["astra"].budget.configured_tpm, 1_000
        )

    def test_litellm_model_map_supplies_a_known_context_limit(self):
        with patch.object(
            litellm, "get_model_info", return_value={"max_input_tokens": 1234}
        ):
            self.assertEqual(backoff._litellm_context_limit("azure/gpt-4o"), 1234)
        with patch.object(litellm, "get_model_info", side_effect=Exception("unknown")):
            self.assertIsNone(backoff._litellm_context_limit("azure/unknown"))


class ServerEntryPointTests(unittest.TestCase):
    def test_the_proxy_always_runs_one_worker(self):
        single = foundry_proxy_server.single_worker_arguments
        self.assertEqual(single(["--port", "1"]), ["--port", "1", "--num_workers", "1"])
        self.assertEqual(single(["--num_workers", "1"]), ["--num_workers", "1"])
        self.assertEqual(single(["--num_workers=1"]), ["--num_workers=1"])
        for arguments in (
            ["--num_workers", "4"],
            ["--num_workers=2"],
            ["--num_workers"],
        ):
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(ValueError, "must be 1"),
            ):
                single(arguments)


@contextmanager
def proxy_app(handler, route):
    """The real LiteLLM proxy app, with auth bypassed and our wrapper installed."""
    app = proxy_server.app
    with (
        patch.dict(
            app.dependency_overrides, {user_api_key_auth: lambda: UserAPIKeyAuth()}
        ),
        patch.object(litellm, "callbacks", [handler]),
        patch.object(
            common_request_processing, "route_request", backoff.with_backoff(route)
        ),
    ):
        yield app


class ProxyIntegrationTests(BackoffTestCase):
    async def post(self, app, body):
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            return await client.post("/v1/responses", json=body)

    async def test_responses_waits_for_local_tpm_reset_and_streams_same_request(self):
        """LiteLLM's own limiter, if re-enabled, still waits for its UTC minute."""
        self.clock = FakeClock(start=0, wall=117.5, auto=True)
        self.handler = backoff.FoundryBackoff(
            self.clock, uniform=lambda: 0.0, jitter_ms=lambda: 0
        )
        self.enterContext(patch.object(backoff, "handler", self.handler))

        usage: Any = AsyncMock()
        usage.current.side_effect = lambda *_: 161337 if self.clock.wall() < 120 else 0
        limiter = ModelRateLimitingCheck(
            usage, clock=lambda: datetime.fromtimestamp(self.clock.wall(), UTC)
        )
        deployment = {
            "model_name": "astra",
            "litellm_params": {"model": "azure/astra", "tpm": 100000},
            "model_info": {"id": "fixture"},
        }
        upstream = AsyncMock()

        async def dispatch():
            await limiter.async_pre_call_check(deployment)
            await upstream()

            async def events():
                yield "data: {}\n\n"

            return events()

        route = AsyncMock(side_effect=lambda *_: dispatch())
        with proxy_app(self.handler, route) as app:
            response = await self.post(
                app, {"model": "astra", "input": "test", "stream": True}
            )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(
            response.headers["content-type"].startswith("text/event-stream")
        )
        self.assertEqual(self.clock.sleeps, [2.5])
        upstream.assert_awaited_once()
        self.assertEqual(route.await_count, 2)

    async def test_oversized_request_gets_a_structured_413(self):
        self.use_real_tokenizer()
        self.configure(tpm=1_000)
        route = AsyncMock()
        text = "The proxy counts every token of a long conversation. " * 1_000

        with proxy_app(self.handler, route) as app:
            response = await self.post(app, {"model": "astra", "input": text})

        self.assertEqual(response.status_code, 413, response.text)
        error = response.json()["error"]
        self.assertIn("1,000 TPM", error["message"])
        # LiteLLM keeps the structured details beside the OpenAI-style fields.
        details = error["provider_specific_fields"]
        self.assertEqual(details["code"], "request_exceeds_tpm_budget")
        self.assertEqual(details["diagnostics"]["effective_tpm"], 1_000)
        diagnostics = details["diagnostics"]
        self.assertEqual(diagnostics["input_tokens"], 10_001)  # o200k_base
        self.assertEqual(diagnostics["input_lower_bound"], 9_000)
        self.assertNotIn("conversation", response.text)  # No prompt contents.
        route.assert_not_awaited()

    async def test_queue_timeout_returns_retry_headers(self):
        d = self.configure(tpm=1_000, max_wait_seconds=5)
        d.budget.charge(1_000, self.clock.now(), "-")
        route = AsyncMock()

        with proxy_app(self.handler, route) as app:
            response = await self.post(app, {"model": "astra", "input": "hi"})

        self.assertEqual(response.status_code, 429, response.text)
        self.assertEqual(response.headers["retry-after"], "55")
        self.assertEqual(response.headers["retry-after-ms"], "55000")
        route.assert_not_awaited()

    async def test_status_endpoint_requires_the_proxy_key_and_reports_deployments(self):
        self.configure()
        app = proxy_server.app
        routes_before = list(app.router.routes)
        try:
            foundry_proxy_server.install_status_route()
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                with patch.dict(
                    app.dependency_overrides,
                    {user_api_key_auth: lambda: UserAPIKeyAuth()},
                ):
                    allowed = await client.get(foundry_proxy_server.STATUS_PATH)

                def refuse():
                    raise backoff.HTTPException(401, "no key")

                with patch.dict(app.dependency_overrides, {user_api_key_auth: refuse}):
                    refused = await client.get(foundry_proxy_server.STATUS_PATH)
        finally:
            app.router.routes[:] = routes_before

        self.assertEqual(allowed.status_code, 200, allowed.text)
        astra = allowed.json()["deployments"]["astra"]
        self.assertEqual(astra["configured"], {"tpm": 100_000, "rpm": 600})
        self.assertEqual(refused.status_code, 401)
