"""Blocking HTTP clients for the Directory API and a game server's ``/healthz``.

The Locust master and workers run under gevent, so plain blocking calls are fine.
Bodies are parsed as JSON and not checked.

- ``DirectoryClient``: one per process, one shared connection pool for every bot.
  ``lookup`` retries per a ``RetryProfile`` (``testkit.loadgen``); ``create_game`` and
  ``results`` make one request each, and the orchestrator retries them itself.
- What is retried: 429, any 5xx, and no answer at all (connection error or timeout).
  Any other status (400, 404, 410, ...) is final. This is the same split as the
  retryable errors of Jared's ``BackendRouter``.
- No answer is reported as status ``NO_RESPONSE`` (0), with the error text as the body.
- ``Retry-After``: the body's ``retryAfterSec`` if present, else the header (seconds).
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from testkit.loadgen import RetryProfile, next_wait

TIMEOUT_S = 10.0
MAX_CONNECTIONS = 500
NO_RESPONSE = 0


@dataclass
class HttpResult:
    status: int  # NO_RESPONSE when no answer came
    body: Any  # parsed JSON; None if not JSON; the error text when status is NO_RESPONSE
    attempts: int = 1
    throttled: int = 0  # 429 answers among the attempts
    retry_after: float | None = None  # from the last answer


def retryable(status: int) -> bool:
    return status == NO_RESPONSE or status == 429 or status >= 500


class DirectoryClient:
    def __init__(self, base_url: str) -> None:
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            timeout=TIMEOUT_S,
            limits=httpx.Limits(
                max_connections=MAX_CONNECTIONS, max_keepalive_connections=MAX_CONNECTIONS
            ),
        )

    def close(self) -> None:
        self._http.close()

    def create_game(self, quiz_id: str, max_players: int) -> HttpResult:
        """``POST /games`` (one request)."""
        return self._request("POST", "/games", json={"quizId": quiz_id, "maxPlayers": max_players})

    def lookup(self, pin: str, profile: RetryProfile) -> HttpResult:
        """``GET /games/{pin}``, retried per ``profile``. ``attempts`` and ``throttled``
        count every request made."""
        start = time.monotonic()
        attempt, throttled = 1, 0
        while True:
            result = self._request("GET", f"/games/{pin}")
            throttled += result.throttled
            if not retryable(result.status) or attempt > profile.max_retries:
                break
            wait = next_wait(profile, attempt, result.retry_after)
            if (
                profile.give_up_s is not None
                and time.monotonic() - start + wait > profile.give_up_s
            ):
                break
            time.sleep(wait)
            attempt += 1
        result.attempts, result.throttled = attempt, throttled
        return result

    def results(self, pin: str, limit: int = 100) -> HttpResult:
        """``GET /games/{pin}/results`` (one request)."""
        return self._request("GET", f"/games/{pin}/results", params={"limit": limit})

    def _request(self, method: str, path: str, **kwargs: Any) -> HttpResult:
        try:
            resp = self._http.request(method, path, **kwargs)
        except httpx.HTTPError as e:
            return HttpResult(NO_RESPONSE, f"{type(e).__name__}: {e}")
        return _result(resp)


def healthz(http_url: str, timeout: float = 5.0) -> HttpResult:
    """One ``GET /healthz``. 200 only when the server's status is ``ok``; 503 while
    starting or draining. Both carry the ``Health`` body."""
    try:
        resp = httpx.get(http_url.rstrip("/") + "/healthz", timeout=timeout)
    except httpx.HTTPError as e:
        return HttpResult(NO_RESPONSE, f"{type(e).__name__}: {e}")
    return _result(resp)


def healthz_url(ws_url: str) -> str:
    """The game server's HTTP base URL from its ``wsUrl``: ``ws://host:port/ws`` ->
    ``http://host:port``."""
    parts = urlsplit(ws_url)
    scheme = "https" if parts.scheme == "wss" else "http"
    return f"{scheme}://{parts.netloc}"


def _result(resp: httpx.Response) -> HttpResult:
    try:
        body = resp.json()
    except ValueError:
        body = None
    retry_after = body.get("retryAfterSec") if isinstance(body, dict) else None
    if retry_after is None:
        retry_after = _seconds(resp.headers.get("Retry-After"))
    return HttpResult(
        resp.status_code, body, throttled=int(resp.status_code == 429), retry_after=retry_after
    )


def _seconds(value: str | None) -> float | None:
    try:
        return float(value) if value is not None else None
    except ValueError:
        return None  # an HTTP date: not sent by this API
