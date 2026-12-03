"""``GameSession``: one game played by a host bot and scripted player bots.

Typical flow::

    s = await GameSession.new(directory, quiz, quiz_id, players=["ann", "bob", "cy"])
    await s.open_question("start")
    out = await s.play_question({"ann": AnswerScript(CORRECT, 600), ...})
    ...
    finals = await s.finish()

``close()`` (called by the ``game_factory`` fixture) ends a game that is still running
and closes every socket.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

from testkit import messages as m
from testkit.bots.host import AsyncHostBot
from testkit.bots.player import AsyncPlayerBot
from testkit.bots.script import AnswerScript
from testkit.http_client import DirectoryClient, HttpResult
from testkit.recorders import QuestionRecord
from testkit.settings import ROOT
from testkit.transport.aio import AsyncGameSocket, Inbound

QUIZ_DIR = ROOT / "fixtures" / "quizzes"


def load_quiz(name: str) -> dict[str, Any]:
    """A quiz from ``fixtures/quizzes/<name>.json`` (Quizzes table format)."""
    return json.loads((QUIZ_DIR / f"{name}.json").read_text(encoding="utf-8"))


@dataclass
class QuestionOutcome:
    """One closed question: the host's ``host_results`` and each player's record."""

    host_results: Inbound
    records: dict[str, QuestionRecord] = field(default_factory=dict)

    @property
    def oracle_errors(self) -> list[str]:
        return [e for r in self.records.values() for e in r.oracle_errors]


class GameSession:
    def __init__(
        self,
        directory: DirectoryClient,
        quiz: dict[str, Any],
        quiz_id: str,
        min_response_ms: int = 0,
    ) -> None:
        self.directory = directory
        self.quiz, self.quiz_id = quiz, quiz_id
        self.answer_key = [q["correctIndex"] for q in quiz["questions"]]
        self.min_response_ms = min_response_ms
        self.created: HttpResult | None = None
        self.host: AsyncHostBot | None = None
        self.players: dict[str, AsyncPlayerBot] = {}
        self.q_index = -1  # last opened question
        self.finished = False

    @classmethod
    async def new(
        cls,
        directory: DirectoryClient,
        quiz: dict[str, Any],
        quiz_id: str,
        *,
        min_response_ms: int = 0,
        max_players: int | None = None,
        claim: bool = True,
        players: tuple[str, ...] | list[str] = (),
    ) -> GameSession:
        """Create the game (asserting 201), then optionally claim it and join players.
        If claiming or joining fails, the sockets opened so far are closed."""
        s = cls(directory, quiz, quiz_id, min_response_ms)
        created = await s.create(max_players)
        assert created.status == 201, f"POST /games: {created.status} {created.body}"
        if claim:
            try:
                await s.claim()
                await s.add_players(list(players))
            except BaseException:
                await s.close()
                raise
        return s

    @property
    def question_count(self) -> int:
        return len(self.quiz["questions"])

    @property
    def game(self) -> dict[str, Any]:
        assert self.created is not None and self.created.status == 201, "create first"
        return self.created.body

    @property
    def pin(self) -> str:
        return self.game["pin"]

    @property
    def ws_url(self) -> str:
        return self.game["wsUrl"]

    # ---- setup ----

    async def create(self, max_players: int | None = None) -> HttpResult:
        self.created = await self.directory.create_game(self.quiz_id, max_players)
        return self.created

    async def claim(self) -> Inbound:
        self.host = AsyncHostBot(self.ws_url, self.pin, self.game["hostToken"])
        return await self.host.claim()

    def new_player(self, username: str) -> AsyncPlayerBot:
        bot = AsyncPlayerBot(username, self.ws_url, self.answer_key, self.min_response_ms)
        self.players[username] = bot
        return bot

    async def add_players(self, usernames: list[str]) -> list[Inbound]:
        """Connect and join each player (one after another); returns their ``joined``."""
        return [await self.new_player(u).join(self.pin) for u in usernames]

    async def try_join(self, username: str) -> tuple[str, dict[str, Any]]:
        """Join a player that may be rejected; returns (reqId sent, ``joined`` or
        ``error``). The bot is not kept in ``players`` and its socket is closed."""
        sock = await AsyncGameSocket.connect(self.ws_url, name=username)
        try:
            msg = m.join(self.pin, username)
            await sock.send(msg)
            return msg["reqId"], (await sock.expect(("joined", "error"))).msg
        finally:
            await sock.close()

    def sockets(self) -> list[AsyncGameSocket]:
        """The host's socket and each player's current socket."""
        socks = [self.host.sock] if self.host and self.host.sock else []
        return socks + [b.sock for b in self.players.values() if b.sock]

    def schema_violations(self) -> list[str]:
        """Every inbound message that did not match api.yaml, on any socket."""
        return [f"{s.name}: {v}" for s in self.sockets() for v in s.schema_violations]

    # ---- playing ----

    def connected_players(self) -> list[AsyncPlayerBot]:
        return [b for b in self.players.values() if b.connected]

    async def open_question(self, command: str = "next") -> Inbound:
        """Host sends ``start`` or ``next``; waits for ``host_question`` and every
        connected player's ``question``. Returns ``host_question``."""
        assert self.host is not None
        await self.host.send(m.start() if command == "start" else m.next_())
        assert self.host.sock is not None
        hq, *_ = await asyncio.gather(
            self.host.sock.expect("host_question"),
            *(b.receive_question() for b in self.connected_players()),
        )
        self.q_index = hq.msg["qIndex"]
        return hq

    async def answer(self, scripts: dict[str, AnswerScript]) -> dict[str, QuestionRecord]:
        """Connected players answer the open question at the same time, per ``scripts``
        (a missing entry means skip)."""
        bots = [b for b in self.connected_players() if b.username in scripts]
        recs = await asyncio.gather(*(b.answer(scripts[b.username], self.q_index) for b in bots))
        return {b.username: r for b, r in zip(bots, recs, strict=True)}

    async def close_question(self) -> QuestionOutcome:
        """Wait (up to the time limit + 3 s) for ``host_results`` and every connected
        player's ``results``."""
        assert self.host is not None and self.host.sock is not None
        limit = self.quiz["questions"][self.q_index]["timeLimitSec"] + 3
        bots = self.connected_players()
        hr, *recs = await asyncio.gather(
            self.host.sock.expect("host_results", limit),
            *(b.receive_results(limit) for b in bots),
        )
        records = {b.username: rec for b, rec in zip(bots, recs, strict=True)}
        return QuestionOutcome(host_results=hr, records=records)

    async def play_question(self, scripts: dict[str, AnswerScript]) -> QuestionOutcome:
        """Answer per ``scripts`` (players left out skip) and wait for the question to
        close."""
        await self.answer(scripts)
        return await self.close_question()

    async def finish(self) -> dict[str, dict[str, Any]]:
        """After the last question: host sends ``next``; returns every ``final``
        (key ``"host"`` for the host)."""
        assert self.host is not None and self.host.sock is not None
        await self.host.send(m.next_())
        return await self.collect_finals()

    async def collect_finals(self) -> dict[str, dict[str, Any]]:
        assert self.host is not None and self.host.sock is not None
        bots = self.connected_players()
        host_final, *finals = await asyncio.gather(
            self.host.sock.expect("final"), *(b.expect_final() for b in bots)
        )
        self.finished = True
        out = {"host": host_final.msg}
        out.update({b.username: f for b, f in zip(bots, finals, strict=True)})
        return out

    # ---- teardown ----

    async def close(self) -> None:
        """End the game if it is still running, then close every socket."""
        host_sock = self.host.sock if self.host else None
        if not self.finished and host_sock is not None and not host_sock.is_closed:
            try:
                await host_sock.send(m.end())
                await host_sock.expect("final")
            except Exception:  # noqa: BLE001 - best-effort cleanup
                pass
        for bot in self.players.values():
            await bot.close()
        if self.host is not None:
            await self.host.close()
