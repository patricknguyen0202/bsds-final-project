"""Records the bots fill in while they play."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class QuestionRecord:
    """What one bot saw and did for one question."""

    q_index: int
    question: dict[str, Any] | None = None  # the `question` message
    recv_wall_ms: int | None = None  # when `question` arrived (epoch ms)
    choice: int | None = None  # None = did not answer
    response_ms: int | None = None
    req_id: str | None = None
    ack: dict[str, Any] | None = None  # `answer_ack`
    error: dict[str, Any] | None = None  # `error` instead of answer_ack
    results: dict[str, Any] | None = None  # the bot's personal `results`
    oracle_errors: list[str] = field(default_factory=list)
