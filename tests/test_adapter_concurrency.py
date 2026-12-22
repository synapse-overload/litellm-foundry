"""What the pinned router holds through a stream and what releases it."""

import asyncio
import json
import threading
from unittest.mock import patch

from tests import test_foundry_routes as routes
from tests.fakes import until
from tests.test_foundry_routes import ROUTES, AdmissionSettings, ProxyRouteCase


class ConcurrentStreamTests(ProxyRouteCase):
    def configure_slot(self, name, route):
        self.deployment_params["max_parallel_requests"] = 1
        deployment = self.configure(name, route)
        deployment.settings = AdmissionSettings(max_wait_seconds=0)
        return deployment

    async def wait_for_successes(self, count):
        await until(lambda: self.trace.count("callback:success") == count)

    async def test_open_stream_and_competing_call_share_only_chat_slots(self):
        for route in ROUTES:
            with self.subTest(route=route):
                name = f"slot-{route}"
                deployment = self.configure_slot(name, route)
                gate = self.azure.gates[name] = threading.Event()
                async with asyncio.TaskGroup() as group:
                    first = group.create_task(self.post(name, route, stream=True))
                    try:
                        await until(lambda: "client:first-body" in self.trace)
                        if route == "native":
                            self.azure.events[name] = self.azure.finished_chat(
                                name, "stop", False
                            )
                        second = await self.post(name, route)
                        sent = 2 if route == "responses" else 1
                        self.assertEqual(deployment.counters["admitted"], 2)
                        self.assertEqual(second.status_code, 200 if sent == 2 else 429)
                        self.assertEqual(len(self.azure.bodies), sent)
                        self.assertFalse(first.done())
                    finally:
                        gate.set()
                await self.active(0)
                self.assertEqual(first.result().status_code, 200)
                self.assertEqual(self.used(name), 32 * sent)
                await self.handler.clock.sleep(11)
                followup = await self.post(name, route)
                self.assertEqual(followup.status_code, 200)
                await self.wait_for_successes(sent + 1)
                self.assertEqual(len(self.azure.bodies), sent + 1)
                self.assertEqual(self.used(name), 32 * (sent + 1))

    async def disconnect_after_body(self, name, route):
        # httpx's in-process transport requires a final body even on disconnect.
        # Drive the real app directly so a disconnected client can stop reading.
        data: dict[str, object]
        if route == "responses":
            path, data = "/v1/responses", {"input": "hello"}
        else:
            path = "/v1/chat/completions"
            data = {"messages": [{"role": "user", "content": "hello"}]}
        body = json.dumps({"model": name, "stream": True, **data}).encode()
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "http_version": "1.1",
            "headers": [(b"host", b"test"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 1),
            "server": ("test", 80),
        }
        first_body = asyncio.Event()
        received = False

        async def receive():
            nonlocal received
            if not received:
                received = True
                return {"type": "http.request", "body": body, "more_body": False}
            await first_body.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                self.assertEqual(message["status"], 200)
            elif message.get("body"):
                first_body.set()

        with patch.object(routes.proxy_server, "llm_router", self.router):
            async with asyncio.timeout(5):
                await self.app(scope, receive, send)
        self.assertTrue(first_body.is_set())

    async def test_disconnect_after_body_keeps_charge_but_releases_slot(self):
        for route in ROUTES:
            with self.subTest(route=route):
                name = f"disconnect-{route}"
                deployment = self.configure_slot(name, route)
                gate = self.azure.gates[name] = threading.Event()
                self.azure.disconnected.add(name)
                try:
                    await self.disconnect_after_body(name, route)
                    await self.active(0)
                finally:
                    gate.set()
                self.assertEqual(deployment.counters["cancelled_during_stream"], 1)
                # A client that left is a result of its own, never a failure.
                self.assertEqual(
                    {k: v for k, v in deployment.counters.items() if "outcome_" in k},
                    {"outcome_disconnected": 1},
                )
                self.assertNotIn("failure", str(dict(deployment.counters)))
                retained = self.used(name)
                self.assertGreaterEqual(
                    retained, deployment.settings.expected_output_tokens
                )
                del self.azure.gates[name]
                followup = await self.post(name, route, stream=True)
                self.assertEqual(followup.status_code, 200)
                await self.active(0)
                self.assertEqual(self.trace.count("settled"), 2)
                self.assertEqual(len(self.azure.bodies), 2)
                self.assertEqual(self.used(name), retained + 32)
