"""``SyncGameSocket``: one blocking WebSocket to a game server, for Locust (gevent).

- Built on websocket-client. A reader thread (a greenlet once Locust has patched the
  standard library) drains the socket into a queue and answers the server's pings, so
  a busy user never misses a pong. The client sends no pings of its own.
- Every inbound message is timestamped: wall ms (compared with ``question.sentAt``) and
  monotonic (for intervals). Messages are not checked against api.yaml and not kept
  after they are read, so 20k bots stay cheap on worker CPU and memory.
- ``expect(..., keep=True)`` sets aside the messages it skips; ``recv`` returns them
  first, in order, so nothing is lost while waiting for one reply.
- The close code is captured. A socket that ends with no close frame reports 1006.
- A failed upgrade (426, 503 full or draining) raises ``UpgradeRejected`` with the
  status, the JSON body and ``Retry-After``.
- ``close`` ends the socket normally (1000); ``abort`` drops the TCP connection with no
  close frame, so the server sees a dropped player.
"""

from __future__ import annotations

import collections
import contextlib
import json
import queue
import socket
import struct
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import Any

import websocket  # websocket-client

DEFAULT_TIMEOUT_S = 5.0
NORMAL_CLOSE = 1000
NO_STATUS_CLOSE = 1005  # a close frame without a code
ABNORMAL_CLOSE = 1006  # seen by the client when the socket ends with no close frame

Where = Callable[[dict[str, Any]], bool] | None


@dataclass(frozen=True)
class CloseInfo:
    code: int
    reason: str


class SocketClosed(Exception):
    """The socket closed while a message was expected."""

    def __init__(self, info: CloseInfo) -> None:
        super().__init__(f"socket closed with {info.code} {info.reason!r}")
        self.info = info


class UpgradeRejected(Exception):
    """The server answered the WebSocket upgrade with an HTTP error."""

    def __init__(self, status: int, body: Any, retry_after: int | None) -> None:
        super().__init__(f"upgrade rejected: {status} {body!r} (Retry-After {retry_after})")
        self.status, self.body, self.retry_after = status, body, retry_after

    @classmethod
    def from_http(cls, status: int, raw_body: Any, retry_after: Any) -> UpgradeRejected:
        """From the raw response: the body as JSON if it parses, Retry-After as an int."""
        try:
            body = json.loads(raw_body or b"")
        except ValueError:
            body = raw_body
        retry = str(retry_after or "")
        return cls(status, body, int(retry) if retry.isdigit() else None)


class UnexpectedMessage(AssertionError):
    """An ``error`` arrived where something else was expected."""


@dataclass
class Inbound:
    msg: dict[str, Any]
    recv_wall_ms: int  # epoch ms, compared with question.sentAt
    recv_mono: float  # time.monotonic(), for intervals

    @property
    def type(self) -> str:
        return str(self.msg.get("type"))


_CLOSED = object()


def now_ms() -> int:
    """Wall-clock epoch ms: the clock of ``Inbound.recv_wall_ms`` and ``question.sentAt``."""
    return time.time_ns() // 1_000_000


def parse_inbound(raw: str | bytes) -> Inbound:
    """Timestamp one received frame and parse it."""
    wall, mono = now_ms(), time.monotonic()
    try:
        msg = json.loads(raw)
    except ValueError:
        msg = {"type": "<invalid json>", "raw": str(raw)[:200]}
    if not isinstance(msg, dict):
        msg = {"type": "<not an object>", "raw": str(raw)[:200]}
    return Inbound(msg, wall, mono)


def as_set(value: str | Collection[str]) -> set[str]:
    """One ``expect`` type or a collection of them, as a set."""
    return {value} if isinstance(value, str) else set(value)


