"""Building blocks for the system tests: the stack, the Directory API, game sockets and games.

Everything talks to the real backend (local stack or AWS) the way the clients do:
HTTP to the Directory, then one WebSocket per host or player to the game server.
"""
import asyncio
import itertools
import math
import re
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import requests

from GameConnection import SocketClosed, open_websocket
from clock import now

REPO = Path(__file__).resolve().parents[3]
PIN_RE = re.compile(r"^[0-9]{6}$")
HTTP_TIMEOUT_SEC = 10


def terraform_output(module, name):
    """Read one Terraform output from infra/<module>, or None if it is not available."""
    try:
        out = subprocess.run(
            ["terraform", f"-chdir={REPO / 'infra' / module}", "output", "-raw", name],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = out.stdout.strip()
    return value if out.returncode == 0 and value and "No outputs" not in value else None


def points_for(response_ms, time_limit_ms):
    """The scoring rule: round(1000 * (1 - responseMs / (2 * timeLimitMs))), clamped to 0..1000.

    Halves round up, like Go's math.Round on the server (962.5 -> 963). Python's round() would
    give 962, because it rounds halves to the nearest even number.
    """
    return min(1000, max(0, math.floor(1000 * (1 - response_ms / (2 * time_limit_ms)) + 0.5)))


def competition_ranks(scores):
    """{name: score} -> {name: rank}, where equal scores share a rank (1, 2, 2, 4)."""
    ordered = sorted(scores.values(), reverse=True)
    return {name: ordered.index(score) + 1 for name, score in scores.items()}


def leaderboard(scores):
    """{name: score} -> [{rank, username, score}] in the server's order (score desc, then name)."""
    ranks = competition_ranks(scores)
    names = sorted(scores, key=lambda n: (-scores[n], n.lower()))
    return [{"rank": ranks[n], "username": n, "score": scores[n]} for n in names]


# ─────────────────────────────── Directory API ───────────────────────────────

class Directory:
    """Raw HTTP calls to the Directory, so tests can check status codes and headers."""

    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()

    def request(self, method, path, **kwargs):
        """Returns (response, elapsed_ms). Retries API Gateway throttling (429) a few times."""
        for attempt in range(5):
            started = time.perf_counter()
            resp = self.session.request(method, self.base_url + path, timeout=HTTP_TIMEOUT_SEC, **kwargs)
            elapsed = (time.perf_counter() - started) * 1000
            if resp.status_code != 429:
                return resp, elapsed
            time.sleep(0.5 * (attempt + 1))
        return resp, elapsed

    def create_game(self, quiz_id, max_players=50):
        return self.request("POST", "/games", json={"quizId": quiz_id, "maxPlayers": max_players})

    def get_game(self, pin):
        return self.request("GET", f"/games/{pin}")

    def get_results(self, pin, limit=10):
        return self.request("GET", f"/games/{pin}/results", params={"limit": limit})

    def list_quizzes(self):
        return self.request("GET", "/quizzes")


@dataclass
class Stack:
    """Where the tests run, chosen with --stack and --base-url."""
    name: str           # "localhost" or "aws"
    base_url: str       # Directory API
    quiz_id: str
    expected_capacity: int | None = None
    directory: Directory = field(init=False)

    def __post_init__(self):
        self.directory = Directory(self.base_url)

    @property
    def locality(self):
        """BackendRouter locality for the frontend client (F15)."""
        return self.name

    @staticmethod
    def health_url(ws_url):
        """ws://host:port/ws -> http://host:port/healthz (the game server hosting a game)."""
        parts = urlsplit(ws_url)
        return f"http://{parts.netloc}/healthz"


# ─────────────────────────────── Game sockets ───────────────────────────────

class WsClient:
    """One game socket. A background task reads every message as it arrives (with its arrival
    time), so a test that is busy elsewhere never makes the server think the client is too slow.

    Messages use the frontend's snake_case keys (GameProtocol converts them to and from the
    wire's camelCase). Each received message also gets `_mono` (now()) and
    `_wall_ms` (epoch milliseconds) for timing.
    """

    _ids = itertools.count(1)

    def __init__(self, name):
        self.name = name
        self.conn = None
        self.queue = asyncio.Queue()
        self.log = []
        self.close_code = None
        self._reader = None

    @classmethod
    async def connect(cls, url, name):
        client = cls(name)
        client.conn = await open_websocket(url)
        client._reader = asyncio.create_task(client._read_forever())
        return client

    async def _read_forever(self):
        try:
            while True:
                message = await self.conn.recv()
                message["_mono"] = now()
                message["_wall_ms"] = now() * 1000
                self.log.append(message)
                await self.queue.put(message)
        except SocketClosed as exc:
            self.close_code = exc.code
            await self.queue.put({"type": "__closed__", "code": exc.code, "_mono": now()})
        except Exception as exc:  # noqa: BLE001 - surfaced to the test as a closed socket
            await self.queue.put({"type": "__closed__", "code": None, "error": repr(exc),
                                  "_mono": now()})

    async def send(self, message, with_req_id=False):
        """Send a message. Returns (req_id or None, monotonic send time)."""
        req_id = None
        if with_req_id:
            req_id = f"r{next(self._ids)}-{uuid.uuid4().hex[:6]}"
            message = {**message, "req_id": req_id}
        sent = now()
        await self.conn.send(message)
        return req_id, sent

    async def expect(self, kind, timeout=10.0, allow_errors=False):
        """Wait for the next message of type `kind`, skipping others.

        An `error` message fails the test unless allow_errors is set (then it is returned
        if kind == "error", or skipped). A closed socket fails the test.
        """
        deadline = now() + timeout
        while True:
            remaining = deadline - now()
            if remaining <= 0:
                seen = [m.get("type") for m in self.log[-8:]]
                raise AssertionError(f"{self.name}: no {kind!r} within {timeout} s (last seen: {seen})")
            try:
                message = await asyncio.wait_for(self.queue.get(), remaining)
            except asyncio.TimeoutError:
                continue
            kind_seen = message.get("type")
            if kind_seen == kind:
                return message
            if kind_seen == "__closed__":
                await self.queue.put(message)  # keep it for expect_close
                raise AssertionError(f"{self.name}: socket closed (code {message.get('code')}) "
                                     f"while waiting for {kind!r}")
            if kind_seen == "error" and not allow_errors:
                raise AssertionError(f"{self.name}: server error while waiting for {kind!r}: "
                                     f"{message.get('code')} {message.get('message')}")

    async def expect_close(self, timeout=10.0):
        """Wait until the server closes the socket. Returns the close code."""
        deadline = now() + timeout
        while self.close_code is None or not self.queue.empty():
            remaining = deadline - now()
            if remaining <= 0:
                raise AssertionError(f"{self.name}: socket still open after {timeout} s")
            try:
                message = await asyncio.wait_for(self.queue.get(), remaining)
            except asyncio.TimeoutError:
                continue
            if message.get("type") == "__closed__":
                return message.get("code")
        return self.close_code

    def drain(self, kind=None):
        """Remove and return queued messages (of one type, or all) without waiting."""
        taken, kept = [], []
        while not self.queue.empty():
            message = self.queue.get_nowait()
            (taken if kind is None or message.get("type") == kind else kept).append(message)
        for message in kept:
            self.queue.put_nowait(message)
        return taken

    @property
    def closed(self):
        return self.close_code is not None

    async def close(self):
        if self.conn is not None and not self.closed:
            try:
                await self.conn.close()
            except Exception:  # noqa: BLE001
                pass
        if self._reader is not None:
            try:
                await asyncio.wait_for(self._reader, 2)
            except (asyncio.TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
                self._reader.cancel()


# ─────────────────────────────── Games ───────────────────────────────

class Game:
    """A game created through the Directory, with its host and player sockets.

    Use it as `async with await Game.create(stack) as game:`. On exit the game is ended
    (host `end`) if it is still running, so no reserved slots are left behind.
    """

    def __init__(self, stack, created):
        self.stack = stack
        self.created = created
        self.pin = created["pin"]
        self.ws_url = created["wsUrl"]
        self.host_token = created["hostToken"]
        self.host = None
        self.players = {}   # name -> WsClient
        self.tokens = {}    # name -> token
        self.finished = False
        self.final = None

    @classmethod
    async def create(cls, stack, max_players=50):
        resp, _ = await asyncio.to_thread(stack.directory.create_game, stack.quiz_id, max_players)
        assert resp.status_code == 201, f"POST /games returned {resp.status_code}: {resp.text}"
        return cls(stack, resp.json())

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.cleanup()

    async def claim(self):
        """Connect the host and send host_claim. Returns `claimed`."""
        self.host = await WsClient.connect(self.ws_url, "host")
        await self.host.send({"type": "host_claim", "pin": self.pin, "host_token": self.host_token})
        return await self.host.expect("claimed")

    async def join(self, name):
        """Connect a player and join. Returns `joined` and keeps the token for rejoining."""
        client = await WsClient.connect(self.ws_url, name)
        await client.send({"type": "join", "pin": self.pin, "username": name})
        joined = await client.expect("joined")
        self.players[name] = client
        self.tokens[name] = joined["token"]
        return joined

    async def join_all(self, names):
        return await asyncio.gather(*(self.join(n) for n in names))

    async def rejoin(self, name):
        """Open a new socket for an existing player and send rejoin. Returns (snapshot, client)."""
        client = await WsClient.connect(self.ws_url, name)
        await client.send({"type": "rejoin", "pin": self.pin, "token": self.tokens[name]})
        snapshot = await client.expect("snapshot")
        old = self.players.get(name)
        self.players[name] = client
        return snapshot, client, old

    async def start(self):
        """Host start. Returns the host's host_question for question 0."""
        await self.host.send({"type": "start"})
        return await self.host.expect("host_question")

    async def answer(self, name, q_index, choice, response_ms):
        """Send an answer with a reqId and wait for its answer_ack. Returns (req_id, ack, ack_ms)."""
        client = self.players[name]
        req_id, sent = await client.send(
            {"type": "answer", "q_index": q_index, "choice": choice, "response_ms": response_ms},
            with_req_id=True)
        ack = await client.expect("answer_ack")
        return req_id, ack, (ack["_mono"] - sent) * 1000

    async def end(self):
        """Host end. Returns the host's `final`."""
        await self.host.send({"type": "end"})
        self.final = await self.host.expect("final")
        self.finished = True
        return self.final

    async def cleanup(self):
        """End the game if it is still running, then close every socket."""
        if not self.finished:
            try:
                if self.host is None or self.host.closed:
                    if self.host is not None:
                        await self.host.close()
                    await self.claim()
                await self.host.send({"type": "end"})
                await self.host.expect("final", timeout=10, allow_errors=True)
                self.finished = True
            except Exception:  # noqa: BLE001 - best effort; the game may already be over
                pass
        clients = [c for c in [self.host, *self.players.values()] if c is not None]
        await asyncio.gather(*(c.close() for c in clients), return_exceptions=True)


async def discover_answer_key(stack):
    """Play one game in which four players pick options 0, 1, 2 and 3 on every question.
    The `results` messages then reveal each question's correctIndex and time limit.
    Returns {"correct": [..], "time_limit_ms": [..], "question_count": n}.
    """
    correct, limits = [], []
    async with await Game.create(stack, max_players=10) as game:
        claimed = await game.claim()
        names = [f"key_{i}" for i in range(4)]
        await game.join_all(names)
        host_q = await game.start()
        for q in range(claimed["question_count"]):
            limits.append(host_q["time_limit_ms"])
            await asyncio.gather(*(game.players[n].expect("question") for n in names))
            await asyncio.gather(*(game.answer(n, q, i, 0) for i, n in enumerate(names)))
            results = await game.host.expect("host_results", timeout=host_q["time_limit_ms"] / 1000 + 10)
            correct.append(results["correct_index"])
            if q + 1 < claimed["question_count"]:
                await game.host.send({"type": "next"})
                host_q = await game.host.expect("host_question")
    return {"correct": correct, "time_limit_ms": limits, "question_count": len(correct)}
