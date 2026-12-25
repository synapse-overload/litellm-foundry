"""No WebSocket client is served, and no WebSocket redirect receives Azure's key."""

import asyncio
import contextlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from typing import override
import unittest
from unittest.mock import patch

from fastapi import FastAPI
import httpx
import websockets
from websockets.asyncio import client as websocket_client
from websockets.exceptions import InvalidStatus

from foundry_local_proxy import foundry_websockets

ROOT = Path(__file__).resolve().parents[1]
PROXY_KEY = "sk-synthetic-local-only"
AZURE_KEY = "synthetic-upstream-only"
FOLLOW_REDIRECT = websocket_client.connect.process_redirect

CONFIG = {
    "model_list": [
        {
            "model_name": "live-test",
            "litellm_params": {
                "model": "azure/live-test",
                "api_base": "placeholder",
                "api_key": AZURE_KEY,
                "api_version": "2025-04-01-preview",
            },
        }
    ],
    "general_settings": {"master_key": PROXY_KEY},
}


class Origin:
    """A loopback server: creates a session on POST, redirects a WebSocket."""

    def __init__(self, location: str | None = None) -> None:
        self.location = location
        self.requests: list[tuple[str, bool]] = []

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.answer, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def answer(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            method = head.partition(" ")[0]
            self.requests.append((method, AZURE_KEY in head))

            if method == "POST":
                body = json.dumps({"session": {"id": "sess_1"}, "sdp": "v=0"})
                status = "200 OK\r\nContent-Type: application/json"
            elif self.location is not None:
                body = ""
                status = f"307 Temporary Redirect\r\nLocation: {self.location}"
            else:
                body, status = "", "404 Not Found"

            writer.write(
                f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\n"
                f"Connection: close\r\n\r\n{body}".encode()
            )
            await writer.drain()
        writer.close()


class OriginCase(unittest.IsolatedAsyncioTestCase):
    @override
    async def asyncSetUp(self):
        self.other = Origin()
        await self.other.start()
        self.addCleanup(self.other.server.close)
        self.azure = Origin(f"ws://127.0.0.1:{self.other.port}/elsewhere")
        await self.azure.start()
        self.addCleanup(self.azure.server.close)


class RedirectTests(OriginCase):
    @override
    def setUp(self):
        self.enterContext(
            patch.object(websocket_client.connect, "process_redirect", FOLLOW_REDIRECT)
        )

    async def connect(self) -> int:
        with self.assertRaises(InvalidStatus) as caught:
            await websockets.connect(
                f"ws://127.0.0.1:{self.azure.port}/realtime",
                additional_headers={"api-key": AZURE_KEY},
                proxy=None,
            )
        return caught.exception.response.status_code

    async def test_a_redirect_is_not_followed(self):
        foundry_websockets.refuse_redirects()

        self.assertEqual(await self.connect(), 307)
        self.assertEqual(self.azure.requests, [("GET", True)])
        self.assertEqual(self.other.requests, [])

    async def test_websockets_alone_would_leak_the_key(self):
        """The reason for the control; a failure here means websockets changed."""
        self.assertEqual(await self.connect(), 404)
        self.assertEqual(self.other.requests, [("GET", True)])

    def test_a_changed_library_is_refused(self):
        def changed(self, exc, uri):
            return exc

        for replacement in (changed, None):
            with (
                self.subTest(replacement),
                patch.object(websocket_client.connect, "process_redirect", replacement),
                self.assertRaisesRegex(RuntimeError, "process_redirect"),
            ):
                foundry_websockets.refuse_redirects()

        with (
            patch.object(websockets, "connect", object()),
            self.assertRaisesRegex(RuntimeError, "asyncio client"),
        ):
            foundry_websockets.refuse_redirects()


class MiddlewareTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_http_reaches_the_application(self):
        self.enterContext(
            patch.object(websocket_client.connect, "process_redirect", FOLLOW_REDIRECT)
        )
        app = FastAPI()
        reached = []

        @app.get("/route")
        async def get():
            reached.append("http")

        @app.websocket("/route")
        async def connect(websocket: object):
            reached.append("websocket")

        foundry_websockets.install(app)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            self.assertEqual((await client.get("/route")).status_code, 200)

        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "websocket.connect"}

        with self.assertLogs("foundry.admission", "WARNING"):
            await app(
                {"type": "websocket", "path": "/route", "headers": []}, receive, send
            )

        self.assertEqual([message["type"] for message in sent], ["websocket.close"])
        self.assertEqual(reached, ["http"])


class ServerTests(OriginCase):
    """The real entry point, in its own process, with a synthetic upstream."""

    async def start(self) -> str:
        folder = self.enterContext(TemporaryDirectory())
        CONFIG["model_list"][0]["litellm_params"]["api_base"] = (  # type: ignore[index]
            f"http://127.0.0.1:{self.azure.port}"
        )
        config = Path(folder, "config.json")
        config.write_text(json.dumps(CONFIG), encoding="utf-8")
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]

        # Settings of the person running the tests must not reach the server.
        kept = ("PATH", "SYSTEMROOT", "TEMP", "TMP", "LANG")
        environment = {name: os.environ[name] for name in kept if name in os.environ}
        environment |= {
            "HOME": folder,
            "USERPROFILE": folder,
            "PYTHONPATH": str(ROOT),
            "PYTHONUTF8": "1",
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        self.log = self.enterContext(Path(folder, "log").open("w+", encoding="utf-8"))
        server = subprocess.Popen(
            [
                *(sys.executable, "-m", "foundry_local_proxy.foundry_proxy_server"),
                *("--config", str(config), "--host", "127.0.0.1", "--port", str(port)),
            ],
            cwd=folder,
            env=environment,
            stdout=self.log,
            stderr=subprocess.STDOUT,
        )
        self.addCleanup(server.wait)
        self.addCleanup(server.kill)

        deadline = time.monotonic() + 120
        async with httpx.AsyncClient(trust_env=False) as client:
            while time.monotonic() < deadline and server.poll() is None:
                with contextlib.suppress(httpx.TransportError):
                    reply = await client.get(f"http://127.0.0.1:{port}/health/liveness")
                    if reply.status_code == 200:
                        return f"127.0.0.1:{port}"
                await asyncio.sleep(0.25)
        self.fail(f"The proxy did not start:\n{self.output()}")

    def output(self) -> str:
        self.log.seek(0)
        return self.log.read()[-3000:]

    async def test_no_websocket_route_is_served_and_the_key_stays_with_azure(self):
        address = await self.start()
        headers = {"Authorization": f"Bearer {PROXY_KEY}"}

        for path in ("/v1/responses", "/v1/realtime?model=live-test", "/openai/v1/x"):
            with self.subTest(path), self.assertRaises(InvalidStatus) as caught:
                await websockets.connect(
                    f"ws://{address}{path}", additional_headers=headers, proxy=None
                )
            self.assertEqual(caught.exception.response.status_code, 403)
        self.assertEqual(self.azure.requests, [])

        # Creating this session over HTTP makes LiteLLM open a WebSocket itself.
        async with httpx.AsyncClient(trust_env=False, timeout=60) as client:
            created = await client.post(
                f"http://{address}/v1/live/sessions",
                headers=headers,
                json={
                    "session": {"model": "live-test"},
                    "transport": {"type": "webrtc", "sdp": "v=0"},
                },
            )

        self.assertEqual(
            self.azure.requests,
            [("POST", True), ("GET", True)],
            f"{created.status_code} {created.text}\n{self.output()}",
        )
        self.assertEqual(self.other.requests, [])


if __name__ == "__main__":
    unittest.main()
