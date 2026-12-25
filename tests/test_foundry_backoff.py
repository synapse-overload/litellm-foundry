import asyncio
from collections.abc import AsyncIterable
import contextlib
from contextlib import contextmanager
from datetime import UTC, datetime
import json
import math
from traceback import walk_tb
from types import SimpleNamespace
from typing import Any, override
import unittest
from unittest.mock import AsyncMock, patch
import uuid

from fastapi import HTTPException
import httpx
from openai import AsyncAzureOpenAI

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    import litellm
    from litellm.constants import REDACTED_BY_LITELLM
    from litellm.litellm_core_utils.exception_mapping_utils import (
        PROVIDER_ORIGIN_STATUS_ATTRIBUTE,
    )
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
    from litellm.proxy import common_request_processing, proxy_server
    from litellm.proxy._types import UserAPIKeyAuth
    from litellm.proxy.auth.user_api_key_auth import user_api_key_auth
    from litellm.router_utils.pre_call_checks.model_rate_limit_check import (
        ModelRateLimitingCheck,
    )
    from litellm.types.router import RouterRateLimitError

    from foundry_local_proxy import foundry_backoff as backoff
    from foundry_local_proxy import foundry_budget, foundry_proxy_server
    from foundry_local_proxy.foundry_admission import AdmissionSettings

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


def unavailable(headers=None, *, proven=True, http=True):
    """A 503 as LiteLLM raises it for Azure's HTTP answer, or as it makes one up.

    ``proven`` records 503 as the provider's own status. ``http`` also chains the
    HTTP client's error for that response, which an error event inside a 200
    stream (with a ``code`` of "503", say) never has.
    """
    response = httpx.Response(
        503,
        request=httpx.Request("POST", "https://azure.example/openai/v1/responses"),
        headers=headers,
    )
    error = litellm.ServiceUnavailableError(
        "unavailable", "azure", "astra", response=response
    )
    if proven:
        setattr(error, PROVIDER_ORIGIN_STATUS_ATTRIBUTE, 503)
    if http:
        error.__cause__ = httpx.HTTPStatusError(
            "503", request=response.request, response=response
        )
    return error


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

    def __aiter__(self):
        raise AssertionError("The proxy must not read the client's stream.")


class BackoffTestCase(unittest.IsolatedAsyncioTestCase):
    auto_clock = True

    @override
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
            self.clock,
            uniform=lambda: 0.0,
            jitter_ms=lambda: 0,
            # A worker thread would race the simulated clock.
            offload_text_bytes=math.inf,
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

    async def test_method_only_limiter_refunds_and_waits_for_the_next_minute(self):
        d = self.configure()
        await self.clock.advance(45)
        error = throttle({"Retry-After": "60"})
        error.request.method = "model_rate_limit_check"
        route = AsyncMock(side_effect=[error, "ok"])

        self.assertEqual(await self.handler.run("astra", route), "ok")
        self.assertEqual(self.clock.sleeps, [15])
        self.assertEqual(d.counters["upstream_429_local-limiter"], 1)
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 1)

    async def test_final_limits_take_precedence_over_the_local_limiter_method(self):
        d = self.configure()
        limits = litellm.exceptions.RateLimitType
        marker = "MODEL_RATE_LIMIT_CHECK"
        for kind, method in (
            (limits.BUDGET, "POST"),
            (limits.BUDGET, marker),
            (limits.MAX_ITERATIONS, marker),
        ):
            with self.subTest(kind=kind, method=method):
                error = throttle()
                error.rate_limit_type = kind
                error.request.method = method
                route = AsyncMock(side_effect=[error, "unexpected retry"])

                with self.assertRaises(litellm.RateLimitError) as caught:
                    await self.handler.run("astra", route)

                self.assertIs(caught.exception, error)
                route.assert_awaited_once()
                self.assertEqual(self.clock.sleeps, [])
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


def local_limiter_error():
    """LiteLLM's minute limiter refusing before anything is sent."""
    error = throttle()
    error.request.method = "model_rate_limit_check"
    return error


class RetryBoundTests(BackoffTestCase):
    """A request is replayed at most ``max_retries`` times, whatever fails."""

    async def run_until_exhausted(self, errors, **settings):
        d = self.configure(**settings)
        azure = AsyncMock(side_effect=[*errors, "unexpected extra send"])
        with self.assertRaises(
            (litellm.RateLimitError, RouterRateLimitError)
        ) as caught:
            await self.handler.run("astra", azure, {"input": "hi"})
        return d, azure, caught.exception

    async def test_six_sends_by_default_then_the_last_error_with_no_final_sleep(self):
        errors = [throttle({"retry-after-ms": "1000"}) for _ in range(7)]

        d, azure, raised = await self.run_until_exhausted(errors)

        self.assertEqual(azure.await_count, 6)
        self.assertIs(raised, errors[5])
        self.assertEqual(self.clock.sleeps, [1.0] * 5)
        counters = d.counters
        self.assertEqual(counters["retries"], 5)
        self.assertEqual(counters["retries_azure"], 5)
        self.assertEqual(counters["retries_unsent"], 0)
        self.assertEqual(counters["retries_exhausted"], 1)
        self.assertEqual(counters["upstream_429_other"], 6)
        # Every rejected send still counts against Azure's RPM, and none
        # of them is left reserved.
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 6)
        self.assertEqual(self.controller.reservations, {})
        # The last 429 set the shared cooldown that the client is told about.
        self.assertEqual(d.budget.not_before - self.clock.now(), 1.0)
        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, raised, UserAPIKeyAuth()
        )
        assert raised.headers is not None
        self.assertEqual(raised.headers["retry-after-ms"], "1000")

    async def test_zero_retries_still_admits_and_sends_once(self):
        errors = [throttle({"x-ms-retry-after-ms": "2500"}), throttle()]

        d, azure, raised = await self.run_until_exhausted(errors, max_retries=0)

        self.assertEqual(azure.await_count, 1)
        self.assertIs(raised, errors[0])
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(d.counters["retries"], 0)
        self.assertEqual(d.counters["retries_exhausted"], 1)
        self.assertEqual(d.counters["upstream_429_other"], 1)
        self.assertEqual(d.budget.not_before - self.clock.now(), 2.5)
        self.assertEqual(self.controller.reservations, {})

        # A request that is not throttled is untouched by the setting.
        self.assertEqual(
            await self.handler.run("astra", AsyncMock(return_value="ok")), "ok"
        )

    async def test_the_limit_is_configurable(self):
        errors = [throttle({"retry-after-ms": "1000"}) for _ in range(5)]

        _, azure, raised = await self.run_until_exhausted(errors, max_retries=2)

        self.assertEqual(azure.await_count, 3)
        self.assertIs(raised, errors[2])

    async def test_a_success_within_the_limit_is_not_an_exhaustion(self):
        d = self.configure(max_retries=2)
        azure = AsyncMock(side_effect=[throttle(), throttle(), Completed()])

        await self.handler.run("astra", azure, {"input": "hi"})

        self.assertEqual(d.counters["retries"], 2)
        self.assertEqual(d.counters["retries_exhausted"], 0)

    async def test_unsent_local_refusals_are_bounded_and_never_charged(self):
        errors = [RouterRateLimitError("astra", 2.0, True, []) for _ in range(5)]

        d, azure, raised = await self.run_until_exhausted(errors, max_retries=2)

        self.assertEqual(azure.await_count, 3)
        self.assertIs(raised, errors[2])
        self.assertEqual(self.clock.sleeps, [2.0, 2.0])
        counters = d.counters
        self.assertEqual(
            (counters["retries_unsent"], counters["retries_azure"]), (2, 0)
        )
        self.assertEqual(counters["upstream_429_local-limiter"], 3)
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 0)
        self.assertEqual(self.controller.reservations, {})
        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, raised, UserAPIKeyAuth()
        )
        self.assertEqual(raised.cooldown_time, 2.0)

    async def test_the_count_survives_a_change_of_error_type(self):
        errors = [
            RouterRateLimitError("astra", 2.0, True, []),
            throttle({"retry-after-ms": "1000"}),
            local_limiter_error(),
            throttle(),
        ]

        d, azure, raised = await self.run_until_exhausted(errors, max_retries=2)

        self.assertEqual(azure.await_count, 3)
        self.assertIs(raised, errors[2])
        counters = d.counters
        self.assertEqual(counters["retries"], 2)
        self.assertEqual(
            (counters["retries_unsent"], counters["retries_azure"]), (1, 1)
        )
        self.assertEqual(counters["retries_exhausted"], 1)
        # Only the one send that reached Azure used a request slot.
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 1)
        self.assertEqual(self.controller.reservations, {})

    async def test_an_earlier_deadline_ends_the_request_before_the_limit(self):
        d = self.configure(max_wait_seconds=3)
        errors = [throttle({"retry-after-ms": "2000"}) for _ in range(3)]
        azure = AsyncMock(side_effect=errors)

        with self.assertRaises(litellm.RateLimitError) as caught:
            await self.handler.run("astra", azure, {"input": "hi"})

        self.assertIs(caught.exception, errors[1])
        self.assertEqual(azure.await_count, 2)
        self.assertEqual(self.clock.sleeps, [2.0])
        self.assertEqual(d.counters["retries"], 1)
        self.assertEqual(d.counters["retries_exhausted"], 0)
        self.assertEqual(self.controller.reservations, {})

    async def test_a_zero_wait_never_replays_even_with_retries_allowed(self):
        d = self.configure(max_wait_seconds=0, max_retries=5)
        error = throttle({"retry-after-ms": "1000"})
        azure = AsyncMock(side_effect=[error, "unexpected extra send"])

        with self.assertRaises(litellm.RateLimitError) as caught:
            await self.handler.run("astra", azure, {"input": "hi"})

        self.assertIs(caught.exception, error)
        azure.assert_awaited_once()
        self.assertEqual(d.counters["retries"], 0)

    async def test_final_errors_are_not_counted_as_exhaustion(self):
        d = self.configure(max_retries=0)
        error = throttle()
        error.rate_limit_type = litellm.exceptions.RateLimitType.BUDGET

        with self.assertRaises(litellm.RateLimitError):
            await self.handler.run("astra", AsyncMock(side_effect=error))

        self.assertEqual(d.counters["retries_exhausted"], 0)
        self.assertEqual(d.counters["upstream_429_other"], 0)
        self.assertEqual(self.clock.sleeps, [])

    async def test_cancelling_a_retry_wait_keeps_the_cooldown_and_releases_everything(
        self,
    ):
        self.clock.auto = False
        d = self.configure()
        azure = AsyncMock(side_effect=throttle({"retry-after-ms": "5000"}))
        task = asyncio.create_task(self.handler.run("astra", azure, {"input": "hi"}))
        await settle()
        self.assertEqual(len(d.waiters), 1)

        task.cancel()
        await settle()

        self.assertTrue(task.cancelled())
        azure.assert_awaited_once()
        self.assertEqual(d.waiters, [])
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["retries"], 0)
        self.assertEqual(d.counters["retries_exhausted"], 0)
        self.assertEqual(d.counters["cancelled_in_queue"], 1)
        # Azure's 429 still holds back the next client.
        self.assertEqual(d.budget.not_before - self.clock.now(), 5.0)

    async def test_an_exhausted_request_does_not_hold_back_the_next_one(self):
        self.clock.auto = False
        # Two reservations of about 60,000 tokens do not fit together.
        d = self.configure(tpm=100_000, expected_output_tokens=60_000, max_retries=0)
        release = asyncio.Event()
        started = []

        async def first():
            await release.wait()
            raise throttle({"retry-after-ms": "5000"})

        async def second():
            started.append(self.clock.now())
            return Completed("resp_2")

        failing = asyncio.create_task(self.handler.run("astra", first, {"input": "a"}))
        await settle()
        waiting = asyncio.create_task(self.handler.run("astra", second, {"input": "b"}))
        await settle()
        self.assertEqual(len(d.waiters), 1)

        release.set()
        await settle()
        with self.assertRaises(litellm.RateLimitError):
            await failing
        self.assertEqual(started, [])  # The cooldown applies to the other client.
        self.assertEqual(self.controller.reservations, {})

        await self.clock.advance(5.0)
        self.assertEqual(getattr(await waiting, "id", None), "resp_2")
        self.assertEqual(started, [1005.0])
        self.assertEqual(d.counters["retries"], 0)

    async def test_only_our_retry_headers_reach_the_client(self):
        error = throttle(
            {
                "x-ms-retry-after-ms": "9000",
                "Retry-After": "4",
                "retry-after-ms": "2000",
                "x-request-id": "request-1",
            }
        )

        _, _, raised = await self.run_until_exhausted([error], max_retries=0)
        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, raised, UserAPIKeyAuth()
        )

        assert raised.headers is not None
        sent = {
            name: value
            for name, value in raised.headers.items()
            if "retry" in name.lower()
        }
        # The longest hint, once, in the two headers this proxy writes; no copy
        # of Azure's own hints, in any case or with LiteLLM's prefix.
        self.assertEqual(sent, {"retry-after-ms": "9000", "retry-after": "9"})
        self.assertEqual(raised.headers["llm_provider-x-request-id"], "request-1")

    async def test_unreadable_and_conflicting_hints_use_the_longest_valid_one(self):
        error = throttle(
            {
                "x-ms-retry-after-ms": "garbage",
                "retry-after-ms": "-4",
                "Retry-After": "3",
            }
        )

        d, _, _ = await self.run_until_exhausted([error], max_retries=0)

        self.assertEqual(d.budget.not_before - self.clock.now(), 3.0)

    async def test_the_azure_millisecond_header_sets_the_retry_delay(self):
        azure = AsyncMock(side_effect=[throttle({"X-MS-Retry-After-MS": "2500"}), "ok"])

        self.assertEqual(await self.handler.run("astra", azure), "ok")

        self.assertEqual(self.clock.sleeps, [2.5])

    async def test_hook_hints_a_429_for_a_deployment_never_cooled_down(self):
        # A final 429, or one LiteLLM raised before dispatch, sets no cooldown.
        self.configure()
        error = throttle({"retry-after": "7"})

        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, error, UserAPIKeyAuth()
        )

        assert error.headers is not None
        self.assertEqual(error.headers["retry-after-ms"], "7000")

    def test_a_longer_hint_in_either_error_source_wins(self):
        error = throttle({"retry-after": "1"})
        error.headers = {"llm_provider-retry-after": "30"}

        headers = backoff._error_headers(error)

        self.assertEqual(backoff.retry_delay_ms(headers, self.clock.wall()), 30_000)


