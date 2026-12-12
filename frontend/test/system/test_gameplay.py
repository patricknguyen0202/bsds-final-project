"""Gameplay over the game socket: F4 lobby, F5 join, F6-B start, F7 answer, F8 scoring,
F11 rejoin and F12 host end."""
import asyncio
import statistics
import time

import pytest

from harness import Game, WsClient, competition_ranks, leaderboard, points_for
from clock import now


def run(coro):
    return asyncio.run(coro)


def elapsed_ms(since_mono):
    return int((now() - since_mono) * 1000)


# ─────────────────────────────── F4 ───────────────────────────────

@pytest.mark.feature("F4", "Host claim and lobby")
def test_F4_host_claim_and_lobby(stack, rec):
    watch_sec = 8.0

    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            game.host = await WsClient.connect(game.ws_url, "host")
            sent = now()
            await game.host.send({"type": "host_claim", "pin": game.pin, "host_token": game.host_token})
            first = await asyncio.wait_for(game.host.queue.get(), 10)
            assert first["type"] == "claimed", f"first message was {first['type']}, not claimed"
            assert first["pin"] == game.pin and first["phase"] == "LOBBY"
            assert first["player_count"] == 0 and first["q_index"] is None
            rec.metric("claim_latency_ms", (first["_mono"] - sent) * 1000, "ms")

            t0 = now()
            events = []  # (time, label, expected player_count, expected connected_count)

            async def actions():
                for i, name in enumerate(["lobby_a", "lobby_b", "lobby_c"], start=1):
                    await asyncio.sleep(1.2)
                    await game.join(name)
                    events.append((now(), f"{name} joins", i, i))
                await asyncio.sleep(1.2)
                await game.players["lobby_c"].close()
                events.append((now(), "lobby_c disconnects", 3, 2))

            async def collect():
                lobbies = []
                while (left := t0 + watch_sec - now()) > 0:
                    try:
                        lobbies.append(await game.host.expect("lobby", timeout=left + 0.01))
                    except AssertionError:
                        break
                return lobbies

            _, lobbies = await asyncio.gather(actions(), collect())
            return lobbies, events, t0

    lobbies, events, t0 = run(scenario())
    rec.series("lobby_messages", [
        {"t": m["_mono"] - t0, "player_count": m["player_count"],
         "connected_count": m["connected_count"]} for m in lobbies])
    rec.series("lobby_events", [{"t": t - t0, "label": label} for t, label, _, _ in events])

    assert len(lobbies) >= 5, f"only {len(lobbies)} lobby messages in {watch_sec} s"
    gaps = [b["_mono"] - a["_mono"] for a, b in zip(lobbies, lobbies[1:])]
    for gap in gaps:
        rec.metric("lobby_interval_sec", gap, "s")
    assert 0.8 <= statistics.median(gaps) <= 1.2, f"median lobby interval {statistics.median(gaps):.2f} s"
    assert all(m["max_players"] == 10 for m in lobbies)
    counts = [m["player_count"] for m in lobbies]
    assert counts == sorted(counts), f"playerCount went down: {counts}"

    # Each change shows up in a lobby message soon after it happens.
    for t, label, players, connected in events:
        match = next((m for m in lobbies if m["_mono"] >= t and m["player_count"] == players
                      and m["connected_count"] == connected), None)
        assert match is not None, f"no lobby with {players}/{connected} after '{label}'"
        rec.metric("lobby_reflect_ms", (match["_mono"] - t) * 1000, "ms", event=label)
        assert match["_mono"] - t <= 2.5, f"'{label}' took {match['_mono'] - t:.1f} s to show"
    assert (lobbies[-1]["player_count"], lobbies[-1]["connected_count"]) == (3, 2)


# ─────────────────────────────── F5 ───────────────────────────────

@pytest.mark.feature("F5", "Join")
def test_F5_join(stack, rec):
    names = [f"joiner_{i}" for i in range(1, 6)]

    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            await game.claim()
            for i, name in enumerate(names, start=1):
                started = now()
                joined = await game.join(name)
                join_ms = (now() - started) * 1000
                assert joined["pin"] == game.pin and joined["username"] == name
                assert isinstance(joined["token"], str) and len(joined["token"]) >= 16
                assert joined["player_id"]
                deadline = now() + 3
                while True:
                    lobby = await game.host.expect("lobby", timeout=max(0.1, deadline - now()))
                    if lobby["player_count"] == i:
                        break
                    assert lobby["player_count"] < i, f"lobby jumped to {lobby['player_count']}"
                rec.metric("join_latency_ms", join_ms, "ms", player=name)
                rec.metric("lobby_count_latency_ms", (lobby["_mono"] - started) * 1000 - join_ms, "ms",
                           player=name)
            assert len(set(game.tokens.values())) == len(names), "two players got the same token"

    run(scenario())


