"""Host and player clients, written against the async GameConnection interface.

The same code runs against FakeGameServer in memory or a real server over WebSocket.

Failures the game server reports are raised as GameRejectedError. When a socket drops, the
session rejoins on its own: a player sends `rejoin` with the token from `joined`, and the host
sends `host_claim` again. The reply is handed to the normal game logic, so the session carries on
from wherever the game is. Status while rejoining is reported through on_event as
`reconnecting` and `reconnected` messages.
"""
import asyncio
import contextlib
import logging
import random
import sys
import threading
import time
import uuid

import GameProtocol as proto
from BackendTypes import BackendError, GameGoneError, GameRejectedError, GameStatus, NotFoundError
from GameConnection import SocketClosed

logger = logging.getLogger(__name__)

DEFAULT_MAX_REJOINS = 3
DEFAULT_REJOIN_DELAY_SEC = 1.0
DEFAULT_HOST_WAIT_SEC = 60.0  # how long a joining player waits for the host to connect
DEFAULT_HOST_POLL_SEC = 2.0   # specs/directory-api.yaml: while CREATED, look the game up again ~2 s later
DEFAULT_MAX_LOBBY_WAIT_SEC = 30.0  # how long a host waits for the expected players before starting anyway


def _rejection(message):
    """Turn a server `error` message into a GameRejectedError."""
    return GameRejectedError(message.get("message", ""), code=message.get("code", "INTERNAL"),
                             status=message.get("status"))


class RandomClicker:
    """A simulated click: a random option, after a random think time inside the time limit."""

    def __init__(self, rng=None):
        self.rng = rng or random.Random()

    async def pick(self, question, elapsed_before_ms=0):
        """Return (choice, response_ms), or None if no time is left."""
        remaining_ms = question["time_limit_ms"] - elapsed_before_ms
        if remaining_ms <= 0:
            return None
        choice = self.rng.randrange(4)
        think_ms = self.rng.uniform(0.2, 0.8) * remaining_ms
        started = time.monotonic()
        await asyncio.sleep(think_ms / 1000)
        return choice, elapsed_before_ms + int((time.monotonic() - started) * 1000)


class HumanClicker:
    """A real player: types an option number (0-3) before the question's time limit runs out.

    Lines from stdin are read on a daemon thread, so an unanswered prompt never blocks shutdown.
    """

    def __init__(self):
        self._lines = None  # asyncio.Queue of typed lines, created on first use

    def _start_reader(self, loop):
        self._lines = asyncio.Queue()

        def read_stdin():
            for line in sys.stdin:
                loop.call_soon_threadsafe(self._lines.put_nowait, line)

        threading.Thread(target=read_stdin, daemon=True).start()

    async def pick(self, question, elapsed_before_ms=0):
        """Return (choice, response_ms), or None if the time runs out first."""
        loop = asyncio.get_running_loop()
        if self._lines is None:
            self._start_reader(loop)
        while not self._lines.empty():  # discard input typed before this question opened
            self._lines.get_nowait()

        started = time.monotonic()
        deadline = started + (question["time_limit_ms"] - elapsed_before_ms) / 1000
        print("Your answer (0-3): ", end="", flush=True)
        while (remaining := deadline - time.monotonic()) > 0:
            try:
                line = await asyncio.wait_for(self._lines.get(), remaining)
            except asyncio.TimeoutError:
                break
            text = line.strip()
            if text in ("0", "1", "2", "3"):
                return int(text), elapsed_before_ms + int((time.monotonic() - started) * 1000)
            print("Type 0, 1, 2 or 3: ", end="", flush=True)
        print("\nTime's up.")
        return None