class UnavailableTests(BackoffTestCase):
    """A 503 Azure answered before any stream is resent by the controller alone."""

    async def test_each_supported_hint_sets_the_wait_and_the_longest_wins(self):
        for headers, wait in (
            ({"Retry-After": "3"}, 3.0),
            ({"retry-after-ms": "2500"}, 2.5),
            ({"x-ms-retry-after-ms": "1500"}, 1.5),
            ({"llm_provider-retry-after-ms": "2200"}, 2.2),
            (
                {
                    "retry-after": "1",
                    "retry-after-ms": "4000",
                    "x-ms-retry-after-ms": "2",
                },
                4.0,
            ),
        ):
            with self.subTest(headers=headers):
                self.clock.sleeps.clear()
                d = self.configure()
                azure = AsyncMock(side_effect=[unavailable(headers), Completed()])

                result = await self.handler.run("astra", azure, {"input": "hi"})

                self.assertIsInstance(result, Completed)
                self.assertEqual(azure.await_count, 2)
                self.assertEqual([round(w, 3) for w in self.clock.sleeps], [wait])
                self.assertEqual(d.hintless_429s, 0)

    async def test_without_a_hint_the_wait_is_bounded_and_jittered(self):
        for uniform, waits in ((0.0, [1.0, 2.0]), (1.0, [2.0, 4.0])):
            with self.subTest(uniform=uniform):
                self.use_clock_and_jitter(uniform)
                azure = AsyncMock(
                    side_effect=[unavailable(), unavailable(), Completed()]
                )

                await self.handler.run("astra", azure, {"input": "hi"})

                self.assertEqual(self.clock.sleeps, waits)
                self.assertTrue(all(w <= 60 for w in self.clock.sleeps))

    def use_clock_and_jitter(self, uniform):
        self.clock = FakeClock(auto=True)
        self.handler = backoff.FoundryBackoff(
            self.clock,
            uniform=lambda: uniform,
            jitter_ms=lambda: 0,
            tokenizer=no_tokenizer,
        )
        self.enterContext(patch.object(backoff, "handler", self.handler))
        self.controller = self.handler.controller
        self.configure()

    async def test_the_third_503_is_final_with_status_and_hint_and_no_last_sleep(self):
        d = self.configure()
        errors = [unavailable({"retry-after-ms": "1500"}) for _ in range(4)]
        azure = AsyncMock(side_effect=errors)

        with self.assertRaises(litellm.ServiceUnavailableError) as caught:
            await self.handler.run("astra", azure, {"input": "hi"})

        self.assertIs(caught.exception, errors[2])
        self.assertEqual(azure.await_count, 3)
        self.assertEqual(self.clock.sleeps, [1.5, 1.5])  # None after the last.
        counters = d.counters
        self.assertEqual((counters["retries"], counters["retries_503"]), (2, 2))
        self.assertEqual(counters["retries_azure"], 2)
        self.assertEqual(counters["upstream_503"], 3)
        self.assertEqual(counters["retries_exhausted"], 1)
        # Never counted as a 429, nor as token exhaustion.
        self.assertFalse([k for k in counters if k.startswith("upstream_429")])
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 0)
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 3)
        self.assertEqual(d.budget.not_before - self.clock.now(), 1.5)

        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, caught.exception, UserAPIKeyAuth()
        )

        self.assertEqual(caught.exception.status_code, 503)
        sent = {
            name: value
            for name, value in (
                getattr(caught.exception, "headers", None) or {}
            ).items()
            if "retry" in name.lower()
        }
        self.assertEqual(sent, {"retry-after-ms": "1500", "retry-after": "2"})

    async def test_mixed_429_and_503_share_the_total_and_the_503_cap(self):
        for errors, retries, retries_503, sends in (
            # Neither count restarts: the 503 cap (2) ends it at the third 503.
            (
                [unavailable(), throttle(), unavailable(), throttle(), unavailable()],
                4,
                2,
                5,
            ),
            (
                [throttle(), unavailable(), throttle(), unavailable(), unavailable()],
                4,
                2,
                5,
            ),
            # The total (3) ends it first.
            ([throttle(), unavailable(), throttle(), throttle(), throttle()], 3, 1, 4),
        ):
            with self.subTest(sends=sends, retries=retries):
                self.controller.deployments.clear()
                d = self.configure(max_retries=3 if retries == 3 else 5)
                azure = AsyncMock(side_effect=[*errors, "unexpected extra send"])

                with self.assertRaises(
                    (litellm.RateLimitError, litellm.ServiceUnavailableError)
                ) as caught:
                    await self.handler.run("astra", azure, {"input": "hi"})

                self.assertIs(caught.exception, errors[sends - 1])
                self.assertEqual(azure.await_count, sends)
                self.assertEqual(d.counters["retries"], retries)
                self.assertEqual(d.counters["retries_503"], retries_503)
                self.assertEqual(d.counters["retries_exhausted"], 1)

    async def test_the_503_retries_never_exceed_a_smaller_total(self):
        d = self.configure(max_retries=1)
        errors = [unavailable(), unavailable(), unavailable()]
        azure = AsyncMock(side_effect=errors)

        with self.assertRaises(litellm.ServiceUnavailableError):
            await self.handler.run("astra", azure, {"input": "hi"})

        self.assertEqual(azure.await_count, 2)
        self.assertEqual(d.counters["retries_503"], 1)

    async def test_the_original_deadline_ends_503_recovery(self):
        d = self.configure(max_wait_seconds=3)
        first = unavailable({"retry-after": "5"})
        azure = AsyncMock(side_effect=[first, Completed()])

        with self.assertRaises(litellm.ServiceUnavailableError) as caught:
            await self.handler.run("astra", azure, {"input": "hi"})

        self.assertIs(caught.exception, first)
        azure.assert_awaited_once()
        self.assertEqual(d.counters["retries"], 0)
        self.assertGreaterEqual(getattr(first, backoff._LOCAL_DELAY), 5000)
        self.assertEqual(self.controller.reservations, {})

        # The client is still told when to come back.
        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, first, UserAPIKeyAuth()
        )
        self.assertEqual(getattr(first, "headers", {}).get("retry-after"), "5")

    async def test_a_zero_wait_or_zero_retries_never_replays_a_503(self):
        for settings in ({"max_wait_seconds": 0}, {"max_retries": 0}):
            with self.subTest(settings):
                self.controller.deployments.clear()
                d = self.configure(**settings)
                error = unavailable({"retry-after-ms": "1000"})
                azure = AsyncMock(side_effect=[error, Completed()])

                with self.assertRaises(litellm.ServiceUnavailableError) as caught:
                    await self.handler.run("astra", azure, {"input": "hi"})

                self.assertIs(caught.exception, error)
                azure.assert_awaited_once()
                self.assertEqual(d.counters["retries"], 0)
                self.assertEqual(d.counters["upstream_503"], 1)

    async def test_cancelling_the_503_wait_resends_nothing_and_keeps_the_cooldown(self):
        self.clock.auto = False
        d = self.configure()
        azure = AsyncMock(
            side_effect=[unavailable({"retry-after-ms": "5000"}), Completed()]
        )
        task = asyncio.create_task(self.handler.run("astra", azure, {"input": "hi"}))
        await settle()
        self.assertEqual(len(d.waiters), 1)

        task.cancel()
        await settle()
        await self.clock.advance(10)

        self.assertTrue(task.cancelled())
        azure.assert_awaited_once()
        self.assertEqual(d.waiters, [])
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["retries"], 0)
        self.assertEqual(d.counters["cancelled_in_queue"], 1)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 0)

    async def test_the_retry_waits_with_its_priority_while_others_wait_behind_it(self):
        self.clock.auto = False
        d = self.configure()
        started: list[str] = []

        async def first():
            started.append("first")
            if started.count("first") == 1:
                raise unavailable({"retry-after-ms": "5000"})
            return Completed("resp_first")

        async def second():
            started.append("second")
            return Completed("resp_second")

        async def other():
            return Completed("resp_other")

        retrying = asyncio.create_task(self.handler.run("astra", first, {"input": "a"}))
        await settle()
        waiting = asyncio.create_task(self.handler.run("astra", second, {"input": "b"}))
        await settle()
        # Another deployment is not held back, this one is for everybody.
        self.assertEqual(
            getattr(await self.handler.run("sol", other, {"input": "c"}), "id", None),
            "resp_other",
        )
        await self.clock.advance(4.9)
        self.assertEqual(started, ["first"])
        self.assertEqual(len(d.waiters), 2)

        await self.clock.advance(0.2)

        self.assertEqual(getattr(await retrying, "id", None), "resp_first")
        self.assertEqual(getattr(await waiting, "id", None), "resp_second")
        self.assertEqual(started, ["first", "first", "second"])
        self.assertEqual(d.counters["retries_503"], 1)
        self.assertEqual(self.controller.reservations, {})

    async def test_only_proven_pre_stream_503s_are_replayed(self):
        mid_stream = litellm.exceptions.MidStreamFallbackError(
            "failed",
            "astra",
            "azure",
            original_exception=unavailable(),
        )
        chained = unavailable()
        chained.__cause__ = mid_stream
        gateway = litellm.BadGatewayError(
            "bad",
            "azure",
            "astra",
            response=httpx.Response(
                502, request=httpx.Request("POST", "https://azure.example/")
            ),
        )
        for label, error in (
            ("invented 503", unavailable(proven=False)),
            # A stream event whose code is "503": LiteLLM records the number as
            # the provider's status, but no HTTP response stands behind it.
            ("503 in a stream event", unavailable(http=False)),
            ("mid-stream", mid_stream),
            ("caused by mid-stream", chained),
            ("502", gateway),
            ("timeout", litellm.Timeout("slow", "astra", "azure")),
            ("connection", litellm.APIConnectionError("down", "azure", "astra")),
            ("500", litellm.InternalServerError("boom", "azure", "astra")),
        ):
            with self.subTest(label):
                self.controller.deployments.clear()
                d = self.configure()
                azure = AsyncMock(side_effect=[error, Completed()])

                with self.assertRaises(type(error)) as caught:
                    await self.handler.run("astra", azure, {"input": "hi"})

                self.assertIs(caught.exception, error)
                azure.assert_awaited_once()
                self.assertEqual(d.counters["retries"], 0)
                self.assertEqual(d.counters["upstream_503"], 0)
                self.assertEqual(d.counters["settled_failed"], 1)
                self.assertEqual(self.clock.sleeps, [])
                # Azure may be running it: the whole reservation stays charged.
                self.assertGreater(
                    d.budget.tokens_used(self.clock.now()),
                    d.settings.expected_output_tokens,
                )
                before = error.headers if hasattr(error, "headers") else None
                await self.handler.async_post_call_failure_hook(
                    {"model": "astra"}, error, UserAPIKeyAuth()
                )
                self.assertEqual(getattr(error, "headers", None), before)

    async def test_a_503_settles_as_a_rejection_before_the_retry_is_charged(self):
        d = self.configure()
        azure = AsyncMock(side_effect=[unavailable(), Completed("resp_ok", 900, 100)])

        await self.handler.run("astra", azure, {"input": "hi"})

        # The rejected send released its tokens but kept its slot; the second
        # send's usage is all that is charged.
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1000)
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 2)
        self.assertEqual(d.counters["settled_success"], 1)
        self.assertEqual(self.controller.reservations, {})


