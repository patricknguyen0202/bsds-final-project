"""Scenario runs: Laggy player, Join and answer errors.

Each run is one test with one result per testing-doc ID. Both need the gameplay handler
and the Directory, and skip until both are reachable. Not written yet: Server crash and
restart (FL1, FL3) and Edge cases (ECR2, ECR4b, INV), which need the Fleet Manager.
"""

from __future__ import annotations

import asyncio

import pytest

from testkit import messages as m
from testkit.bots.script import CORRECT, AnswerScript
from testkit.checks import Checks
from testkit.expectations import Expectations
from testkit.settings import Settings
from testkit.transport.aio import now_ms
from testkit.transport.faults import set_lag
from tests.helpers import GameFactory, check_http_error, check_ws_error

pytestmark = [
    pytest.mark.scenario,
    pytest.mark.needs_directory,
    pytest.mark.needs_gameplay,
]

LAG_MS = (300, 1500)  # the laggy bot's added delay in Q1, then Q2 (each way)
LATE_BY_MS = 1000  # how long after deadline + grace the late answer reaches the server
CLOSE_TOLERANCE_S = 1.5  # a timer close is this close to the time limit


# ---------------------------------------------------------------- Laggy player


@pytest.mark.run_laggy_player
@pytest.mark.test_id("N1", "T2")
async def test_run_laggy_player(
    game_factory: GameFactory,
    checks: Checks,
    settings: Settings,
    expectations: Expectations,
    record_property,
) -> None:
    s = await game_factory(quiz="timing-10s", players=("laggy", "ann", "bob"))
    laggy = s.players["laggy"]

    # Q1, 300 ms lag: everyone answers; the laggy bot is scored on its own responseMs
    set_lag(laggy.sock, LAG_MS[0])
    await s.open_question("start")
    out = await s.play_question(
        {"laggy": AnswerScript(CORRECT, 1500), "ann": AnswerScript(CORRECT, 1000),
         "bob": AnswerScript(CORRECT, 2000)}
    )  # fmt: skip
    rec = out.records["laggy"]
    checks.that("N1", rec.ack is not None, f"answer with 300 ms lag acknowledged ({rec.error})")
    checks.no_errors("N1", out.oracle_errors, "Q1: points use each bot's own responseMs")
    checks.equal("N1", out.host_results.msg["closedBy"], "ALL_ANSWERED", "Q1 closedBy")

    # Q2, 1,500 ms lag: the others answer at once. The laggy bot sees the question `lag`
    # after it was sent and its answer takes `lag` to arrive, so it answers late enough
    # to reach the server LATE_BY_MS after deadline + grace.
    set_lag(laggy.sock, LAG_MS[1])
    hq = await s.open_question("next")
    q, limit_ms = s.q_index, hq.msg["timeLimitMs"]
    await s.answer({"ann": AnswerScript(CORRECT, 800), "bob": AnswerScript(CORRECT, 1200)})
    respond_ms = limit_ms + settings.timing.answer_grace_ms + LATE_BY_MS - 2 * LAG_MS[1]
    seen_ms = laggy.records[q].recv_wall_ms
    await asyncio.sleep(max(0, seen_ms + respond_ms - now_ms()) / 1000)
    late = m.answer(q, s.answer_key[q], respond_ms)
    await laggy.sock.send(late)

    # The question closes on time for the others; the laggy bot still gets its results
    # (scored 0: the late answer must not count), then the error for its late answer.
    out = await s.close_question()
    hr = out.host_results
    checks.equal("T2", hr.msg["closedBy"], "TIMER", "Q2 closedBy")
    open_s = hr.recv_mono - hq.recv_mono
    record_property("n1_q2_open_s", round(open_s, 2))
    limit_s = limit_ms / 1000
    checks.that(
        "N1", limit_s - 0.5 <= open_s <= limit_s + CLOSE_TOLERANCE_S,
        f"Q2 open for {open_s:.2f} s, time limit {limit_s:g} s (+{CLOSE_TOLERANCE_S} s allowed)",
    )  # fmt: skip
    checks.that("N1", "laggy" in out.records, "laggy bot gets Q2 results")
    checks.no_errors("N1", out.oracle_errors, "Q2: the late answer scores nothing")

    reply = (await laggy.sock.expect("error", 5)).msg
    code = reply.get("code")
    record_property("n1_late_answer_code", code)
    codes = expectations.late_answer_codes
    expected = code if code in codes else codes[0]  # any of them passes
    for test_id in ("T2", "N1"):
        check_ws_error(checks, test_id, reply, expected, late["reqId"], "late answer")

    # Never marked disconnected: every progress counts 3 connected players
    connected = [p.msg["connected"] for p in s.host.received("progress")]
    checks.that("N1", connected and set(connected) == {3}, f"progress.connected values {connected}")
    checks.equal("N1", hr.msg["playerCount"], 3, "Q2 host_results playerCount")
    checks.that("N1", laggy.connected, "laggy bot still connected")

    finals = await s.finish()
    checks.equal("N1", finals["laggy"].get("yourScore"), laggy.score, "laggy bot's final score")
    checks.no_errors("N1", s.schema_violations(), "every message matches api.yaml")
    checks.assert_all()


# ------------------------------------------------------ Join and answer errors


@pytest.mark.run_join_answer_errors
@pytest.mark.test_id("EH1", "EH2", "EH4a")
async def test_run_join_answer_errors(game_factory: GameFactory, checks: Checks) -> None:
    s = await game_factory(players=("ann", "bob"))

    # EH1: usernames are unique ignoring case and must match the Username pattern
    for username, code, what in [
        ("ANN", "USERNAME_TAKEN", "a taken name in another case"),
        ("a" * 21, "INVALID_USERNAME", "a 21-character name"),
        ("bad!name", "INVALID_USERNAME", "a name with a bad character"),
    ]:
        req_id, reply = await s.try_join(username)
        check_ws_error(checks, "EH1", reply, code, req_id, f"join with {what}")

    # EH4a: a mistyped PIN is unknown (404); a malformed one is rejected (400)
    mistyped = f"{(int(s.pin) + 1) % 10**6:06d}"
    result = await s.directory.lookup(mistyped)
    check_http_error(checks, "EH4a", result, 404, f"GET /games/{mistyped} (mistyped)")
    result = await s.directory.lookup("12ab")
    check_http_error(checks, "EH4a", result, 400, "GET /games/12ab (malformed)")

    # EH2: while Q2 is open, an answer for Q1 gets WRONG_QUESTION and changes nothing
    await s.open_question("start")
    await s.play_question({u: AnswerScript(CORRECT, 700) for u in s.players})
    await s.open_question("next")
    ann = s.players["ann"]
    req_id, reply = await ann.send_answer(0, s.answer_key[0], 500)
    check_ws_error(checks, "EH2", reply.msg, "WRONG_QUESTION", req_id, "answer for Q1 during Q2")
    out = await s.play_question({u: AnswerScript(CORRECT, 900) for u in s.players})
    rec = out.records["ann"]
    checks.that("EH2", rec.ack is not None, f"ann can still answer Q2 ({rec.error})")
    checks.no_errors("EH2", out.oracle_errors, "scores unchanged by the rejected answer")
    checks.no_errors("EH2", s.schema_violations(), "every message matches api.yaml")
    checks.assert_all()