# ─────────────────────────────── F6-B ───────────────────────────────

@pytest.mark.feature("F6-B", "Start")
def test_F6B_start(stack, rec):
    names = [f"starter_{i:02d}" for i in range(1, 11)]

    async def scenario():
        async with await Game.create(stack, max_players=20) as game:
            claimed = await game.claim()
            await game.join_all(names)
            sent, sent_wall_ms = now(), now() * 1000
            await game.host.send({"type": "start"})
            host_q = await game.host.expect("host_question")
            questions = await asyncio.gather(*(game.players[n].expect("question") for n in names))
            return claimed, sent, sent_wall_ms, host_q, questions

    claimed, sent, sent_wall_ms, host_q, questions = run(scenario())
    assert host_q["q_index"] == 0 and isinstance(host_q["text"], str) and host_q["text"]
    assert len(host_q["options"]) == 4 and host_q["time_limit_ms"] > 0
    assert host_q["question_count"] == claimed["question_count"]
    rec.metric("start_to_host_question_ms", (host_q["_mono"] - sent) * 1000, "ms")

    sent_at = {q["sent_at"] for q in questions}
    assert len(sent_at) == 1, "players got different sentAt values for one broadcast"
    for name, q in zip(names, questions):
        assert q["q_index"] == 0 and q["time_limit_ms"] == host_q["time_limit_ms"]
        assert isinstance(q["sent_at"], int)
        assert abs(q["sent_at"] - q["_wall_ms"]) < 60_000, "sentAt is not a current epoch-ms time"
        rec.metric("start_to_question_ms", (q["_mono"] - sent) * 1000, "ms", player=name)
        # receive - sentAt compares two machines' clocks, so it is not a latency. The server stamped
        # sentAt roughly halfway between our start and the question's arrival; our times are real
        # time (NTP-corrected, clock.py), so this estimates how far the server's clock is off real
        # time. On AWS it should be close to 0; on the local stack it shows the local wall clock's error.
        midpoint = sent_wall_ms + (q["_wall_ms"] - sent_wall_ms) / 2
        rec.metric("server_clock_ahead_ms", q["sent_at"] - midpoint, "ms", player=name)
    spread = (max(q["_mono"] for q in questions) - min(q["_mono"] for q in questions)) * 1000
    rec.metric("broadcast_spread_ms", spread, "ms", players=len(names))


# ─────────────────────────────── F7 ───────────────────────────────

@pytest.mark.feature("F7", "Answer")
def test_F7_answer(stack, rec):
    names = [f"answerer_{i}" for i in range(1, 6)]

    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            await game.claim()
            await game.join_all(names)
            await game.start()
            questions = {n: await game.players[n].expect("question") for n in names}
            t0 = now()
            for name in names:
                await asyncio.sleep(0.8)  # more than the server's 500 ms progress interval
                req_id, ack, ack_ms = await game.answer(name, 0, 0, elapsed_ms(questions[name]["_mono"]))
                assert ack["req_id"] == req_id, f"{name}: ack reqId {ack['req_id']!r} != {req_id!r}"
                assert ack["q_index"] == 0
                rec.metric("answer_ack_ms", ack_ms, "ms", player=name)
            results = await game.host.expect("host_results", timeout=10)
            progress = [m for m in game.host.log if m["type"] == "progress" and m["q_index"] == 0]
            return results, progress, t0

    results, progress, t0 = run(scenario())
    rec.series("progress", [{"t": m["_mono"] - t0, "answered": m["answered"],
                             "connected": m["connected"]} for m in progress])
    answered = [m["answered"] for m in progress]
    assert answered, "the host got no progress messages"
    assert answered == sorted(set(answered)), f"progress.answered did not go up: {answered}"
    assert answered[-1] >= len(names) - 1, f"last progress.answered {answered[-1]} of {len(names)}"
    assert all(m["connected"] == len(names) for m in progress)
    assert results["answered"] == len(names) and results["closed_by"] == "ALL_ANSWERED"


# ─────────────────────────────── F8 ───────────────────────────────

# Per question: player -> (answers correctly?, responseMs), or None for no answer.
# Q1 makes the ranks 1, 2, 2, 4. Q2 leaves one player silent, so the timer closes it.
# Two answers land exactly on .5 points, to check that halves round up like the server's Go
# math.Round: Q1's 1500 ms with 20 s questions (AWS: 962.5 -> 963) and Q3's 1515 ms with 5 s
# questions (local stack: 848.5 -> 849).
F8_PLAN = [
    {"p1_fast": (True, 600), "p2_tie": (True, 1500), "p3_tie": (True, 1500), "p4_slow": (False, 300)},
    {"p1_fast": (True, 0), "p2_tie": (False, 400), "p3_tie": (True, 2500), "p4_slow": None},
    {"p1_fast": (False, 1000), "p2_tie": (True, 1515), "p3_tie": (True, 1515), "p4_slow": (True, 3000)},
]


