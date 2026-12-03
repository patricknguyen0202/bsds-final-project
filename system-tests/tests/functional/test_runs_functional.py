"""Grouped functional runs: Happy path, Scoring and anti-cheat, Rejoin.

Each run is one test; ``checks`` keeps one result per testing-doc ID, so one failing ID
does not hide the others. All three need the gameplay handler and the Directory, and
skip until both are reachable.
"""

from __future__ import annotations

import asyncio
import time

import pytest

from testkit.bots.script import CORRECT, WRONG, AnswerScript
from testkit.bots.session import GameSession, QuestionOutcome
from testkit.checks import Checks
from testkit.contract import FINAL_LEADERBOARD_MAX, LOBBY_INTERVAL_S, TOP5_SIZE
from testkit.expectations import Expectations
from testkit.scoring import check_leaderboard, competition_ranks
from testkit.transport.aio import Inbound, now_ms
from testkit.transport.faults import abrupt_close, suppress_pongs
from tests.helpers import (
    DROP_WINDOW_S,
    GameFactory,
    check_arrives,
    check_closed_normally,
    check_drop,
    check_results_saved,
    check_ws_error,
)

pytestmark = [
    pytest.mark.functional,
    pytest.mark.needs_directory,
    pytest.mark.needs_gameplay,
]


async def _check_lookup(checks: Checks, s: GameSession, status: str, joinable: bool) -> None:
    r = await s.directory.lookup(s.pin)
    body = r.body or {}
    checks.equal(
        "F3", (r.status, body.get("status"), body.get("joinable")), (200, status, joinable),
        f"GET /games/{{pin}} in {status} (status, game status, joinable)",
    )  # fmt: skip
    checks.no_errors("F3", r.schema_errors, f"GameLookup body in {status}")


# ---------------------------------------------------------------- Happy path


@pytest.mark.run_happy_path
@pytest.mark.test_id("F2-B", "F3", "F4", "F5", "F6-B", "F7", "F9", "F10-B", "EH1")
async def test_run_happy_path(game_factory: GameFactory, checks: Checks) -> None:
    # F2-B: create
    s = await game_factory(claim=False)
    # The GameCreated schema covers a 6-digit PIN, wsUrl, hostToken, claimBy and CREATED
    checks.no_errors("F2-B", s.created.schema_errors, "GameCreated body")
    await _check_lookup(checks, s, "CREATED", False)

    # F4: claim, then lobby about once per second
    claimed = (await s.claim()).msg
    checks.equal("F4", (claimed["phase"], claimed["playerCount"]), ("LOBBY", 0), "claimed")
    await _check_lookup(checks, s, "LOBBY", True)
    host = s.host.sock

    # F5: three players join; the lobby count goes up with each
    for n, name in enumerate(["ann", "bob", "cy"], start=1):
        joined = (await s.new_player(name).join(s.pin)).msg
        checks.that("F5", joined.get("token"), f"{name}: joined carries a token")
        await check_arrives(
            checks, "F5", host, "lobby", 3, lambda msg, n=n: msg["playerCount"] == n,
            f"lobby shows {n} players",
        )  # fmt: skip

    window_start = time.monotonic()
    await asyncio.sleep(3.2)
    lobbies = [i.msg for i in host.history if i.type == "lobby" and i.recv_mono >= window_start]
    checks.that(
        "F4", 2 <= len(lobbies) <= 4,
        f"{len(lobbies)} lobby messages in 3.2 s, expected about one per {LOBBY_INTERVAL_S:g} s",
    )  # fmt: skip
    checks.that(
        "F4",
        lobbies and all((x["playerCount"], x["connectedCount"]) == (3, 3) for x in lobbies),
        f"lobby counts while 3 players are connected: {lobbies}",
    )

    # EH1 (started) and F6-B: start
    hq = (await s.open_question("start")).msg
    checks.equal("F6-B", hq["qIndex"], 0, "host_question qIndex")
    for name, bot in s.players.items():
        q = bot.records[0].question
        checks.that("F6-B", q and isinstance(q.get("sentAt"), int), f"{name}: question with sentAt")
    await _check_lookup(checks, s, "PLAYING", False)
    req_id, reply = await s.try_join("latecomer")
    check_ws_error(checks, "EH1", reply, "JOINING_CLOSED", req_id, "join after start")

    # F7: answers at different times; ack echoes reqId; host progress.answered goes up
    recs = await s.answer(
        {"ann": AnswerScript(CORRECT, 500), "bob": AnswerScript(WRONG, 1500),
         "cy": AnswerScript(CORRECT, 2500)}
    )  # fmt: skip
    for name, rec in recs.items():
        checks.that("F7", rec.ack is not None, f"{name}: answer_ack received ({rec.error})")
        if rec.ack:
            checks.equal("F7", rec.ack.get("reqId"), rec.req_id, f"{name}: answer_ack reqId")
    await s.close_question()
    answered = [p.msg["answered"] for p in s.host.received("progress", 0)]
    checks.that("F7", answered and max(answered) >= 1, f"progress.answered values {answered}")
    checks.equal("F7", answered, sorted(answered), "progress.answered never goes down")

    # F9: next through the last question, then final COMPLETED and close 1000
    for q in range(1, s.question_count):
        hq = (await s.open_question("next")).msg
        checks.equal("F9", hq["qIndex"], q, "next opens the next question")
        for name, bot in s.players.items():
            checks.that("F9", q in bot.records, f"{name}: got question {q}")
        await s.play_question({u: AnswerScript(CORRECT, 800) for u in s.players})
    finals = await s.finish()
    for who, final in finals.items():
        checks.equal("F9", final["reason"], "COMPLETED", f"{who}: final reason")
    await check_closed_normally(checks, "F9", s)
    checks.no_errors("F9", s.schema_violations(), "every message matches api.yaml")

    # F10-B: results saved and the game is gone
    await check_results_saved(checks, "F10-B", s, finals["host"])

    # EH1 (full): maxPlayers 2 with 2 players, a third gets GAME_FULL
    full = await game_factory(max_players=2, players=("p1", "p2"))
    req_id, reply = await full.try_join("p3")
    check_ws_error(checks, "EH1", reply, "GAME_FULL", req_id, "join a full game")

    checks.assert_all()


