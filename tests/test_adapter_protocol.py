"""Client-to-wire transformations and provenance under the pinned proxy."""

from unittest.mock import patch

from tests.fakes import until
from tests.test_foundry_routes import ROUTES, ProxyRouteCase, backoff

PIXEL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0l"
    "EQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
)


class ProtocolTests(ProxyRouteCase):
    async def test_response_identifier_round_trips_and_restores_context(self):
        name = "context-chain"
        deployment = self.configure(name, "responses")
        first = await self.post(
            name, "responses", instructions="brief", prompt_cache_key="synthetic"
        )
        self.assertEqual(first.status_code, 200)
        await until(lambda: "callback:success" in self.trace)
        second = await self.post(
            name, "responses", previous_response_id=first.json()["id"]
        )
        self.assertEqual(second.status_code, 200)
        await until(lambda: self.trace.count("callback:success") == 2)
        self.check_sends(deployment, "responses", 2, 2)
        original, continuation = self.azure.bodies
        self.assertEqual(original["prompt_cache_key"], "synthetic")
        self.assertEqual(continuation["previous_response_id"], f"resp_{name}")
        self.assertNotIn("instructions", continuation)
        self.assertEqual(deployment.counters["continuation_known"], 1)
        self.assertEqual(self.used(name), 64)

    async def test_schema_and_tool_result_keep_call_identity(self):
        schema = {
            "name": "result",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"a": {"type": "integer"}},
                "required": ["a"],
                "additionalProperties": False,
            },
        }
        function = {
            "name": "lookup",
            "description": "test",
            "parameters": {"type": "object", "properties": {}},
        }
        call = {
            "type": "function",
            "id": "call_1",
            "function": {"name": "lookup", "arguments": "{}"},
        }
        messages = [
            {"role": "system", "content": "brief"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ]
        for route in ("converted", "native"):
            with self.subTest(route):
                name = f"{route}-schema"
                deployment = self.configure(name, route)
                if route == "native":
                    self.azure.events[name] = self.azure.finished_chat(
                        name, "stop", False
                    )
                response = await self.post(
                    name,
                    route,
                    messages=messages,
                    tools=[{"type": "function", "function": function}],
                    response_format={"type": "json_schema", "json_schema": schema},
                )
                self.assertEqual(response.status_code, 200)
                await until(lambda: "callback:success" in self.trace)
                self.check_sends(deployment, route, 1, 1)
                (body,) = self.azure.bodies
                if route == "native":
                    self.assertEqual(body["messages"], messages)
                    self.assertEqual(body["response_format"]["json_schema"], schema)
                else:
                    self.assertEqual(
                        body["text"]["format"], {"type": "json_schema", **schema}
                    )
                    self.assertEqual(body["tools"][0]["name"], "lookup")
                    request, result = body["input"][-2:]
                    self.assertEqual(request["type"], "function_call")
                    self.assertEqual(result["type"], "function_call_output")
                    self.assertEqual(request["call_id"], "call_1")
                    self.assertEqual(result["call_id"], request["call_id"])
                    self.assertEqual(result["output"][0]["text"], "ok")

    async def test_inline_image_keeps_detail_without_external_fetch(self):
        direct = {"type": "input_image", "image_url": PIXEL, "detail": "low"}
        chat = {"type": "image_url", "image_url": {"url": PIXEL, "detail": "low"}}
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-image"
                deployment = self.configure(name, route)
                if route == "native":
                    self.azure.events[name] = self.azure.finished_chat(
                        name, "stop", False
                    )
                key, image = (
                    ("input", direct) if route == "responses" else ("messages", chat)
                )
                response = await self.post(
                    name, route, **{key: [{"role": "user", "content": [image]}]}
                )
                self.assertEqual(response.status_code, 200)
                await until(lambda: "callback:success" in self.trace)
                self.check_sends(deployment, route, 1, 1)
                (body,) = self.azure.bodies
                key = "messages" if route == "native" else "input"
                self.assertEqual(
                    body[key][0]["content"], [chat if route == "native" else direct]
                )

    async def test_tool_interrupted_after_arguments_is_not_replayed(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-tool-fault"
                deployment = self.configure(name, route)
                if route == "native":
                    first = self.azure.finished_chat(name, "tool", True)[0]
                    events = [
                        first,
                        {"error": {"code": "server_error", "message": "fixture"}},
                    ]
                else:
                    events = self.azure.terminal(name, "tool")[:3]
                    error = self.azure.terminal(name, "error")[-1]
                    events.append({**error, "sequence_number": 3})
                self.azure.events[name] = events
                response = await self.post(name, route, stream=True)
                await self.active(0)
                self.assertIn("lookup", response.text)
                self.assertIn("callback:failure", self.trace)
                self.check_sends(deployment, route, 1, 1)
                self.assertEqual(deployment.counters["settled_without_usage"], 1)
                self.assertGreater(
                    self.used(name), deployment.settings.expected_output_tokens
                )

    async def test_usage_subtotals_survive_conversion_without_double_charge(self):
        writer = backoff.telemetry.writer
        self.enterContext(patch.object(writer, "enabled", return_value=True))
        recorded = self.enterContext(patch.object(writer, "emit"))
        for route in ROUTES:
            for stream in (False, True):
                with self.subTest(route=route, stream=stream):
                    name = f"{route}-counts-{int(stream)}"
                    deployment = self.configure(name, route)
                    native = route == "native"
                    events = (
                        self.azure.finished_chat(name, "stop", stream)
                        if native
                        else self.azure.responses(name)
                    )
                    usage = (events[-1] if native else events[-1]["response"])["usage"]
                    usage[
                        "prompt_tokens_details" if native else "input_tokens_details"
                    ] = {"cached_tokens": 10}
                    usage[
                        "completion_tokens_details"
                        if native
                        else "output_tokens_details"
                    ] = {"reasoning_tokens": 4}
                    self.azure.events[name] = events
                    response = await self.post(name, route, stream=stream)
                    self.assertEqual(response.status_code, 200)
                    await self.active(0)
                    await until(lambda: "callback:success" in self.trace)
                    self.check_sends(deployment, route, 1, 1)
                    (row,) = [
                        c.kwargs
                        for c in recorded.call_args_list
                        if c.args == ("request_completed",)
                    ]
                    self.assertEqual(
                        (
                            row["source"],
                            row["actual_input"],
                            row["actual_output"],
                            row["cached_input"],
                            row["reasoning_tokens"],
                        ),
                        ("azure", 25, 7, 10, 4),
                    )
                    self.assertEqual(self.used(name), 32)
                    recorded.reset_mock()