class RetryOwnershipTests(BackoffTestCase):
    """The controller is the only retry owner, for every body that is routed."""

    async def run_body(self, body):
        """Run a body that has controls to remove; returns the logged events."""
        azure = AsyncMock(return_value="sent")
        with self.assertLogs("foundry.admission", "WARNING") as logs:
            await self.handler.run("astra", azure, body)
        return logs.output

    async def test_retry_and_fallback_keys_are_pinned_off_and_named_only(self):
        d = self.configure()
        body = {
            "input": "hi",
            "num_retries": 5,
            "fallbacks": [{"astra": ["sol"]}],
            "secret_value": "kept",
        }
        output = await self.run_body(body)

        self.assertEqual(body["num_retries"], 0)
        self.assertNotIn("fallbacks", body)
        self.assertEqual(body["secret_value"], "kept")
        self.assertEqual(d.counters["client_retry_controls_removed"], 1)
        text = "\n".join(output)
        self.assertIn('"keys": ["fallbacks", "num_retries"]', text)
        self.assertNotIn("sol", text)

    async def test_only_a_nonzero_budget_is_reported(self):
        for value, reported in (
            (0, False),
            (5, True),
            ("5", True),
            (None, True),
            (False, False),  # False == 0: not a budget at all.
        ):
            with self.subTest(value=value):
                d = self.configure()
                d.counters.clear()
                body = {"input": "hi", "num_retries": value}
                await self.handler.run("astra", AsyncMock(return_value="x"), body)
                self.assertEqual(body["num_retries"], 0)
                self.assertEqual(
                    d.counters["client_retry_controls_removed"], int(reported)
                )

    async def test_a_body_without_retry_controls_is_not_reported(self):
        d = self.configure()
        body = {"input": "hi"}
        await self.handler.run("astra", AsyncMock(return_value="x"), body)
        self.assertEqual(body["num_retries"], 0)
        self.assertEqual(d.counters["client_retry_controls_removed"], 0)

    async def test_an_override_keeps_its_other_settings(self):
        d = self.configure()
        saved = {"num_retries": 3, "fallbacks": [{"astra": ["sol"]}], "timeout": 30}
        override = {
            **saved,
            "retry_policy": {"RateLimitErrorRetries": 5},
            "model_group_retry_policy": {"astra": {}},
            "context_window_fallbacks": [],
            "content_policy_fallbacks": [],
            "default_fallbacks": ["sol"],
            "max_fallbacks": 3,
            "enable_mid_stream_fallback_continuation": True,
            "fallback_on_saturation": True,
            "routing_strategy": "simple-shuffle",
        }
        body = {"input": "hi", "router_settings_override": override}
        output = await self.run_body(body)

        self.assertEqual(
            body["router_settings_override"],
            {"timeout": 30, "routing_strategy": "simple-shuffle"},
        )
        # The key's own settings object is never edited in place.
        self.assertIn("fallbacks", override)
        self.assertEqual(d.counters["client_retry_controls_removed"], 1)
        text = "\n".join(output)
        self.assertIn("router_settings_override.fallbacks", text)
        self.assertIn("router_settings_override.num_retries", text)
        self.assertNotIn("simple-shuffle", text)

    async def test_an_override_with_a_zero_budget_is_not_reported(self):
        d = self.configure()
        body = {"input": "hi", "router_settings_override": {"num_retries": 0}}
        await self.handler.run("astra", AsyncMock(return_value="x"), body)
        self.assertEqual(body["router_settings_override"], {})
        self.assertEqual(d.counters["client_retry_controls_removed"], 0)

    async def test_fallbacks_are_disabled_for_the_router_only(self):
        for router, expected in ((object(), True), (None, False)):
            with self.subTest(router=router):
                self.controller.deployments.clear()
                self.configure()
                body = {"input": "hi", "disable_fallbacks": False}
                with patch.object(
                    self.handler,
                    "deployment_for",
                    return_value=self.controller.deployments["astra"],
                ):
                    await self.handler.run(
                        "astra", AsyncMock(return_value="x"), body, router=router
                    )
                self.assertIs(body.get("disable_fallbacks"), expected)

    async def test_an_unadmitted_request_still_loses_its_retry_controls(self):
        """A failed router lookup leaves the router free to resend the request."""
        body = {
            "input": "hi",
            "num_retries": 4,
            "fallbacks": [{"astra": ["sol"]}],
            "router_settings_override": {"fallbacks": [{"astra": ["sol"]}]},
        }
        azure = AsyncMock(return_value="sent")
        with (
            patch.object(self.handler, "deployment_for", return_value=None),
            self.assertLogs("foundry.admission", "WARNING") as logs,
        ):
            result = await self.handler.run("astra", azure, body, router=object())

        self.assertEqual(result, "sent")
        azure.assert_awaited_once()
        self.assertEqual(body["num_retries"], 0)
        self.assertNotIn("fallbacks", body)
        self.assertEqual(body["router_settings_override"], {})
        self.assertIs(body["disable_fallbacks"], True)
        counters = self.controller.counters
        self.assertEqual(counters["unadmitted"], 1)
        self.assertEqual(counters["client_retry_controls_removed_unadmitted"], 1)
        self.assertIn("fallbacks", "\n".join(logs.output))
        self.assertEqual(self.controller.deployments, {})

    async def test_other_routes_are_untouched(self):
        seen = []

        async def route(data, router, user_model, kind, key=None):
            async def sent():
                seen.append(json.dumps(data, sort_keys=True))
                return "sent"

            return sent()

        wrapped = backoff.with_backoff(route)
        for route_type in ("aembedding", "aimage_generation", "amoderation"):
            with self.subTest(route_type):
                body = {
                    "model": "astra",
                    "input": "hi",
                    "num_retries": 5,
                    "fallbacks": [{"astra": ["sol"]}],
                    "router_settings_override": {"num_retries": 5},
                }
                before = json.dumps(body, sort_keys=True)
                seen.clear()

                result = await (await wrapped(body, None, None, route_type))

                self.assertEqual(result, "sent")
                self.assertEqual(seen, [before])
                self.assertEqual(self.controller.deployments, {})

    async def test_a_list_of_models_is_refused_before_anything_is_sent(self):
        azure = AsyncMock(return_value="sent")
        body = {"model": "astra,sol", "num_retries": 3}
        with (
            self.assertLogs("foundry.admission", "WARNING"),
            self.assertRaises(backoff.AdmissionError) as caught,
        ):
            await self.handler.run("astra,sol", azure, body)

        azure.assert_not_awaited()
        error = caught.exception
        self.assertEqual(error.status_code, 400)
        self.assertEqual(error.rejected.code, "unsupported_model_list")
        self.assertEqual(self.controller.counters["rejected_unsupported_model_list"], 1)
        self.assertEqual(self.controller.deployments, {})
        self.assertEqual(
            self.controller.snapshot()["counters"],
            {"rejected_unsupported_model_list": 1},
        )
        # The failure hook leaves a local refusal alone.
        await self.handler.async_post_call_failure_hook(
            {"model": "astra,sol"}, error, UserAPIKeyAuth()
        )