# ---------------------------------------------------- Scoring and anti-cheat


def _check_question(
    checks: Checks, s: GameSession, out: QuestionOutcome, closed_by: str, what: str
) -> None:
    """F8 checks for one closed question: oracle, ranks, top5, distribution, answered."""
    hr = out.host_results.msg
    checks.no_errors("F8", out.oracle_errors, f"{what}: points, correct, yourChoice, score")
    checks.equal("F8", hr["closedBy"], closed_by, f"{what}: closedBy")
    scores = {name: bot.score for name, bot in s.players.items()}
    ranks = competition_ranks(scores)
    for name, rec in out.records.items():
        checks.equal("F8", rec.results["rank"], ranks[name], f"{what}: {name} rank")
        checks.no_errors(
            "F8", check_leaderboard(rec.results["top5"], scores, TOP5_SIZE), f"{what}: {name} top5"
        )
    checks.no_errors("F8", check_leaderboard(hr["top5"], scores, TOP5_SIZE), f"{what}: host top5")
    acked = [r for r in out.records.values() if r.ack is not None]
    dist = [0, 0, 0, 0]
    for r in acked:
        dist[r.choice] += 1
    checks.equal("F8", hr["distribution"], dist, f"{what}: distribution")
    checks.equal("F8", hr["answered"], len(acked), f"{what}: answered = bot acks")


@pytest.mark.run_scoring_anticheat
@pytest.mark.test_id("F8", "EH6", "EH2")
async def test_run_scoring_anticheat(
    game_factory: GameFactory, checks: Checks, expectations: Expectations
) -> None:
    s = await game_factory(players=("fast", "slow", "wrong", "tied"))
    fast, slow, tied = s.players["fast"], s.players["slow"], s.players["tied"]

    # Q1: everyone answers -> ALL_ANSWERED; ranks 1, 2, 2, 4 (slow and tied score the same)
    await s.open_question("start")
    out = await s.play_question(
        {"fast": AnswerScript(CORRECT, 600), "slow": AnswerScript(CORRECT, 2400),
         "wrong": AnswerScript(WRONG, 1200), "tied": AnswerScript(CORRECT, 2400)}
    )  # fmt: skip
    _check_question(checks, s, out, "ALL_ANSWERED", "Q1")
    ranks = {n: r.results["rank"] for n, r in out.records.items()}
    checks.equal("F8", ranks, {"fast": 1, "slow": 2, "tied": 2, "wrong": 4}, "Q1 ranks")

    # Q2: "wrong" skips -> TIMER. "fast" answers too fast (anti-cheat). "slow" answers
    # twice (ALREADY_ANSWERED). "tied" first claims an impossible responseMs
    # (INVALID_RESPONSE_TIME), then answers normally.
    await s.open_question("next")
    q = s.q_index
    key = s.answer_key[q]
    too_fast = expectations.min_response_ms - 50
    errors: dict[str, tuple[str, Inbound]] = {}

    async def slow_twice() -> None:
        await slow.answer(AnswerScript(CORRECT, 1000), q)
        errors["double"] = await slow.send_answer(q, key, 1100)

    async def tied_impossible_then_normal() -> None:
        await asyncio.sleep(0.3)
        elapsed = now_ms() - tied.records[q].recv_wall_ms
        errors["impossible"] = await tied.send_answer(q, key, elapsed + 2000)
        await tied.answer(AnswerScript(CORRECT, 1500), q)

    await asyncio.gather(
        fast.answer(AnswerScript(CORRECT, too_fast, send_delay_ms=600), q),
        slow_twice(),
        tied_impossible_then_normal(),
    )
    out = await s.close_question()
    _check_question(checks, s, out, "TIMER", "Q2")

    req_id, reply = errors["double"]
    check_ws_error(checks, "EH2", reply.msg, "ALREADY_ANSWERED", req_id, "second answer")
    req_id, reply = errors["impossible"]
    check_ws_error(
        checks, "EH2", reply.msg, "INVALID_RESPONSE_TIME", req_id, "responseMs > elapsed + 500"
    )

    cheat = out.records["fast"]
    if expectations.anti_cheat_mode == "zero_points":
        checks.that("EH6", cheat.ack is not None, f"too-fast answer acknowledged ({cheat.error})")
        checks.equal("EH6", cheat.results["points"], 0, "too-fast correct answer scores 0")
    else:
        check_ws_error(checks, "EH6", cheat.error or {}, "INVALID_RESPONSE_TIME", cheat.req_id,
                       "too-fast answer rejected")  # fmt: skip
        checks.equal("EH6", cheat.results["points"], 0, "rejected answer scores 0")
    checks.that("EH6", fast.connected, "the cheater stays connected")

    # Q3: everyone answers normally -> ALL_ANSWERED; the cheater scores normally again
    await s.open_question("next")
    out = await s.play_question({u: AnswerScript(CORRECT, 700) for u in s.players})
    _check_question(checks, s, out, "ALL_ANSWERED", "Q3")
    checks.no_errors("EH6", out.records["fast"].oracle_errors, "cheater's next normal answer")

    finals = await s.finish()
    scores = {n: b.score for n, b in s.players.items()}
    checks.no_errors(
        "F8", check_leaderboard(finals["host"]["leaderboard"], scores, FINAL_LEADERBOARD_MAX),
        "final leaderboard",
    )  # fmt: skip
    for name in s.players:
        checks.equal("F8", finals[name].get("yourScore"), scores[name], f"{name}: final yourScore")
    checks.no_errors("F8", s.schema_violations(), "every message matches api.yaml")
    checks.assert_all()


