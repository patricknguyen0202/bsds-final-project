"""Custom Locust events, reported through Locust's request statistics.

The time is in ms. A failure carries a short cause as its text (``TIMEOUT``,
``CLOSE_1006``, ``WS_503``, ``HTTP_429``, ``ERROR_<code>``, ...), so Locust groups
failures by cause.

Names: ``lookup`` (``HTTP``: ``GET /games/{pin}`` with its retries), and ``WS``:
``join_total`` (lookup start to ``joined``), ``question_delivery`` (receive time minus
``question.sentAt``), ``answer_ack`` (send to ack, monotonic), ``rejoin`` (drop to
``snapshot``) and ``disconnect`` (a socket that closed with a code other than 1000).
"""

from __future__ import annotations

from typing import Any


def fire(
    env: Any, name: str, ms: float, error: str | None = None, request_type: str = "WS"
) -> None:
    env.events.request.fire(
        request_type=request_type,
        name=name,
        response_time=ms,
        response_length=0,
        exception=Exception(error) if error else None,
        context={},
    )