class BookkeepingFailureTests(BackoffTestCase):
    """A failure while recording a 429 or 503 must not strand the reservation."""

    async def test_a_failing_cooldown_settles_and_keeps_the_original_error(self):
        for label, error in (("429", throttle()), ("503", unavailable())):
            with self.subTest(label):
                self.controller.deployments.clear()
                d = self.configure()
                azure = AsyncMock(side_effect=[error, Completed()])
                with (
                    patch.object(d, "cooldown", side_effect=RuntimeError("secret")),
                    self.assertLogs("foundry.admission", "ERROR") as logs,
                    self.assertRaises(type(error)) as caught,
                ):
                    await self.handler.run("astra", azure, {"input": "hi"})

                self.assertIs(caught.exception, error)
                azure.assert_awaited_once()  # No retry after broken accounting.
                self.assertEqual(self.controller.reservations, {})
                self.assertEqual(d.counters["settled_failed"], 1)
                # Conservative: the whole reservation stays in the window.
                self.assertGreater(
                    d.budget.tokens_used(self.clock.now()),
                    d.settings.expected_output_tokens,
                )
                text = "\n".join(logs.output)
                self.assertIn("retry_bookkeeping_failed", text)
                self.assertIn("RuntimeError", text)
                self.assertNotIn("secret", text)

    async def test_a_failing_settlement_still_raises_the_original_error(self):
        d = self.configure()
        error = throttle()
        with (
            patch.object(d, "cooldown", side_effect=RuntimeError),
            patch.object(d, "settle_failed", side_effect=ValueError),
            self.assertLogs("foundry.admission", "ERROR") as logs,
            self.assertRaises(type(error)) as caught,
        ):
            await self.handler.run(
                "astra", AsyncMock(side_effect=[error]), {"input": "hi"}
            )
        self.assertIs(caught.exception, error)
        self.assertIn("ValueError", "\n".join(logs.output))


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

    async def test_trace_measures_only_content_and_concurrent_queue_pressure(self):
        self.clock.auto = False
        writer = backoff.telemetry.writer
        self.enterContext(patch.object(writer, "enabled", return_value=True))
        events = self.enterContext(patch.object(writer, "emit"))
        self.configure(tpm=6000)
        await self.handler.run(
            "astra",
            AsyncMock(return_value=Stream({"other": "ignored"})),
            {"litellm_call_id": "stream", "stream": True},
        )
        details = {backoff.TOKEN_KEY: self.controller.by_call_id["stream"].token}
        chunk = self.handler.async_post_call_streaming_deployment_hook
        await chunk(details, {"type": "response.created"}, None)
        await self.clock.advance(1)
        delta = {"type": "response.output_text.delta", "delta": "private-text"}
        await chunk(details, delta, None)
        second = asyncio.create_task(
            self.handler.run("astra", AsyncMock(return_value=Completed()))
        )
        await settle()
        await self.clock.advance(2)
        await chunk(details, delta, None)
        second.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await second
        await self.clock.advance(1)
        await self.callback("stream", Completed())
        rows = [
            c.kwargs for c in events.call_args_list if c.args == ("request_completed",)
        ]
        self.assertEqual([r["outcome"] for r in rows], ["cancelled", "success"])
        self.assertEqual(rows[0]["attempt"], 0)
        self.assertEqual(rows[1]["queued_overlap_s"], 2)
        self.assertEqual(rows[1]["first_content_ms"], 1000)
        self.assertEqual(rows[1]["generation_ms"], 2000)
        self.assertNotIn("private-text", str(events.call_args_list))

    async def test_every_kind_of_generated_delta_is_timed(self):
        """A turn may hold only a refusal or a tool call, and still has a speed."""
        writer = backoff.telemetry.writer
        self.enterContext(patch.object(writer, "enabled", return_value=True))
        events = self.enterContext(patch.object(writer, "emit"))
        self.configure()
        hook = self.handler.async_post_call_streaming_deployment_hook
        call = {"type": "function_call"}
        search = {"type": "web_search_call"}

        def event(kind, **fields):
            return {"type": f"response.{kind}", **fields}

        def chat(**delta):
            return {"choices": [{"delta": delta}]}

        for name, chunk, timed in (
            ("text", event("output_text.delta", delta="x"), True),
            ("refusal", event("refusal.delta", delta="x"), True),
            ("function", event("function_call_arguments.delta", delta="x"), True),
            ("custom tool", event("custom_tool_call_input.delta", delta="x"), True),
            ("chat text", chat(content="x"), True),
            ("chat refusal", chat(refusal="x"), True),
            ("chat tool", chat(tool_calls=[{"index": 0}]), True),
            ("empty text", event("output_text.delta", delta=""), False),
            ("empty chat", chat(role="assistant"), False),
            ("call item", event("output_item.added", item=call), False),
            ("server tool", event("output_item.done", item=search), False),
        ):
            with self.subTest(name):
                events.reset_mock()
                body = {"litellm_call_id": name, "stream": True}
                await self.handler.run("astra", AsyncMock(return_value=Stream()), body)
                token = self.controller.by_call_id[name].token
                for _ in range(2):
                    self.clock.time += 1
                    await hook({backoff.TOKEN_KEY: token}, chunk, None)
                await self.callback(name, Completed())

                (row,) = (
                    call.kwargs
                    for call in events.call_args_list
                    if call.args == ("request_completed",)
                )
                times = (row["first_content_ms"], row["generation_ms"])
                self.assertEqual(times, (1000, 1000) if timed else (None, None))

    async def test_streams_are_settled_by_the_callback_and_never_retried(self):
        d = self.configure()
        body = {"input": "hello", "litellm_call_id": "call-s"}
        dispatch = AsyncMock(return_value=Stream())

        stream = await self.handler.run("astra", dispatch, body)

        self.assertIsInstance(stream, Stream)
        reservation = self.controller.by_call_id["call-s"]
        self.assertEqual(reservation.state, "streaming")
        reserved = 2 + 4_096  # "hello" by its bytes with the margin, and output.
        self.assertEqual(reservation.charge.tokens, reserved + 1)
        self.assertEqual(d.budget.last_headers.remaining_tokens, 90_000)

        # An error inside the started stream reaches only the failure callback.
        await self.handler.async_log_failure_event(
            {"litellm_call_id": "call-s"}, None, None, None
        )
        dispatch.assert_awaited_once()
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["stream_failed"], 1)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), reserved + 1)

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

    async def test_trace_counts_retries_once_and_excludes_upstream_messages(self):
        writer = backoff.telemetry.writer
        self.enterContext(patch.object(writer, "enabled", return_value=True))
        events = self.enterContext(patch.object(writer, "emit"))
        azure = AsyncMock(
            side_effect=[
                throttle({"retry-after-ms": "2000"}, "private message"),
                Completed(),
            ]
        )
        await self.handler.run("astra", azure)
        calls = events.call_args_list
        completed = [c.kwargs for c in calls if c.args == ("request_completed",)]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0]["attempt"], 2)
        self.assertGreaterEqual(completed[0]["retry_wait_ms"], 2000)
        self.assertEqual(
            {c.kwargs["request_id"] for c in calls if "request_id" in c.kwargs},
            {completed[0]["request_id"]},
        )
        self.assertIn("cooldown", [c.kwargs.get("blocker") for c in calls])
        self.assertNotIn("private message", str(calls))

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
        error = ValueError("not retryable")

        async def dispatch():
            raise error

        try:
            await self.handler.run("astra", dispatch, {"input": "x"})
        except ValueError as caught:
            self.assertIs(caught, error)
            frames = [frame.f_code for frame, _ in walk_tb(caught.__traceback__)]
            self.assertIs(frames[-1], dispatch.__code__)
            self.assertEqual(len(frames), len(set(frames)))
        else:
            self.fail("Expected the dispatch error to propagate")

        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["settled_failed"], 1)

    async def test_either_disconnect_marker_is_enough(self):
        for number, marker in enumerate(
            ({"error_class": "ClientDisconnected"}, {"error_code": "499"})
        ):
            with self.subTest(marker=marker):
                d = self.configure(f"model-{number}")
                body = {"input": "hello", "litellm_call_id": "call"}
                stream = AsyncMock(return_value=Stream())
                await self.handler.run(d.name, stream, body)
                reserved = d.budget.tokens_used(self.clock.now())

                await self.handler.async_log_success_event(
                    {
                        "litellm_call_id": "call",
                        "standard_logging_object": {"error_information": marker},
                    },
                    Completed("resp_d", 8, 1),
                    None,
                    None,
                )
                self.assertEqual(d.budget.tokens_used(self.clock.now()), reserved)
                self.assertEqual(d.counters["cancelled_during_stream"], 1)

    async def test_a_server_error_keeps_the_output_reservation(self):
        for status in (500, 502, 503, 408):
            with self.subTest(status=status):
                d = self.configure(f"model-{status}")
                error = litellm.APIError(status, "broken", "azure", "astra")
                with self.assertRaises(litellm.APIError):
                    await self.handler.run(
                        d.name, AsyncMock(side_effect=error), {"input": "x" * 3_000}
                    )
                self.assertEqual(
                    d.budget.tokens_used(self.clock.now()), 1_000 * 1.1 + 4_096
                )


class MissingUsageTests(BackoffTestCase):
    """A complete response is complete whether or not it reports usage."""

    async def result_of(self, d, usage, **fields):
        result = SimpleNamespace(id="resp_1", usage=usage, **fields)
        result._hidden_params = Completed()._hidden_params
        body = {"input": "x" * 3_000, "litellm_call_id": "call"}
        await self.handler.run(d.name, AsyncMock(return_value=result), body)
        return d.budget.tokens_used(self.clock.now())

    async def test_absent_usage_keeps_the_reservation_and_teaches_nothing(self):
        d = self.configure()
        for usage in (None, {}, {"input_tokens": 10**30, "output_tokens": 0}):
            with self.subTest(usage=usage):
                d.budget.charges.clear()
                self.assertEqual(await self.result_of(d, usage), 1_100 + 4_096)
        self.assertEqual(d.counters["settled_without_usage"], 3)
        self.assertEqual(self.controller.reservations, {})
        calibration = self.controller.estimator.calibration("astra")
        learned = sum(len(outputs) for outputs in calibration.outputs.values())
        self.assertEqual((calibration.samples, learned), (0, 0))
        # The headers of the same response still count.
        self.assertEqual(d.budget.last_headers.remaining_tokens, 90_000)

    async def test_reported_zeros_are_usage_unless_litellm_made_them_up(self):
        d = self.configure()
        zeros = {"input_tokens": 0, "output_tokens": 0}
        self.assertEqual(await self.result_of(d, zeros, object="response"), 0)
        # An empty answer is ordinary usage.
        usage = {"input_tokens": 900, "output_tokens": 0}
        self.assertEqual(await self.result_of(d, usage, object="response"), 900)

        # LiteLLM fills in zeros for a Chat Completion without usage.
        chat = self.configure("chat")
        usage = {"prompt_tokens": 0, "completion_tokens": 0}
        used = await self.result_of(chat, usage, object="chat.completion")
        self.assertEqual(used, 1_100 + 4_096)

    async def test_a_stream_reported_with_zeros_keeps_its_reservation(self):
        d = self.configure()
        body = {"input": "x" * 3_000, "litellm_call_id": "call"}
        await self.handler.run("astra", AsyncMock(return_value=Stream()), body)
        await self.callback("call", Completed("resp", 0, 0))

        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1_100 + 4_096)
        self.assertEqual(d.counters["settled_without_usage"], 1)


class UntrustedMetadataTests(BackoffTestCase):
    async def test_unreadable_numbers_do_not_lose_the_response_or_the_rest(self):
        d = self.configure()
        result = Completed()
        result._hidden_params["additional_headers"].update(
            {"llm_provider-x-ratelimit-limit-tokens": "9" * 4_400}
        )

        sent = await self.handler.run(
            "astra", AsyncMock(return_value=result), {"input": "hi"}
        )

        self.assertIs(sent, result)
        self.assertEqual(d.budget.tokens_used(self.clock.now()), 1_000)
        self.assertIsNone(d.budget.reported_tpm)
        self.assertEqual(d.budget.last_headers.remaining_tokens, 90_000)
        self.assertEqual(self.controller.reservations, {})

    async def test_an_unreadable_hint_on_a_429_still_backs_off_and_retries(self):
        headers = {**RATE_LIMIT_HEADERS, "retry-after": "9" * 4_400}
        azure = AsyncMock(side_effect=[throttle(headers), Completed()])
        d = self.configure()

        await self.handler.run("astra", azure, {"input": "hi"})

        self.assertEqual(self.clock.sleeps, [1.0])  # The hint-less backoff.
        self.assertEqual(d.budget.requests_used(self.clock.now(), 60), 2)
        self.assertEqual(self.controller.reservations, {})

    async def test_broken_accounting_never_fails_an_answered_request(self):
        d = self.configure()
        estimator = self.controller.estimator
        body = {"input": "x" * 3_000}
        for result in (Completed(), Stream()):
            with (
                self.subTest(type(result).__name__),
                patch.object(estimator, "reconcile", side_effect=RuntimeError),
                patch.object(d, "observe", side_effect=RuntimeError),
                self.assertLogs("foundry.admission", "ERROR"),
            ):
                sent = await self.handler.run(
                    "astra", AsyncMock(return_value=result), body
                )
                self.assertIs(sent, result)
        # The complete response is settled; the stream awaits its callback.
        states = [r.state for r in self.controller.reservations.values()]
        self.assertEqual(states, ["streaming"])