# ---------------------------------------------------------------- Rejoin


@pytest.mark.run_rejoin
@pytest.mark.test_id("F11", "FL5", "T3")
async def test_run_rejoin(game_factory: GameFactory, checks: Checks, record_property) -> None:
    # T3, host view: a player stops answering pings in the lobby; the host's
    # connectedCount drops, then the player rejoins.
    lobby = await game_factory(players=("dan", "eve"))
    dan = lobby.players["dan"]
    host = lobby.host.sock
    suppress_pongs(dan.sock)
    silent_at = time.monotonic()
    try:
        await host.expect("lobby", DROP_WINDOW_S[1], where=lambda msg: msg["connectedCount"] == 1)
        dropped_after = round(time.monotonic() - silent_at, 1)
    except TimeoutError:
        dropped_after = None
    record_property("t3_host_view_drop_after_s", dropped_after)
    await check_drop(checks, "T3", dropped_after, dan.sock)  # as the host's lobby shows it
    snap = (await dan.rejoin()).msg
    checks.equal("T3", (snap["phase"], snap["username"]), ("LOBBY", "dan"), "snapshot after rejoin")
    await check_arrives(
        checks, "T3", host, "lobby", 3, lambda msg: msg["connectedCount"] == 2,
        "connectedCount back to 2",
    )  # fmt: skip

    # F11 and FL5: a player drops during Q2; the others answer and Q2 closes at once.
    s = await game_factory(players=("ann", "bob", "cy"))
    ann = s.players["ann"]
    await s.open_question("start")
    await s.play_question(
        {u: AnswerScript(CORRECT, 600 + 300 * i) for i, u in enumerate(s.players)}
    )
    hq = await s.open_question("next")
    abrupt_close(ann.sock)
    await ann.sock.expect_close(timeout=5)
    out = await s.play_question(
        {"bob": AnswerScript(CORRECT, 800), "cy": AnswerScript(CORRECT, 1000)}
    )
    hr = out.host_results
    checks.equal("FL5", hr.msg["closedBy"], "ALL_ANSWERED", "closedBy with one player gone")
    open_s = hr.recv_mono - hq.recv_mono
    limit_s = hq.msg["timeLimitMs"] / 1000
    checks.that("FL5", open_s < limit_s, f"question open {open_s:.1f} s, time limit {limit_s:g} s")

    snap = (await ann.rejoin()).msg
    scores = {n: b.score for n, b in s.players.items()}
    want = {"phase": "RESULTS", "qIndex": s.q_index, "score": ann.score, "answeredCurrent": False,
            "rank": competition_ranks(scores)["ann"]}  # fmt: skip
    got = {k: snap.get(k) for k in want}
    checks.equal("F11", got, want, "snapshot after rejoin")

    await s.open_question("next")
    out = await s.play_question({u: AnswerScript(CORRECT, 900) for u in s.players})
    checks.that("F11", "ann" in out.records, "rejoined player gets the next question's results")
    checks.no_errors("F11", out.oracle_errors, "scores after rejoin")
    finals = await s.finish()
    checks.equal("F11", finals["ann"].get("yourScore"), ann.score, "rejoined player's final score")
    violations = s.schema_violations() + lobby.schema_violations()
    checks.no_errors("F11", violations, "every message matches api.yaml")
    checks.assert_all()