class _Client:
    """Send/receive plumbing shared by the host and player sessions, including rejoining."""

    def __init__(self, conn, who, on_event, *, connect=None, max_rejoins=DEFAULT_MAX_REJOINS,
                 rejoin_delay_sec=DEFAULT_REJOIN_DELAY_SEC):
        self.conn = conn
        self.who = who
        self._on_event = on_event
        self._connect = connect  # async () -> GameConnection; None means no rejoining
        self.max_rejoins = max_rejoins
        self.rejoin_delay_sec = rejoin_delay_sec
        self._pending = []  # replies to a rejoin, handed out by _recv before anything else

    def _rejoin_request(self):
        """Return (message, expected_reply_type) for rejoining. Subclasses implement this."""
        raise NotImplementedError

    def _notify(self, message):
        if self._on_event is not None:
            self._on_event(self.who, message)

    def _can_rejoin(self, exc):
        return self._connect is not None and exc.code not in (proto.SUPERSEDED, proto.NORMAL_CLOSE)

    async def _send(self, message):
        try:
            await self.conn.send(message)
        except SocketClosed as exc:
            await self._rejoin(exc)  # the message is not resent; callers handle that where needed

    async def _recv(self):
        if self._pending:
            message = self._pending.pop(0)
        else:
            try:
                message = await self.conn.recv()
            except SocketClosed as exc:
                await self._rejoin(exc)
                message = self._pending.pop(0)
        self._notify(message)
        return message

    async def _request(self, message, expected_type):
        """Send a message and wait for its reply. A reply that arrives via a rejoin also counts."""
        message["req_id"] = uuid.uuid4().hex[:8]
        await self._send(message)
        while True:
            reply = await self._recv()
            if reply["type"] == "error":
                raise _rejection(reply)
            if reply["type"] == expected_type:
                return reply

    async def _rejoin(self, cause):
        """Reconnect and rejoin the game. Queues the reply for _recv. Raises if that is not possible."""
        if not self._can_rejoin(cause):
            raise cause
        last_error = cause
        for attempt in range(1, self.max_rejoins + 1):
            self._notify({"type": "reconnecting", "attempt": attempt, "max_attempts": self.max_rejoins})
            if attempt > 1:
                await asyncio.sleep(self.rejoin_delay_sec)
            message, expected_type = self._rejoin_request()
            try:
                self.conn = await self._connect()
                reply = await self._raw_request(message, expected_type)
            except (GameRejectedError, GameGoneError, NotFoundError):
                raise  # the game is over or the token is no good; retrying cannot help
            except (SocketClosed, BackendError) as err:
                logger.debug("%s rejoin attempt %d failed: %s", self.who, attempt, err)
                last_error = err
                continue
            self._pending.append(reply)
            self._notify({"type": "reconnected"})
            return
        raise last_error

    async def _raw_request(self, message, expected_type):
        """Send and wait for a reply on the current connection, with no reconnect logic."""
        message["req_id"] = uuid.uuid4().hex[:8]
        await self.conn.send(message)
        while True:
            reply = await self.conn.recv()
            if reply["type"] == "error":
                raise _rejection(reply)
            if reply["type"] == expected_type:
                return reply


