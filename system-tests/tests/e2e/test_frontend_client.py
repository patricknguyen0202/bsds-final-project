"""Client interop (F15): Jared's real terminal client plays a full game, 1 host and 5
bots, against the real stack.

Only this test touches ``frontend/``: it imports ``run_simulation`` (not a subprocess,
because ``simulate.py`` exits 0 even when every player fails). Scores are not checked,
since Jared's bots answer at random; scoring is covered by F8. A failure here is a
client/server interop finding for the team, not a test bug. Known open point: Jared's
fake backend uses letter-and-digit PINs, while the contract allows digits only.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import pytest

from testkit.checks import Checks
from testkit.settings import ROOT, Settings
from testkit.whitebox.dynamo import DynamoInspector
from tests.helpers import seeded_quiz

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.needs_directory,
    pytest.mark.needs_gameplay,
    pytest.mark.run_client_interop,
]

FRONTEND_SRC = ROOT.parent / "frontend" / "src"
NUM_PLAYERS = 5


@pytest.fixture
def frontend() -> Any:
    """Jared's ``GameSessions`` and ``BackendRouter`` modules; skips if they cannot load."""
    sys.path.insert(0, str(FRONTEND_SRC))
    try:
        sessions = pytest.importorskip("GameSessions", reason=f"cannot import {FRONTEND_SRC}")
        router = pytest.importorskip("BackendRouter", reason=f"cannot import {FRONTEND_SRC}")
        yield sessions, router
    finally:
        sys.path.remove(str(FRONTEND_SRC))


@pytest.mark.test_id("F15")
async def test_frontend_client_full_game(
    frontend: Any,
    settings: Settings,
    game_server: dict[str, Any],
    directory: str,
    dynamo: DynamoInspector,
    checks: Checks,
) -> None:
    sessions, router = frontend
    locality = "localhost" if settings.target == "local" else "aws"
    backend = router.BackendRouter(locality, base_url=directory)
    events: list[tuple[str, Any]] = []
    with seeded_quiz(dynamo) as (quiz_id, _):
        outcome = await sessions.run_simulation(
            backend, quiz_id, num_players=NUM_PLAYERS,
            on_event=lambda who, msg: events.append((str(who), msg)),
        )  # fmt: skip

    host = outcome["host"]
    checks.that("F15", isinstance(host, dict), f"host ended with {host!r}")
    if isinstance(host, dict):
        checks.equal("F15", host.get("reason"), "COMPLETED", "host final reason")
        checks.equal("F15", host.get("player_count"), NUM_PLAYERS, "host final player count")
    for name, result in outcome["players"].items():
        checks.that(
            "F15", isinstance(result, dict) and result.get("type") == "final",
            f"{name} ended with {result!r}",
        )  # fmt: skip
    checks.equal("F15", len(outcome["players"]), NUM_PLAYERS, "players that ran")

    if any(not s.startswith("passed") for s in checks.summary().values()):
        settings.results_dir.mkdir(parents=True, exist_ok=True)
        log = settings.results_dir / "f15-events.json"
        log.write_text(json.dumps(events, indent=1, default=str), encoding="utf-8")
    checks.assert_all()