class AttemptIdentityTests(BackoffTestCase):
    """Callbacks belong to one attempt, whatever call id the client chose."""

    auto_clock = False

    def request(self, text="hi", call_id="chosen"):
        """A request as the proxy builds it, with LiteLLM's logging object."""
        logging_obj = SimpleNamespace(model_call_details={"litellm_call_id": call_id})
        return {
            "input": text,
            "litellm_call_id": call_id,
            "litellm_logging_obj": logging_obj,
        }

    async def finish(self, body, response, event="success"):
        callback = getattr(self.handler, f"async_log_{event}_event")
        details = body["litellm_logging_obj"].model_call_details
        await callback(dict(details), response, None, None)

    async def stream(self, model, body):
        await self.handler.run(model, AsyncMock(return_value=Stream()), body)

    def used(self, model):
        deployment = self.controller.deployments[model]
        return deployment.budget.tokens_used(self.clock.now())

    async def test_concurrent_streams_with_one_call_id_settle_their_own(self):
        usage = {"first": (25, 7), "second": (250, 7)}
        for order in (("first", "second"), ("second", "first")):
            for models in (["a", "b"], ["same", "same"]):
                with self.subTest(order=order, models=models):
                    self.controller.deployments.clear()
                    for model in set(models):
                        self.configure(model)
                    bodies = {name: self.request() for name in usage}
                    for name, model in zip(usage, models, strict=True):
                        await self.stream(model, bodies[name])
                    model_of = dict(zip(usage, models, strict=True))

                    first, last = order
                    await self.finish(bodies[first], Completed("r1", *usage[first]))
                    self.assertEqual(len(self.controller.reservations), 1)
                    if models[0] != models[1]:
                        self.assertEqual(self.used(model_of[first]), sum(usage[first]))
                    await self.finish(bodies[last], Completed("r2", *usage[last]))

                    # Clean at once, not when the lease runs out.
                    self.assertEqual(self.controller.reservations, {})
                    self.assertEqual(self.controller.by_call_id, {})
                    self.assertEqual(sum(self.used(m) for m in set(models)), 289)

    async def test_competing_terminal_callbacks_retire_only_their_own_attempt(self):
        for first in ("success", "failure"):
            with self.subTest(first=first):
                self.configure(first)
                body, other = self.request(), self.request()
                await self.stream(first, body)
                await self.stream(first, other)
                success = self.finish(body, Completed("done", 25, 7))
                failure = self.finish(body, None, "failure")
                pair = (success, failure) if first == "success" else (failure, success)
                await asyncio.gather(*pair)
                self.assertEqual(len(self.controller.reservations), 1)
                before = self.used(first)
                await self.finish(body, Completed("late", 999, 999))
                self.assertEqual(self.used(first), before)
                await self.finish(other, Completed("other", 200, 8))
                self.assertFalse(self.controller.reservations)
                self.assertFalse(self.controller.by_call_id)
                self.assertLess(self.used(first), before)

    async def test_repeated_and_foreign_callbacks_change_nothing(self):
        self.configure()
        live, done, refused = (self.request() for _ in range(3))
        await self.stream("astra", live)
        await self.stream("astra", done)
        await self.finish(done, Completed("r", 25, 7))

        before = self.used("astra")
        await self.finish(done, Completed("r", 900, 900))
        await self.finish(done, None, "failure")
        # A request that was refused before it had a reservation.
        self.configure("busy").cooldown(1_000_000)
        with self.assertRaises(backoff.AdmissionError):
            await self.handler.run("busy", AsyncMock(), refused)
        await self.finish(refused, None, "failure")

        self.assertEqual(self.used("astra"), before)
        self.assertEqual(len(self.controller.reservations), 1)
        await self.finish(live, Completed("r", 250, 7))
        self.assertEqual(self.used("astra"), 289)

    async def test_a_call_id_alone_never_settles_a_tagged_request(self):
        """Another kind of request, such as an embedding, may reuse the id."""
        self.configure()
        body = self.request()
        await self.stream("astra", body)
        before = self.used("astra")

        await self.callback("chosen", Completed("r", 1, 1))

        self.assertEqual(self.used("astra"), before)
        self.assertEqual(len(self.controller.reservations), 1)

    async def test_without_a_tag_a_shared_call_id_settles_neither(self):
        """Better an expiring lease than another request's usage."""
        self.configure()
        for _ in range(2):
            body = {"input": "hi", "litellm_call_id": "chosen"}
            await self.stream("astra", body)
        await self.callback("chosen", Completed("r", 25, 7))
        self.assertEqual(len(self.controller.reservations), 2)

        # A missing callback ends with the lease.
        await self.clock.advance(1_801)
        self.controller.snapshot()
        self.assertEqual(self.controller.reservations, {})

    async def test_a_late_429_report_does_not_end_the_retry(self):
        self.configure()
        body = self.request()
        refused = throttle({"retry-after-ms": "1000"})
        azure = AsyncMock(side_effect=[refused, Stream()])
        task = asyncio.create_task(self.handler.run("astra", azure, body))
        await settle()
        await self.clock.advance(1)
        await task

        details = body["litellm_logging_obj"].model_call_details
        details["exception"] = refused
        await self.finish(body, None, "failure")
        self.assertEqual(len(self.controller.reservations), 1)

        # The stream's own failure, even if it is another 429, does.
        details["exception"] = throttle()
        await self.finish(body, None, "failure")
        self.assertEqual(self.controller.reservations, {})

    async def test_a_late_503_report_does_not_end_the_retry_and_tokens_stay_distinct(
        self,
    ):
        d = self.configure()
        body = self.request()
        rejected = unavailable({"retry-after-ms": "1000"})
        azure = AsyncMock(side_effect=[rejected, Stream()])
        task = asyncio.create_task(self.handler.run("astra", azure, body))
        await settle()
        await self.clock.advance(1)
        await task

        (reservation,) = self.controller.reservations.values()
        self.assertEqual(reservation.earlier_errors, (rejected,))
        self.assertEqual(d.counters["retries_503"], 1)
        details = body["litellm_logging_obj"].model_call_details
        self.assertEqual(details[backoff.TOKEN_KEY], reservation.token)
        details["exception"] = rejected
        await self.finish(body, None, "failure")
        self.assertEqual(len(self.controller.reservations), 1)

        # A repeated or foreign report with the first attempt's own token
        # cannot touch the second attempt either.
        details[backoff.TOKEN_KEY] = "token-of-the-first-attempt"
        await self.finish(body, None, "failure")
        self.assertEqual(len(self.controller.reservations), 1)
        details[backoff.TOKEN_KEY] = reservation.token

        # The stream's own failure does.
        details["exception"] = unavailable()
        await self.finish(body, None, "failure")
        self.assertEqual(self.controller.reservations, {})


class RetryPriorityTests(BackoffTestCase):
    """A retried request competes as the request it was, not as a new one."""

    auto_clock = False

    async def race(self, *delays):
        """The order in which A, B and C are sent; Azure refuses A's first try.

        Any two exceed the TPM together. B waits while A runs, so it becomes
        the head of the queue and goes next; then A competes with C.
        """
        self.configure(tpm=100_000, expected_output_tokens=60_000)
        order = []
        refusals = [throttle({"retry-after-ms": "1000"})]

        async def send(name, delay):
            async def azure():
                order.append(name)
                await self.clock.sleep(5)
                if name == "A" and refusals:
                    raise refusals.pop()
                return Completed()

            if delay:
                await self.clock.sleep(delay)
            body = {"input": "hi", "prompt_cache_key": name}
            await self.handler.run("astra", azure, body)

        names = zip("ABC", delays, strict=True)
        tasks = [asyncio.create_task(send(name, delay)) for name, delay in names]
        await self.clock.advance(200)
        await asyncio.gather(*tasks)
        return "".join(order)

    async def test_a_retry_keeps_the_age_it_had_earned(self):
        self.assertEqual(await self.race(0, 1, 3), "ABAC")

    async def test_a_retry_keeps_its_place_among_equals(self):
        self.assertEqual(await self.race(0, 0, 0), "ABAC")


class LimitDiscoveryTests(BackoffTestCase):
    auto_clock = False

    async def test_the_429_that_reveals_the_limit_reprices_its_own_retry(self):
        self.configure(tpm=None, rpm=None, max_wait_seconds=10)
        refused = throttle({"x-ratelimit-limit-tokens": "1000", "retry-after": "1"})
        azure = AsyncMock(side_effect=[refused, Completed()])
        task = asyncio.create_task(self.handler.run("astra", azure, {"input": "hello"}))
        await settle()
        waiter = self.controller.deployments["astra"].waiters[0]
        # 4,098 tokens reserved at first; the whole window is 1,000.
        self.assertEqual((waiter.cost, waiter.since), (1_000, 1000.0))
        self.assertEqual(waiter.deadline, 1010.0)

        await self.clock.advance(1)
        await task
        self.assertEqual(azure.await_count, 2)
        self.assertEqual(self.controller.deployments["astra"].counters["retries"], 1)

    async def test_a_retry_that_is_never_sent_is_not_counted(self):
        d = self.configure(tpm=1_000, max_wait_seconds=3)
        refused = throttle(
            {
                "x-ratelimit-limit-tokens": "1000",
                "x-ratelimit-remaining-tokens": "0",
                "x-ratelimit-reset-tokens": "60",
                "retry-after": "1",
            }
        )
        azure = AsyncMock(side_effect=refused)
        task = asyncio.create_task(self.handler.run("astra", azure, {"input": "hi"}))
        await self.clock.advance(3)

        with self.assertRaises(litellm.RateLimitError) as caught:
            await task
        self.assertIs(caught.exception, refused)
        azure.assert_awaited_once()
        self.assertEqual(d.counters["retries"], 0)
        self.assertEqual(d.counters["upstream_429_tpm"], 1)

        # Azure said one second, but its window resets 57 seconds from now.
        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, refused, UserAPIKeyAuth()
        )
        assert refused.headers is not None
        self.assertEqual(refused.headers["retry-after"], "57")


class ZeroWaitTests(BackoffTestCase):
    async def test_a_zero_wait_sends_what_fits_and_never_retries(self):
        """Under a real clock every step takes a little time."""

        class Ticking(FakeClock):
            @override
            def now(self):
                self.time += 0.000_1
                return self.time

        self.clock = Ticking(auto=True)
        self.handler.controller.clock = self.clock
        d = self.configure(tpm=10_000, max_wait_seconds=0)
        azure = AsyncMock(return_value=Completed())
        await self.handler.run("astra", azure, {"input": "hi"})
        azure.assert_awaited_once()

        refused = throttle({"retry-after-ms": "1000"})
        azure = AsyncMock(side_effect=refused)
        with self.assertRaises(litellm.RateLimitError):
            await self.handler.run("astra", azure, {"input": "hi"})
        azure.assert_awaited_once()

        d.budget.not_before = -math.inf
        d.budget.charge(9_000, self.clock.time, "-")
        with self.assertRaises(backoff.AdmissionError) as caught:
            await self.handler.run("astra", AsyncMock(), {"input": "hi"})
        self.assertEqual(caught.exception.rejected.code, "queue_timeout")


