"""A local stand-in for the whole backend, so a host and players in different terminals can play.

It serves the Directory REST API on http://localhost:8080 and the game-server WebSocket on
ws://localhost:8081/ws. Both are backed by one FakeDatabase, so every client sees the same games.

    python frontend/test/local_server.py                                    # terminal 1
    python frontend/src/main.py --player-type host --locality localhost     # terminal 2
    python frontend/src/main.py --player-type player --locality localhost   # terminal 3

The REST API and the WebSocket use two ports because the websockets library's handshake parser
rejects POST requests, and the REST API needs POST /games.
"""
import argparse
import asyncio
import http
import json
import logging
import os
import sys
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

import websockets  # noqa: E402

from BackendTypes import (  # noqa: E402
    BackendError,
    GameGoneError,
    GameNotFinishedError,
    InternalError,
    NoCapacityError,
    NotFoundError,
    ServiceUnavailableError,
    ThrottledError,
    ValidationError,
)
from FakeDatabase import FakeDatabase  # noqa: E402
from GameConnection import WebSocketConnection  # noqa: E402

logger = logging.getLogger("local_server")

# HTTP status and machine-readable error code for each BackendError (api.yaml, components/responses)
ERROR_RESPONSES = {
    ValidationError: (400, "VALIDATION_ERROR"),
    NotFoundError: (404, "NOT_FOUND"),
    NoCapacityError: (503, "NO_CAPACITY"),
    GameNotFinishedError: (409, "GAME_NOT_FINISHED"),
    ThrottledError: (429, "THROTTLED"),
    ServiceUnavailableError: (503, "SERVER_UNAVAILABLE"),
    InternalError: (500, "INTERNAL"),
}
MAX_BODY_BYTES = 1 << 20


# ----- Conversions from the Python types to the spec's JSON -----

def quiz_json(q):
    return {"quizId": q.quiz_id, "title": q.title, "questionCount": q.question_count,
            "defaultTimeLimitSec": q.default_time_limit_sec}


def game_created_json(g):
    return {"pin": g.pin, "gameId": str(g.game_id), "wsUrl": g.ws_url, "hostToken": g.host_token,
            "quizId": g.quiz_id, "maxPlayers": g.max_players, "status": g.status.value,
            "claimBy": g.claim_by.isoformat()}


def game_lookup_json(g):
    return {"pin": g.pin, "wsUrl": g.ws_url, "status": g.status.value, "joinable": g.joinable}


def results_json(r):
    return {"pin": r.pin, "gameId": str(r.game_id), "quizId": r.quiz_id,
            "endedAt": r.ended_at.isoformat(), "playerCount": r.player_count,
            "leaderboard": [{"rank": e.rank, "username": e.username, "score": e.score}
                            for e in r.leaderboard]}


def health_json(h):
    return {"status": h.status, "serverId": h.server_id, "version": h.version, "capacity": h.capacity,
            "reserved": h.reserved, "connections": h.connections, "activeGames": h.active_games,
            "uptimeSec": h.uptime_sec}


def int_param(query, name, default):
    raw = query.get(name, [None])[0]
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        raise ValidationError(f"{name} must be an integer") from None


