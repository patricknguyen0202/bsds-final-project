"""F15 Client interop: the real frontend client (GameSessions + BackendRouter) plays a full
game with 1 host and 5 bots against the stack, exactly as `simulate.py` does."""
import asyncio

import pytest

from BackendRouter import BackendRouter
from GameSessions import run_simulation
from clock import now

BOTS = 5


@pytest.mark.feature("F15", "Client interop")
def test_F15_client_interop(stack, rec):
    backend = BackendRouter(stack.locality, base_url=stack.base_url)
    events = []

    def on_event(who, message):
        events.append({"t": now(), "who": who, "type": message["type"]})

    started = now()
    outcome = asyncio.run(run_simulation(backend, stack.quiz_id, BOTS, max_players=20,
                                         lobby_wait_sec=1.0, results_pause_sec=0.5, on_event=on_event))
    duration = now() - started
    rec.metric("game_duration_sec", duration, "s", players=BOTS)

    # Record every player's outcome first, so a failure shows which bot went wrong and why.
    players = {name: ({"error": repr(r)} if isinstance(r, BaseException) else
                      {"reason": r["reason"], "rank": r["your_rank"], "score": r["your_score"],
                       "player_count": r["player_count"]})
               for name, r in outcome["players"].items()}
    rec.value("player_outcomes", players)
    failed = {n: p["error"] for n, p in players.items() if "error" in p}
    assert not failed, f"players that did not finish: {failed}"

    host = outcome["host"]
    assert not isinstance(host, BaseException), f"host failed: {host!r}"
    assert host["reason"] == "COMPLETED", f"host final reason {host['reason']}"
    assert host["player_count"] == BOTS, f"host saw {host['player_count']} of {BOTS} players"

    finals = []
    for name, p in players.items():
        assert p["reason"] == "COMPLETED" and p["player_count"] == BOTS, f"{name}: {p}"
        finals.append({"player": name, "rank": p["rank"], "score": p["score"]})
    rec.value("player_finals", sorted(finals, key=lambda f: f["rank"]))
    rec.value("message_counts", {t: sum(1 for e in events if e["type"] == t)
                                 for t in sorted({e["type"] for e in events})})
    errors = [e for e in events if e["type"] == "error"]
    assert not errors, f"the clients saw server errors: {errors}"
