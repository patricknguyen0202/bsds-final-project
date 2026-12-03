"""Small check helpers shared by the system tests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from testkit.bots.session import GameSession, load_quiz
from testkit.checks import Checks
from testkit.contract import ABNORMAL_CLOSE, NORMAL_CLOSE, PONG_WAIT_S
from testkit.scoring import leaderboards_equal
from testkit.transport.aio import AsyncGameSocket, Where, error_problems
from testkit.transport.faults import resume
from testkit.whitebox.dynamo import DynamoInspector

# A socket that stops answering pings is dropped 45 s after its last message.
# Allowed window for the measured drop time (polling and scheduling add a little).
DROP_WINDOW_S = (PONG_WAIT_S - 5, PONG_WAIT_S + 5)

# The game_factory fixture: await make(quiz=..., max_players=..., claim=..., players=...)
GameFactory = Callable[..., Awaitable[GameSession]]


@dataclass
class ConnectionGame:
    """A claimed game for connection-level tests (the ``connection_game`` fixture)."""

    ws_url: str
    pin: str
    host: AsyncGameSocket


@contextmanager
def seeded_quiz(dynamo: DynamoInspector, name: str = "test-3q") -> Iterator[tuple[str, dict]]:
    """Write ``fixtures/quizzes/<name>.json`` to the Quizzes table (tests may write their
    own quizzes); yields (quizId, quiz) and deletes the quiz afterwards."""
    quiz = load_quiz(name)
    quiz_id = dynamo.put_quiz(quiz, name=name)
    try:
        yield quiz_id, quiz
    finally:
        dynamo.delete_quiz(quiz_id)


async def check_arrives(
    checks: Checks,
    test_id: str,
    sock: AsyncGameSocket,
    type_: str,
    timeout: float,
    where: Where,
    what: str,
) -> None:
    """``what`` holds: a ``type_`` message matching ``where`` arrives within ``timeout``."""
    try:
        await sock.expect(type_, timeout, where=where)
        checks.that(test_id, True, what)
    except TimeoutError:
        checks.that(test_id, False, f"{what}: not within {timeout:g} s")


def check_ws_error(
    checks: Checks, test_id: str, msg: dict[str, Any], code: str, req_id: str | None, what: str
) -> None:
    """The reply is an ``error`` with ``code``, its contract status, and echoes reqId."""
    checks.no_errors(test_id, error_problems(msg, code, req_id), what)


def check_http_error(checks: Checks, test_id: str, result: Any, status: int, what: str) -> None:
    """An HTTP error has the expected status and a valid ``Error`` body."""
    checks.equal(test_id, result.status, status, f"{what}: HTTP status")
    checks.no_errors(test_id, result.schema_errors, f"{what}: Error body")


async def check_closed_normally(checks: Checks, test_id: str, s: GameSession) -> None:
    """After ``final``, every socket of the game closes with 1000."""
    for sock in s.sockets():
        try:
            info = await sock.expect_close(timeout=5)
            checks.equal(test_id, info.code, NORMAL_CLOSE, f"{sock.name}: close code after final")
        except TimeoutError:
            checks.that(test_id, False, f"{sock.name}: socket still open 5 s after final")


async def check_results_saved(
    checks: Checks, test_id: str, s: GameSession, final: dict[str, Any]
) -> None:
    """GET /results matches the host's ``final``; the lookup is then 410 ENDED."""
    res = await s.directory.results(s.pin)
    checks.equal(test_id, res.status, 200, "GET /games/{pin}/results status")
    checks.no_errors(test_id, res.schema_errors, "FinalResults body")
    if res.status == 200:
        board = res.body["leaderboard"]
        checks.that(
            test_id, leaderboards_equal(board, final["leaderboard"]),
            f"results leaderboard {board} matches final {final['leaderboard']}",
        )  # fmt: skip
        checks.equal(test_id, res.body["playerCount"], final["playerCount"], "results playerCount")
    gone = await s.directory.lookup(s.pin)
    status = (gone.status, (gone.body or {}).get("status"))
    checks.equal(test_id, status, (410, "ENDED"), "lookup after end")
    checks.no_errors(test_id, gone.schema_errors, "GameGone body")


async def check_drop(
    checks: Checks, test_id: str, dropped_after: float | None, sock: AsyncGameSocket
) -> None:
    """A silent socket was dropped inside ``DROP_WINDOW_S``. Then reads again and checks
    that it sees close code 1006 (the server dropped TCP with no close frame)."""
    lo, hi = DROP_WINDOW_S
    checks.that(
        test_id, dropped_after is not None and lo <= dropped_after <= hi,
        f"{sock.name}: dropped after {dropped_after} s, expected {lo}-{hi} s",
    )  # fmt: skip
    resume(sock)
    try:
        info = await sock.expect_close(timeout=5)
        checks.equal(test_id, info.code, ABNORMAL_CLOSE, f"{sock.name}: close code when dropped")
    except TimeoutError:
        checks.that(test_id, False, f"{sock.name}: still connected after going silent")
