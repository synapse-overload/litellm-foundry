"""Separate router retries from handler recovery and transport failures."""

import asyncio
import threading
import unittest
from unittest.mock import patch

import httpx

from tests.fakes import until
from tests.test_foundry_backoff import AsyncHTTPHandler, litellm
from tests.test_foundry_routes import ROUTES, ProxyRouteCase


class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_phase_does_not_trigger_a_second_transport_attempt(self):
        for fault in (
            httpx.ConnectTimeout,
            httpx.WriteTimeout,
            httpx.ReadTimeout,
            httpx.PoolTimeout,
            httpx.RemoteProtocolError,
        ):
            with self.subTest(fault=fault):
                await self.inject(fault)

    async def test_connection_recovery_depends_on_who_created_the_client(self):
        await self.inject(httpx.ConnectError, owned=False)
        await self.inject(httpx.ConnectError, owned=True)

    async def inject(self, fault, *, owned=True):
        attempts = []

        def transport(request):
            attempts.append(request.content)
            if len(attempts) == 1:
                raise fault("fixture", request=request)
            return httpx.Response(
                200,
                json={
                    "id": "resp_fixture",
                    "object": "response",
                    "created_at": 1,
                    "model": "fixture",
                    "status": "completed",
                    "output": [],
                },
            )

        async with (
            httpx.AsyncClient(transport=httpx.MockTransport(transport)) as first,
            httpx.AsyncClient(transport=httpx.MockTransport(transport)) as replacement,
        ):
            clients = [first, replacement] if owned else [replacement]
            with patch.object(AsyncHTTPHandler, "create_client", side_effect=clients):
                handler = AsyncHTTPHandler(client=None if owned else first)
                call = litellm.aresponses(
                    model="azure/gpt-6.2-astra",
                    api_key="test-only",
                    api_base="http://127.0.0.1/openai/v1",
                    input="hello",
                    client=handler,
                )
                if owned and fault is httpx.ConnectError:
                    result = await call
                    self.assertEqual(getattr(result, "status", None), "completed")
                    self.assertEqual(len(attempts), 2)
                    self.assertEqual(attempts[0], attempts[1])
                    self.assertTrue(replacement.is_closed)
                else:
                    expected = (
                        litellm.Timeout
                        if issubclass(fault, httpx.TimeoutException)
                        else litellm.APIError
                    )
                    with self.assertRaises(expected):
                        await call
                    self.assertEqual(len(attempts), 1)
                self.assertFalse(first.is_closed)

    async def test_cached_clients_are_scoped_and_expire_without_immediate_close(self):
        from litellm.caching.evicted_client_closer import EvictedClientCloser
        from litellm.caching.llm_caching_handler import LLMClientCache
        from litellm.llms.custom_httpx.http_handler import get_async_httpx_client

        now = 0.0
        closer = EvictedClientCloser(grace_seconds=10, clock=lambda: now)
        cache = LLMClientCache(evicted_client_closer=closer)
        with (
            patch.object(cache, "_clock", lambda: now),
            patch.object(litellm, "in_memory_llm_clients_cache", cache),
            patch.object(
                AsyncHTTPHandler,
                "create_client",
                side_effect=lambda **kw: httpx.AsyncClient(trust_env=False),
            ),
        ):

            def client(timeout):
                handler = get_async_httpx_client("azure", {"timeout": timeout})
                self.addAsyncCleanup(handler.close)
                return handler

            first = client(1)
            transport = first.client
            self.assertIs(first, client(1))
            self.assertIsNot(first, client(2))
            now = 3601.0
            self.assertIsNot(first, client(1))
            self.assertFalse(transport.is_closed)
            now += 11
            closer.reap()
            await until(lambda: transport.is_closed)

    async def test_one_connection_pool_releases_on_close_and_replaces_stale_socket(
        self,
    ):
        """Use a real socket, one held body and server-initiated orderly close."""
        accepted = 0
        calls = []
        closed = asyncio.Event()
        peers = set()

        async def serve(reader, writer):
            nonlocal accepted
            accepted += 1
            connection = accepted
            try:
                while True:
                    try:
                        await reader.readuntil(b"\r\n\r\n")
                    except asyncio.IncompleteReadError:
                        break
                    calls.append(connection)
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    await writer.drain()
                    if len(calls) == 2:
                        break
            finally:
                writer.close()
                await writer.wait_closed()
                if connection == 1:
                    closed.set()

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:

            def connected(reader, writer):
                peers.add(writer)
                group.create_task(serve(reader, writer))

            server = await asyncio.start_server(connected, "127.0.0.1", 0)
            url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/"
            async with (
                server,
                httpx.AsyncClient(
                    limits=httpx.Limits(max_connections=1), trust_env=False
                ) as client,
            ):
                handler = AsyncHTTPHandler(client=client)
                pending = await handler.post(url, stream=True, timeout=2)
                try:
                    with self.assertRaises(litellm.Timeout):
                        await handler.post(url, timeout=httpx.Timeout(2, pool=0.1))
                    self.assertEqual(calls, [1])
                    await pending.aread()
                finally:
                    await pending.aclose()
                self.assertEqual((await handler.post(url, timeout=2)).text, "ok")
                await closed.wait()
                self.assertEqual((await handler.post(url, timeout=2)).text, "ok")
            self.assertEqual(calls, [1, 1, 2])
        self.assertTrue(all(peer.is_closing() for peer in peers))


