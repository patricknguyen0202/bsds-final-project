"""F9 Next and final, and F10-B Persistence. Both look at one game played start to finish."""
import asyncio
import time

import pytest

from harness import Game
from clock import now

PLAYERS = ["flow_a", "flow_b", "flow_c"]


def flow_answer(name, q, key):
    """(choice, responseMs): flow_a is always right, flow_b only on the first question, flow_c never,
    so the final leaderboard has three different ranks to compare."""
    right = name == "flow_a" or (name == "flow_b" and q == 0)
    return (key if right else (key + 1) % 4), {"flow_a": 400, "flow_b": 250, "flow_c": 100}[name]


@pytest.fixture(scope="module")
def completed_game(stack, answer_key):
    """Play a whole game: every player answers every question, the host presses next each time.
    Returns a transcript with the messages and timings F9 and F10-B check."""
    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            claimed = await game.claim()
            await game.join_all(PLAYERS)
            host_q = await game.start()
            questions_seen = []
            for q in range(claimed["question_count"]):
                arrivals = {n: await game.players[n].expect("question") for n in PLAYERS}
                questions_seen.append({"q": q, "host_question": host_q, "players": arrivals})
                for n in PLAYERS:
                    choice, response_ms = flow_answer(n, q, answer_key["correct"][q])
                    wait = response_ms / 1000 - (now() - arrivals[n]["_mono"])
                    if wait > 0:  # responseMs may not exceed the time that really passed
                        await asyncio.sleep(wait)
                    await game.answer(n, q, choice, response_ms)
                host_results = await game.host.expect("host_results", timeout=30)
                questions_seen[-1]["host_results"] = host_results
                next_sent = now()
                await game.host.send({"type": "next"})
                questions_seen[-1]["next_sent"] = next_sent
                if q + 1 < claimed["question_count"]:
                    host_q = await game.host.expect("host_question")
            final_host = await game.host.expect("final")
            game.final, game.finished = final_host, True
            final_players = {n: await game.players[n].expect("final") for n in PLAYERS}
            close_codes = {"host": await game.host.expect_close()}
            for n in PLAYERS:
                close_codes[n] = await game.players[n].expect_close()
            return {"pin": game.pin, "claimed": claimed, "questions": questions_seen,
                    "final_host": final_host, "final_players": final_players,
                    "close_codes": close_codes, "finished_at": now()}
    return asyncio.run(scenario())


@pytest.mark.feature("F9", "Next and final")
def test_F9_next_and_final(completed_game, rec):
    g = completed_game
    count = g["claimed"]["question_count"]
    assert len(g["questions"]) == count

    for q, seen in enumerate(g["questions"]):
        assert seen["host_question"]["q_index"] == q
        assert all(m["q_index"] == q for m in seen["players"].values())
        if q > 0:  # question q was opened by the `next` sent after question q-1
            sent = g["questions"][q - 1]["next_sent"]
            rec.metric("next_to_host_question_ms", (seen["host_question"]["_mono"] - sent) * 1000, "ms", q=q)
            for name, m in seen["players"].items():
                rec.metric("next_to_question_ms", (m["_mono"] - sent) * 1000, "ms", q=q, player=name)
        assert seen["host_results"]["is_last_question"] is (q == count - 1)

    last_next = g["questions"][-1]["next_sent"]
    rec.metric("next_to_final_ms", (g["final_host"]["_mono"] - last_next) * 1000, "ms")
    assert g["final_host"]["reason"] == "COMPLETED"
    assert g["final_host"]["player_count"] == len(PLAYERS)
    for name, final in g["final_players"].items():
        assert final["reason"] == "COMPLETED", f"{name}: {final['reason']}"
        assert final["your_rank"] >= 1 and final["your_score"] >= 0
        assert final["podium"] == g["final_host"]["podium"]
    rec.value("close_codes", g["close_codes"])
    assert set(g["close_codes"].values()) == {1000}, f"close codes {g['close_codes']}"


@pytest.mark.feature("F10-B", "Persistence")
def test_F10B_persistence(completed_game, stack, rec):
    g = completed_game
    pin = g["pin"]
    started = now()
    while True:
        resp, ms = stack.directory.get_results(pin, limit=10)
        if resp.status_code == 200 or now() - started > 20:
            break
        time.sleep(0.5)
    rec.metric("results_available_after_final_ms", (now() - g["finished_at"]) * 1000, "ms")
    rec.metric("results_request_ms", ms, "ms")
    assert resp.status_code == 200, f"GET /games/{pin}/results -> {resp.status_code} {resp.text}"
    body = resp.json()

    sent = [{"rank": e["rank"], "username": e["username"], "score": e["score"]}
            for e in g["final_host"]["leaderboard"]]
    saved = [{"rank": e["rank"], "username": e["username"], "score": e["score"]} for e in body["leaderboard"]]
    rec.value("final_vs_saved", {"final": sent, "saved": saved})
    assert saved == sent, f"saved leaderboard {saved} != final {sent}"
    assert body["pin"] == pin and body["playerCount"] == len(PLAYERS)
    assert body["quizId"] == stack.quiz_id and body["endedAt"]
    for name, final in g["final_players"].items():
        mine = next(e for e in saved if e["username"] == name)
        assert (mine["rank"], mine["score"]) == (final["your_rank"], final["your_score"])

    resp, ms = stack.directory.get_game(pin)
    rec.metric("lookup_ended_ms", ms, "ms")
    assert resp.status_code == 410, f"GET /games/{pin} -> {resp.status_code} {resp.text}"
    assert resp.json()["status"] == "ENDED"
