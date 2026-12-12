"""Error handling over the game socket: EH1 join errors and EH2 answer errors.

Each refused message must get an `error` with the right status and code, echo the message's
reqId and type, and change nothing in the game. A refused join also closes the socket with 1000;
a refused answer leaves it open.
"""
import asyncio

import pytest

from harness import Game, WsClient
from clock import now

# The server's RESPONSE_SLACK_MS default: with STRICT_TIMING on (the default), an answer is refused
# when responseMs > elapsed + this, where elapsed is the server's time since the question opened.
RESPONSE_SLACK_MS = 500


def run(coro):
    return asyncio.run(coro)


async def expect_error(client, code, status, request_type, req_id, sent):
    """Wait for the reply to the message just sent and check it is the right `error`.
    Returns the send → error latency in ms."""
    replies = {"error", "joined", "answer_ack", "__closed__"}  # skips lobby, progress, question
    deadline = now() + 5
    while True:
        remaining = deadline - now()
        assert remaining > 0, f"{client.name}: no reply to {request_type} within 5 s, expected {code}"
        try:
            err = await asyncio.wait_for(client.queue.get(), remaining)
        except asyncio.TimeoutError:
            continue
        if err.get("type") in replies:
            break
    if err["type"] == "__closed__":
        await client.queue.put(err)  # keep it for expect_close
    assert err["type"] == "error", (
        f"{client.name}: got {err['type']} instead of error {code}: the server did not refuse it"
        + (" (is STRICT_TIMING off?)" if code == "INVALID_RESPONSE_TIME" else ""))
    assert err["code"] == code, f"{client.name}: got {err['code']} ({err.get('message')}), expected {code}"
    assert err["status"] == status, f"{client.name}: {code} has status {err['status']}, expected {status}"
    assert err.get("req_id") == req_id, f"{client.name}: error reqId {err.get('req_id')!r} != {req_id!r}"
    assert err.get("request_type") == request_type, f"{client.name}: requestType {err.get('request_type')!r}"
    assert isinstance(err.get("message"), str) and err["message"]
    return (err["_mono"] - sent) * 1000


# ─────────────────────────────── EH1 ───────────────────────────────

# 20 characters, the longest allowed, using every allowed punctuation mark.
LONGEST_NAME = "Max_Len.Name-20 char"
assert len(LONGEST_NAME) == 20


@pytest.mark.feature("EH1", "Join errors")
def test_EH1_join_errors(stack, rec):
    """maxPlayers 3. Refused joins must not take a slot, and the server checks in the spec's order:
    phase, then username pattern, then username taken, then full."""
    cases = []  # every refused join: {case, code, ms, close}

    async def refused_join(game, case, username, code, status):
        client = await WsClient.connect(game.ws_url, f"refused:{case}")
        try:
            req_id, sent = await client.send({"type": "join", "pin": game.pin, "username": username},
                                             with_req_id=True)
            ms = await expect_error(client, code, status, "join", req_id, sent)
            close = await client.expect_close(timeout=5)
            assert close == 1000, f"{case}: socket closed with {close}, expected 1000"
        finally:
            await client.close()
        cases.append({"case": case, "username": username, "code": code, "ms": ms, "close": close,
                      "done": now()})
        rec.metric("reject_ms", ms, "ms", case=case, code=code)

    async def scenario():
        async with await Game.create(stack, max_players=3) as game:
            await game.claim()
            await game.join("alice")
            await game.join("bob")

            # USERNAME_TAKEN, case-insensitive (409, close 1000).
            await refused_join(game, "same name", "alice", "USERNAME_TAKEN", 409)
            await refused_join(game, "upper case", "ALICE", "USERNAME_TAKEN", 409)
            await refused_join(game, "mixed case", "Bob", "USERNAME_TAKEN", 409)

            # INVALID_USERNAME: must match ^[A-Za-z0-9_ .-]{1,20}$ (400, close 1000).
            await refused_join(game, "empty", "", "INVALID_USERNAME", 400)
            await refused_join(game, "21 chars", "a" * 21, "INVALID_USERNAME", 400)
            await refused_join(game, "symbol !", "bad!name", "INVALID_USERNAME", 400)
            await refused_join(game, "non-ASCII", "名字", "INVALID_USERNAME", 400)

            # The longest allowed name joins: the third and last slot. None of the refused
            # sockets above took a slot.
            joined = await game.join(LONGEST_NAME)
            assert joined["username"] == LONGEST_NAME

            # GAME_FULL at maxPlayers (409, close 1000).
            await refused_join(game, "full", "carol", "GAME_FULL", 409)
            # Order: the username checks come before the full check.
            await refused_join(game, "full + taken", "ALICE", "USERNAME_TAKEN", 409)
            await refused_join(game, "full + invalid", "bad!name", "INVALID_USERNAME", 400)

            # The host's lobby shows 3 players, all connected: no refused join counted.
            last_refusal, deadline = cases[-1]["done"], now() + 3
            while True:
                lobby = await game.host.expect("lobby", timeout=max(0.1, deadline - now()))
                if lobby["_mono"] > last_refusal:
                    break
            lobbies = [m for m in game.host.log if m["type"] == "lobby"]
            assert max(m["player_count"] for m in lobbies) <= 3, "a refused join was counted"
            assert (lobby["player_count"], lobby["connected_count"], lobby["max_players"]) == (3, 3, 3)

            # JOINING_CLOSED after start (409, close 1000). The phase check comes first, so a taken
            # or invalid name also gets JOINING_CLOSED.
            await game.start()
            await refused_join(game, "after start", "dave", "JOINING_CLOSED", 409)
            await refused_join(game, "started + taken", "alice", "JOINING_CLOSED", 409)
            await refused_join(game, "started + invalid", "bad!name", "JOINING_CLOSED", 409)

            # The three real players were not disturbed: each gets question 0 on its open socket.
            for name in ["alice", "bob", LONGEST_NAME]:
                q = await game.players[name].expect("question")
                assert q["q_index"] == 0
                assert not game.players[name].closed

    run(scenario())
    rec.value("cases", [{k: v for k, v in c.items() if k != "done"} for c in cases])
    codes = {c["code"] for c in cases}
    assert codes == {"USERNAME_TAKEN", "INVALID_USERNAME", "GAME_FULL", "JOINING_CLOSED"}


