"""``AsyncPlayerBot``: one scripted player.

It joins (or rejoins with its saved token), answers each question per its script,
records a ``QuestionRecord``, and checks every personal ``results`` against the
scoring oracle using its own choice and responseMs and ``results.correctIndex``.
A rejoin after a drop is done by the test, by hand, with ``rejoin()``.
"""

from __future__ import annotations

import asyncio
from typing import Any

from testkit import messages as m
from testkit.bots.script import AnswerScript
from testkit.recorders import QuestionRecord
from testkit.scoring import expected_points
from testkit.transport.aio import DEFAULT_TIMEOUT_S, AsyncGameSocket, Inbound


class AsyncPlayerBot:
    def __init__(
        self, username: str, ws_url: str, answer_key: list[int], min_response_ms: int = 0
    ) -> None:
        self.username = username
        self.ws_url = ws_url
        self.answer_key = answer_key  # correctIndex per question, from the seeded quiz
        self.min_response_ms = min_response_ms  # anti-cheat minimum the oracle applies
        self.sock: AsyncGameSocket | None = None
        self.pin: str | None = None
        self.token: str | None = None
        self.score = 0  # running score per the oracle
        self.records: dict[int, QuestionRecord] = {}

    @property
    def connected(self) -> bool:
        return self.sock is not None and not self.sock.is_closed

    async def connect(self) -> AsyncGameSocket:
        self.sock = await AsyncGameSocket.connect(self.ws_url, name=self.username)
        return self.sock

    async def join(self, pin: str) -> Inbound:
        """Connect and join; returns ``joined`` (or raises on ``error``) and keeps the token."""
        sock = await self.connect()
        msg = m.join(pin, self.username)
        await sock.send(msg)
        joined = await sock.expect("joined")
        self.pin, self.token = pin, joined.msg["token"]
        return joined

    async def rejoin(self) -> Inbound:
        """Open a new socket and rejoin with the saved token; returns ``snapshot``."""
        assert self.pin and self.token, "rejoin needs an earlier join"
        if self.sock is not None:
            await self.sock.close()
        sock = await self.connect()
        await sock.send(m.rejoin(self.pin, self.token))
        return await sock.expect("snapshot")

    async def receive_question(self, timeout: float = DEFAULT_TIMEOUT_S) -> QuestionRecord:
        assert self.sock is not None
        q = await self.sock.expect("question", timeout)
        rec = QuestionRecord(q.msg["qIndex"], q.msg, q.recv_wall_ms)
        self.records[rec.q_index] = rec
        return rec

    async def answer(self, script: AnswerScript, q_index: int | None = None) -> QuestionRecord:
        """Answer the last question received, per ``script``; waits for ack or error."""
        assert self.sock is not None
        rec = self.records[max(self.records) if q_index is None else q_index]
        choice = script.resolve_choice(self.answer_key[rec.q_index])
        await asyncio.sleep(script.delay_ms / 1000)
        rec.req_id, reply = await self.send_answer(rec.q_index, choice, script.response_ms)
        if reply.type == "answer_ack":
            rec.choice, rec.response_ms, rec.ack = choice, script.response_ms, reply.msg
        else:
            rec.error = reply.msg
        return rec

    async def send_answer(self, q_index: int, choice: int, response_ms: int) -> tuple[str, Inbound]:
        """Send one raw answer and return (reqId, reply). Used for the error cases; the
        oracle does not count it unless the test records it."""
        assert self.sock is not None
        msg = m.answer(q_index, choice, response_ms)
        await self.sock.send(msg)
        return msg["reqId"], await self.sock.expect(("answer_ack", "error"))

    async def receive_results(self, timeout: float = DEFAULT_TIMEOUT_S) -> QuestionRecord:
        """Wait for ``results`` and check it with the oracle (errors go in the record)."""
        assert self.sock is not None
        res = (await self.sock.expect("results", timeout)).msg
        rec = self.records.setdefault(res["qIndex"], QuestionRecord(res["qIndex"]))
        rec.results = res
        rec.oracle_errors = self.check_results(rec, res)
        return rec

    def check_results(self, rec: QuestionRecord, res: dict[str, Any]) -> list[str]:
        answered = rec.ack is not None
        correct = answered and rec.choice == res["correctIndex"]
        time_limit = rec.question["timeLimitMs"] if rec.question else None
        points = 0
        if correct and time_limit is not None and rec.response_ms is not None:
            points = expected_points(rec.response_ms, time_limit, self.min_response_ms)
        self.score += points
        want = {
            "correct": correct,
            "points": points,
            "yourChoice": rec.choice if answered else None,
            "score": self.score,
        }
        errors = [
            f"{self.username} q{rec.q_index}: {k} {res.get(k)!r}, expected {v!r}"
            for k, v in want.items()
            if res.get(k) != v
        ]
        if errors:
            self.score = res.get("score", self.score)  # resync so later questions are judged alone
        return errors

    async def expect_final(self, timeout: float = DEFAULT_TIMEOUT_S) -> dict[str, Any]:
        assert self.sock is not None
        return (await self.sock.expect("final", timeout)).msg

    async def close(self) -> None:
        if self.sock is not None:
            await self.sock.close()
