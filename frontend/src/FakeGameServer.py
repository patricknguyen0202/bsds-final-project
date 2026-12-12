"""In-process game server that implements the WebSocket protocol from api.yaml.

The 'fake' locality uses it through connect(), with no network. serve() exposes the
same server on a real port, so the WebSocket path can be tested on localhost.
"""
import asyncio
import logging
import math
import re
import secrets
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

import websockets

import GameProtocol as proto
from BackendTypes import FinalResults, GameStatus, LeaderboardEntry, Question
from GameConnection import GameConnection, SocketClosed, WebSocketConnection, make_pipe

logger = logging.getLogger(__name__)

# In-memory phases (spec GamePhase). CREATED is before the host claims the game.
CREATED, LOBBY, QUESTION, RESULTS, FINISHED = "CREATED", "LOBBY", "QUESTION", "RESULTS", "FINISHED"

FIRST_MESSAGE_TIMEOUT_SEC = 10.0
ANSWER_GRACE_SEC = 1.0
RESPONSE_SLACK_MS = 500
LOBBY_TICK_SEC = 1.0
PROGRESS_INTERVAL_SEC = 0.5
USERNAME_RE = re.compile(proto.USERNAME_PATTERN)


@dataclass
class GameRegistration:
    """Everything the game server needs to run one game. Created by the Directory."""
    pin: str
    game_id: uuid.UUID
    host_token: str
    quiz_id: str
    quiz_title: str
    questions: list[Question]
    max_players: int


@dataclass
class _Player:
    player_id: str
    username: str
    token: str
    score: int = 0
    conn: GameConnection | None = None
    answer: tuple[int, int] | None = None  # (choice, response_ms) for the open question
    points: int = 0                        # points earned on the last closed question


@dataclass
class _Game:
    reg: GameRegistration
    phase: str = CREATED
    host_conn: GameConnection | None = None
    players: dict[str, _Player] = field(default_factory=dict)  # keyed by lowercase username
    q_index: int | None = None
    q_started: float = 0.0  # monotonic seconds when the open question was sent
    timer: asyncio.Task | None = None
    lobby_task: asyncio.Task | None = None
    progress_at: float = 0.0
    last_host_results: dict | None = None

    @property
    def question(self):
        return self.reg.questions[self.q_index]

    def connected_players(self):
        return [p for p in self.players.values() if p.conn is not None]


@dataclass
class _Session:
    conn: GameConnection
    game: _Game | None = None
    role: str | None = None  # "host" or "player" once attached
    player: _Player | None = None


