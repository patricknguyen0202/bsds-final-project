"""Host end (F12): the host ends a game mid-question; everyone gets final HOST_ENDED,
sockets close with 1000, and the results are still saved."""

from __future__ import annotations

import pytest

from testkit import messages as m
from testkit.bots.script import CORRECT, AnswerScript
from testkit.checks import Checks
from tests.helpers import GameFactory, check_closed_normally, check_results_saved

pytestmark = [
    pytest.mark.functional,
    pytest.mark.needs_directory,
    pytest.mark.needs_gameplay,
    pytest.mark.local_only,
    pytest.mark.run_host_end,
]


@pytest.mark.test_id("F12")
async def test_host_ends_mid_question(game_factory: GameFactory, checks: Checks) -> None:
    s = await game_factory(players=("ann", "bob", "cy"))
    await s.open_question("start")
    await s.answer({"ann": AnswerScript(CORRECT, 500)})  # one answer in, then the host ends
    await s.host.send(m.end())
    finals = await s.collect_finals()
    for who, final in finals.items():
        checks.equal("F12", final["reason"], "HOST_ENDED", f"{who}: final reason")
    await check_closed_normally(checks, "F12", s)
    await check_results_saved(checks, "F12", s, finals["host"])
    checks.assert_all()
