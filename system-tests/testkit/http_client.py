"""Our own HTTP clients for the Directory API and a game server's ``/healthz``.

Not Jared's ``BackendRouter``: that is the client under test, it turns keys into
snake_case dataclasses (the raw JSON is lost for schema checks) and it retries on its
own. Here every call is one request, and every response body is checked against the
api.yaml schema for its status code.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

from testkit.contract import schema_errors

DEFAULT_TIMEOUT_S = 10.0


@dataclass
class HttpResult:
    status: int
    body: Any  # parsed JSON, or None if the body was not JSON
    schema_errors: list[str] = field(default_factory=list)


def _result(resp: httpx.Response, schemas: dict[int, str]) -> HttpResult:
    try:
        body = resp.json()
    except ValueError:
        body = None
    name = schemas.get(resp.status_code) or ("Error" if resp.status_code >= 400 else None)
    errors: list[str] = []
    if name:
        errors = (
            [f"{resp.status_code}: body is not JSON"]
            if body is None
            else [f"{resp.status_code} {name}: {e}" for e in schema_errors(name, body)]
        )
    return HttpResult(resp.status_code, body, errors)


class DirectoryClient:
    """Async client for the Directory API (one request per call, no retries)."""

    def __init__(self, base_url: str, timeout: float = DEFAULT_TIMEOUT_S) -> None:
        self._http = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout)

    async def __aenter__(self) -> DirectoryClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def create_game(self, quiz_id: str, max_players: int | None = None) -> HttpResult:
        body: dict[str, Any] = {"quizId": quiz_id}
        if max_players is not None:
            body["maxPlayers"] = max_players
        return _result(await self._http.post("/games", json=body), {201: "GameCreated"})

    async def lookup(self, pin: str) -> HttpResult:
        """``GET /games/{pin}`` with the PIN exactly as given (no format check), so a
        malformed PIN such as ``12ab`` can be sent."""
        resp = await self._http.get(f"/games/{pin}")
        return _result(resp, {200: "GameLookup", 410: "GameGone"})

    async def results(self, pin: str, limit: int | None = None) -> HttpResult:
        params = {"limit": limit} if limit is not None else None
        resp = await self._http.get(f"/games/{pin}/results", params=params)
        return _result(resp, {200: "FinalResults", 410: "GameGone"})


def healthz(server_http_url: str, timeout: float = 5.0) -> HttpResult:
    """One ``GET /healthz`` (blocking). 200 only when the server's status is ``ok``; 503
    while starting or draining. Both carry the ``Health`` body."""
    resp = httpx.get(server_http_url.rstrip("/") + "/healthz", timeout=timeout)
    return _result(resp, {200: "Health", 503: "Health"})


def reachable(url: str, path: str, timeout: float = 3.0) -> str | None:
    """None if ``GET url+path`` gets any HTTP answer; otherwise why not (for skip reasons)."""
    try:
        httpx.get(url.rstrip("/") + path, timeout=timeout)
    except httpx.HTTPError as e:
        return f"{type(e).__name__}: {e}"
    return None
