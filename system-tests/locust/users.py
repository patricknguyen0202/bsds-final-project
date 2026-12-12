"""``PlayerUser``: one stress bot (runs on the Locust workers).

Locust spawns the run's peak users once; each user then loops over the run's steps:

1. Wait for an ``assign`` newer than its last step, take its slot
   (``testkit.loadgen.slot_of``) and find its game; a user past the step's total sits
   the step out.
2. Join: sleep a random time in ``[0, join_window_s]``, look the PIN up (retried per
   the step's retry profile), connect to the lookup's ``wsUrl`` (upgrade 503s and
   failed connects retried the same way), ``join``, expect ``joined``.
3. Play until ``final``: answer each ``question`` with a random choice after a random
   ``responseMs``, or skip it (no answer) with the step's ``skip_rate``; record
   ``results`` scores.
4. A socket that closes with any code but 1000, or a ``drop`` from the orchestrator for
   this bot (rejoin storm), leads to a rejoin: lookup, connect, ``rejoin`` with the
   token, expect ``snapshot``. At most 3 rejoins per game; a failed rejoin ends the
   bot's game.

The bot's rows go to the worker's CSV files (``testkit.botlog``) when its game ends,
when a newer step is assigned while it still plays, or when the run stops.

Failure causes: ``THROTTLE_EXHAUSTED`` (lookup still 429 after its retries),
``HTTP_<status>`` (``HTTP_0``: no answer), ``WS_<status>`` (``WS_0``: no connection),
``CLOSE_<code>``, ``ERROR_<code>``, ``TIMEOUT``.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Any

import gevent
from events import fire
from gevent.event import AsyncResult

from locust import User, constant, task
from testkit import messages as m
from testkit.botlog import BotLog
from testkit.http_client import DirectoryClient
from testkit.loadgen import RetryProfile, game_for_slot, next_wait, retry_profile, slot_of
from testkit.settings import load_settings
from testkit.transport.sync import (
    NORMAL_CLOSE,
    SocketClosed,
    SyncGameSocket,
    UpgradeRejected,
    now_ms,
)

JOIN_TIMEOUT_S = 10
ACK_TIMEOUT_S = 5
RECV_POLL_S = 5  # how often a waiting bot checks whether a newer step was assigned
MAX_REJOINS = 3


# ---- worker state, set by the orchestrator's messages ----


class Worker:
    target = ""  # config target, from the run file (set by the locustfile)
    latest: dict[str, Any] | None = None  # the newest assignment
    next_assignment = AsyncResult()  # set (and replaced) by every new assignment
    directory: DirectoryClient | None = None
    log: BotLog | None = None
    playing: dict[str, set[PlayerUser]] = {}  # pin -> bots in that game


def configure(target: str) -> None:
    Worker.target = target


def on_assign(environment: Any, msg: Any, **_: Any) -> None:
    data = msg.data
    if Worker.directory is None:
        settings = load_settings(Worker.target, run_id=data["run_id"])
        # the master's URL, so DIRECTORY_URL is needed only where the master runs
        Worker.directory = DirectoryClient(data["directory_url"])
        Worker.log = BotLog(settings.results_dir, _worker_index(environment))
    Worker.latest = data
    waiting, Worker.next_assignment = Worker.next_assignment, AsyncResult()
    waiting.set(data)


def on_drop(environment: Any, msg: Any, **_: Any) -> None:
    """Rejoin storm: bots of the game whose seat is a multiple of round(1 / fraction)
    drop their socket at once."""
    data = msg.data
    every = round(1 / data["fraction"])
    for bot in list(Worker.playing.get(data["pin"], ())):
        if bot.game is not None and bot.game.step == data["step"] and bot.game.seat % every == 0:
            bot.storm()


def _worker_index(environment: Any) -> int:
    return getattr(environment.runner, "worker_index", 0)


def _superseded(step: int) -> bool:
    return Worker.latest is not None and Worker.latest["step"] > step


# ---- one bot's game ----


@dataclass
class BotGame:
    step: int
    pin: str
    seat: int  # position inside the game (rejoin storm)
    profile: RetryProfile
    join: dict[str, Any]
    questions: dict[int, dict[str, Any]] = field(default_factory=dict)
    rejoins: list[dict[str, Any]] = field(default_factory=list)
    token: str | None = None
    storm_pending: bool = False


class PlayerUser(User):
    wait_time = constant(0)
    _count = 0  # users started on this worker

    def on_start(self) -> None:
        self.index = PlayerUser._count
        PlayerUser._count += 1
        self.rng = random.Random()
        self.last_step = 0
        self.sock: SyncGameSocket | None = None
        self.game: BotGame | None = None

    def on_stop(self) -> None:
        self._end_game()

    @task
    def play_step(self) -> None:
        a = self._next_assignment()
        if a is None:
            return
        self.last_step = a["step"]
        games = a["games"]
        sizes = [g["players"] for g in games]
        slot = slot_of(self.index, _worker_index(self.environment), a["worker_count"])
        i = game_for_slot(slot, sizes)
        if i is None:
            return  # more users than players in this step: sit it out
        g = games[i]
        name = f"b{a['step']}-{_worker_index(self.environment)}-{self.index}"
        join = {"step": a["step"], "pin": g["pin"], "bot": name, "slot": slot}
        seat = slot - sum(sizes[:i])
        self.game = BotGame(a["step"], g["pin"], seat, retry_profile(a["retry"]), join)
        Worker.playing.setdefault(g["pin"], set()).add(self)
        try:
            gevent.sleep(self.rng.uniform(0, a["join_window_s"]))
            if self._join(name):
                self._play(a["answers"])
        finally:
            self._end_game()

    def _next_assignment(self) -> dict[str, Any] | None:
        latest = Worker.latest
        if latest is not None and latest["step"] > self.last_step:
            return latest
        try:
            return Worker.next_assignment.get(timeout=RECV_POLL_S)
        except gevent.Timeout:
            return None

    def storm(self) -> None:
        """Called by ``on_drop``: drop the socket now; the play loop rejoins."""
        if self.game is not None and self.sock is not None:
            self.game.storm_pending = True
            self.sock.abort()

    # ---- join and rejoin ----

    def _join(self, name: str) -> bool:
        game = self.game
        assert game is not None
        row = game.join
        row["started_ms"] = now_ms()
        start = time.monotonic()
        sock, cause = self._connect(row, "lookup_attempts", "ws_attempts", "throttled")
        if sock is not None:
            self.sock = sock
            try:
                sock.send(m.join(game.pin, name))
                reply = sock.expect(("joined", "error"), JOIN_TIMEOUT_S)
                if reply.type == "error":
                    cause = f"ERROR_{reply.msg.get('code')}"
                else:
                    game.token = reply.msg.get("token")
                    row["joined_ms"] = reply.recv_wall_ms
            except Exception as e:  # noqa: BLE001 - turned into a failure cause
                cause = _cause(e)
        ms = (time.monotonic() - start) * 1000
        fire(self.environment, "join_total", ms, cause)
        if cause:
            row["failure_cause"] = cause
            return False
        return True

    def _connect(
        self, row: dict[str, Any], lookups: str, ws_tries: str, throttled: str
    ) -> tuple[SyncGameSocket | None, str | None]:
        """Lookup (with retries), then connect to its wsUrl (with retries). Fills the
        attempt counts into ``row`` under the given keys; returns the socket or a cause."""
        game, directory = self.game, Worker.directory
        assert game is not None and directory is not None
        start = time.monotonic()
        lk = directory.lookup(game.pin, game.profile)
        row[lookups], row[throttled] = lk.attempts, lk.throttled
        cause = None
        if lk.status != 200:
            cause = "THROTTLE_EXHAUSTED" if lk.status == 429 else f"HTTP_{lk.status}"
        fire(self.environment, "lookup", (time.monotonic() - start) * 1000, cause, "HTTP")
        if cause:
            return None, cause
        ws_url = lk.body["wsUrl"]
        for attempt in range(1, game.profile.max_retries + 2):
            row[ws_tries] = attempt
            retry_after = None
            try:
                return SyncGameSocket.connect(ws_url, name=game.join["bot"]), None
            except UpgradeRejected as e:
                cause, retry_after = f"WS_{e.status}", e.retry_after
                if e.status != 503:
                    return None, cause
            except Exception:  # noqa: BLE001 - no connection: retried like a 503
                cause = "WS_0"
            if attempt <= game.profile.max_retries:
                gevent.sleep(next_wait(game.profile, attempt, retry_after))
        return None, cause

    def _rejoin(self, cause: str) -> bool:
        game = self.game
        assert game is not None
        if self.sock is not None:
            self.sock.abort()
        game.storm_pending = False
        row: dict[str, Any] = {
            "step": game.step, "pin": game.pin, "bot": game.join["bot"], "cause": cause,
            "started_ms": now_ms(), "score_before": game.join.get("last_score"),
        }  # fmt: skip
        game.rejoins.append(row)
        start = time.monotonic()
        sock, error = self._connect(row, "attempts", "ws_attempts", "throttled")
        row["attempts"] = row.get("attempts", 0) + row.pop("ws_attempts", 0)
        if sock is not None:
            self.sock = sock
            try:
                sock.send(m.rejoin(game.pin, game.token or ""))
                snap = sock.expect(("snapshot", "error"), JOIN_TIMEOUT_S)
                if snap.type == "error":
                    error = f"ERROR_{snap.msg.get('code')}"
                else:
                    row["snapshot_score"] = snap.msg.get("score")
            except Exception as e:  # noqa: BLE001 - turned into a failure cause
                error = _cause(e)
        row["done_ms"] = now_ms()
        row["ok"] = int(error is None)
        fire(self.environment, "rejoin", (time.monotonic() - start) * 1000, error)
        return error is None

    # ---- playing ----

    def _play(self, answers: dict[str, Any]) -> None:
        game = self.game
        assert game is not None
        row = game.join
        row["closes_1013"] = row["rejoins"] = row["rejoin_failed"] = 0
        while True:
            assert self.sock is not None
            try:
                inbound = self.sock.recv(RECV_POLL_S)
            except TimeoutError:
                if _superseded(game.step):
                    return
                continue
            except SocketClosed as e:
                code = e.info.code
                if code == NORMAL_CLOSE and not game.storm_pending:
                    return  # the game ended (final already read) or the server closed it
                if code == 1013:
                    row["closes_1013"] += 1
                if not game.storm_pending:
                    fire(self.environment, "disconnect", 0, f"CLOSE_{code}")
                cause = "STORM" if game.storm_pending else f"CLOSE_{code}"
                if row["rejoins"] >= MAX_REJOINS:
                    row["rejoin_failed"] = 1
                    return
                row["rejoins"] += 1
                if not self._rejoin(cause):
                    row["rejoin_failed"] = 1
                    return
                continue
            msg = inbound.msg
            if inbound.type == "question":
                self._answer(inbound, answers)
            elif inbound.type == "results":
                q = game.questions.setdefault(msg.get("qIndex"), self._question_row(msg))
                q["results_recv_ms"], q["results_score"] = inbound.recv_wall_ms, msg.get("score")
                row["last_score"] = msg.get("score")
            elif inbound.type == "final":
                row["final_score"], row["final_rank"] = msg.get("yourScore"), msg.get("yourRank")
                return

    def _question_row(self, msg: dict[str, Any]) -> dict[str, Any]:
        game = self.game
        assert game is not None
        bot = game.join["bot"]
        return {"step": game.step, "pin": game.pin, "bot": bot, "q_index": msg.get("qIndex")}

    def _answer(self, inbound: Any, answers: dict[str, Any]) -> None:
        game, sock = self.game, self.sock
        assert game is not None and sock is not None
        msg = inbound.msg
        q = game.questions.setdefault(msg["qIndex"], self._question_row(msg))
        q["sent_at"], q["question_recv_ms"] = msg.get("sentAt"), inbound.recv_wall_ms
        fire(self.environment, "question_delivery", inbound.recv_wall_ms - msg.get("sentAt", 0))
        if self.rng.random() < answers.get("skip_rate", 0):
            return  # skipped: no answer and no ack; `results` still comes
        response_ms = self.rng.randint(answers["min_response_ms"], answers["max_response_ms"])
        q["response_ms"] = response_ms
        gevent.sleep(max(0.0, response_ms / 1000 - (time.monotonic() - inbound.recv_mono)))
        error = None
        try:
            sent = sock.send(m.answer(msg["qIndex"], self.rng.randrange(4), response_ms))
            # messages that arrive during the ack wait are kept and handled by _play
            ack = sock.expect(
                ("answer_ack", "error"),
                ACK_TIMEOUT_S,
                where=_for_question(msg["qIndex"]),
                keep=True,
            )
            q["ack_ms"] = round((ack.recv_mono - sent) * 1000, 1)
            if ack.type == "error":
                error = f"ERROR_{ack.msg.get('code')}"
        except Exception as e:  # noqa: BLE001 - no ack, or the socket dropped (rejoin follows)
            error = _cause(e)
        if error:
            q["ack_error"] = error
            if not (error.startswith("CLOSE_") or game.storm_pending):  # a rejoin follows
                fire(self.environment, "answer_ack", 0, error)
        else:
            fire(self.environment, "answer_ack", q["ack_ms"])

    # ---- end of a game ----

    def _end_game(self) -> None:
        game, self.game = self.game, None
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        if game is None:
            return
        Worker.playing.get(game.pin, set()).discard(self)
        if Worker.log is not None:
            questions = [game.questions[k] for k in sorted(game.questions, key=_sort_key)]
            Worker.log.write(game.join, questions, game.rejoins)


def _for_question(q_index: int) -> Any:
    return lambda msg: msg.get("type") == "error" or msg.get("qIndex") == q_index


def _sort_key(q_index: Any) -> int:
    return q_index if isinstance(q_index, int) else -1


def _cause(e: Exception) -> str:
    if isinstance(e, SocketClosed):
        return f"CLOSE_{e.info.code}"
    if isinstance(e, TimeoutError):
        return "TIMEOUT"
    return type(e).__name__