class FakeGameServer:
    def __init__(self, on_status=None, on_results=None):
        """on_status(pin, GameStatus) and on_results(pin, FinalResults) keep the Directory in step."""
        self._games: dict[str, _Game] = {}
        self._on_status = on_status or (lambda pin, status: None)
        self._on_results = on_results or (lambda pin, results: None)
        self._tasks: set[asyncio.Task] = set()

    def register_game(self, reg: GameRegistration):
        self._games[reg.pin] = _Game(reg)

    async def connect(self) -> GameConnection:
        """Open an in-memory connection. Returns the client end."""
        client_end, server_end = make_pipe()
        task = asyncio.create_task(self._serve(server_end))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return client_end

    async def handle_connection(self, conn: GameConnection):
        """Run the game protocol on an open connection. Used by the WebSocket server."""
        await self._serve(conn)

    async def serve(self, host="localhost", port=8080):
        """Serve this game server on a real WebSocket port. Returns the websockets server."""
        async def handler(ws):
            await self._serve(WebSocketConnection(ws))

        return await websockets.serve(handler, host, port)

    # ----- Connection lifecycle -----

    async def _serve(self, conn):
        session = _Session(conn)
        try:
            try:
                first = await asyncio.wait_for(conn.recv(), FIRST_MESSAGE_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                await conn.close(proto.NO_FIRST_MESSAGE, "No identifying first message")
                return
            if not await self._attach(session, first):
                return
            while True:
                await self._dispatch(session, await conn.recv())
        except SocketClosed:
            pass
        finally:
            self._detach(session)

    def _detach(self, session):
        """Forget a dropped connection. Players keep their seat and can rejoin."""
        game = session.game
        if game is None:
            return
        if session.role == "host" and game.host_conn is session.conn:
            game.host_conn = None
        elif session.role == "player" and session.player.conn is session.conn:
            session.player.conn = None

    async def _attach(self, session, msg):
        kind = msg.get("type")
        if kind not in ("host_claim", "join", "rejoin"):
            await session.conn.close(proto.POLICY_VIOLATION, "First message must be host_claim, join or rejoin")
            return False
        game = self._games.get(msg.get("pin"))
        # The real server only learns about a game from its first host_claim, so until the host
        # connects (phase CREATED) a join or rejoin gets GAME_NOT_FOUND, the same as an unknown PIN.
        if game is None or (kind != "host_claim" and game.phase == CREATED):
            return await self._refuse(session, msg, 404, "GAME_NOT_FOUND", "Unknown game", proto.GAME_NOT_FOUND)
        session.game = game
        if kind == "host_claim":
            return await self._claim(session, msg)
        if kind == "join":
            return await self._join(session, msg)
        return await self._rejoin(session, msg)

    # ----- Attaching: host_claim, join, rejoin -----

    async def _claim(self, session, msg):
        game = session.game
        if game.phase == FINISHED:
            return await self._refuse(session, msg, 410, "GAME_FINISHED", "Game is finished")
        if msg.get("host_token") != game.reg.host_token:
            return await self._refuse(session, msg, 401, "INVALID_TOKEN", "Invalid host token",
                                      proto.INVALID_TOKEN)
        if game.host_conn is not None and game.host_conn is not session.conn:
            await game.host_conn.close(proto.SUPERSEDED, "Superseded by a newer host connection")

        game.host_conn = session.conn
        session.role = "host"
        if game.phase == CREATED:
            game.phase = LOBBY
            self._on_status(game.reg.pin, GameStatus.LOBBY)
            game.lobby_task = asyncio.create_task(self._lobby_loop(game))

        await self._send(session.conn, self._claimed(game, msg.get("req_id")))
        if game.phase == QUESTION:
            await self._send(session.conn, self._host_question(game))
        elif game.phase == RESULTS and game.last_host_results:
            await self._send(session.conn, game.last_host_results)
        return True

    async def _join(self, session, msg):
        game = session.game
        username = msg.get("username")
        if game.phase == FINISHED:
            return await self._refuse(session, msg, 410, "GAME_FINISHED", "Game is finished")
        if game.phase != LOBBY:
            return await self._refuse(session, msg, 409, "JOINING_CLOSED", "Game already started; use rejoin",
                                      proto.NORMAL_CLOSE)
        if not isinstance(username, str) or not USERNAME_RE.match(username):
            return await self._refuse(session, msg, 400, "INVALID_USERNAME", "Username is not allowed")
        key = username.lower()
        if key in game.players:
            return await self._refuse(session, msg, 409, "USERNAME_TAKEN", "Username is taken")
        if len(game.players) >= game.reg.max_players:
            return await self._refuse(session, msg, 409, "GAME_FULL", "Game is full")

        player = _Player(player_id=uuid.uuid4().hex, username=username,
                         token=secrets.token_urlsafe(16), conn=session.conn)
        game.players[key] = player
        session.role = "player"
        session.player = player
        await self._send(session.conn, {
            "type": "joined", "req_id": msg.get("req_id"), "pin": game.reg.pin,
            "player_id": player.player_id, "token": player.token, "username": player.username,
        })
        return True

    async def _rejoin(self, session, msg):
        game = session.game
        if game.phase == FINISHED:
            return await self._refuse(session, msg, 410, "GAME_FINISHED", "Game is finished")
        token = msg.get("token")
        player = next((p for p in game.players.values() if p.token == token), None)
        if player is None:
            return await self._refuse(session, msg, 401, "INVALID_TOKEN", "Invalid player token",
                                      proto.INVALID_TOKEN)
        if player.conn is not None and player.conn is not session.conn:
            await player.conn.close(proto.SUPERSEDED, "Superseded by a newer connection")
        player.conn = session.conn
        session.role = "player"
        session.player = player
        await self._send(session.conn, self._snapshot(game, player, msg.get("req_id")))
        return True

    # ----- Gameplay commands -----

    async def _dispatch(self, session, msg):
        kind = msg.get("type")
        if kind in ("host_claim", "join", "rejoin"):
            return await self._error(session, msg, 400, "INVALID_MESSAGE", "Connection is already attached")
        if kind in ("start", "next", "end"):
            if session.role != "host":
                return await self._error(session, msg, 403, "NOT_HOST", "Only the host can do this")
            if kind == "start":
                return await self._start(session, msg)
            if kind == "next":
                return await self._next(session, msg)
            return await self._end(session, msg)
        if kind == "answer":
            if session.role != "player":
                return await self._error(session, msg, 403, "NOT_PLAYER", "Only players can answer")
            return await self._answer(session, msg)
        return await self._error(session, msg, 400, "INVALID_MESSAGE", f"Unknown message type {kind!r}")

    async def _start(self, session, msg):
        game = session.game
        if game.phase != LOBBY or not game.players:
            return await self._error(session, msg, 409, "WRONG_PHASE", "Start needs a lobby with players")
        self._stop_lobby(game)
        self._on_status(game.reg.pin, GameStatus.PLAYING)
        await self._open_question(game, 0)

    async def _next(self, session, msg):
        game = session.game
        if game.phase != RESULTS:
            return await self._error(session, msg, 409, "WRONG_PHASE", "Next is only valid after results")
        following = game.q_index + 1
        if following < len(game.reg.questions):
            await self._open_question(game, following)
        else:
            await self._finish(game, "COMPLETED")

    async def _end(self, session, msg):
        game = session.game
        if game.phase == FINISHED:
            return await self._error(session, msg, 410, "GAME_FINISHED", "Game is finished")
        await self._finish(game, "HOST_ENDED")

    async def _answer(self, session, msg):
        game, player = session.game, session.player
        if game.phase != QUESTION:
            return await self._error(session, msg, 409, "WRONG_PHASE", "No question is open")
        choice = msg.get("choice")
        if not isinstance(choice, int) or isinstance(choice, bool) or not 0 <= choice <= 3:
            return await self._error(session, msg, 400, "INVALID_CHOICE", "Choice must be 0-3")
        if msg.get("q_index") != game.q_index:
            return await self._error(session, msg, 409, "WRONG_QUESTION", "That question is not open")
        if player.answer is not None:
            return await self._error(session, msg, 409, "ALREADY_ANSWERED", "Already answered")

        now = time.monotonic()
        elapsed_ms = (now - game.q_started) * 1000
        limit_ms = game.question.time_limit_sec * 1000
        if elapsed_ms > limit_ms + ANSWER_GRACE_SEC * 1000:
            return await self._error(session, msg, 410, "DEADLINE_PASSED", "The question has closed")
        response_ms = msg.get("response_ms")
        if (not isinstance(response_ms, int) or response_ms < 0
                or response_ms > elapsed_ms + RESPONSE_SLACK_MS):
            return await self._error(session, msg, 422, "INVALID_RESPONSE_TIME", "responseMs is not plausible")

        player.answer = (choice, response_ms)
        await self._send(session.conn, {"type": "answer_ack", "req_id": msg.get("req_id"),
                                        "q_index": game.q_index})
        await self._maybe_progress(game)

        connected = game.connected_players()
        if connected and all(p.answer is not None for p in connected):
            await self._close_question(game, game.q_index, "ALL_ANSWERED")

    # ----- Game flow -----

    async def _open_question(self, game, index):
        game.phase = QUESTION
        game.q_index = index
        game.q_started = time.monotonic()
        game.progress_at = 0.0
        for player in game.players.values():
            player.answer = None
        question = game.question
        question_msg = {
            "type": "question", "q_index": index, "question_count": len(game.reg.questions),
            "time_limit_ms": question.time_limit_sec * 1000, "sent_at": int(time.time() * 1000),
        }
        for player in game.connected_players():
            await self._send(player.conn, question_msg)
        if game.host_conn is not None:
            await self._send(game.host_conn, self._host_question(game))
        game.timer = asyncio.create_task(
            self._timer(game, index, question.time_limit_sec + ANSWER_GRACE_SEC)
        )

    async def _timer(self, game, index, seconds):
        await asyncio.sleep(seconds)
        await self._close_question(game, index, "TIMER")

    async def _close_question(self, game, index, closed_by):
        if game.phase != QUESTION or game.q_index != index:
            return
        game.phase = RESULTS
        if game.timer is not None and game.timer is not asyncio.current_task():
            game.timer.cancel()
        game.timer = None

        question = game.question
        limit_ms = question.time_limit_sec * 1000
        distribution = [0, 0, 0, 0]
        answered = 0
        for player in game.players.values():
            player.points = 0
            if player.answer is None:
                continue
            choice, response_ms = player.answer
            answered += 1
            distribution[choice] += 1
            if choice == question.correct_index:
                # Halves round up, like the real server's Go math.Round (Python's round() rounds
                # 962.5 down to 962, to the nearest even number).
                player.points = min(1000, max(0, math.floor(1000 * (1 - response_ms / (2 * limit_ms)) + 0.5)))
            player.score += player.points

        board = self._leaderboard(game)
        ranks = {entry.username.lower(): entry.rank for entry in board}
        top5 = [self._entry_dict(e) for e in board[:5]]
        for player in game.connected_players():
            choice = player.answer[0] if player.answer else None
            await self._send(player.conn, {
                "type": "results", "q_index": index, "correct_index": question.correct_index,
                "your_choice": choice, "correct": choice == question.correct_index,
                "points": player.points, "score": player.score,
                "rank": ranks[player.username.lower()], "player_count": len(game.players), "top5": top5,
            })

        game.last_host_results = {
            "type": "host_results", "q_index": index, "correct_index": question.correct_index,
            "distribution": distribution, "answered": answered, "player_count": len(game.players),
            "top5": top5, "is_last_question": index == len(game.reg.questions) - 1,
            "closed_by": closed_by,
        }
        if game.host_conn is not None:
            await self._send(game.host_conn, game.last_host_results)

    async def _finish(self, game, reason):
        if game.phase == FINISHED:
            return
        game.phase = FINISHED
        if game.timer is not None and game.timer is not asyncio.current_task():
            game.timer.cancel()
        game.timer = None
        self._stop_lobby(game)

        board = self._leaderboard(game)
        self._on_results(game.reg.pin, FinalResults(
            pin=game.reg.pin,
            game_id=game.reg.game_id,
            quiz_id=game.reg.quiz_id,
            ended_at=datetime.now(timezone.utc),
            player_count=len(game.players),
            leaderboard=board,
        ))
        self._on_status(game.reg.pin, GameStatus.ENDED)

        podium = [self._entry_dict(e) for e in board[:3]]
        top10 = [self._entry_dict(e) for e in board[:10]]
        ranks = {e.username.lower(): e.rank for e in board}
        scores = {p.username.lower(): p.score for p in game.players.values()}
        if game.host_conn is not None:
            await self._send(game.host_conn, {"type": "final", "reason": reason, "podium": podium,
                                              "leaderboard": top10, "player_count": len(game.players)})
            await game.host_conn.close(proto.NORMAL_CLOSE, "Game finished")
        for player in game.connected_players():
            key = player.username.lower()
            await self._send(player.conn, {
                "type": "final", "reason": reason, "podium": podium, "leaderboard": top10,
                "player_count": len(game.players), "your_rank": ranks[key], "your_score": scores[key],
            })
            await player.conn.close(proto.NORMAL_CLOSE, "Game finished")

    async def _lobby_loop(self, game):
        while game.phase == LOBBY:
            if game.host_conn is not None:
                await self._send(game.host_conn, {
                    "type": "lobby", "player_count": len(game.players),
                    "connected_count": len(game.connected_players()),
                    "max_players": game.reg.max_players,
                })
            await asyncio.sleep(LOBBY_TICK_SEC)

    def _stop_lobby(self, game):
        if game.lobby_task is not None and game.lobby_task is not asyncio.current_task():
            game.lobby_task.cancel()
        game.lobby_task = None

    async def _maybe_progress(self, game):
        now = time.monotonic()
        if game.host_conn is None or now - game.progress_at < PROGRESS_INTERVAL_SEC:
            return
        game.progress_at = now
        elapsed_ms = (now - game.q_started) * 1000
        await self._send(game.host_conn, {
            "type": "progress", "q_index": game.q_index,
            "answered": sum(p.answer is not None for p in game.players.values()),
            "connected": len(game.connected_players()),
            "time_left_ms": max(0, int(game.question.time_limit_sec * 1000 - elapsed_ms)),
        })

    # ----- Message builders and helpers -----

    def _claimed(self, game, req_id):
        return {
            "type": "claimed", "req_id": req_id, "pin": game.reg.pin, "game_id": str(game.reg.game_id),
            "quiz_title": game.reg.quiz_title, "question_count": len(game.reg.questions),
            "max_players": game.reg.max_players, "phase": game.phase,
            "q_index": game.q_index, "player_count": len(game.players),
        }

    def _host_question(self, game):
        question = game.question
        return {
            "type": "host_question", "q_index": game.q_index,
            "question_count": len(game.reg.questions),
            "time_limit_ms": question.time_limit_sec * 1000,
            "text": question.text, "options": list(question.options),
        }

    def _snapshot(self, game, player, req_id):
        time_left = None
        if game.phase == QUESTION:
            elapsed_ms = (time.monotonic() - game.q_started) * 1000
            time_left = max(0, int(game.question.time_limit_sec * 1000 - elapsed_ms))
        rank = None
        if game.phase != LOBBY:
            rank = next(e.rank for e in self._leaderboard(game) if e.username == player.username)
        return {
            "type": "snapshot", "req_id": req_id, "pin": game.reg.pin, "username": player.username,
            "phase": game.phase, "question_count": len(game.reg.questions),
            "q_index": game.q_index, "time_left_ms": time_left,
            "answered_current": game.phase == QUESTION and player.answer is not None,
            "score": player.score, "rank": rank,
        }

    def _leaderboard(self, game):
        """Competition ranking: tied scores share a rank (1, 2, 2, 4)."""
        ordered = sorted(game.players.values(), key=lambda p: (-p.score, p.username.lower()))
        board, previous_score, rank = [], None, 0
        for position, player in enumerate(ordered, start=1):
            if player.score != previous_score:
                rank, previous_score = position, player.score
            board.append(LeaderboardEntry(rank, player.username, player.score))
        return board

    @staticmethod
    def _entry_dict(entry):
        return {"rank": entry.rank, "username": entry.username, "score": entry.score}

    async def _send(self, conn, message):
        try:
            await conn.send(message)
        except SocketClosed:
            pass  # the dropped connection is cleaned up by its own _serve task

    async def _error(self, session, msg, status, code, message):
        payload = {"type": "error", "request_type": msg.get("type"), "status": status,
                   "code": code, "message": message}
        if msg.get("req_id") is not None:
            payload["req_id"] = msg["req_id"]
        await self._send(session.conn, payload)
        return False

    async def _refuse(self, session, msg, status, code, message, close_code=proto.NORMAL_CLOSE):
        """Reject the first message and close the connection."""
        await self._error(session, msg, status, code, message)
        await session.conn.close(close_code, message)
        return False