class DeadlineTests(ProxyRouteCase):
    async def test_idle_stream_after_content_fails_without_replay(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"idle-{route}"
                deployment = self.configure(name, route)
                gate = self.azure.gates[name] = threading.Event()
                self.azure.disconnected.add(name)
                try:
                    response = await self.post(
                        name, route, stream=True, stream_timeout=0.5, timeout=1
                    )
                finally:
                    gate.set()
                await self.active(0)
                self.assertEqual(response.status_code, 200)
                self.assertIn('"hi"', response.text)
                self.assertIn('"error"', response.text)
                self.assertIn("callback:failure", self.trace)
                self.assertEqual(deployment.counters["settled_without_usage"], 1)
                self.check_sends(deployment, route, 1, 1)

    async def test_translated_errors_preserve_provider_hint_and_status_class(self):
        for status in (408, 409, 422, 502, 504, 529):
            with self.subTest(status=status):
                name = f"error-{status}"
                deployment = self.configure(name, "responses")
                self.azure.failures[name] = [status] * 3
                self.azure.headers[name] = {"retry-after": "2"}
                response = await self.post(name, "responses")
                await until(lambda: "callback:failure" in self.trace)
                self.assertEqual(response.status_code, 503 if status == 529 else status)
                self.assertEqual(response.headers["llm_provider-retry-after"], "2")
                self.check_sends(deployment, "responses", 1, 1 if status == 422 else 3)

    async def test_total_deadline_expires_without_replay_and_is_refused_for_streams(
        self,
    ):
        for route in ROUTES:
            with self.subTest(route):
                # LiteLLM builds part of a route on its first request, which
                # can outlast the deadline below. Warm it on another deployment.
                warm = f"{route}-warm"
                self.configure(warm, route)
                self.assertEqual((await self.post(warm, route)).status_code, 200)
                name = f"{route}-total"
                deployment = self.configure(name, route)
                response = await self.post(name, route, stream=True, total_timeout=1)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(self.azure.bodies)
                self.assertFalse(deployment.counters["admitted"])
                self.azure.failures[name] = [0]
                response = await self.post(name, route, total_timeout=1)
                self.assertEqual(response.status_code, 408)
                self.assertEqual(self.attempts, 1)
                self.assertEqual(len(self.azure.bodies), 1)
                self.assertNotIn("total_timeout", self.azure.bodies[0])
                self.assertEqual(deployment.counters["cancelled_in_flight"], 1)

    async def test_router_releases_a_healthy_route_after_a_short_cooldown(self):
        self.settings["cooldown_time"] = 1
        name = "recovered-auth"
        deployment = self.configure(name, "responses")
        self.azure.failures[name] = [401]
        first = await self.post(name, "responses")
        self.assertEqual(first.status_code, 401)
        await until(lambda: "callback:failure" in self.trace)
        await asyncio.sleep(1.1)
        second = await self.post(name, "responses")
        self.assertEqual(second.status_code, 200)
        await until(lambda: "callback:success" in self.trace)
        self.check_sends(deployment, "responses", 2, 2)