# ─────────────────────────────── EH2 ───────────────────────────────

@pytest.mark.feature("EH2", "Answer errors")
def test_EH2_answer_errors(stack, rec):
    """Three players on question 0. Refused answers must keep the socket open and must not count
    as an answer: the player can still answer afterwards, and the question closes ALL_ANSWERED
    with exactly 3 answers. Needs STRICT_TIMING on (the server default)."""
    cases = []  # every refused answer: {case, code, ms}

    async def refused_answer(game, name, case, code, status, q_index, choice, response_ms):
        client = game.players[name]
        req_id, sent = await client.send(
            {"type": "answer", "q_index": q_index, "choice": choice, "response_ms": response_ms},
            with_req_id=True)
        ms = await expect_error(client, code, status, "answer", req_id, sent)
        assert not client.closed, f"{case}: the socket closed after a refused answer"
        cases.append({"case": case, "code": code, "ms": ms, "response_ms": response_ms})
        rec.metric("reject_ms", ms, "ms", case=case, code=code)

    async def scenario():
        names = ["ann", "ben", "cat"]
        async with await Game.create(stack, max_players=5) as game:
            await game.claim()
            await game.join_all(names)
            host_q = await game.start()
            questions = {n: await game.players[n].expect("question") for n in names}
            limit = host_q["time_limit_ms"]
            assert limit >= 4000, f"questions of {limit} ms are too short for this test"

            def elapsed(name):
                """ms since this player received the question. The server opened it a little
                earlier, so its own elapsed time is always at least this."""
                return int((now() - questions[name]["_mono"]) * 1000)

            # WRONG_QUESTION: only question 0 is open (409).
            await refused_answer(game, "ann", "qIndex 1 (next)", "WRONG_QUESTION", 409, 1, 0, 100)
            await refused_answer(game, "ann", "qIndex 5", "WRONG_QUESTION", 409, 5, 0, 100)

            # INVALID_RESPONSE_TIME (422): claiming more time than the question has been open.
            await asyncio.sleep(0.5)
            await refused_answer(game, "ann", "elapsed + 1000 ms", "INVALID_RESPONSE_TIME", 422,
                                 0, 0, elapsed("ann") + RESPONSE_SLACK_MS + 1000)
            await refused_answer(game, "ann", "elapsed + 5000 ms", "INVALID_RESPONSE_TIME", 422,
                                 0, 0, elapsed("ann") + 5000)
            await refused_answer(game, "ann", "negative", "INVALID_RESPONSE_TIME", 422, 0, 0, -1)

            # None of those counted: ann can still answer. Within the 500 ms slack is accepted.
            within_slack = elapsed("ann") + RESPONSE_SLACK_MS - 100
            _, ack, _ = await game.answer("ann", 0, 2, within_slack)
            assert ack["q_index"] == 0
            rec.value("accepted_within_slack_ms", within_slack)

            # ALREADY_ANSWERED (409), even with a different choice.
            await refused_answer(game, "ann", "second answer", "ALREADY_ANSWERED", 409,
                                 0, 3, elapsed("ann"))
            await refused_answer(game, "ann", "third answer", "ALREADY_ANSWERED", 409,
                                 0, 2, elapsed("ann"))
            # Order: the qIndex check comes before the already-answered check.
            await refused_answer(game, "ann", "answered + qIndex 1", "WRONG_QUESTION", 409,
                                 1, 0, elapsed("ann"))

            # The other two answer once each, so the question closes early with exactly 3 answers.
            await game.answer("ben", 0, 1, elapsed("ben"))
            await game.answer("cat", 0, 0, elapsed("cat"))
            host_results = await game.host.expect("host_results", timeout=limit / 1000 + 5)
            ann_results = await game.players["ann"].expect("results", timeout=5)
            return host_results, ann_results

    host_results, ann_results = run(scenario())
    rec.value("cases", cases)
    assert host_results["answered"] == 3, f"host_results.answered {host_results['answered']}, expected 3"
    assert host_results["closed_by"] == "ALL_ANSWERED"
    assert sum(host_results["distribution"]) == 3
    assert ann_results["your_choice"] == 2, "a refused answer replaced ann's first answer"
    assert {c["code"] for c in cases} == {"WRONG_QUESTION", "ALREADY_ANSWERED", "INVALID_RESPONSE_TIME"}