@pytest.mark.feature("F8", "Question close and scoring")
def test_F8_question_close_and_scoring(stack, rec, answer_key):
    n_questions = min(len(F8_PLAN), answer_key["question_count"])
    if n_questions < 2:
        pytest.skip("the quiz needs at least 2 questions to see both closedBy values")
    names = list(F8_PLAN[0])
    scores = {n: 0 for n in names}
    checks, closings = [], []

    async def play_answer(game, name, q, question, plan, key):
        if plan is None:
            return None
        correct, response_ms = plan
        response_ms = min(response_ms, int(question["time_limit_ms"] * 0.6))
        choice = key if correct else (key + 1) % 4
        wait = response_ms / 1000 - (now() - question["_mono"])
        if wait > 0:  # the server rejects a responseMs longer than the real elapsed time
            await asyncio.sleep(wait)
        await game.answer(name, q, choice, response_ms)
        return choice, response_ms

    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            await game.claim()
            await game.join_all(names)
            host_q = await game.start()
            for q in range(n_questions):
                key = answer_key["correct"][q]
                questions = {n: await game.players[n].expect("question") for n in names}
                limit = questions[names[0]]["time_limit_ms"]
                answers = await asyncio.gather(*(
                    play_answer(game, n, q, questions[n], F8_PLAN[q][n], key) for n in names))
                answers = dict(zip(names, answers))
                host_results = await game.host.expect("host_results", timeout=limit / 1000 + 10)
                player_results = {n: await game.players[n].expect("results") for n in names}

                expected_points = {}
                for n in names:
                    a = answers[n]
                    expected_points[n] = points_for(a[1], limit) if a and a[0] == key else 0
                    scores[n] += expected_points[n]
                ranks = competition_ranks(scores)
                board = leaderboard(scores)

                for n in names:
                    r, a = player_results[n], answers[n]
                    checks.append({"q": q, "player": n, "expected": expected_points[n],
                                   "actual": r["points"], "response_ms": a[1] if a else None,
                                   "correct": bool(a and a[0] == key), "rank": r["rank"]})
                    assert r["correct_index"] == key, f"Q{q + 1}: correctIndex {r['correct_index']} != {key}"
                    assert r["your_choice"] == (a[0] if a else None)
                    assert r["correct"] is bool(a and a[0] == key)
                    assert r["points"] == expected_points[n], \
                        f"Q{q + 1} {n}: points {r['points']}, expected {expected_points[n]}"
                    assert r["score"] == scores[n], f"Q{q + 1} {n}: score {r['score']} != {scores[n]}"
                    assert r["rank"] == ranks[n], f"Q{q + 1} {n}: rank {r['rank']} != {ranks[n]}"
                    assert r["player_count"] == len(names)
                    assert [dict(e) for e in r["top5"]] == board[:5], f"Q{q + 1}: top5 {r['top5']}"

                distribution = [0, 0, 0, 0]
                for a in answers.values():
                    if a:
                        distribution[a[0]] += 1
                expected_closed = "TIMER" if any(a is None for a in answers.values()) else "ALL_ANSWERED"
                assert host_results["distribution"] == distribution
                assert host_results["answered"] == sum(1 for a in answers.values() if a)
                assert host_results["closed_by"] == expected_closed
                assert host_results["correct_index"] == key
                assert [dict(e) for e in host_results["top5"]] == board[:5]
                closings.append({"q": q, "closed_by": host_results["closed_by"], "time_limit_ms": limit,
                                 "close_after_ms": (host_results["_mono"] - host_q["_mono"]) * 1000})
                if q == 0:
                    assert sorted(ranks.values()) == [1, 2, 2, 4], f"Q1 ranks {ranks}"

                await game.host.send({"type": "next"})
                if q + 1 < answer_key["question_count"]:
                    host_q = await game.host.expect("host_question")
            if n_questions == answer_key["question_count"]:
                game.final = await game.host.expect("final")
                game.finished = True
                assert game.final["reason"] == "COMPLETED"
                assert [dict(e) for e in game.final["leaderboard"]] == leaderboard(scores)[:10]

    run(scenario())
    rec.value("points_checks", checks)
    rec.value("closings", closings)
    for c in closings:
        rec.metric("close_after_ms", c["close_after_ms"], "ms", closed_by=c["closed_by"], q=c["q"])
    assert {c["closed_by"] for c in closings} == {"TIMER", "ALL_ANSWERED"}