class HostSession(_Client):
    def __init__(self, conn, pin, host_token, *, lobby_wait_sec=1.0, results_pause_sec=0.5,
                 on_event=None, connect=None, max_rejoins=DEFAULT_MAX_REJOINS,
                 rejoin_delay_sec=DEFAULT_REJOIN_DELAY_SEC):
        super().__init__(conn, "host", on_event, connect=connect, max_rejoins=max_rejoins,
                         rejoin_delay_sec=rejoin_delay_sec)
        self.pin = pin
        self.host_token = host_token
        self.lobby_wait_sec = lobby_wait_sec
        self.results_pause_sec = results_pause_sec
        self.claimed = None

    def _rejoin_request(self):
        return {"type": "host_claim", "pin": self.pin, "host_token": self.host_token}, "claimed"

    async def claim(self):
        """Attach to the game as its host. Players can join once this returns."""
        self.claimed = await self._request(
            {"type": "host_claim", "pin": self.pin, "host_token": self.host_token}, "claimed"
        )
        return self.claimed

    async def play(self, expected_players=None, max_lobby_wait_sec=DEFAULT_MAX_LOBBY_WAIT_SEC):
        """Lobby, start, then advance through every question. Returns `final`.

        The host stays in the lobby for lobby_wait_sec. With expected_players it also waits until
        the lobby shows that many players (at most max_lobby_wait_sec), so a slow joiner is not
        locked out by an early start.
        """
        await self._wait_for_lobby(expected_players, max_lobby_wait_sec)
        await self.start()
        return await self.run_questions()

    async def run(self):
        await self.claim()
        return await self.play()

    async def wait_for_start(self):
        """Show lobby updates until the host presses Enter."""
        enter = asyncio.ensure_future(asyncio.to_thread(input, "Press Enter to start the game..."))
        while not enter.done():
            recv = asyncio.ensure_future(self._recv())
            done, _ = await asyncio.wait({enter, recv}, return_when=asyncio.FIRST_COMPLETED)
            if recv in done:
                recv.result()  # lobby update, already shown by on_event
            else:
                recv.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await recv

    async def start(self):
        """Ask the server to start the game. Raises GameRejectedError if it refuses (e.g. no players)."""
        await self._send({"type": "start"})
        while True:
            message = await self._recv()
            if message["type"] == "error":
                raise _rejection(message)
            if message["type"] == "host_question":
                return message
            if message["type"] == "claimed" and message["phase"] == "LOBBY":
                # Rejoined before the start arrived, so the start was lost. Send it again.
                await self._send({"type": "start"})

    async def run_questions(self, advance=None):
        """Advance through the questions until the game ends. Returns `final`.

        After each question's results, `advance(host_results)` is awaited before `next` is sent.
        Without it, the session just pauses for results_pause_sec.
        """
        while True:
            message = await self._recv()
            if message["type"] == "final":
                return message
            if message["type"] == "error":
                raise _rejection(message)
            if message["type"] == "host_results":
                if advance is None:
                    await asyncio.sleep(self.results_pause_sec)
                else:
                    await advance(message)
                await self._send({"type": "next"})

    async def _wait_for_lobby(self, expected_players=None, max_wait_sec=DEFAULT_MAX_LOBBY_WAIT_SEC):
        loop = asyncio.get_running_loop()
        started = loop.time()
        min_deadline = started + self.lobby_wait_sec
        max_deadline = started + max(self.lobby_wait_sec, max_wait_sec)
        players = 0
        while True:
            now = loop.time()
            enough = expected_players is None or players >= expected_players
            if now >= max_deadline or (now >= min_deadline and enough):
                if not enough:
                    logger.warning("starting with %d of %d expected players after %.0f s",
                                   players, expected_players, now - started)
                return
            deadline = min_deadline if now < min_deadline else max_deadline
            try:
                message = await asyncio.wait_for(self._recv(), deadline - now)
            except asyncio.TimeoutError:
                continue
            if message["type"] == "lobby":
                players = message["player_count"]


