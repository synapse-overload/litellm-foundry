"""The generated routes through the real LiteLLM router, against a loopback server.

Only Azure is fake. The router, the conversion of Chat Completions to the
Responses API, the stream wrappers and the logging callbacks are LiteLLM's own,
because the proxy depends on how the pinned version connects them.
"""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any
import unittest
from unittest.mock import patch

with patch.dict("os.environ", {"LITELLM_LOCAL_MODEL_COST_MAP": "True"}):
    import litellm
    from litellm.responses import streaming_iterator

    from scripts import foundry_backoff as backoff
    from scripts.foundry_admission import AdmissionSettings

from scripts.foundry_deployments import _route
from tests.fakes import FakeClock, until

LIMITS = {"tpm": 100_000, "rpm": 600}


class LoopbackAzure:
    """Serves one fixed answer per deployment on 127.0.0.1."""

    def __init__(self) -> None:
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
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        for gate in self.gates.values():
            gate.set()
        self.server.shutdown()
        self.server.server_close()

    def answer(self, http: BaseHTTPRequestHandler, body: dict[str, Any]) -> None:
        self.bodies.append(body)
        name = http.path.partition("/deployments/")[2].partition("/")[0]
        name = name or body["model"]
        http.send_response(200)
        http.send_header("Content-Type", "text/event-stream")
        for key, value in self.headers[name].items():
            http.send_header(key, value)
        http.end_headers()

        is_chat = "/chat/completions" in http.path
        events = self.chat(name) if is_chat else self.responses(name)
        for index, event in enumerate(events):
            # LiteLLM reads ahead to the first content, so only the end can wait.
            if index == len(events) - 1 and name in self.gates:
                self.gates[name].wait(10)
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


def rate_limits(limit: int, remaining: int) -> dict[str, str]:
    return {
        "x-ratelimit-limit-tokens": str(limit),
        "x-ratelimit-remaining-tokens": str(remaining),
        "x-ratelimit-limit-requests": "600",
        "x-ratelimit-remaining-requests": "599",
    }


class GeneratedRouteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.azure = LoopbackAzure()
        self.addCleanup(self.azure.close)
        self.handler = backoff.FoundryBackoff(FakeClock(), jitter_ms=lambda: 0)
        self.controller = self.handler.controller
        environment = {"FOUNDRY_BASE_URL": self.azure.url, "AZURE_API_KEY": "test-only"}
        self.enterContext(patch.dict("os.environ", environment))
        for callbacks in ("_async_success_callback", "_async_failure_callback"):
            self.enterContext(patch.object(litellm, callbacks, [self.handler]))
        name = "_estimate_usage_safely"  # As the server entry point does.
        marked = backoff.with_estimate_mark(getattr(streaming_iterator, name))
        self.enterContext(patch.object(streaming_iterator, name, marked))

    def route(self, *names, **info):
        """A router with the entries the proxy generates for these deployments."""
        entries = []
        for name in names:
            entry = _route({"name": name, "model": "gpt-5", "limits": LIMITS}, {}, [])
            entry["model_info"].update(info)
            # The generated file leaves these to LiteLLM's configuration loader.
            entry["litellm_params"].update(
                api_base=self.azure.url, api_key="test-only", api_version="preview"
            )
            entries.append(entry)
            self.controller.deployment(
                name, tpm=100_000, rpm=600, settings=AdmissionSettings()
            )
            self.azure.usage[name] = (25, 7)
            self.azure.headers[name] = rate_limits(100_000, 99_975)
        self.router = litellm.Router(model_list=entries, num_retries=0)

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
        """The client leaves mid-stream; nothing more is known of the usage."""
        self.route("astra")
        self.azure.gates["astra"] = threading.Event()
        stream = await self.open("astra", chat=False)
        reserved = self.used("astra")
        reader = asyncio.create_task(self.read(stream))
        await asyncio.sleep(0)
        reader.cancel()
        self.azure.gates["astra"].set()
        await asyncio.gather(reader, return_exceptions=True)
        self.assertEqual(self.used("astra"), reserved)
