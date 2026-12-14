import asyncio
from datetime import UTC, datetime
from email.utils import format_datetime
from typing import Any
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
import httpx

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    from litellm import RateLimitError
    from litellm.types.router import RouterRateLimitError

    from scripts import foundry_backoff as backoff


# Stands in for the hook arguments that the callback never reads.
UNUSED: Any = None


class BackoffTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.handler = backoff.FoundryBackoff()
        self.clock = self.enterContext(
            patch.object(backoff, "monotonic", return_value=100)
        )
        self.enterContext(patch.object(backoff.random, "randint", return_value=0))

    async def record_failure(self, model, error):
        await self.handler.async_post_call_failure_hook({"model": model}, error, UNUSED)

    async def before_call(self, model):
        await self.handler.async_pre_call_hook(
            UNUSED, UNUSED, {"model": model}, "aresponses"
        )

    async def test_azure_ms_hint_reaches_client_and_gates_only_its_deployment(self):
        error = RateLimitError(
            "throttled",
            "azure",
            "astra",
            response=httpx.Response(
                429,
                request=httpx.Request(
                    "POST", "https://azure.example/openai/v1/responses"
                ),
                headers={
                    "retry-after-ms": "75432",
                    "Retry-After": "45",
                    "request-id": "fixture",
                },
            ),
        )
        await self.record_failure("astra", error)

        assert error.headers is not None
        self.assertEqual(error.headers["retry-after"], "76")
        self.assertGreaterEqual(int(error.headers["retry-after-ms"]), 75432)
        self.assertEqual(error.headers["request-id"], "fixture")

        self.clock.return_value = 120
        # A shorter overlapping hint must not win.
        await self.record_failure("astra", HTTPException(429))

        await self.before_call("sol")

        with self.assertRaises(HTTPException) as result:
            await asyncio.wait_for(
                self.before_call("astra"),
                1,
            )

        self.assertEqual(result.exception.status_code, 429)
        assert result.exception.headers is not None
        self.assertEqual(result.exception.headers["retry-after"], "56")
        self.assertAlmostEqual(
            int(result.exception.headers["retry-after-ms"]), 55432, delta=1
        )

    async def test_responses_rejects_early_retries_without_dispatch_or_longer_cooldown(
        self,
    ):
        import litellm
        from litellm.proxy import proxy_server
        from litellm.proxy._types import UserAPIKeyAuth
        from litellm.proxy.auth.user_api_key_auth import user_api_key_auth

        await self.record_failure("astra", HTTPException(429))
        app = proxy_server.app

        with (
            patch.dict(
                app.dependency_overrides, {user_api_key_auth: lambda: UserAPIKeyAuth()}
            ),
            patch.object(litellm, "callbacks", [self.handler]),
            patch(
                "litellm.proxy.common_request_processing.route_request",
                new_callable=AsyncMock,
            ) as route,
            self.assertLogs("LiteLLM Proxy", level="ERROR"),
        ):
            async with (
                asyncio.timeout(5),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                for now, remaining in ((125, "6"), (130, "1")):
                    self.clock.return_value = now
                    response = await client.post(
                        "/v1/responses",
                        json={"model": "astra", "input": "test", "stream": True},
                    )

                    self.assertEqual(response.status_code, 429)
                    self.assertEqual(response.headers["retry-after"], remaining)
                    self.assertEqual(
                        response.headers["retry-after-ms"], str(int(remaining) * 1000)
                    )

            route.assert_not_awaited()

        self.clock.return_value = 131
        await self.before_call("astra")

    async def test_two_headerless_or_invalid_retries_cross_a_minute(self):
        for headers in ({}, {"Retry-After": "not a date", "retry-after-ms": "-10"}):
            error = HTTPException(429, headers=headers)
            await self.record_failure("astra", error)

            assert error.headers is not None
            self.clock.return_value += int(error.headers["retry-after"])

        self.assertGreater(self.clock.return_value - 100, 60)

        error = HTTPException(403)
        await self.record_failure("sol", error)

        self.assertIsNone(error.headers)
        self.assertNotIn("sol", self.handler.not_before)

    async def test_http_date_and_router_generated_cooldown_are_not_shortened(self):
        date = format_datetime(datetime.fromtimestamp(1101, tz=UTC), usegmt=True)

        with patch.object(backoff, "time", return_value=1000.5):
            self.assertEqual(backoff.retry_delay_ms({"Retry-After": date}), 100500)

        # Typed loosely: the callback adds a headers attribute to the error.
        error: Any = RouterRateLimitError("astra", 80.5, True, [])
        await self.record_failure("astra", error)

        self.assertEqual(error.headers["retry-after"], "81")
        self.assertGreaterEqual(error.cooldown_time, 80.5)