# ─────────────────────────────── F11 ───────────────────────────────

@pytest.mark.feature("F11", "Rejoin")
def test_F11_rejoin(stack, rec):
    async def timed_rejoin(game, name, case):
        started = now()
        snapshot, client, old = await game.rejoin(name)
        rec.metric("rejoin_latency_ms", (now() - started) * 1000, "ms", case=case)
        return snapshot, old

    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            await game.claim()
            await game.join_all(["ra", "rb", "rc"])
            await game.start()
            questions = {n: await game.players[n].expect("question") for n in ["ra", "rb", "rc"]}
            limit = questions["ra"]["time_limit_ms"]

            await game.answer("ra", 0, 0, elapsed_ms(questions["ra"]["_mono"]))

            # rb drops before answering, then rejoins while the question is open.
            await game.players["rb"].close()
            await asyncio.sleep(0.3)
            snap, _ = await timed_rejoin(game, "rb", "mid-question, not answered")
            assert snap["pin"] == game.pin and snap["username"] == "rb"
            assert snap["phase"] == "QUESTION" and snap["q_index"] == 0
            assert snap["answered_current"] is False
            assert 0 < snap["time_left_ms"] <= limit
            assert snap["score"] == 0 and snap["rank"] is None
            assert snap["question_count"] >= 1
            await game.answer("rb", 0, 1, elapsed_ms(questions["rb"]["_mono"]))

            # ra opens a second socket while the first is still open: the old one is superseded.
            snap, old = await timed_rejoin(game, "ra", "mid-question, answered")
            assert await old.expect_close() == 4009
            assert snap["phase"] == "QUESTION" and snap["answered_current"] is True

            await game.answer("rc", 0, 2, elapsed_ms(questions["rc"]["_mono"]))
            await game.host.expect("host_results", timeout=10)
            results_c = await game.players["rc"].expect("results")

            # rc rejoins during RESULTS: the snapshot carries the score and rank just sent.
            snap, old = await timed_rejoin(game, "rc", "results phase")
            assert snap["phase"] == "RESULTS" and snap["q_index"] == 0
            assert snap["score"] == results_c["score"] and snap["rank"] == results_c["rank"]
            assert snap["time_left_ms"] is None

            # A wrong token is refused with close 4001.
            bad = await WsClient.connect(game.ws_url, "bad_token")
            await bad.send({"type": "rejoin", "pin": game.pin, "token": "not-a-real-token"})
            error = await bad.expect("error", allow_errors=True)
            assert error["code"] == "INVALID_TOKEN"
            assert await bad.expect_close() == 4001

    run(scenario())


# ─────────────────────────────── F12 ───────────────────────────────

@pytest.mark.feature("F12", "Host end")
def test_F12_host_end(stack, rec):
    names = ["ender_1", "ender_2"]

    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            await game.claim()
            await game.join_all(names)
            await game.start()
            questions = {n: await game.players[n].expect("question") for n in names}
            for i, n in enumerate(names):
                await game.answer(n, 0, i, elapsed_ms(questions[n]["_mono"]))
            await game.host.expect("host_results", timeout=10)
            sent = now()
            final = await game.end()
            finals = {n: await game.players[n].expect("final") for n in names}
            codes = [await c.expect_close() for c in [game.host, *game.players.values()]]
            return game.pin, final, finals, codes, sent

    pin, final, finals, codes, sent = run(scenario())
    assert final["reason"] == "HOST_ENDED"
    assert all(f["reason"] == "HOST_ENDED" for f in finals.values())
    assert codes == [1000] * len(codes), f"close codes {codes}"
    rec.metric("end_to_final_ms", (final["_mono"] - sent) * 1000, "ms")

    started = now()
    while True:
        resp, _ = stack.directory.get_results(pin)
        if resp.status_code == 200 or now() - started > 20:
            break
        time.sleep(0.5)
    rec.metric("results_saved_after_ms", (now() - sent) * 1000, "ms")
    assert resp.status_code == 200, f"GET /games/{pin}/results -> {resp.status_code} {resp.text}"
    body = resp.json()
    saved = [{"rank": e["rank"], "username": e["username"], "score": e["score"]} for e in body["leaderboard"]]
    sent_board = [{"rank": e["rank"], "username": e["username"], "score": e["score"]} for e in final["leaderboard"]]
    rec.value("final_vs_saved", {"final": sent_board, "saved": saved})
    assert saved == sent_board and body["playerCount"] == len(names)
    resp, _ = stack.directory.get_game(pin)
    assert resp.status_code == 410 and resp.json()["status"] == "ENDED"
