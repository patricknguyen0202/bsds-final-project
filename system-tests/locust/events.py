"""Custom Locust events, reported through Locust's request statistics.

``request_type`` is ``WS``; the time is in ms. A failure carries a short
cause as its text (``TIMEOUT``, ``CLOSE_1006``, ``WS_503``, ``ERROR_<code>``), so
Locust groups failures by cause.

Names in use: ``join``, ``question_delivery`` (receive time minus ``question.sentAt``),
``answer_ack`` (send to ack, monotonic) and ``disconnect``.
"""

from __future__ import annotations

from typing import Any


def fire(env: Any, name: str, ms: float, error: str | None = None) -> None:
    env.events.request.fire(
        request_type="WS",
        name=name,
        response_time=ms,
        response_length=0,
        exception=Exception(error) if error else None,
        context={},
    )
