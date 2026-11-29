"""Async connections to a game server.

GameConnection is the one interface the clients and the server code use:
  WebSocketConnection  wraps a real `websockets` connection (localhost / aws)
  InMemoryConnection   one end of an in-process pipe (fake locality, and tests)

Both send and receive plain dicts. Both raise SocketClosed when the other side closes.
"""
import asyncio
from abc import ABC, abstractmethod

import websockets
from websockets.exceptions import ConnectionClosed, WebSocketException

import GameProtocol as proto
from BackendTypes import BackendUnreachableError

OPEN_TIMEOUT_SEC = 5


class SocketClosed(Exception):
    """The connection closed. `code` is the WebSocket close code when one was given."""

    def __init__(self, code=None, reason=""):
        self.code = code
        self.reason = reason
        detail = f": {reason}" if reason else ""
        super().__init__(f"Socket closed (code={code}){detail}")


class GameConnection(ABC):
    @abstractmethod
    async def send(self, message: dict) -> None:
        """Send one message. Raises SocketClosed if the connection is closed."""

    @abstractmethod
    async def recv(self) -> dict:
        """Wait for the next message. Raises SocketClosed when the connection closes."""

    @abstractmethod
    async def close(self, code: int = proto.NORMAL_CLOSE, reason: str = "") -> None:
        """Close the connection and tell the other side why."""


class WebSocketConnection(GameConnection):
    def __init__(self, ws):
        self._ws = ws

    async def send(self, message):
        try:
            await self._ws.send(proto.encode(message))
        except ConnectionClosed as exc:
            raise _closed_from(exc) from exc

    async def recv(self):
        try:
            text = await self._ws.recv()
        except ConnectionClosed as exc:
            raise _closed_from(exc) from exc
        return proto.decode(text)

    async def close(self, code=proto.NORMAL_CLOSE, reason=""):
        await self._ws.close(code, reason)


def _closed_from(exc):
    frame = exc.rcvd or exc.sent
    if frame is None:
        return SocketClosed()
    return SocketClosed(frame.code, frame.reason)


async def open_websocket(url):
    """Connect to a real game server. Raises BackendUnreachableError if it cannot connect."""
    try:
        ws = await websockets.connect(url, open_timeout=OPEN_TIMEOUT_SEC)
    except (OSError, TimeoutError, WebSocketException) as exc:
        raise BackendUnreachableError(f"Could not open {url}: {exc}") from exc
    return WebSocketConnection(ws)


class InMemoryConnection(GameConnection):
    """One end of an in-process pipe. Messages are JSON-encoded, like real frames."""

    def __init__(self, inbox, outbox):
        self._inbox = inbox
        self._outbox = outbox
        self._closed_locally = False
        self._close_info = None  # set once a close signal has been read

    async def send(self, message):
        if self._closed_locally:
            raise SocketClosed(reason="closed locally")
        self._outbox.put_nowait(("msg", proto.encode(message)))

    async def recv(self):
        if self._close_info is not None:
            raise SocketClosed(*self._close_info)
        kind, payload = await self._inbox.get()
        if kind == "close":
            self._close_info = payload
            raise SocketClosed(*payload)
        return proto.decode(payload)

    async def close(self, code=proto.NORMAL_CLOSE, reason=""):
        if self._closed_locally:
            return
        self._closed_locally = True
        signal = ("close", (code, reason))
        self._outbox.put_nowait(signal)  # the other side sees the close
        self._inbox.put_nowait(signal)   # wakes our own pending recv()


def make_pipe():
    """Return two connected ends: (client_end, server_end)."""
    a_inbox, b_inbox = asyncio.Queue(), asyncio.Queue()
    return InMemoryConnection(a_inbox, b_inbox), InMemoryConnection(b_inbox, a_inbox)