class PlayerSession(_Client):
    """A player: looks up the game, joins, answers each question, and rejoins after a drop."""

    def __init__(self, backend, pin, username, *, clicker=None, on_event=None,
                 max_rejoins=DEFAULT_MAX_REJOINS, rejoin_delay_sec=DEFAULT_REJOIN_DELAY_SEC,
                 host_wait_sec=DEFAULT_HOST_WAIT_SEC, host_poll_sec=DEFAULT_HOST_POLL_SEC):
        super().__init__(None, username, on_event, connect=self._connect_to_game,
                         max_rejoins=max_rejoins, rejoin_delay_sec=rejoin_delay_sec)
        self.backend = backend
        self.pin = pin
        self.username = username
        self.clicker = clicker or RandomClicker()
        self.host_wait_sec = host_wait_sec
        self.host_poll_sec = host_poll_sec
        self.token = None
        self.player_id = None
        self._question = None  # the last question opened, used to work out time left after a rejoin

    async def _connect_to_game(self):
        # The spec says to look the game up again when a reconnect fails, so do that first.
        lookup = await asyncio.to_thread(self.backend.get_game, self.pin)
        return await self.backend.open_game_socket(lookup.ws_url)

    def _rejoin_request(self):
        return {"type": "rejoin", "pin": self.pin, "token": self.token}, "snapshot"

    async def _wait_for_host(self):
        """Look the game up until its host has connected (status no longer CREATED).

        The game server only knows a game once the host has claimed it; joining earlier gets
        GAME_NOT_FOUND. Returns the GameLookup. Raises GameRejectedError (HOST_NOT_CONNECTED) if
        the host has not connected within host_wait_sec.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.host_wait_sec
        notified = False
        while True:
            lookup = await asyncio.to_thread(self.backend.get_game, self.pin)
            if lookup.status is not GameStatus.CREATED:
                return lookup
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise GameRejectedError("The host has not connected to the game yet",
                                        code="HOST_NOT_CONNECTED", status=404)
            if not notified:
                self._notify({"type": "waiting_for_host"})
                notified = True
            await asyncio.sleep(min(self.host_poll_sec, remaining))

    async def join(self):
        """Wait for the host, connect to the game's server, and join as `username`.

        Raises GameRejectedError if the server refuses (e.g. USERNAME_TAKEN, GAME_FULL) or the host
        never connects, or a BackendError if the game cannot be found or is over. Keeps the token
        for rejoining.
        """
        lookup = await self._wait_for_host()
        self.conn = await self.backend.open_game_socket(lookup.ws_url)
        joined = await self._request(
            {"type": "join", "pin": self.pin, "username": self.username}, "joined"
        )
        self.token = joined["token"]
        self.player_id = joined["player_id"]
        return joined

    async def run(self):
        """Join the game and play until `final`. Returns the `final` message."""
        await self.join()
        return await self.play()

    async def play(self):
        """Answer questions as they open, until the game ends. Returns the `final` message."""
        while True:
            message = await self._recv()
            if message["type"] == "question":
                self._question = message
                await self._answer(message)
            elif message["type"] == "snapshot":
                await self._resume(message)
            elif message["type"] == "final":
                return message

    async def _resume(self, snapshot):
        """After a rejoin: if the question is still open and unanswered, answer it with the time left."""
        time_left = snapshot["time_left_ms"]
        if snapshot["phase"] != "QUESTION" or snapshot["answered_current"] or not time_left:
            return
        known = self._question is not None and self._question["q_index"] == snapshot["q_index"]
        limit = self._question["time_limit_ms"] if known else time_left
        question = {"q_index": snapshot["q_index"], "time_limit_ms": limit}
        await self._answer(question, elapsed_before_ms=limit - time_left)

    async def _answer(self, question, elapsed_before_ms=0):
        picked = await self.clicker.pick(question, elapsed_before_ms)
        if picked is None:  # no answer in time; the server closes the question on its timer
            return
        choice, response_ms = picked
        await self._send({"type": "answer", "q_index": question["q_index"],
                          "choice": choice, "response_ms": response_ms})


async def run_simulation(backend, quiz_id, num_players=5, *, max_players=1000,
                         lobby_wait_sec=1.0, results_pause_sec=0.5, on_event=None):
    """Create a game with one host and `num_players` bots, and play it to the end.

    Returns {"host": final-or-exception, "players": {username: final-or-exception}}.
    """
    game = await asyncio.to_thread(backend.create_game, quiz_id, max_players)
    host = HostSession(
        await backend.open_game_socket(game.ws_url), game.pin, game.host_token,
        lobby_wait_sec=lobby_wait_sec, results_pause_sec=results_pause_sec, on_event=on_event,
        connect=lambda: backend.open_game_socket(game.ws_url),
    )
    await host.claim()  # players can only join once the host has claimed the game

    players = [
        PlayerSession(backend, game.pin, f"bot_{i:03d}", on_event=on_event)
        for i in range(1, num_players + 1)
    ]
    outcomes = await asyncio.gather(
        host.play(expected_players=num_players), *(p.run() for p in players), return_exceptions=True
    )
    return {
        "host": outcomes[0],
        "players": {p.username: outcome for p, outcome in zip(players, outcomes[1:])},
    }
