"""Per-worker CSV files of what every bot saw (``results/<run_id>/worker-<n>-*.csv``).

- ``joins``: one row per bot per game.
- ``questions``: one row per bot per question received. A skipped question (the bot
  sent no answer) has ``response_ms``, ``ack_ms`` and ``ack_error`` empty.
- ``rejoins``: one row per rejoin.

Each worker process writes only its own three files, so no locking across processes
is needed; inside a process, writes happen between gevent switches. Rows are written
and flushed when a bot's game ends. Column order is fixed.
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import Any, TextIO

JOIN_COLUMNS = [
    "step", "pin", "bot", "slot", "started_ms", "joined_ms", "lookup_attempts", "throttled",
    "ws_attempts", "failure_cause", "closes_1013", "rejoins", "rejoin_failed", "last_score",
    "final_score", "final_rank",
]  # fmt: skip
QUESTION_COLUMNS = [
    "step", "pin", "bot", "q_index", "sent_at", "question_recv_ms", "response_ms", "ack_ms",
    "ack_error", "results_recv_ms", "results_score",
]  # fmt: skip
REJOIN_COLUMNS = [
    "step", "pin", "bot", "cause", "started_ms", "done_ms", "attempts", "throttled", "ok",
    "score_before", "snapshot_score",
]  # fmt: skip
FILES = {"joins": JOIN_COLUMNS, "questions": QUESTION_COLUMNS, "rejoins": REJOIN_COLUMNS}


class BotLog:
    def __init__(self, results_dir: Path, worker: int) -> None:
        results_dir.mkdir(parents=True, exist_ok=True)
        self._files: list[TextIO] = []
        self._writers: dict[str, csv.DictWriter[str]] = {}
        for name, columns in FILES.items():
            path = results_dir / f"worker-{worker}-{name}.csv"
            new = not path.exists()
            f = path.open("a", newline="", encoding="utf-8")
            writer = csv.DictWriter(f, columns, lineterminator="\n")
            if new:
                writer.writeheader()
            self._files.append(f)
            self._writers[name] = writer

    def write(
        self,
        join: dict[str, Any],
        questions: list[dict[str, Any]],
        rejoins: list[dict[str, Any]],
    ) -> None:
        """One bot's rows for one game; missing values are written empty."""
        self._writers["joins"].writerow(join)
        self._writers["questions"].writerows(questions)
        self._writers["rejoins"].writerows(rejoins)
        for f in self._files:
            f.flush()

    def close(self) -> None:
        for f in self._files:
            f.close()