class TokenizerTests(unittest.IsolatedAsyncioTestCase):
    """The bundled o200k_base vocabulary, through the proxy's own loader."""

    @override
    def setUp(self):
        count = backoff.load_o200k()
        assert count is not None
        self.count = count

    async def test_repetitive_text_is_not_refused_for_its_bytes(self):
        """400 KB of separator lines is about 10,000 tokens, not 135,000."""
        handler = backoff.FoundryBackoff(
            FakeClock(auto=True), offload_text_bytes=math.inf
        )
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
        deployment = handler.controller.deployment(
            "astra", tpm=None, rpm=None, settings=AdmissionSettings()
        )
        # Never early: only a large body starts the timer of its deadline.
        handler.controller.clock = FakeClock()
        small = await handler.measure({"input": "x" * 100}, deployment, 2_000.0)
        large = await handler.measure({"input": "x" * 10_000}, deployment, 2_000.0)
        schema = {"tools": [{"description": "x" * 10_000}]}
        await handler.measure(schema, deployment, 2_000.0)

        self.assertEqual((small.text_tokens, large.text_tokens), (25, 2_500))
        self.assertEqual(threads, [True, False, False])

    def test_joining_parts_can_save_tokens_or_cost_them(self):
        """Why the refusal bound takes the smaller of two counts."""
        self.assertEqual(self.count("a"), 1)
        self.assertEqual(self.count("a" * 2_000), 250)
        pair = "adda" + "forward"
        self.assertEqual(self.count("adda") + self.count("forward"), 2)
        self.assertGreater(self.count(pair * 500), 1_000)

        for parts, smaller in (
            (["a"] * 2_000, 250),
            (["adda", "forward"] * 500, 1_000),
        ):
            content = [{"type": "input_text", "text": part} for part in parts]
            body = {"input": [{"role": "user", "content": content}]}
            estimate = backoff.TokenEstimator(counter=self.count).estimate(
                "astra", body, AdmissionSettings().estimator()
            )
            self.assertEqual(estimate.input_lower_bound(), math.floor(smaller * 0.9))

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

    def test_no_way_of_writing_the_option_yields_two_workers(self):
        """Checked against the pinned LiteLLM's own parser, without running it."""
        from litellm.proxy.proxy_cli import run_server

        def workers(arguments):
            checked = foundry_proxy_server.single_worker_arguments(arguments)
            foundry_proxy_server.check_single_worker(run_server, checked)
            context = run_server.make_context("litellm", [*checked])
            return context.params["num_workers"]

        self.enterContext(patch.dict("os.environ", {"NUM_WORKERS": "3"}))
        for arguments in (
            [],
            ["--num_workers=1"],
            ["--num_workers", "1", "--num_workers=1"],
            ["--port", "4001", "--", "x"],  # Nothing after "--" is an option.
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(workers(arguments), 1)

        for arguments in (
            ["--num_workers", "1", "--num_workers=2"],
            ["--num_workers=2", "--num_workers", "1"],
            ["--num_workers="],
            ["--num_workers", "one"],
            ["--num_workers", "-1"],
            ["--num_workers"],
        ):
            with (
                self.subTest(arguments=arguments),
                self.assertRaisesRegex(ValueError, "must be 1"),
            ):
                workers(arguments)

        # The second check stands on its own.
        with self.assertRaisesRegex(ValueError, "2 workers"):
            foundry_proxy_server.check_single_worker(run_server, ["--num_workers=2"])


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


class AzureAdapterContractTests(BackoffTestCase):
    async def test_direct_responses_failures_reach_dispatch_without_router(self):
        """Count sends below the router, including a timeout after sending."""
        deployment = self.configure(max_wait_seconds=0)
        sends = 0

        def azure(request: httpx.Request) -> httpx.Response:
            nonlocal sends
            sends += 1
            if status is None:
                raise httpx.ReadTimeout("fixture", request=request)
            return httpx.Response(
                status, json={"error": {"message": "fixture"}}, headers=headers
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(azure)) as client:
            transport = AsyncHTTPHandler(client=client)

            async def dispatch():
                return await litellm.aresponses(
                    model="azure/gpt-6.2-astra",
                    api_base="http://127.0.0.1/openai/v1",
                    api_key="test-only",
                    client=transport,
                    input="hello",
                )

            for status, headers, expected in (
                (429, {"retry-after": "300"}, litellm.RateLimitError),
                (503, {}, litellm.ServiceUnavailableError),
                (503, {"retry-after": "1"}, litellm.ServiceUnavailableError),
                (500, {}, litellm.APIError),
                (400, {}, litellm.BadRequestError),
                (401, {}, litellm.AuthenticationError),
                (403, {}, litellm.APIError),
                (None, {}, litellm.Timeout),
            ):
                with self.subTest(status=status, hinted=bool(headers)):
                    sends = 0
                    before = deployment.counters["admitted"]
                    with self.assertRaises(expected):
                        await self.handler.run("astra", dispatch, {"input": "hello"})
                    self.assertEqual(sends, 1)
                    self.assertEqual(deployment.counters["admitted"], before + 1)
                    self.assertFalse(self.controller.reservations)
                    await self.clock.advance(301)

    async def test_stream_headers_precede_usage_settlement_by_the_real_callback(self):
        """Replace only the HTTP transport, not the adapter or logging callback."""
        deployment = self.configure()
        body = {"input": "hello", "litellm_call_id": "adapter-contract"}
        # Without the router, use the base model: unknown aliases fake streaming.
        model = "gpt-6.2-astra"

        def azure(request: httpx.Request) -> httpx.Response:
            self.assertEqual(request.url.path, "/openai/v1/responses")
            self.assertIs(json.loads(request.content)["stream"], True)
            completed = {
                "type": "response.completed",
                "sequence_number": 1,
                "response": {
                    "id": "resp_fixture",
                    "object": "response",
                    "created_at": 1,
                    "model": model,
                    "status": "completed",
                    "output": [],
                    "usage": {
                        "input_tokens": 1234,
                        "output_tokens": 56,
                        "total_tokens": 1290,
                    },
                },
            }
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream", **RATE_LIMIT_HEADERS},
                text=f"data: {json.dumps(completed)}\n\ndata: [DONE]\n\n",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(azure)) as client:
            self.enterContext(
                patch.object(litellm, "_async_success_callback", [self.handler])
            )

            async def dispatch():
                return await litellm.aresponses(
                    model=f"azure/{model}",
                    api_base="http://127.0.0.1/openai/v1",
                    api_key="test-only",
                    client=AsyncHTTPHandler(client=client),
                    stream=True,
                    **body,
                )

            stream = await self.handler.run("astra", dispatch, body)
            self.assertEqual(deployment.snapshot()["azure"]["remaining_tokens"], 90_000)
            self.assertIn(body["litellm_call_id"], self.controller.by_call_id)
            assert isinstance(stream, AsyncIterable)
            async for _ in stream:
                pass

            # LiteLLM dispatches success logging in a background task.
            async with asyncio.timeout(5):
                while body["litellm_call_id"] in self.controller.by_call_id:
                    await asyncio.sleep(0.01)
        self.assertEqual(deployment.counters["settled_success"], 1)
        self.assertEqual(deployment.budget.tokens_used(self.clock.now()), 1290)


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

            class Events:
                # The proxy inspects the assembled response for tool containers.
                completed_response: object | None = None

                async def __aiter__(self):
                    self.completed_response = SimpleNamespace(output=[])
                    yield 'data: {"type":"response.completed"}\n\n'

            return Events()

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
        self.assertEqual(error["code"], "request_exceeds_tpm_budget")
        self.assertEqual(error["type"], "invalid_request_error")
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
        error = response.json()["error"]
        self.assertEqual(error["code"], "queue_timeout")
        self.assertEqual(error["type"], "rate_limit_error")
        self.assertEqual(
            error["provider_specific_fields"]["diagnostics"]["effective_tpm"], 1_000
        )
        route.assert_not_awaited()

    async def test_context_overflow_has_the_code_openai_clients_look_for(self):
        self.use_real_tokenizer()
        self.configure(tpm=1_000_000, context_tokens=100)
        route = AsyncMock()

        with proxy_app(self.handler, route) as app:
            for stream in (False, True):
                body = {"model": "astra", "input": "word " * 500, "stream": stream}
                response = await self.post(app, body)
                self.assertEqual(response.status_code, 400, response.text)
                error = response.json()["error"]
                self.assertEqual(error["code"], "context_length_exceeded")
                self.assertIn("does not shorten", error["message"])
                self.assertNotIn("word word", response.text)
        route.assert_not_awaited()

    async def test_an_error_from_azure_keeps_litellm_s_own_envelope(self):
        self.configure()
        refused = litellm.BadRequestError("no such tool", "astra", "azure")
        route = AsyncMock(side_effect=refused)

        with proxy_app(self.handler, route) as app:
            response = await self.post(app, {"model": "astra", "input": "hi"})

        self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(response.json()["error"]["code"], "400")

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
                    raise HTTPException(401, "no key")

                with patch.dict(app.dependency_overrides, {user_api_key_auth: refuse}):
                    refused = await client.get(foundry_proxy_server.STATUS_PATH)
        finally:
            app.router.routes[:] = routes_before

        self.assertEqual(allowed.status_code, 200, allowed.text)
        astra = allowed.json()["deployments"]["astra"]
        self.assertEqual(astra["configured"], {"tpm": 100_000, "rpm": 600})
        self.assertEqual(refused.status_code, 401)


def finished(*, status="completed", output=None):
    """A Responses result that has ended, with what its output holds."""
    result: Any = Completed()
    result.status = status
    result.output = (
        [{"type": "message", "content": [{"type": "output_text", "text": "hi"}]}]
        if output is None
        else output
    )
    return result


class NativeChatStream(Stream):
    """A native Chat stream wrapper: it keeps what it relayed, for itself."""

    def __init__(self, text="", *, disqualifying=False):
        super().__init__()
        self.response_uptil_now = text
        self.sent_first_chunk = bool(text)
        self._emitted_disqualifying_content = disqualifying


class ResponsesStream(Stream):
    """A Responses stream, whose every chunk reaches the streaming hook."""

    def __init__(self):
        super().__init__()
        self.completed_response = None
        self.request_data = {}


