"""Serve HTTP only, and keep Azure credentials on Azure's own WebSocket address.

LiteLLM also serves its routes over WebSocket. Those requests do not pass
through admission control, and the ``websockets`` library that LiteLLM uses to
reach Azure follows a redirect to any host and sends every header again,
Azure's key included. ``foundry_redirects`` guards httpx only.

Two controls close this:

- ``RefuseWebSockets`` turns away every WebSocket client before LiteLLM sees the
  connection. It covers the whole protocol, because LiteLLM has many such routes
  and an upgrade can add more.
- ``refuse_redirect`` stops LiteLLM's own connections from following a redirect.
  It is still needed: the HTTP routes that start a realtime or live session make
  LiteLLM open a WebSocket to Azure itself.

``install`` fails loudly if ``websockets`` changed, so an upgrade can never
silently drop the protection.
"""

import inspect
import logging
from typing import TYPE_CHECKING

import websockets
from websockets.asyncio import client as websocket_client

if TYPE_CHECKING:
    from fastapi import FastAPI
    from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger("foundry.admission")

_PARAMETERS = ["self", "exc"]


class RefuseWebSockets:
    """ASGI middleware that rejects a WebSocket handshake and passes the rest on."""

    def __init__(self, app: "ASGIApp") -> None:
        self.app = app

    async def __call__(self, scope: "Scope", receive: "Receive", send: "Send") -> None:
        if scope["type"] != "websocket":
            await self.app(scope, receive, send)
            return

        # The path is left out: it is the client's text.
        logger.warning("refused a WebSocket connection: this proxy serves HTTP only")
        # Closing before accepting makes the server answer the handshake with 403.
        await send({"type": "websocket.close", "code": 1008, "reason": ""})


def refuse_redirect(self: object, exc: Exception) -> Exception | str:
    """Replace ``connect.process_redirect``: the redirect is the final answer.

    ``connect`` raises an exception returned from here and follows a string.
    """
    return exc


def refuse_redirects() -> None:
    """Stop every ``websockets`` client here from following a redirect."""
    connect = websocket_client.connect
    current = getattr(connect, "process_redirect", None)

    if current is None or list(inspect.signature(current).parameters) != _PARAMETERS:
        raise RuntimeError(
            "websockets changed connect.process_redirect; the redirect control"
            " in foundry_websockets.py needs review."
        )
    # LiteLLM uses both names.
    if websockets.connect is not connect:
        raise RuntimeError(
            "websockets.connect is not the asyncio client; the redirect control"
            " in foundry_websockets.py needs review."
        )

    connect.process_redirect = refuse_redirect  # type: ignore[method-assign]


def install(app: "FastAPI") -> None:
    """Apply both controls before the server starts; raise RuntimeError if unsafe."""
    refuse_redirects()
    # The last middleware added is the outermost, so nothing of LiteLLM's runs first.
    app.add_middleware(RefuseWebSockets)
