"""Fault injection on an ``AsyncGameSocket``.

- ``suppress_pongs``: pause reading from the TCP transport, so the library never sees
  the server's pings and never answers them. The server uses standard ping frames, so
  this is enough. While suppressed the socket refuses to send: any client message would
  push the server's 45 s read deadline out again.
- ``resume``: read again. If the server dropped the connection meanwhile, the socket
  then reports close code 1006.
- ``abrupt_close``: drop the TCP connection with no close frame (a player's network
  going away).
- ``set_lag``: a slow network (N1). Every message waits ``lag_ms`` before it is sent,
  and every received message (and the close) becomes visible ``lag_ms`` after it
  arrives. Pings and pongs are not delayed; a lag of a few seconds is far below the
  45 s pong wait anyway. Raise the lag between questions, not while messages are in
  flight: lowering it can let a later message overtake an earlier one.
"""

from __future__ import annotations

from testkit.transport.aio import AsyncGameSocket


def suppress_pongs(sock: AsyncGameSocket) -> None:
    sock.suppressed = True
    sock.ws.transport.pause_reading()


def resume(sock: AsyncGameSocket) -> None:
    sock.suppressed = False
    sock.ws.transport.resume_reading()


def abrupt_close(sock: AsyncGameSocket) -> None:
    sock.ws.transport.abort()


def set_lag(sock: AsyncGameSocket, lag_ms: int) -> None:
    """Delay every send and receive by ``lag_ms``. ``set_lag(sock, 0)`` removes the lag."""
    sock.lag_ms = lag_ms