class LocalServer:
    def __init__(self, db: FakeDatabase):
        self.db = db

    # ----- WebSocket -----

    async def handle_ws(self, ws):
        await self.db.game_server.handle_connection(WebSocketConnection(ws))

    # ----- HTTP -----

    async def handle_http(self, reader, writer):
        try:
            status, payload, headers = await self._read_and_dispatch(reader)
        except Exception:  # keep the server alive whatever a request looks like
            logger.exception("Unhandled error serving a request")
            status, payload, headers = 500, {"error": "INTERNAL", "message": "Internal server error"}, {}
        try:
            _write_json(writer, status, payload, headers)
            await writer.drain()
        finally:
            writer.close()

    async def _read_and_dispatch(self, reader):
        request_line = await reader.readline()
        if not request_line:
            return 400, {"error": "VALIDATION_ERROR", "message": "Empty request"}, {}
        parts = request_line.decode("latin-1").split()
        if len(parts) != 3:
            return 400, {"error": "VALIDATION_ERROR", "message": "Malformed request line"}, {}
        method, target, _ = parts

        headers = {}
        while True:
            line = await reader.readline()
            if line in (b"", b"\r\n", b"\n"):
                break
            name, _, value = line.decode("latin-1").partition(":")
            headers[name.strip().lower()] = value.strip()

        length = int(headers.get("content-length") or 0)
        if length > MAX_BODY_BYTES:
            return 413, {"error": "VALIDATION_ERROR", "message": "Body too large"}, {}
        body = await reader.readexactly(length) if length else b""

        logger.info("%s %s", method, target)
        return self.dispatch(method, target, body)

    def dispatch(self, method, target, body):
        """Run one request against the FakeDatabase. Returns (status, json_payload, extra_headers)."""
        path = urlsplit(target).path.rstrip("/") or "/"
        try:
            return self.route(method, target, body)
        except GameGoneError as exc:
            pin = path.split("/")[2] if path.startswith("/games/") else None
            return 410, {"pin": pin, "status": exc.game_status, "message": exc.message}, {}
        except json.JSONDecodeError:
            return 400, {"error": "VALIDATION_ERROR", "message": "Body is not valid JSON"}, {}
        except BackendError as exc:
            return _error_response(exc)

    def route(self, method, target, body):
        url = urlsplit(target)
        path = url.path.rstrip("/") or "/"
        query = parse_qs(url.query)
        parts = path.split("/")  # "/quizzes/x" -> ["", "quizzes", "x"]

        if method == "GET" and path == "/healthz":
            return 200, health_json(self.db.health_check()), {}

        if path == "/quizzes" and method == "GET":
            page = self.db.list_quizzes(int_param(query, "limit", 25), query.get("nextToken", [None])[0])
            return 200, {"quizzes": [quiz_json(q) for q in page.quizzes], "nextToken": page.next_token}, {}

        if len(parts) == 3 and parts[1] == "quizzes" and method == "GET":
            return 200, quiz_json(self.db.get_quiz(unquote(parts[2]))), {}

        if path == "/games" and method == "POST":
            data = json.loads(body or b"{}")
            if not isinstance(data, dict):
                raise ValidationError("Body must be a JSON object")
            game = self.db.create_game(data.get("quizId", ""), data.get("maxPlayers", 1000))
            return 201, game_created_json(game), {"Location": f"/games/{game.pin}"}

        if len(parts) == 3 and parts[1] == "games" and method == "GET":
            return 200, game_lookup_json(self.db.get_game(parts[2])), {}

        if len(parts) == 4 and parts[1] == "games" and parts[3] == "results" and method == "GET":
            results = self.db.get_game_results(parts[2], int_param(query, "limit", 10))
            return 200, results_json(results), {}

        return 404, {"error": "NOT_FOUND", "message": f"No route for {method} {path}"}, {}


def _error_response(exc):
    status, code = ERROR_RESPONSES.get(type(exc), (500, "INTERNAL"))
    payload = {"error": code, "message": exc.message}
    headers = {}
    if exc.retry_after_sec is not None:
        payload["retryAfterSec"] = exc.retry_after_sec
        headers["Retry-After"] = str(exc.retry_after_sec)
    return status, payload, headers


def _write_json(writer, status, payload, extra_headers):
    phrase = http.HTTPStatus(status).phrase
    data = json.dumps(payload).encode()
    lines = [f"HTTP/1.1 {status} {phrase}", "Content-Type: application/json",
             f"Content-Length: {len(data)}", "Connection: close"]
    lines += [f"{name}: {value}" for name, value in extra_headers.items()]
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + data)


async def run(host, port, ws_port):
    server = LocalServer(FakeDatabase(ws_url=f"ws://{host}:{ws_port}/ws"))
    http_server = await asyncio.start_server(server.handle_http, host, port)
    ws_server = await websockets.serve(server.handle_ws, host, ws_port)
    print(f"Local backend running.\n  REST API:  http://{host}:{port}\n"
          f"  Game WS:   ws://{host}:{ws_port}/ws\nPress Ctrl+C to stop.")
    async with http_server, ws_server:
        await asyncio.Future()  # run until interrupted


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local fake backend for playing across terminals")
    parser.add_argument("--host", default="localhost")
    parser.add_argument("--port", type=int, default=8080, help="REST API port (default: 8080)")
    parser.add_argument("--ws-port", type=int, default=8081, help="game WebSocket port (default: 8081)")
    parser.add_argument("--debug", action="store_true", help="log each request")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO if args.debug else logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(run(args.host, args.port, args.ws_port))
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
