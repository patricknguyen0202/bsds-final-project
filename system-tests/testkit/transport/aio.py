"""``AsyncGameSocket``: one WebSocket to a game server, for pytest bots (asyncio).

- A background reader drains the socket into a queue, so a slow test never stops the
  library from answering the server's pings.
- Every inbound message is timestamped (wall ms for ``sentAt`` latency, monotonic for
  intervals) and checked against its api.yaml schema; violations are kept on the socket.
- The close code is captured. A socket that ends with no close frame reports 1006.
- A failed upgrade (426, 503 full or draining) raises ``UpgradeRejected`` with the
  status, the JSON body and ``Retry-After``.
- The client sends no pings of its own, so only the server's keepalive is in play.
- Optional lag (``faults.set_lag``) delays sends and received messages inside this
  wrapper, not in the OS.

``GameSocketBase`` holds what this socket shares with ``sync.SyncGameSocket``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidStatus

from testkit.contract import ABNORMAL_CLOSE, WS_ERROR_STATUS, validate_server_message

DEFAULT_TIMEOUT_S = 5.0
Where = Callable[[dict[str, Any]], bool] | None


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
    """An ``error`` (or other message) arrived where something else was expected."""


@dataclass
class Inbound:
    msg: dict[str, Any]
    recv_wall_ms: int  # epoch ms, compared with question.sentAt
    recv_mono: float  # time.monotonic(), for intervals
    schema_errors: list[str] = field(default_factory=list)

    @property
    def type(self) -> str:
        return str(self.msg.get("type"))


@dataclass(frozen=True)
class CloseInfo:
    code: int
    reason: str


_CLOSED = object()


def now_ms() -> int:
    """Wall-clock epoch ms: the clock of ``Inbound.recv_wall_ms`` and ``question.sentAt``."""
    return time.time_ns() // 1_000_000


def parse_inbound(raw: str | bytes) -> Inbound:
    """Timestamp one received frame, parse it and check it against api.yaml."""
    wall, mono = now_ms(), time.monotonic()
    try:
        msg = json.loads(raw)
    except ValueError:
        msg = {"type": "<invalid json>", "raw": str(raw)[:200]}
    if not isinstance(msg, dict):
        msg = {"type": "<not an object>", "raw": str(raw)[:200]}
    return Inbound(msg, wall, mono, validate_server_message(msg))


def error_problems(msg: dict[str, Any], code: str, req_id: str | None) -> list[str]:
    """How a reply differs from an ``error`` with ``code``, its status and ``req_id``."""
    if msg.get("type") != "error":
        return [f"got {msg.get('type')!r}, expected error {code}"]
    problems = []
    if msg.get("code") != code:
        problems.append(f"code {msg.get('code')!r}, expected {code!r}")
    if code in WS_ERROR_STATUS and msg.get("status") != WS_ERROR_STATUS[code]:
        problems.append(f"status {msg.get('status')}, expected {WS_ERROR_STATUS[code]}")
    if req_id is not None and msg.get("reqId") != req_id:
        problems.append(f"reqId {msg.get('reqId')!r}, expected {req_id!r}")
    return problems


def as_set(value: str | Collection[str]) -> set[str]:
    """One ``expect`` type or a collection of them, as a set."""
    return {value} if isinstance(value, str) else set(value)


class GameSocketBase:
    """Received history, the close, and the checks behind ``expect``. Subclasses set
    ``ws`` and ``_queue`` (asyncio or thread queue) and run a reader that calls
    ``_push`` and finally ``_mark_closed``."""

    def __init__(self, name: str, queue: Any) -> None:
        self.name = name
        self.history: list[Inbound] = []  # every inbound message, in order
        self.schema_violations: list[str] = []
        self.close_info: CloseInfo | None = None
        self._queue = queue

    @property
    def is_closed(self) -> bool:
        return self.close_info is not None

    def _push(self, raw: str | bytes) -> None:
        inbound = parse_inbound(raw)
        self.schema_violations.extend(f"{inbound.type}: {e}" for e in inbound.schema_errors)
        self.history.append(inbound)
        self._queue.put_nowait(inbound)

    def _mark_closed(self, code: int, reason: str) -> None:
        self.close_info = CloseInfo(code, reason)
        self._queue.put_nowait(_CLOSED)

    def _unwrap(self, item: Any) -> Inbound:
        """A queued message, or ``SocketClosed`` once everything before the close was read."""
        if item is _CLOSED:
            self._queue.put_nowait(_CLOSED)  # stay closed for later calls
            assert self.close_info is not None
            raise SocketClosed(self.close_info)
        return item

    def _matches(self, inbound: Inbound, wanted: set[str], where: Where) -> bool:
        """True if ``expect`` is waiting for ``inbound``. An ``error`` that was not
        expected raises ``UnexpectedMessage`` at once instead of waiting for the timeout."""
        if inbound.type in wanted and (where is None or where(inbound.msg)):
            return True
        if inbound.type == "error" and "error" not in wanted:
            raise UnexpectedMessage(f"{self.name}: expected {sorted(wanted)}, got {inbound.msg}")
        return False

    def _no_match(self, wanted: set[str], timeout: float) -> str:
        return f"{self.name}: no {sorted(wanted)} within {timeout:g} s"


class AsyncGameSocket(GameSocketBase):
    def __init__(self, ws: ClientConnection, name: str = "") -> None:
        super().__init__(name, asyncio.Queue())
        self.ws = ws
        self.suppressed = False  # set by faults.suppress_pongs: nothing may be sent
        self.lag_ms = 0  # set by faults.set_lag: added to every send and receive
        self._reader = asyncio.create_task(self._read())

    @classmethod
    async def connect(
        cls, ws_url: str, name: str = "", open_timeout: float = DEFAULT_TIMEOUT_S
    ) -> AsyncGameSocket:
        try:
            ws = await connect(
                ws_url, open_timeout=open_timeout, ping_interval=None, close_timeout=2
            )
        except InvalidStatus as e:
            resp = e.response
            raise UpgradeRejected.from_http(
                resp.status_code, resp.body, resp.headers.get("Retry-After")
            ) from e
        return cls(ws, name)

    # ---- sending ----

    async def send(self, msg: dict[str, Any] | str) -> float:
        """Send a dict as JSON, or a string as it is, after ``lag_ms``. Returns the
        monotonic time it went out."""
        if self.suppressed:
            raise RuntimeError("socket is in suppress_pongs(): sending would reset the deadline")
        if self.lag_ms > 0:
            await asyncio.sleep(self.lag_ms / 1000)
        await self.ws.send(msg if isinstance(msg, str) else json.dumps(msg))
        return time.monotonic()

    # ---- receiving ----

    async def _read(self) -> None:
        try:
            async for raw in self.ws:
                self._after_lag(self._push, raw)
        except ConnectionClosed:
            pass
        finally:
            with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(self.ws.wait_closed(), 3)
            code = self.ws.close_code or ABNORMAL_CLOSE
            self._after_lag(self._mark_closed, code, self.ws.close_reason or "")

    def _after_lag(self, fn: Callable[..., None], *args: Any) -> None:
        """Run ``fn`` now, or ``lag_ms`` later. Messages and the close are delayed
        alike, so they stay in order while the lag does not go down."""
        if self.lag_ms > 0:
            asyncio.get_running_loop().call_later(self.lag_ms / 1000, fn, *args)
        else:
            fn(*args)

    async def recv(self, timeout: float = DEFAULT_TIMEOUT_S) -> Inbound:
        """Next inbound message. Raises ``SocketClosed`` once the socket is closed and
        every earlier message was read, ``TimeoutError`` if nothing comes in time."""
        return self._unwrap(await asyncio.wait_for(self._queue.get(), timeout))

    async def expect(
        self, types: str | Collection[str], timeout: float = DEFAULT_TIMEOUT_S, where: Where = None
    ) -> Inbound:
        """Skip messages until one of ``types`` (matching ``where``) arrives. Skipped
        messages stay in ``history``."""
        wanted = as_set(types)
        deadline = time.monotonic() + timeout
        while True:
            try:
                inbound = await self.recv(max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                raise TimeoutError(self._no_match(wanted, timeout)) from None
            if self._matches(inbound, wanted, where):
                return inbound

    async def expect_close(self, timeout: float = DEFAULT_TIMEOUT_S) -> CloseInfo:
        """Wait for the socket to close (reading past any messages); returns its close."""
        deadline = time.monotonic() + timeout
        with contextlib.suppress(SocketClosed):
            while True:
                try:
                    await self.recv(max(0.0, deadline - time.monotonic()))
                except TimeoutError:
                    raise TimeoutError(f"{self.name}: still open after {timeout:g} s") from None
        assert self.close_info is not None
        return self.close_info

    async def close(self) -> None:
        """Close normally (1000) and stop the reader. Safe to call more than once."""
        if self.suppressed:  # a paused transport would never see the close handshake
            self.ws.transport.abort()
        with contextlib.suppress(Exception):
            await self.ws.close()
        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
            await asyncio.wait_for(self._reader, 3)
        if not self._reader.done():
            self._reader.cancel()