def chat_chunk(delta, finish=None):
    chunk = {
        "id": "chatcmpl-fixture",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "gpt-6.2-astra",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return f"data: {json.dumps(chunk)}\n\n"


def results(deployment):
    """The deployment's result counters, which hold only bounded labels."""
    return {
        key: count
        for key, count in deployment.counters.items()
        if key.startswith(("outcome_", "failure_", "failed_after"))
    }


def disconnected(call_id):
    return {
        "litellm_call_id": call_id,
        "standard_logging_object": {
            "error_information": {"error_class": "ClientDisconnected"}
        },
    }


class OutcomeRecordingTests(BackoffTestCase):
    """One result for each logical request, whoever reports it and when."""

    async def stream(self, call_id="call-1", dispatch=None):
        body = {"input": "hello", "litellm_call_id": call_id}
        await self.handler.run(
            "astra", dispatch or AsyncMock(return_value=Stream()), body
        )
        return self.controller.by_call_id[call_id]

    async def test_repeated_and_late_reports_count_one_result(self):
        d = self.configure()
        early = throttle()
        reservation = await self.stream(
            dispatch=AsyncMock(side_effect=[early, Stream()])
        )
        self.assertEqual(results(d), {})

        # The first attempt's failure arrives late; it is not this attempt's.
        late = {"litellm_call_id": "call-1", "exception": early}
        await self.handler.async_log_failure_event(late, None, None, None)
        self.assertEqual(results(d), {})

        await self.callback("call-1", finished())
        await self.callback("call-1", finished(status="incomplete"))
        await self.handler.async_log_failure_event(
            {"litellm_call_id": "call-1", "exception": RuntimeError("words")},
            None,
            None,
            None,
        )
        self.assertEqual(results(d), {"outcome_completed": 1})
        self.assertEqual(reservation.state, "settled")
        self.assertEqual(d.counters["admitted"], 2)

    async def test_a_cancelled_request_keeps_its_result_when_usage_arrives(self):
        self.clock.auto = False
        d = self.configure()
        started = asyncio.Event()

        async def slow_azure():
            started.set()
            await asyncio.Future()

        task = asyncio.create_task(
            self.handler.run(
                "astra", slow_azure, {"input": "y", "litellm_call_id": "c"}
            )
        )
        await started.wait()
        task.cancel()
        await settle()
        self.assertEqual(results(d), {"outcome_cancelled": 1})

        await self.callback("c", finished())
        self.assertEqual(results(d), {"outcome_cancelled": 1})
        self.assertEqual(
            d.counters["settled_success"] + d.counters["settled_without_usage"], 1
        )

    async def test_a_disconnect_is_a_result_and_not_a_failure(self):
        for reporter in ("success", "failure"):
            with self.subTest(reporter):
                d = self.configure(f"model-{reporter}")
                body = {"input": "hello", "litellm_call_id": reporter}
                await self.handler.run(d.name, AsyncMock(return_value=Stream()), body)
                kwargs = disconnected(reporter)
                if reporter == "success":
                    await self.handler.async_log_success_event(
                        kwargs, finished(), None, None
                    )
                else:
                    await self.handler.async_log_failure_event(
                        {**kwargs, "exception": RuntimeError("words")}, None, None, None
                    )
                self.assertEqual(results(d), {"outcome_disconnected": 1})

    async def test_failures_inside_a_stream_are_classified_without_the_message(self):
        d = self.configure()
        await self.stream()
        error = litellm.APIError(
            500, "SECRET-WORDS", "azure", "astra", body={"code": "server_error"}
        )
        await self.handler.async_log_failure_event(
            {"litellm_call_id": "call-1", "exception": error}, None, None, None
        )
        self.assertEqual(results(d), {"outcome_failed": 1, "failure_server": 1})
        self.assertNotIn("SECRET", str(dict(d.counters)))

    async def test_the_hook_keeps_only_kinds_and_works_with_telemetry_off(self):
        d = self.configure()
        reservation = await self.stream()
        details = {backoff.TOKEN_KEY: reservation.token}
        chunk = self.handler.async_post_call_streaming_deployment_hook
        self.assertFalse(backoff.telemetry.writer.enabled())

        for event in (
            {"type": "response.created"},
            {"type": "response.output_text.delta", "delta": "private-text"},
            {"type": "response.refusal.delta", "delta": "private-refusal"},
        ):
            await chunk(details, event, None)
        self.assertEqual(reservation.seen, backoff.Seen.TEXT | backoff.Seen.REFUSAL)
        # Flags, not text: nothing of the chunks is in the attempt.
        self.assertNotIn("private", repr(reservation))

        # A contradiction is unknown; a final nothing after output is not empty.
        await self.callback("call-1", finished(output=[]))
        self.assertEqual(results(d), {"outcome_unknown": 1})

    async def test_an_empty_result_needs_a_definitive_nothing(self):
        for label, result, expected in (
            ("nothing", finished(output=[]), "outcome_empty"),
            ("no output list", Completed(), "outcome_unknown"),
        ):
            with self.subTest(label):
                d = self.configure(f"model-{label}")
                result_ = await self.handler.run(
                    d.name, AsyncMock(return_value=result), {"input": "hello"}
                )
                self.assertIs(result_, result)
                self.assertEqual(results(d), {expected: 1})

    async def test_an_error_that_ends_the_request_is_counted_with_its_class(self):
        d = self.configure()
        error = litellm.BadRequestError(
            "SECRET-WORDS", "astra", "azure", body={"code": "content_filter"}
        )
        with self.assertRaises(litellm.BadRequestError):
            await self.handler.run(
                "astra", AsyncMock(side_effect=error), {"input": "x"}
            )
        self.assertEqual(results(d), {"outcome_failed": 1, "failure_blocked_prompt": 1})

    async def test_a_local_refusal_is_not_an_upstream_result(self):
        self.use_real_tokenizer()
        d = self.configure(tpm=1_000_000, context_tokens=100)
        with self.assertRaises(backoff.AdmissionError):
            await self.handler.run(
                "astra", AsyncMock(return_value=finished()), {"input": "word " * 500}
            )
        self.assertEqual(results(d), {})

    async def test_a_failing_observation_never_fails_or_unsettles_a_request(self):
        sent = finished()
        for label, target in (
            ("the classifier", patch.object(backoff, "classify_result")),
            ("the counter", None),
        ):
            with self.subTest(label):
                d = self.configure(f"model-{label}")
                with contextlib.ExitStack() as stack:
                    if target is not None:
                        stack.enter_context(target).side_effect = RuntimeError("bug")
                    else:
                        stack.enter_context(
                            patch.object(d, "count", side_effect=RuntimeError("bug"))
                        )
                    logs = stack.enter_context(
                        self.assertLogs("foundry.admission", "ERROR")
                    )
                    result = await self.handler.run(
                        d.name, AsyncMock(return_value=sent), {"input": "hello"}
                    )
                self.assertIs(result, sent)
                self.assertIn("outcome_failed", "\n".join(logs.output))
                # The settlement that follows is unaffected.
                self.assertEqual(self.controller.reservations, {})
                self.assertEqual(d.counters["settled_success"], 1)

    # --- Native Chat, where the hook sees the final chunk only -----------------

    async def native_chat(self, d, chunks, *, drop):
        """A real LiteLLM native Chat stream over a fixture Azure."""

        class Body(httpx.AsyncByteStream):
            @override
            async def __aiter__(self):
                for chunk in chunks:
                    yield chunk.encode()
                if drop:
                    raise httpx.ReadError("dropped")
                yield b"data: [DONE]\n\n"

        def azure(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, stream=Body()
            )

        http = httpx.AsyncClient(transport=httpx.MockTransport(azure))
        self.addAsyncCleanup(http.aclose)
        options: dict[str, Any] = {
            "api_key": "test-only",
            "azure_endpoint": "http://127.0.0.1",
            "api_version": "2024-10-21",
            "http_client": http,
            "max_retries": 0,
        }
        client = AsyncAzureOpenAI(**options)
        # LiteLLM copies its callbacks into global lists once; use this test's.
        for name in ("callbacks", "_async_success_callback", "_async_failure_callback"):
            self.enterContext(patch.object(litellm, name, [self.handler]))
        call_id = f"native-{uuid.uuid4().hex}"
        body = {
            "messages": [{"role": "user", "content": "hello"}],
            "litellm_call_id": call_id,
            "stream": True,
        }

        async def dispatch():
            return await litellm.acompletion(
                model="azure/gpt-6.2-astra", client=client, **body
            )

        stream = await self.handler.run(d.name, dispatch, body)
        reservation = self.controller.by_call_id[call_id]
        assert isinstance(stream, AsyncIterable)
        try:
            async for _ in stream:
                pass
        except Exception as error:
            return reservation, error
        finally:
            async with asyncio.timeout(5):
                while call_id in self.controller.by_call_id:
                    await asyncio.sleep(0.01)
        return reservation, None

    async def test_a_native_chat_stream_that_fails_after_text_is_partial_output(self):
        d = self.configure()
        chunks = [
            chat_chunk({"role": "assistant", "content": ""}),
            chat_chunk({"content": "private-words"}),
        ]
        reservation, error = await self.native_chat(d, chunks, drop=True)

        self.assertIsNotNone(error)
        # LiteLLM reports a native Chat chunk to the hook only at the end, so the
        # per-chunk flags know nothing; the wrapper's own record does.
        self.assertEqual(reservation.seen, backoff.Seen.NONE)
        self.assertFalse(reservation.relay_complete)
        self.assertEqual(
            results(d),
            {"outcome_failed": 1, "failure_connection": 1, "failed_after_output": 1},
        )

    async def test_a_native_chat_stream_that_fails_before_text_is_not_partial(self):
        d = self.configure()
        chunks = [chat_chunk({"role": "assistant", "content": ""})]
        _, error = await self.native_chat(d, chunks, drop=True)
        self.assertIsNotNone(error)
        self.assertEqual(results(d), {"outcome_failed": 1, "failure_connection": 1})

    async def test_a_native_chat_stream_is_read_from_the_wrapper_only_when_asked(self):
        d = self.configure()
        box = [NativeChatStream()]
        stream = box[0]

        async def dispatch():
            return box[0]

        await self.handler.run("astra", dispatch, {"litellm_call_id": "c"})
        reservation = self.controller.by_call_id["c"]
        self.assertEqual(reservation.relayed(), backoff.Seen.NONE)
        stream.response_uptil_now = "private-words"
        stream._emitted_disqualifying_content = True
        self.assertEqual(reservation.relayed(), backoff.Seen.TEXT | backoff.Seen.OTHER)
        # Held weakly: a stream whose end is never reported is not kept alive.
        del stream
        box.clear()
        self.assertEqual(reservation.relayed(), backoff.Seen.NONE)
        self.assertNotIn("private", repr(reservation))
        self.assertEqual(results(d), {})

    # --- A filter that ends a response after it started --------------------------

    async def test_a_filter_after_relayed_output_is_a_filtered_completion(self):
        blocked = litellm.BadRequestError(
            "SECRET-WORDS", "astra", "azure", body={"code": "content_filter"}
        )
        for label, stream, expected in (
            ("responses text", ResponsesStream(), backoff.Seen.TEXT),
            ("native chat text", NativeChatStream("private-words"), backoff.Seen.NONE),
        ):
            with self.subTest(label):
                d = self.configure(f"model-{label}")
                call_id = f"filter-{label}"
                await self.handler.run(
                    d.name,
                    AsyncMock(return_value=stream),
                    {"litellm_call_id": call_id},
                )
                reservation = self.controller.by_call_id[call_id]
                if expected:
                    reservation.seen = expected
                await self.handler.async_log_failure_event(
                    {"litellm_call_id": call_id, "exception": blocked}, None, None, None
                )
                self.assertEqual(
                    results(d), {"outcome_filtered": 1, "failed_after_output": 1}
                )

    async def test_a_filter_before_any_output_is_a_blocked_prompt(self):
        d = self.configure()
        await self.stream()
        blocked = litellm.BadRequestError(
            "SECRET-WORDS", "astra", "azure", body={"code": "content_filter"}
        )
        await self.handler.async_log_failure_event(
            {"litellm_call_id": "call-1", "exception": blocked}, None, None, None
        )
        self.assertEqual(results(d), {"outcome_failed": 1, "failure_blocked_prompt": 1})

    async def test_a_filter_after_the_first_delta_was_consumed_in_dispatch(self):
        """Converted Chat reads its first delta before dispatch returns."""
        d = self.configure()
        blocked = litellm.BadRequestError(
            "SECRET-WORDS", "astra", "azure", body={"code": "content_filter"}
        )

        async def dispatch():
            delta = {"choices": [{"delta": {"content": "private-words"}}]}
            await self.handler.async_post_call_streaming_deployment_hook(
                {}, delta, None
            )
            raise blocked

        with self.assertRaises(litellm.BadRequestError):
            await self.handler.run("astra", dispatch, {"litellm_call_id": "c"})
        self.assertEqual(results(d), {"outcome_filtered": 1, "failed_after_output": 1})

        # Without output the same error is the prompt's rejection.
        d = self.configure("model-bare")
        with self.assertRaises(litellm.BadRequestError):
            await self.handler.run(
                d.name, AsyncMock(side_effect=blocked), {"litellm_call_id": "d"}
            )
        self.assertEqual(results(d), {"outcome_failed": 1, "failure_blocked_prompt": 1})

    async def test_output_of_an_attempt_that_was_retried_is_not_the_requests(self):
        d = self.configure()
        blocked = litellm.BadRequestError(
            "words", "astra", "azure", body={"code": "content_filter"}
        )
        attempts = 0

        async def dispatch():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                delta = {"choices": [{"delta": {"content": "private-words"}}]}
                await self.handler.async_post_call_streaming_deployment_hook(
                    {}, delta, None
                )
                raise throttle({"retry-after-ms": "1000"})
            raise blocked

        with self.assertRaises(litellm.BadRequestError):
            await self.handler.run("astra", dispatch, {"litellm_call_id": "c"})
        self.assertEqual(attempts, 2)
        self.assertEqual(results(d), {"outcome_failed": 1, "failure_blocked_prompt": 1})

    # --- Server-run tools -----------------------------------------------------

    async def test_a_server_run_tool_beside_text_is_a_completed_response(self):
        search = {"type": "web_search_call"}
        message = {"type": "message", "content": [{"type": "output_text", "text": "x"}]}

        # Batch.
        d = self.configure("model-batch")
        await self.handler.run(
            d.name,
            AsyncMock(return_value=finished(output=[search, message])),
            {"input": "hello"},
        )
        self.assertEqual(results(d), {"outcome_completed": 1})

        # Streamed: the events, then the final object.
        d = self.configure("model-stream")
        await self.handler.run(
            d.name,
            AsyncMock(return_value=ResponsesStream()),
            {"input": "hello", "litellm_call_id": "web"},
        )
        reservation = self.controller.by_call_id["web"]
        details = {backoff.TOKEN_KEY: reservation.token}
        hook = self.handler.async_post_call_streaming_deployment_hook
        for event in (
            {"type": "response.output_item.added", "item": search},
            {"type": "response.output_item.done", "item": search},
            {"type": "response.output_text.delta", "delta": "words"},
        ):
            await hook(details, event, None)
        self.assertEqual(reservation.seen, backoff.Seen.TEXT | backoff.Seen.OTHER)
        await self.callback("web", finished(output=[search, message]))
        self.assertEqual(results(d), {"outcome_completed": 1})

    # --- What failed, and who said so ----------------------------------------------

    async def test_failures_are_split_between_the_provider_and_litellm(self):
        provider = litellm.InternalServerError("words", "azure", "astra")
        setattr(provider, PROVIDER_ORIGIN_STATUS_ATTRIBUTE, 500)
        wrapped_429 = litellm.exceptions.MidStreamFallbackError(
            "words", "astra", "azure", original_exception=throttle()
        )
        for label, error, expected in (
            ("provider 500", provider, {"failure_server": 1}),
            (
                "litellm connection",
                litellm.APIConnectionError(
                    message="words", llm_provider="azure", model="astra"
                ),
                {"failure_adapter": 1},
            ),
            (
                "conversion",
                litellm.InternalServerError("words", "azure", "astra"),
                {"failure_adapter": 1},
            ),
            ("mid-stream 429", wrapped_429, {"failure_throttled": 1}),
        ):
            with self.subTest(label):
                d = self.configure(f"model-{label}")
                call_id = f"c-{label}"
                await self.handler.run(
                    d.name,
                    AsyncMock(return_value=Stream()),
                    {"litellm_call_id": call_id},
                )
                await self.handler.async_log_failure_event(
                    {"litellm_call_id": call_id, "exception": error}, None, None, None
                )
                self.assertEqual(results(d), {"outcome_failed": 1, **expected})

    # --- Streams that nothing ever ends -----------------------------------------

    async def test_a_stream_whose_end_is_never_reported_is_unknown_at_expiry(self):
        self.clock.auto = False
        d = self.configure()
        await self.stream()
        self.assertEqual(results(d), {})

        await self.clock.advance(1_801)
        self.controller.snapshot()
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["lease_expired"], 1)
        self.assertEqual(results(d), {"outcome_unknown": 1})

        # Nothing more is counted by a late report, or a second snapshot.
        await self.callback("call-1", finished())
        self.controller.snapshot()
        self.assertEqual(results(d), {"outcome_unknown": 1})

    async def test_expiry_keeps_a_result_the_request_already_has(self):
        self.clock.auto = False
        d = self.configure()
        started = asyncio.Event()

        async def slow_azure():
            started.set()
            await asyncio.Future()

        task = asyncio.create_task(
            self.handler.run(
                "astra", slow_azure, {"input": "y", "litellm_call_id": "c"}
            )
        )
        await started.wait()
        task.cancel()
        await settle()
        self.assertEqual(results(d), {"outcome_cancelled": 1})

        await self.clock.advance(1_801)
        self.controller.snapshot()
        self.assertEqual(d.counters["lease_expired"], 1)
        self.assertEqual(results(d), {"outcome_cancelled": 1})

    async def test_a_failing_expiry_observer_never_keeps_a_lease_alive(self):
        self.clock.auto = False
        d = self.configure()
        await self.stream()

        def broken(reservation):
            raise ZeroDivisionError

        self.controller.on_expire = broken
        await self.clock.advance(1_801)
        self.controller.snapshot()
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["lease_expired"], 1)

    # --- Observation that breaks, and attempts that overlap --------------------------

    async def test_a_raising_thunk_or_trace_leaves_settlement_alone(self):
        d = self.configure()
        # The thunk that reads the verdict raises.
        with (
            patch.object(backoff, "_error_verdict", side_effect=RuntimeError("bug")),
            self.assertLogs("foundry.admission", "ERROR") as logs,
            self.assertRaises(litellm.BadRequestError),
        ):
            await self.handler.run(
                "astra",
                AsyncMock(side_effect=litellm.BadRequestError("w", "astra", "azure")),
                {"input": "x"},
            )
        self.assertIn("outcome_failed", "\n".join(logs.output))
        self.assertEqual(results(d), {})
        self.assertEqual(self.controller.reservations, {})

        # The trace that carries the verdict raises.
        writer = backoff.telemetry.writer
        self.enterContext(patch.object(writer, "enabled", return_value=True))
        self.enterContext(patch.object(writer, "emit"))
        self.enterContext(
            patch.object(
                backoff.telemetry.Trace, "result", side_effect=RuntimeError("x")
            )
        )
        d = self.configure("model-trace")
        sent = finished()
        with self.assertLogs("foundry.admission", "ERROR") as logs:
            result = await self.handler.run(
                d.name, AsyncMock(return_value=sent), {"input": "hello"}
            )
        self.assertIs(result, sent)
        self.assertIn("outcome_failed", "\n".join(logs.output))
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["settled_success"], 1)

    async def test_the_dispatching_mark_is_reset_after_a_cancelled_dispatch(self):
        self.configure()
        seen = []

        async def cancelled():
            seen.append(backoff._DISPATCHING.get())
            raise asyncio.CancelledError

        self.assertIsNone(backoff._DISPATCHING.get())
        with self.assertRaises(asyncio.CancelledError):
            await self.handler.run("astra", cancelled, {"input": "x"})
        self.assertIsNone(backoff._DISPATCHING.get())
        # During dispatch it named the attempt, which the hook relies on.
        self.assertEqual(len(seen), 1)
        self.assertIsInstance(seen[0], str)

        # And after a failure or a handed-back stream.
        for outcome in (RuntimeError("bug"), Stream()):
            dispatch = AsyncMock(
                **{
                    "side_effect"
                    if isinstance(outcome, Exception)
                    else "return_value": outcome
                }
            )
            with contextlib.suppress(RuntimeError):
                await self.handler.run("astra", dispatch, {"input": "x"})
            self.assertIsNone(backoff._DISPATCHING.get())

    async def test_a_late_failure_of_an_earlier_attempt_is_told_by_more_than_identity(
        self,
    ):
        self.clock.auto = False
        d = self.configure()
        details = {"litellm_call_id": "late"}
        body = {
            "input": "hello",
            "litellm_call_id": "late",
            "litellm_logging_obj": SimpleNamespace(model_call_details=details),
        }
        refused = throttle({"retry-after-ms": "1000"})
        attempts = 0

        async def dispatch():
            nonlocal attempts
            attempts += 1
            # LiteLLM stamps every attempt as it sends it.
            details[backoff.ATTEMPT_MARKER_KEY] = f"marker-{attempts}"
            if attempts == 1:
                raise refused
            return Stream()

        task = asyncio.create_task(self.handler.run("astra", dispatch, body))
        await settle()
        await self.clock.advance(1)
        await task
        (reservation,) = self.controller.reservations.values()
        self.assertEqual(reservation.earlier_markers, ("marker-1",))

        def report(exception, marker=None):
            return self.handler.async_log_failure_event(
                {
                    **details,
                    "exception": exception,
                    backoff.ATTEMPT_MARKER_KEY: marker
                    or details[backoff.ATTEMPT_MARKER_KEY],
                },
                None,
                None,
                None,
            )

        # An error wrapped around the one that was handled, or mapped from it.
        wrapper = RuntimeError("another object")
        wrapper.__cause__ = refused
        await report(wrapper)
        inner = RuntimeError("the one it came from")
        refused.__cause__ = inner
        await report(inner)
        # A different object, but stamped as the earlier attempt's own.
        await report(RuntimeError("unrelated object"), marker="marker-1")
        self.assertEqual(reservation.state, "streaming")
        self.assertEqual(len(self.controller.reservations), 1)
        self.assertEqual(results(d), {})
        self.assertEqual(d.counters["stream_failed"], 0)

        # The stream's own failure, stamped as its own, still ends it.
        await report(RuntimeError("the stream's own"))
        self.assertEqual(self.controller.reservations, {})
        self.assertEqual(d.counters["stream_failed"], 1)
        self.assertEqual(results(d), {"outcome_failed": 1, "failure_other": 1})

    # --- Redacted results ------------------------------------------------------

    async def test_a_redacted_result_is_never_called_empty_or_completed_by_its_text(
        self,
    ):
        redacted = REDACTED_BY_LITELLM
        text = finished(
            output=[
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": redacted}],
                }
            ]
        )
        for label, relayed, exact, expected in (
            ("no evidence", backoff.Seen.NONE, False, "outcome_unknown"),
            ("exact nothing", backoff.Seen.NONE, True, "outcome_empty"),
            ("text relayed", backoff.Seen.TEXT, True, "outcome_completed"),
            ("text relayed natively", backoff.Seen.TEXT, False, "outcome_completed"),
        ):
            with self.subTest(label):
                d = self.configure(f"model-{label}")
                call_id = f"r-{label}"
                await self.handler.run(
                    d.name,
                    AsyncMock(return_value=Stream()),
                    {"input": "hello", "litellm_call_id": call_id},
                )
                reservation = self.controller.by_call_id[call_id]
                reservation.seen = relayed
                reservation.relay_complete = exact
                with patch.object(litellm, "turn_off_message_logging", True):
                    await self.callback(call_id, text)
                self.assertEqual(results(d), {expected: 1})

    async def test_redaction_in_the_real_success_callback_leaves_structure_only(self):
        """The shipped policy: LiteLLM hands the callback a redacted copy."""
        seen_results = []
        classify = backoff.classify_result

        def spy(result, *context):
            seen_results.append(result)
            return classify(result, *context)

        self.enterContext(patch.object(backoff, "classify_result", spy))
        words = chat_chunk({"role": "assistant", "content": "private-words"})
        empty = chat_chunk({"role": "assistant", "content": ""})
        stop = chat_chunk({}, "stop")
        for label, redacted, chunks, expected in (
            ("plain text", False, [words, stop], {"outcome_completed": 1}),
            ("plain empty", False, [empty, stop], {"outcome_empty": 1}),
            ("redacted text", True, [words, stop], {"outcome_completed": 1}),
            # Empty and text look alike once redacted, and a native Chat stream
            # cannot prove nothing was relayed: undecided, never "empty".
            ("redacted empty", True, [empty, stop], {"outcome_unknown": 1}),
        ):
            with self.subTest(label):
                seen_results.clear()
                d = self.configure(f"model-{label}")
                with patch.object(litellm, "turn_off_message_logging", redacted):
                    await self.native_chat(d, chunks, drop=False)
                self.assertEqual(results(d), expected)
                (final,) = seen_results
                content = final.choices[0].message.content
                if redacted:
                    self.assertEqual(content, REDACTED_BY_LITELLM)
                else:
                    self.assertNotEqual(content, REDACTED_BY_LITELLM)
