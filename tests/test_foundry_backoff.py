import asyncio
from datetime import UTC, datetime
from email.utils import format_datetime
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


def throttle(headers=None):
    return litellm.RateLimitError(
        "throttled",
        "azure",
        "astra",
        response=httpx.Response(
            429,
            request=httpx.Request("POST", "https://azure.example/openai/v1/responses"),
            headers=headers,
        ),
    )


class BackoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handler = backoff.FoundryBackoff()
        self.enterContext(patch.object(backoff, "handler", self.handler))
        self.clock = self.enterContext(
            patch.object(backoff, "monotonic", return_value=0)
        )
        self.enterContext(patch.object(backoff.random, "randint", return_value=0))

        async def advance(seconds):
            self.clock.return_value += seconds

        self.sleep = self.enterContext(
            patch.object(backoff, "sleep", side_effect=advance)
        )

    async def test_responses_waits_for_local_tpm_reset_and_streams_same_request(self):
        wall_time = 117.5

        def now():
            return wall_time + self.clock.return_value

        self.enterContext(patch.object(backoff, "time", side_effect=now))
        usage: Any = AsyncMock()
        usage.current.side_effect = lambda *_: 161337 if now() < 120 else 0
        limiter = ModelRateLimitingCheck(
            usage, clock=lambda: datetime.fromtimestamp(now(), UTC)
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
        app = proxy_server.app
        with (
            patch.dict(
                app.dependency_overrides, {user_api_key_auth: lambda: UserAPIKeyAuth()}
            ),
            patch.object(litellm, "callbacks", [self.handler]),
            patch.object(
                common_request_processing, "route_request", backoff.with_backoff(route)
            ),
        ):
            async with (
                asyncio.timeout(5),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                response = await client.post(
                    "/v1/responses",
                    json={"model": "astra", "input": "test", "stream": True},
                )

        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(
            response.headers["content-type"].startswith("text/event-stream")
        )
        self.sleep.assert_awaited_once_with(2.5)
        upstream.assert_awaited_once()
        self.assertEqual(route.await_count, 2)

    async def test_azure_hint_delays_only_the_throttled_model(self):
        entered_wait = asyncio.Event()
        reset = asyncio.Event()

        async def wait(seconds):
            entered_wait.set()
            await reset.wait()
            self.clock.return_value = seconds

        self.sleep.side_effect = wait
        azure = AsyncMock(
            side_effect=[throttle({"retry-after-ms": "2500", "Retry-After": "2"}), "ok"]
        )
        other = AsyncMock(return_value="other")
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(self.handler.run("astra", azure))
            await entered_wait.wait()
            self.assertEqual(await self.handler.run("sol", other), "other")
            self.assertEqual(azure.await_count, 1)

            second_call = AsyncMock(return_value="queued")
            second = tasks.create_task(self.handler.run("astra", second_call))
            await asyncio.sleep(0)
            second_call.assert_not_awaited()
            reset.set()

        self.assertEqual(first.result(), "ok")
        self.assertEqual(second.result(), "queued")
        self.assertTrue(all(call.args == (2.5,) for call in self.sleep.await_args_list))

    async def test_wait_budget_keeps_last_error_and_retry_headers(self):
        last = throttle({"retry-after-ms": "300000"})
        azure = AsyncMock(side_effect=[throttle({"retry-after": "90"}), last])

        with self.assertRaises(litellm.RateLimitError) as result:
            await self.handler.run("astra", azure)

        self.assertIs(result.exception, last)
        self.sleep.assert_awaited_once_with(90)
        await self.handler.async_post_call_failure_hook(
            {"model": "astra"}, last, UserAPIKeyAuth()
        )
        assert last.headers is not None
        self.assertEqual(last.headers["retry-after"], "300")
        self.assertEqual(last.headers["retry-after-ms"], "300000")

    async def test_cancellation_does_not_retry_and_other_errors_pass_through(self):
        started = asyncio.Event()

        async def wait(_):
            started.set()
            await asyncio.Future()

        self.sleep.side_effect = wait
        azure = AsyncMock(side_effect=throttle())
        async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
            task = tasks.create_task(self.handler.run("astra", azure))
            await started.wait()
            task.cancel()

        self.assertTrue(task.cancelled())
        azure.assert_awaited_once()
        self.sleep.assert_awaited_once_with(31)

        with self.assertRaisesRegex(ValueError, "not retryable"):
            await self.handler.run(
                "sol", AsyncMock(side_effect=ValueError("not retryable"))
            )

    async def test_http_date_and_router_cooldown_are_not_shortened(self):
        date = format_datetime(datetime.fromtimestamp(1101, tz=UTC), usegmt=True)
        with patch.object(backoff, "time", return_value=1000.5):
            self.assertEqual(backoff.retry_delay_ms({"Retry-After": date}), 100500)

        route = AsyncMock(
            side_effect=[RouterRateLimitError("astra", 80.5, True, []), "ok"]
        )
        self.assertEqual(await self.handler.run("astra", route), "ok")
        self.sleep.assert_awaited_once_with(80.5)