class SyncGameSocket:
    def __init__(self, ws: websocket.WebSocket, name: str = "") -> None:
        self.name = name
        self.ws = ws
        self.close_info: CloseInfo | None = None
        self._queue: queue.Queue[Any] = queue.Queue()
        # messages set aside by expect(keep=True), oldest first; recv returns them first
        self._kept: collections.deque[Inbound] = collections.deque()
        self._reader = threading.Thread(target=self._read, name=f"ws-{name}", daemon=True)
        self._reader.start()

    @classmethod
    def connect(
        cls, ws_url: str, name: str = "", open_timeout: float = DEFAULT_TIMEOUT_S
    ) -> SyncGameSocket:
        try:
            ws = websocket.create_connection(ws_url, timeout=open_timeout, enable_multithread=True)
        except websocket.WebSocketBadStatusException as e:
            headers = {k.lower(): v for k, v in (getattr(e, "resp_headers", None) or {}).items()}
            raise UpgradeRejected.from_http(
                e.status_code, getattr(e, "resp_body", None), headers.get("retry-after")
            ) from e
        ws.settimeout(None)  # the reader blocks until a frame comes
        return cls(ws, name)

    @property
    def is_closed(self) -> bool:
        return self.close_info is not None

    def send(self, msg: dict[str, Any] | str) -> float:
        """Send a dict as JSON, or a string as it is. Returns the monotonic send time."""
        self.ws.send(msg if isinstance(msg, str) else json.dumps(msg))
        return time.monotonic()

    def _read(self) -> None:
        code, reason = ABNORMAL_CLOSE, ""
        try:
            while True:
                opcode, frame = self.ws.recv_data_frame(True)  # pings are answered inside
                if opcode in (websocket.ABNF.OPCODE_TEXT, websocket.ABNF.OPCODE_BINARY):
                    self._queue.put_nowait(parse_inbound(frame.data))
                elif opcode == websocket.ABNF.OPCODE_CLOSE:
                    code, reason = _close_frame(frame.data)
                    break
        except Exception:  # noqa: BLE001 - the connection dropped: 1006
            pass
        finally:
            self.close_info = CloseInfo(code, reason)
            self._queue.put_nowait(_CLOSED)
            with contextlib.suppress(Exception):
                self.ws.shutdown()

    def recv(self, timeout: float = DEFAULT_TIMEOUT_S) -> Inbound:
        """Next inbound message. Raises ``SocketClosed`` once the socket is closed and
        every earlier message was read, ``TimeoutError`` if nothing comes in time."""
        if self._kept:
            return self._kept.popleft()
        try:
            item = self._queue.get(timeout=timeout)
        except queue.Empty:
            raise TimeoutError(f"{self.name}: nothing within {timeout:g} s") from None
        if item is _CLOSED:
            self._queue.put_nowait(_CLOSED)  # stay closed for later calls
            assert self.close_info is not None
            raise SocketClosed(self.close_info)
        return item

    def expect(
        self,
        types: str | Collection[str],
        timeout: float = DEFAULT_TIMEOUT_S,
        where: Where = None,
        keep: bool = False,
    ) -> Inbound:
        """Skip messages until one of ``types`` (matching ``where``) arrives. An ``error``
        that was not expected raises ``UnexpectedMessage`` at once. With ``keep``, the
        skipped messages are set aside for the next ``recv`` calls instead of dropped."""
        wanted = as_set(types)
        what = f"{self.name}: expected {sorted(wanted)}"
        deadline = time.monotonic() + timeout
        skipped: list[Inbound] = []
        try:
            while True:
                try:
                    inbound = self.recv(max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    raise TimeoutError(f"{what}, nothing within {timeout:g} s") from None
                if inbound.type in wanted and (where is None or where(inbound.msg)):
                    return inbound
                if inbound.type == "error" and "error" not in wanted:
                    raise UnexpectedMessage(f"{what}, got {inbound.msg}")
                skipped.append(inbound)
        finally:
            if keep and skipped:
                skipped.extend(self._kept)
                self._kept = collections.deque(skipped)

    def close(self) -> None:
        """Close normally (1000), wait briefly for the server's close frame, then drop
        the TCP connection. Safe to call more than once."""
        if self.close_info is None:
            with contextlib.suppress(Exception):
                self.ws.send_close(NORMAL_CLOSE)
            self._reader.join(3)
        with contextlib.suppress(Exception):
            self.ws.shutdown()

    def abort(self) -> None:
        """Drop the TCP connection with no close frame; the reader then reports 1006.
        Safe to call more than once."""
        sock = self.ws.sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)  # wakes the reader blocked in recv
        with contextlib.suppress(Exception):
            self.ws.shutdown()


def _close_frame(data: bytes) -> tuple[int, str]:
    if len(data) < 2:
        return NO_STATUS_CLOSE, ""
    return struct.unpack("!H", data[:2])[0], data[2:].decode("utf-8", "replace")
