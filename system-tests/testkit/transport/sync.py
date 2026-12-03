"""``SyncGameSocket``: the blocking twin of ``AsyncGameSocket``, for Locust (gevent).

- Same interface as far as Locust needs it: ``connect``, ``send``, ``recv``,
  ``expect``, ``is_closed``, ``close``, ``history``, ``schema_violations``, and the same
  ``Inbound`` and exceptions (shared through ``GameSocketBase``).
- Built on websocket-client. A reader thread (a greenlet once Locust has patched the
  standard library) drains the socket into a queue and answers the server's pings, so
  a busy user never misses a pong.
- Every inbound message is checked against api.yaml, as in ``AsyncGameSocket``.
"""

from __future__ import annotations

import contextlib
import json
import queue
import struct
import threading
import time
from collections.abc import Collection
from typing import Any

import websocket  # websocket-client

from testkit.contract import ABNORMAL_CLOSE, NORMAL_CLOSE
from testkit.transport.aio import (
    DEFAULT_TIMEOUT_S,
    GameSocketBase,
    Inbound,
    UpgradeRejected,
    Where,
    as_set,
)

NO_STATUS_CLOSE = 1005  # a close frame without a code


class SyncGameSocket(GameSocketBase):
    def __init__(self, ws: websocket.WebSocket, name: str = "") -> None:
        super().__init__(name, queue.Queue())
        self.ws = ws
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
                    self._push(frame.data)
                elif opcode == websocket.ABNF.OPCODE_CLOSE:
                    code, reason = _close_frame(frame.data)
                    break
        except Exception:  # noqa: BLE001 - the connection dropped: 1006
            pass
        finally:
            self._mark_closed(code, reason)
            with contextlib.suppress(Exception):
                self.ws.shutdown()

    def recv(self, timeout: float = DEFAULT_TIMEOUT_S) -> Inbound:
        """Next inbound message. Raises ``SocketClosed`` once the socket is closed and
        every earlier message was read, ``TimeoutError`` if nothing comes in time."""
        try:
            return self._unwrap(self._queue.get(timeout=timeout))
        except queue.Empty:
            raise TimeoutError(f"{self.name}: nothing within {timeout:g} s") from None

    def expect(
        self, types: str | Collection[str], timeout: float = DEFAULT_TIMEOUT_S, where: Where = None
    ) -> Inbound:
        """Skip messages until one of ``types`` (matching ``where``) arrives."""
        wanted = as_set(types)
        deadline = time.monotonic() + timeout
        while True:
            try:
                inbound = self.recv(max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                raise TimeoutError(self._no_match(wanted, timeout)) from None
            if self._matches(inbound, wanted, where):
                return inbound

    def close(self) -> None:
        """Close normally (1000), wait briefly for the server's close frame, then drop
        the TCP connection. Safe to call more than once."""
        if self.close_info is None:
            with contextlib.suppress(Exception):
                self.ws.send_close(NORMAL_CLOSE)
            self._reader.join(3)
        with contextlib.suppress(Exception):
            self.ws.shutdown()


def _close_frame(data: bytes) -> tuple[int, str]:
    if len(data) < 2:
        return NO_STATUS_CLOSE, ""
    return struct.unpack("!H", data[:2])[0], data[2:].decode("utf-8", "replace")
