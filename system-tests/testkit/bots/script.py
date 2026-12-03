"""``AnswerScript``: what a bot answers to one question, and when."""

from __future__ import annotations

from dataclasses import dataclass

CORRECT = True
WRONG = False


@dataclass(frozen=True)
class AnswerScript:
    correct: bool = CORRECT  # CORRECT or WRONG
    response_ms: int = 500  # the responseMs the bot reports
    send_delay_ms: int | None = None  # how long after `question` it sends; default response_ms

    @property
    def delay_ms(self) -> int:
        return self.response_ms if self.send_delay_ms is None else self.send_delay_ms

    def resolve_choice(self, correct_index: int) -> int:
        """The option to send, from the seeded quiz's answer key."""
        return correct_index if self.correct else (correct_index + 1) % 4
