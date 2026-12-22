"""The generated routes through the real LiteLLM router, against a loopback server.

Only Azure is fake. The router, the conversion of Chat Completions to the
Responses API, the stream wrappers and the logging callbacks are LiteLLM's own,
because the proxy depends on how the pinned version connects them.
"""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any
import unittest
from unittest.mock import patch

import httpx

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    import litellm
    from litellm.proxy import common_request_processing, proxy_server
    from litellm.responses import streaming_iterator
    from litellm.router_python_host import PythonHost

    from scripts import foundry_backoff as backoff
    from scripts.foundry_admission import AdmissionSettings

from scripts.foundry_deployments import _route, load_policy
from tests.fakes import FakeClock, until
from tests.test_foundry_backoff import proxy_app

LIMITS = {"tpm": 100_000, "rpm": 600}


class LoopbackAzure:
    """Serve scripted replies on a private port and count actual wire sends."""

    def __init__(self) -> None:
        self.trace: list[str] = []
        self.failures: dict[str, list[int]] = {}
        self.first_stream: dict[str, list[dict[str, Any]]] = {}
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.finished = threading.Event()
        self.disconnected: set[str] = set()
        self.usage: dict[str, tuple[int, int] | None] = {}
        self.silent: set[str] = set()  # Answers without any output text.
        self.headers: dict[str, dict[str, str]] = {}
        self.gates: dict[str, threading.Event] = {}
        self.bodies: list[dict[str, Any]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                size = int(self.headers["Content-Length"])
                outer.answer(self, json.loads(self.rfile.read(size)))

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = False  # server_close joins the timeout handlers.
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,))
        self.thread.start()

    def close(self) -> None:
        self.finished.set()
        for gate in self.gates.values():
            gate.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def answer(self, http: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        self.bodies.append(body)
        name = http.path.partition("/deployments/")[2].partition("/")[0]
        name = name or body["model"]
        failures = self.failures.get(name)
        status = failures.pop(0) if failures else 200
        self.trace.append(f"send:{status}" if status else "send:stall")
        if status == 0:
            self.finished.wait(10)  # Accept the request but never send headers.
            return
        streaming = status == 200 and body.get("stream")
        http.send_response(status)
        http.send_header(
            "Content-Type", "text/event-stream" if streaming else "application/json"
        )
        for key, value in self.headers[name].items():
            http.send_header(key, value)
        http.end_headers()
        if status != 200:
            http.wfile.write(b'{"error":{"message":"fixture","code":"fixture"}}')
            return

        is_chat = "/chat/completions" in http.path
        events = self.first_stream.pop(name, None) or self.events.get(name)
        if events is None:
            events = self.chat(name) if is_chat else self.responses(name)
        if not streaming:
            reply = events[-1] if is_chat else events[-1]["response"]
            http.wfile.write(json.dumps(reply).encode())
            return
        for index, event in enumerate(events):
            # LiteLLM reads ahead to the first content, so only the end can wait.
            if index == len(events) - 1 and name in self.gates:
                self.gates[name].wait(10)
                if name in self.disconnected:
                    return
            http.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            http.wfile.flush()
        http.wfile.write(b"data: [DONE]\n\n")

    def responses(self, name: str) -> list[dict[str, Any]]:
        usage = self.usage[name]
        text = {"type": "output_text", "text": "hi", "annotations": []}
        message = {
            "type": "message",
            "id": "msg_1",
            "role": "assistant",
            "status": "completed",
            "content": [text],
        }
        response = {
            "id": f"resp_{name}",
            "object": "response",
            "created_at": 1,
            "model": name,
            "status": "completed",
            "output": [message],
            "usage": usage
            and {
                "input_tokens": usage[0],
                "output_tokens": usage[1],
                "total_tokens": sum(usage),
            },
        }
        started = {**response, "status": "in_progress", "output": [], "usage": None}
        delta = {
            "type": "response.output_text.delta",
            "sequence_number": 1,
            "delta": "hi",
            "item_id": "msg_1",
            "output_index": 0,
            "content_index": 0,
        }
        return [
            {"type": "response.created", "sequence_number": 0, "response": started},
            *([] if name in self.silent else [delta]),
            {
                "type": "response.completed",
                "sequence_number": 2,
                "response": response,
            },
        ]

    def terminal(self, name, outcome):
        started, delta, end = self.responses(name)
        response = end["response"]
        if outcome == "error":
            return [
                started,
                delta,
                {
                    "type": "error",
                    "sequence_number": 2,
                    "code": "server_error",
                    "message": "fixture",
                    "param": None,
                },
            ]
        if outcome in ("failed", "incomplete"):
            end["type"] = f"response.{outcome}"
            response["status"] = outcome
            response["output"][0]["status"] = "incomplete"
            if outcome == "failed":
                response["error"] = {"code": "server_error", "message": "fixture"}
            else:
                response["incomplete_details"] = {"reason": "max_output_tokens"}
            return [started, delta, end]
        if outcome == "empty":
            response["output"] = []
        elif outcome == "refusal":
            response["output"][0]["content"] = [
                {"type": "refusal", "refusal": "declined"}
            ]
        elif outcome == "tool":
            response["output"] = [
                {
                    "id": "fc_1",
                    "type": "function_call",
                    "name": "lookup",
                    "call_id": "call_1",
                    "arguments": "{}",
                    "status": "completed",
                }
            ]
        if not response["output"]:
            end["sequence_number"] = 1
            return [started, end]

        item = response["output"][0]
        initial = {**item, "status": "in_progress"}
        if outcome == "tool":
            initial["arguments"] = ""
            delta = {"type": "response.function_call_arguments.delta", "delta": "{}"}
        else:
            initial["content"] = []
            delta = {
                "type": "response.refusal.delta",
                "delta": "declined",
                "content_index": 0,
            }
        end["sequence_number"] = 4
        return [
            started,
            {
                "type": "response.output_item.added",
                "sequence_number": 1,
                "output_index": 0,
                "item": initial,
            },
            {**delta, "sequence_number": 2, "output_index": 0, "item_id": item["id"]},
            {
                "type": "response.output_item.done",
                "sequence_number": 3,
                "output_index": 0,
                "item": item,
            },
            end,
        ]

    def chat(self, name: str) -> list[dict[str, Any]]:
        usage = self.usage[name]
        chunk = {
            "id": "chatcmpl_1",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": name,
        }
        delta = {"role": "assistant", "content": "hi"}
        events: list[dict[str, Any]] = [
            {**chunk, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
            {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        if usage is not None:
            counts = {
                "prompt_tokens": usage[0],
                "completion_tokens": usage[1],
                "total_tokens": sum(usage),
            }
            events.append({**chunk, "choices": [], "usage": counts})
        return events

    def finished_chat(self, name, reason, stream):
        first, stop, usage = self.chat(name)
        message = first["choices"][0]["delta"]
        if reason in ("refusal", "empty", "tool"):
            message["content"] = None
            if reason == "refusal":
                message["refusal"] = "declined"
            elif reason == "tool":
                call: dict[str, Any] = {
                    "type": "function",
                    "id": "call_1",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
                if stream:
                    call["index"] = 0
                message["tool_calls"] = [call]
            reason = "tool_calls" if reason == "tool" else "stop"
        stop["choices"][0]["finish_reason"] = reason
        if stream:
            return [first, stop, usage]
        choice = {
            "index": 0,
            "message": message,
            "finish_reason": reason,
        }
        return [{**usage, "object": "chat.completion", "choices": [choice]}]


def rate_limits(limit: int, remaining: int) -> dict[str, str]:
    return {
        "x-ratelimit-limit-tokens": str(limit),
        "x-ratelimit-remaining-tokens": str(remaining),
        "x-ratelimit-limit-requests": "600",
        "x-ratelimit-remaining-requests": "599",
    }


class ObservedBackoff(backoff.FoundryBackoff):
    """Record the boundary events, never the request or response content."""

    def __init__(self, trace):
        super().__init__(FakeClock(auto=True), jitter_ms=lambda: 0)
        self.trace = trace
        self.events: list[tuple[str, tuple[int, int] | None]] = []

    def _dispatched(self, deployment, reservation, result):
        self.trace.append("handoff")
        self.events.append(("handoff", None))
        super()._dispatched(deployment, reservation, result)

    async def async_log_success_event(self, kwargs, response_obj, start_time, end_time):
        usage = backoff.usage_tokens(backoff._field(response_obj, "usage"))
        self.trace.append("callback:success")
        self.events.append(("success", usage))
        await super().async_log_success_event(
            kwargs, response_obj, start_time, end_time
        )

    async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
        usage = backoff.usage_tokens(backoff._field(response_obj, "usage"))
        self.trace.append("callback:failure")
        self.events.append(("failure", usage))
        await super().async_log_failure_event(
            kwargs, response_obj, start_time, end_time
        )


class RouteCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.azure = LoopbackAzure()
        self.addCleanup(self.azure.close)
        self.deployment_params: dict[str, object] = {}
        self.trace = self.azure.trace
        self.handler = ObservedBackoff(self.trace)
        self.controller = self.handler.controller
        environment = {
            "FOUNDRY_BASE_URL": self.azure.url,
            "AZURE_API_KEY": "test-only",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        self.enterContext(patch.dict("os.environ", environment))
        for callbacks in ("_async_success_callback", "_async_failure_callback"):
            self.enterContext(patch.object(litellm, callbacks, [self.handler]))
        name = "_estimate_usage_safely"  # As the server entry point does.
        marked = backoff.with_estimate_mark(getattr(streaming_iterator, name))
        self.enterContext(patch.object(streaming_iterator, name, marked))

    def route(self, *names, settings=None, timeout=None, **info):
        """A router with the entries the proxy generates for these deployments."""
        entries = []
        for name in names:
            entry = _route({"name": name, "model": "gpt-5", "limits": LIMITS}, {}, [])
            entry["model_info"].update(info)
            # The generated file leaves these to LiteLLM's configuration loader.
            entry["litellm_params"].update(
                api_base=self.azure.url, api_key="test-only", api_version="preview"
            )
            entry["litellm_params"].update(self.deployment_params)
            if timeout is not None:
                entry["litellm_params"]["timeout"] = timeout
            entries.append(entry)
            if settings is None:
                self.controller.deployment(
                    name, tpm=100_000, rpm=600, settings=AdmissionSettings()
                )
            self.azure.usage[name] = (25, 7)
            self.azure.headers[name] = rate_limits(100_000, 99_975)
        self.router = litellm.Router(
            model_list=entries, **(settings or {"num_retries": 0})
        )

    async def open(self, name, *, chat, call_id="chosen-by-the-client"):
        """Start a stream through the admission wrapper; returns it unread."""
        content = (
            {"messages": [{"role": "user", "content": "hello"}]}
            if chat
            else {"input": "hello"}
        )
        body = {"model": name, "stream": True, "litellm_call_id": call_id, **content}
        call = self.router.acompletion if chat else self.router.aresponses

        async def dispatch():
            return await call(**body)

        return await self.handler.run(name, dispatch, body, self.router)

    async def read(self, stream):
        async for _ in stream:
            pass

    async def active(self, count):
        """LiteLLM reports a finished stream from a background task."""
        await until(lambda: len(self.controller.reservations) == count)

    def used(self, name):
        deployment = self.controller.deployments[name]
        return deployment.budget.tokens_used(self.handler.clock.now())


def stream_events(response):
    return [
        json.loads(line[5:])
        for line in response.iter_lines()
        if line.startswith("data:") and line[5:].strip() != "[DONE]"
    ]


ROUTES = ("responses", "converted", "native")


class ProxyRouteCase(RouteCase):
    def setUp(self):
        super().setUp()
        policy = Path(__file__).resolve().parents[1] / "litellm.policy.yaml"
        config, _, _ = load_policy(policy)
        self.settings = config["router_settings"]
        self.enterContext(
            patch.dict(
                proxy_server.general_settings,
                {
                    "cancel_on_disconnect": config["general_settings"][
                        "cancel_on_disconnect"
                    ]
                },
            )
        )
        for key in ("drop_params", "turn_off_message_logging"):
            self.enterContext(
                patch.object(litellm, key, config["litellm_settings"][key])
            )
        accepted = set(proxy_server.router_init_args()).difference(
            proxy_server.ROUTER_SETTINGS_MANAGED_OUTSIDE_CONFIG
        )
        self.assertFalse(self.settings.keys() - accepted, "Ignored router settings")
        self.settings.update(
            router_general_settings=proxy_server.RouterGeneralSettings(
                async_only_mode=True
            ),
            ignore_invalid_deployments=True,
        )
        self.timeouts: list[tuple[object, object]] = []
        self.enterContext(patch.object(backoff, "handler", self.handler))
        self.enterContext(
            patch.object(backoff.telemetry.writer, "enabled", return_value=False)
        )
        self.app = self.enterContext(
            proxy_app(self.handler, common_request_processing.route_request)
        )
        self.attempts = 0
        invoke = PythonHost.invoke

        def observe(host, op):
            endpoint = invoke(host, op)
            if op not in ("acompletion", "aresponses"):
                return endpoint

            async def call(*args, **kwargs):
                self.attempts += 1
                self.trace.append(f"adapter:{op}")
                self.timeouts.append(
                    (kwargs.get("timeout"), kwargs.get("stream_timeout"))
                )
                return await endpoint(*args, **kwargs)

            return call

        # Count router-to-adapter calls separately from socket sends. Skip only
        # the router's wall-clock wait; its retry decisions still run.
        self.enterContext(patch.object(PythonHost, "invoke", observe))
        self.delays: list[float] = []

        async def sleep(host, delay):
            self.trace.append("router:wait")
            self.delays.append(delay)
            await asyncio.sleep(0)

        self.enterContext(patch.object(PythonHost, "sleep", sleep))

    def configure(self, name, route, *, control=False, timeout=None):
        settings = self.settings.copy()
        if control:
            settings["num_retries"] = 0
        info = (
            {"mode": "chat", "base_model": "azure/gpt-4o"} if route == "native" else {}
        )
        self.route(name, settings=settings, timeout=timeout, **info)
        self.handler.events.clear()
        self.attempts = 0
        self.azure.bodies.clear()
        self.trace.clear()
        self.delays.clear()
        self.timeouts.clear()
        deployment = self.handler.deployment_for(name, self.router)
        assert deployment is not None, "Generated route must resolve uniquely"
        admit = deployment.admit
        finish = deployment._finish

        async def admitted(*args, **kwargs):
            reservation = await admit(*args, **kwargs)
            self.trace.append("admitted")
            return reservation

        def settled(*args, **kwargs):
            finish(*args, **kwargs)
            self.trace.append("settled")

        self.enterContext(patch.object(deployment, "admit", admitted))
        self.enterContext(patch.object(deployment, "_finish", settled))
        method = "aresponses" if route == "responses" else "acompletion"
        dispatch = getattr(self.router, method)

        async def routed(*args, **kwargs):
            self.trace.append("router")
            return await dispatch(*args, **kwargs)

        self.enterContext(patch.object(self.router, method, routed))
        return deployment

    async def post(self, name, route, *, stream=False, disconnect=None, **params):
        content: dict[str, Any]
        if route == "responses":
            path, content = "/v1/responses", {"input": "hello"}
        else:
            path, content = (
                "/v1/chat/completions",
                {"messages": [{"role": "user", "content": "hello"}]},
            )

        async def observe(scope, receive, send):
            started = False

            async def forward(message):
                nonlocal started
                if message["type"] == "http.response.body":
                    if message.get("body") and not started:
                        self.trace.append("client:first-body")
                        started = True
                    if not message.get("more_body", False):
                        self.trace.append("client:end")
                await send(message)

            body_read = False

            async def incoming():
                nonlocal body_read
                if body_read and disconnect is not None:
                    await disconnect.wait()
                    self.trace.append("client:disconnect")
                    return {"type": "http.disconnect"}
                message = await receive()
                body_read = not message.get("more_body", False)
                return message

            self.trace.append("request")
            await self.app(scope, incoming, forward)

        async with (
            asyncio.timeout(8),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=observe), base_url="http://test"
            ) as client,
        ):
            with patch.object(proxy_server, "llm_router", self.router):
                return await client.post(
                    path, json={"model": name, "stream": stream, **content, **params}
                )

    def check_sends(self, deployment, route, admissions, max_attempts):
        self.assertEqual(deployment.counters["admitted"], admissions)
        for event in ("admitted", "router", "settled"):
            self.assertEqual(self.trace.count(event), admissions, self.trace)
        self.assertIn(self.attempts, range(admissions, max_attempts + 1))
        self.assertEqual(len(self.azure.bodies), self.attempts)
        for body in self.azure.bodies:
            self.assertIn("messages" if route == "native" else "input", body)
        self.assertFalse(self.controller.reservations)

    def fail_before_content(self, name, route):
        if route == "native":
            events = [{"error": {"code": "server_error", "message": "fixture"}}]
        else:
            created, _, error = self.azure.terminal(name, "error")
            error["sequence_number"] = 1
            events = [created, error]
        self.azure.first_stream[name] = events


class LifecycleTests(ProxyRouteCase):
    async def test_timeout_precedence_at_adapter_boundary(self):
        for route in ROUTES:
            for stream in (False, True):
                with self.subTest(route=route, stream=stream):
                    name = f"{route}-timeout-order-{int(stream)}"
                    deployment = self.configure(name, route, timeout=2.5)
                    if route == "native":
                        self.azure.events[name] = self.azure.finished_chat(
                            name, "stop", stream
                        )
                    response = await self.post(
                        name, route, stream=stream, timeout=8, stream_timeout=4
                    )
                    self.assertEqual(response.status_code, 200)
                    await self.wait_for_successes(1)
                    self.check_sends(deployment, route, 1, 1)
                    expected = 4 if stream and route == "responses" else 8
                    self.assertEqual(self.timeouts, [(expected, 4)])
                    self.assertNotIn("timeout", self.azure.bodies[0])
                    self.assertNotIn("stream_timeout", self.azure.bodies[0])

    async def test_zero_retry_control_stops_before_content_recovery(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-early-control"
                deployment = self.configure(name, route, control=True)
                self.fail_before_content(name, route)
                response = await self.post(name, route, stream=True)
                await self.active(0)
                await until(lambda: "callback:failure" in self.trace)
                self.check_sends(deployment, route, 1, 1)
                self.assertNotIn("router:wait", self.trace)
                if route == "responses":
                    self.assertEqual(
                        stream_events(response)[-1]["type"], "response.failed"
                    )
                else:
                    self.assertEqual(response.status_code, 500)

    async def test_stream_recovery_never_replays_after_first_client_body(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-early"
                deployment = self.configure(name, route)
                self.fail_before_content(name, route)
                response = await self.post(name, route, stream=True)
                await self.active(0)
                await until(lambda: "callback:failure" in self.trace)
                if self.attempts > 1:
                    await until(lambda: "callback:success" in self.trace)
                    self.assertEqual(response.status_code, 200)
                    self.assertIn(("success", (25, 7)), self.handler.events)
                self.check_sends(deployment, route, 1, 2)
                after_body = self.trace[self.trace.index("client:first-body") :]
                self.assertFalse(
                    any(e.startswith("send:") for e in after_body), self.trace
                )
                self.assertEqual(self.trace.count("client:end"), 1)

    async def test_authentication_cooldown_does_not_send_or_charge_the_next_call(self):
        name = "auth-cooldown"
        deployment = self.configure(name, "responses")
        self.azure.failures[name] = [401]
        first = await self.post(name, "responses")
        self.assertEqual(first.status_code, 401)
        await until(lambda: "callback:failure" in self.trace)
        charged = self.used(name)
        # Do not advance our fake clock against the router's real cooldown.
        deployment.settings = AdmissionSettings(max_wait_seconds=0)
        second = await self.post(name, "responses")
        self.assertEqual(second.status_code, 429)
        await until(lambda: self.trace.count("callback:failure") == 2)
        self.assertEqual(self.trace.count("router"), 2)
        self.assertEqual(len(self.azure.bodies), 1)
        self.assertEqual(self.used(name), charged)
        self.assertFalse(self.controller.reservations)

    async def test_request_can_lower_retry_budget_without_forwarding_it(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-no-retry"
                deployment = self.configure(name, route)
                self.azure.failures[name] = [503]
                response = await self.post(name, route, num_retries=0)
                self.assertEqual(response.status_code, 503)
                await until(lambda: "callback:failure" in self.trace)
                self.check_sends(deployment, route, 1, 1)
                self.assertNotIn("num_retries", self.azure.bodies[0])

    async def test_content_gate_separates_handoff_from_usage_and_end(self):
        name = "gated-response"
        deployment = self.configure(name, "responses")
        gate = self.azure.gates[name] = threading.Event()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(self.post(name, "responses", stream=True))
            try:
                await until(lambda: "client:first-body" in self.trace or task.done())
                self.assertIn("client:first-body", self.trace)
                self.assertLess(
                    self.trace.index("handoff"), self.trace.index("client:first-body")
                )
                self.assertNotIn("settled", self.trace)
                self.assertNotIn("client:end", self.trace)
                self.assertEqual(len(self.controller.reservations), 1)
            finally:
                gate.set()
        self.assertEqual(task.result().status_code, 200)
        await self.active(0)
        self.check_sends(deployment, "responses", 1, 1)
        self.assertLess(
            self.trace.index("callback:success"), self.trace.index("settled")
        )
        self.assertEqual(self.used(name), 32)

    async def test_disconnect_before_headers_abandons_the_only_send(self):
        name = "disconnect-before-headers"
        deployment = self.configure(name, "responses")
        self.azure.failures[name] = [0]
        disconnect = asyncio.Event()
        async with asyncio.TaskGroup() as group:
            task = group.create_task(
                self.post(name, "responses", disconnect=disconnect)
            )
            await until(lambda: "send:stall" in self.trace or task.done())
            disconnect.set()
        self.assertEqual(task.result().status_code, 499)
        self.assertEqual(self.trace.count("send:stall"), 1)
        self.assertEqual(deployment.counters["cancelled_in_flight"], 1)
        self.assertGreater(self.used(name), deployment.settings.expected_output_tokens)

    async def test_cancel_during_router_wait_stops_resend_and_keeps_charge(self):
        name = "cancel-wait"
        deployment = self.configure(name, "responses")
        self.azure.failures[name] = [503]
        self.azure.headers[name] = {"retry-after": "2"}
        waiting = asyncio.Event()

        async def pause(host, delay):
            self.delays.append(delay)
            waiting.set()
            await asyncio.Event().wait()

        with patch.object(PythonHost, "sleep", pause):
            task = asyncio.create_task(self.post(name, "responses"))
            try:
                await until(lambda: waiting.is_set() or task.done())
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertGreaterEqual(self.delays[0], 2)
        self.assertEqual(self.attempts, 1)
        self.assertEqual(len(self.azure.bodies), 1)
        self.assertEqual(deployment.counters["cancelled_in_flight"], 1)
        self.assertGreater(self.used(name), deployment.settings.expected_output_tokens)
        (reservation,) = self.controller.reservations.values()
        self.assertEqual(reservation.state, "abandoned")
        self.controller.expire_leases(reservation.lease_until)
        self.assertFalse(self.controller.reservations)

    async def wait_for_successes(self, count):
        await until(lambda: self.trace.count("callback:success") >= count)

    async def test_repeated_prompts_preserve_controls_without_caching(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-repeat"
                deployment = self.configure(name, route)
                params: dict[str, Any] = {"max_completion_tokens": 200}
                if route == "native":
                    self.azure.events[name] = self.azure.finished_chat(
                        name, "stop", False
                    )
                elif route == "converted":
                    params["reasoning_effort"] = "high"
                else:
                    params = {
                        "reasoning": {"effort": "high"},
                        "max_output_tokens": 200,
                        "store": False,
                    }
                for index in (1, 2):
                    response = await self.post(name, route, **params)
                    self.assertEqual(response.status_code, 200)
                    await self.wait_for_successes(index)
                    self.assertEqual(self.used(name), 32 * index)
                self.check_sends(deployment, route, 2, 2)
                for body in self.azure.bodies:
                    if route == "native":
                        self.assertEqual(body["max_completion_tokens"], 200)
                    else:
                        self.assertEqual(body["reasoning"], {"effort": "high"})
                        self.assertEqual(body["max_output_tokens"], 200)
                        self.assertNotIn("reasoning_effort", body)
                    if route == "responses":
                        self.assertIs(body["store"], False)


class ProxyContractTests(ProxyRouteCase):
    async def test_failure_sends_with_policy_and_without_router_retries(self):
        hints = {"retry-after": "300", "retry-after-ms": "300000"}
        for route in ROUTES:
            for control in (True, False):
                for status, hinted in (
                    (400, False),
                    (401, False),
                    (403, False),
                    (404, False),
                    (429, True),
                    (500, False),
                    (503, False),
                    (503, True),
                    (0, False),
                ):
                    name = f"{route}-{status}-{int(hinted)}-{int(control)}"
                    with self.subTest(name, control=control):
                        deployment = self.configure(
                            name,
                            route,
                            control=control,
                            timeout=0.3 if not status else None,
                        )
                        limit = (
                            1
                            if control or status in (400, 401, 404, 429)
                            else 1 + self.settings["num_retries"]
                        )
                        self.azure.failures[name] = [status] * limit
                        self.azure.headers[name] = hints if hinted else {}
                        response = await self.post(name, route)
                        await until(lambda: self.handler.events)
                        self.assertEqual(response.status_code, status or 408)
                        self.assertEqual(self.handler.events, [("failure", None)])
                        # Bound router attempts, but don't require it to replay a
                        # possibly accepted request. Every send needs an attempt.
                        self.check_sends(deployment, route, 1, limit)
                        retry = {
                            key: response.headers[key]
                            for key in hints
                            if key in response.headers
                        }
                        if status == 429:
                            self.assertEqual(retry, hints)
                            self.assertEqual(self.used(name), 0)
                        else:
                            self.assertEqual(deployment.counters["settled_failed"], 1)
                            if hinted:
                                for key, value in hints.items():
                                    self.assertEqual(
                                        response.headers[f"llm_provider-{key}"], value
                                    )
                            else:
                                self.assertEqual(retry, {})
                            output = deployment.settings.expected_output_tokens
                            self.assertGreater(self.used(name), 0)
                            if status in (400, 401, 403, 404):
                                self.assertLess(self.used(name), output)
                            else:
                                self.assertGreater(self.used(name), output)

    async def test_throttling_stops_after_the_default_retries_with_one_hint(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-exhausted"
                deployment = self.configure(name, route, control=True)
                self.azure.failures[name] = [429] * 8
                self.azure.headers[name] = {
                    "X-MS-Retry-After-MS": "1000",
                    "x-request-id": "request-1",
                }
                response = await self.post(name, route)
                await until(lambda: self.handler.events)

                self.assertEqual(response.status_code, 429)
                # The original send and five retries, each admitted and settled.
                self.check_sends(deployment, route, 6, 6)
                self.assertEqual(deployment.counters["retries"], 5)
                self.assertEqual(deployment.counters["retries_exhausted"], 1)
                self.assertEqual(self.used(name), 0)
                # Only the two headers this proxy writes say when to retry.
                hints = {
                    key: value
                    for key, value in response.headers.items()
                    if "retry" in key.lower()
                }
                self.assertEqual(hints, {"retry-after-ms": "1000", "retry-after": "1"})
                self.assertEqual(
                    response.headers["llm_provider-x-request-id"], "request-1"
                )

    async def test_retryable_429_requires_another_admission_before_stream_handoff(self):
        for route in ROUTES:
            with self.subTest(route):
                name = f"{route}-recover"
                deployment = self.configure(name, route)
                self.azure.failures[name] = [429]
                self.azure.headers[name] = {"retry-after": "1"}
                response = await self.post(name, route, stream=True)
                await self.active(0)
                self.assertEqual(response.status_code, 200)
                rows = stream_events(response)
                if route == "responses":
                    self.assertEqual(rows[1]["delta"], "hi")
                else:
                    self.assertEqual(rows[0]["choices"][0]["delta"]["content"], "hi")
                self.check_sends(deployment, route, 2, 2)
                self.assertEqual(deployment.counters["retries"], 1)
                self.assertEqual(deployment.counters["settled_success"], 1)
                self.assertEqual(self.used(name), 32)
                # The first attempt's failure may be reported late. Only the
                # handed-off stream can settle the successful reservation.
                await until(lambda: len(self.handler.events) >= 3)
                events = self.handler.events.copy()
                events.remove(("failure", None))
                self.assertEqual(events, [("handoff", None), ("success", (25, 7))])

    async def outcome(self, route, case, stream):
        name = f"{route}-{case.replace('_', '-')}-{int(stream)}"
        deployment = self.configure(name, route)
        self.azure.events[name] = (
            self.azure.finished_chat(name, case, stream)
            if route == "native"
            else self.azure.terminal(name, case)
        )
        response = await self.post(name, route, stream=stream)
        self.assertEqual(response.status_code, 200)
        await self.active(0)
        await until(lambda: len(self.handler.events) >= 2)
        self.check_sends(deployment, route, 1, 1)
        self.assertEqual(len(self.handler.events), 2)
        if stream:
            self.assertEqual(self.handler.events[0][0], "handoff")
        rows = stream_events(response) if stream else [response.json()]
        self.assertTrue(rows)
        return deployment, rows

    async def test_reported_usage_survives_terminal_results(self):
        for route, cases in (
            ("responses", ("incomplete", "empty", "refusal", "tool", "failed")),
            ("converted", ("incomplete", "refusal", "tool")),
            ("native", ("content_filter", "length", "refusal", "tool", "empty")),
        ):
            for case in cases:
                for stream in (False, True):
                    if stream and case == "failed":
                        continue  # Stream errors follow the failure callback path.
                    with self.subTest(route=route, case=case, stream=stream):
                        deployment, rows = await self.outcome(route, case, stream)
                        self.assertIn(("success", (25, 7)), self.handler.events)
                        self.assertEqual(deployment.counters["settled_success"], 1)
                        self.assertEqual(self.used(deployment.name), 32)
                        if route == "responses":
                            result = rows[-1]["response"] if stream else rows[-1]
                            self.check_response(case, result)
                        else:
                            self.check_chat(case, rows, stream)

    def check_response(self, case, result):
        status = case if case in ("incomplete", "failed") else "completed"
        self.assertEqual(result["status"], status)
        self.assertEqual(result["usage"]["total_tokens"], 32)
        if case == "empty":
            self.assertEqual(result["output"], [])
        elif case == "refusal":
            self.assertEqual(result["output"][0]["content"][0]["refusal"], "declined")
        elif case == "tool":
            self.assertEqual(result["output"][0]["type"], "function_call")

    def check_chat(self, case, rows, stream):
        reasons = {
            "incomplete": "length",
            "refusal": "stop",
            "empty": "stop",
            "tool": "tool_calls",
        }
        choices = [choice for row in rows for choice in row["choices"]]
        self.assertEqual(choices[-1]["finish_reason"], reasons.get(case, case))
        if not stream:
            self.assertEqual(rows[-1]["usage"]["total_tokens"], 32)
        first = choices[0]["delta" if stream else "message"]
        if case == "tool":
            self.assertEqual(first["tool_calls"][0]["function"]["name"], "lookup")
        if case == "refusal" and stream:
            self.assertEqual(first.get("refusal") or first.get("content"), "declined")

    async def test_stream_errors_do_not_replay_after_partial_content(self):
        for route in ("responses", "converted"):
            for case in ("error", "failed"):
                with self.subTest(route=route, case=case):
                    deployment, rows = await self.outcome(route, case, True)
                    if route == "responses":
                        self.assertEqual(rows[1]["delta"], "hi")
                        self.assertEqual(rows[-1]["type"], "response.failed")
                    else:
                        self.assertEqual(
                            rows[0]["choices"][0]["delta"]["content"], "hi"
                        )
                        self.assertIn("error", rows[-1])
                    self.assertEqual(self.handler.events[-1][0], "failure")
                    self.assert_conservative_charge(deployment)

    async def test_empty_converted_stream_does_not_replay_or_double_charge(self):
        deployment, rows = await self.outcome("converted", "empty", True)
        self.assertEqual(rows[-1]["choices"][0]["finish_reason"], "stop")
        self.assert_conservative_charge(deployment)

    def assert_conservative_charge(self, deployment):
        # If conversion lost the usage, never treat it as a zero-token reply.
        counters = deployment.counters
        self.assertEqual(
            counters["settled_without_usage"] + counters["settled_success"], 1
        )
        if self.handler.events[-1][1] is not None:
            self.assertEqual(counters["settled_success"], 1)
        if counters["settled_success"]:
            self.assertEqual(self.used(deployment.name), 32)
        else:
            self.assertGreater(
                self.used(deployment.name), deployment.settings.expected_output_tokens
            )


class GeneratedRouteTests(RouteCase):
    async def test_telemetry_times_content_without_logging_chunks_or_call_ids(self):
        writer = backoff.telemetry.writer
        self.enterContext(patch.object(litellm, "callbacks", [self.handler]))
        self.enterContext(patch.object(writer, "enabled", return_value=True))
        recorded = self.enterContext(patch.object(writer, "emit"))
        for name, chat, mode in (
            ("direct", False, "responses"),
            ("converted", True, "responses"),
            ("native", True, "chat"),
        ):
            base = {"base_model": "azure/gpt-4o"} if mode == "chat" else {}
            self.route(name, mode=mode, **base)
            stream = await self.open(name, chat=chat)
            await self.read(stream)
            await self.active(0)
        rows = [
            c.kwargs
            for c in recorded.call_args_list
            if c.args == ("request_completed",)
        ]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({r["request_id"] for r in rows}), 3)
        for row in rows:
            self.assertEqual(
                (row["source"], row["actual_input"], row["actual_output"]),
                ("azure", 25, 7),
            )
            if row["deployment"] == "native":
                # This adapter invokes the deployment hook for the stop chunk only.
                self.assertIsNone(row["first_content_ms"])
            else:
                self.assertIsNotNone(row["first_content_ms"], row["deployment"])
        self.assertNotIn("chosen-by-the-client", str(recorded.call_args_list))
        self.assertNotIn("hello", str(recorded.call_args_list))

    async def test_every_route_reports_azure_s_own_limits(self):
        """20,000 TPM instead of 100,000: a reduction this proxy must notice."""
        for label, chat, mode in (
            ("responses", False, "responses"),
            ("chat converted to responses", True, "responses"),
            ("native chat", True, "chat"),
        ):
            with self.subTest(label):
                name = label.replace(" ", "-")
                base = {"base_model": "azure/gpt-4o"} if mode == "chat" else {}
                self.route(name, mode=mode, **base)
                self.azure.headers[name] = rate_limits(20_000, 19_975)
                budget = self.controller.deployments[name].budget

                stream = await self.open(name, chat=chat)
                # Known before the client reads a byte.
                self.assertEqual(budget.effective_tpm(1000.0), 20_000)
                headers = budget.last_headers
                assert headers is not None
                self.assertEqual(headers.remaining_tokens, 19_975)

                await self.read(stream)
                await self.active(0)
                self.assertEqual(self.used(name), 32)  # Counted once.
                counters = self.controller.deployments[name].counters
                self.assertEqual(counters["settled_success"], 1)
                self.assertEqual(counters["reductions_detected"], 1)

    async def test_streams_sharing_a_call_id_settle_their_own_usage(self):
        for chat in (False, True):
            for order in (("one", "two"), ("two", "one")):
                with self.subTest(chat=chat, order=order):
                    self.controller.deployments.clear()
                    self.route("one", "two")
                    self.azure.usage["two"] = (250, 7)
                    self.azure.gates = {n: threading.Event() for n in order}
                    streams = {n: await self.open(n, chat=chat) for n in ("one", "two")}

                    used = {"one": 32, "two": 257}
                    for left, name in zip((1, 0), order, strict=True):
                        self.azure.gates[name].set()
                        await self.read(streams[name])
                        await self.active(left)
                        self.assertEqual(self.used(name), used[name])
                    self.assertEqual(self.controller.by_call_id, {})

    async def test_litellm_s_own_estimate_is_not_taken_for_azure_s_usage(self):
        """Without usage in a stream, LiteLLM counts the text and says nothing.

        Azure's 25 tokens of input include what a count of "hello" misses.
        """
        for label, chat, silent in (
            ("responses", False, False),
            ("converted chat", True, False),
            ("read ahead to the end", False, True),
            # LiteLLM reads this one to its end, and estimates, before the proxy
            # sees it.
            ("converted chat, read ahead", True, True),
        ):
            for usage in ((25, 7), None):
                with self.subTest(label, usage=usage):
                    self.controller.deployments.clear()
                    self.controller.estimator = type(self.controller.estimator)()
                    self.route("astra")
                    self.azure.usage["astra"] = usage
                    self.azure.silent = {"astra"} if silent else set()

                    stream = await self.open("astra", chat=chat)
                    reserved = self.used("astra")
                    await self.read(stream)
                    await self.active(0)

                    counters = self.controller.deployments["astra"].counters
                    samples = self.controller.estimator.calibration("astra").samples
                    if usage is None:
                        self.assertEqual(self.used("astra"), reserved)
                        self.assertEqual(counters["settled_without_usage"], 1)
                        self.assertEqual(samples, 0)
                    else:
                        self.assertEqual(self.used("astra"), 32)
                        self.assertEqual(counters["settled_success"], 1)
                        self.assertEqual(counters["settled_with_litellm_count"], 0)
                        self.assertEqual(samples, 1)

    async def test_native_chat_usage_is_azure_s_only_if_a_chunk_reports_it(self):
        # LiteLLM remembers a name's mode for the whole process, so this one
        # must not have served Responses in another test.
        name = "native-only"
        for usage, learned in (((25, 7), 1), (None, 0)):
            with self.subTest(usage=usage):
                self.controller.deployments.clear()
                self.controller.estimator = type(self.controller.estimator)()
                self.route(name, mode="chat", base_model="azure/gpt-4o")
                self.azure.usage[name] = usage

                await self.read(await self.open(name, chat=True))
                await self.active(0)

                counters = self.controller.deployments[name].counters
                self.assertEqual(
                    counters["settled_with_litellm_count"], 1 - learned, counters
                )
                samples = self.controller.estimator.calibration(name).samples
                self.assertEqual(samples, learned)

    async def test_the_attempt_token_never_reaches_azure(self):
        self.route("astra")
        for chat in (False, True):
            await self.read(await self.open("astra", chat=chat))
        await self.active(0)
        self.assertEqual(len(self.azure.bodies), 2)
        for body in self.azure.bodies:
            self.assertNotIn("foundry", json.dumps(body))
            self.assertNotIn("litellm", json.dumps(body))

    async def test_an_abandoned_stream_keeps_its_charge(self):
        for route in ROUTES:
            with self.subTest(route):
                async with asyncio.timeout(5):
                    await self.disconnect(route)

    async def disconnect(self, route):
        """Cancel only after a real delta, while the usage is still withheld."""
        name = f"lost-{route}"
        chat = route != "responses"
        info = (
            {"mode": "chat", "base_model": "azure/gpt-4o"} if route == "native" else {}
        )
        self.route(name, **info)
        gate = self.azure.gates[name] = threading.Event()
        delivered = asyncio.Event()
        sends = len(self.azure.bodies)
        stream = await self.open(name, chat=chat, call_id=name)
        reserved = self.used(name)

        async def read():
            async for event in stream:
                if chat:
                    if event.choices and event.choices[0].delta.content == "hi":
                        delivered.set()
                elif getattr(event, "delta", None) == "hi":
                    delivered.set()

        reader = asyncio.create_task(read())
        try:
            await delivered.wait()
        finally:
            reader.cancel()
            self.azure.disconnected.add(name)
            gate.set()
            with self.assertRaises(asyncio.CancelledError):
                await reader
        self.assertEqual(len(self.azure.bodies) - sends, 1)
        self.assertEqual(self.used(name), reserved)
        self.assertEqual(self.controller.estimator.calibration(name).samples, 0)
