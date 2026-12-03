"""Registration and health (F13-B, F13-W).

F13-B compares ``/healthz`` with live counts during a small game. Against Hao's stub
only the counts the connection layer produces are checked (capacity, connections);
``reserved`` and ``activeGames`` are checked once the real gameplay handler runs.

F13-W reads the server's ``Servers`` row: it needs the DynamoDB registry, which is
still a stand-in that only logs, so it fails until that lands (and skips if DynamoDB
itself is not reachable).
"""

from __future__ import annotations

import asyncio
import itertools
import time
from typing import Any

import pytest

from testkit import messages as m
from testkit.checks import Checks
from testkit.contract import HEARTBEAT_INTERVAL_S
from testkit.http_client import healthz
from testkit.settings import Settings
from testkit.transport.aio import AsyncGameSocket
from testkit.whitebox.dynamo import DynamoInspector, wait_for
from tests.helpers import ConnectionGame

pytestmark = [pytest.mark.functional, pytest.mark.run_registration]


def _healthz(settings: Settings) -> dict[str, Any]:
    return healthz(settings.server.http_url).body


@pytest.mark.test_id("F13-B")
async def test_healthz_matches_live_counts(
    settings: Settings,
    connection_game: ConnectionGame,
    checks: Checks,
    request: pytest.FixtureRequest,
) -> None:
    g = connection_game
    before = _healthz(settings)  # already counts the host socket
    players = []
    for i in range(3):
        sock = await AsyncGameSocket.connect(g.ws_url, name=f"h{i}")
        await sock.send(m.join(g.pin, f"health_{i}"))
        await sock.expect("joined")
        players.append(sock)

    during = _healthz(settings)
    checks.equal("F13-B", during["capacity"], settings.server.capacity, "capacity")
    checks.equal("F13-B", during["connections"], before["connections"] + 3, "connections")
    if settings.server.handler == "game":
        checks.that("F13-B", during["activeGames"] >= 1, f"activeGames {during['activeGames']}")
        try:
            dynamo: DynamoInspector | None = request.getfixturevalue("dynamo")
        except pytest.skip.Exception:
            dynamo = None
        if dynamo is not None:
            row = dynamo.server(during["serverId"]) or {}
            checks.equal(
                "F13-B", during["reserved"], row.get("reserved"), "reserved vs Servers row"
            )
        else:
            checks.that("F13-B", during["reserved"] >= 1, f"reserved {during['reserved']}")

    for sock in players:
        await sock.close()
    try:
        await asyncio.to_thread(
            wait_for,
            lambda: _healthz(settings)["connections"] == before["connections"],
            5,
            0.2,
            "connections back to the count before the game",
        )
        checks.that("F13-B", True, "connections drop when players leave")
    except TimeoutError as e:
        checks.that("F13-B", False, str(e))
    checks.assert_all()


@pytest.mark.whitebox
@pytest.mark.needs_servers_row
@pytest.mark.test_id("F13-W")
def test_registration_row_and_heartbeat(
    settings: Settings, game_server: dict[str, Any], dynamo: DynamoInspector, checks: Checks
) -> None:
    server_id = game_server["serverId"]
    row = dynamo.server(server_id)
    if not checks.that("F13-W", row is not None, f"no Servers row for {server_id!r}"):
        checks.assert_all()
    health = _healthz(settings)
    checks.equal("F13-W", row["status"], "ACTIVE", "status")
    checks.equal("F13-W", row["capacity"], settings.server.capacity, "capacity")
    checks.equal("F13-W", row["reserved"], health["reserved"], "reserved vs /healthz")
    if health.get("activeGames") == 0:
        checks.equal("F13-W", row["reserved"], 0, "reserved with no games")
    checks.equal("F13-W", row["address"].rstrip("/") + "/ws", settings.server.ws_url, "address")

    # heartbeatAt (epoch seconds) advances at least twice in 25 s, about 10 s apart
    beats = [row["heartbeatAt"]]
    deadline = time.monotonic() + 2.5 * HEARTBEAT_INTERVAL_S
    while len(beats) < 3 and time.monotonic() < deadline:
        time.sleep(1)
        beat = (dynamo.server(server_id) or {}).get("heartbeatAt")
        if beat is not None and beat != beats[-1]:
            beats.append(beat)
    checks.that("F13-W", len(beats) >= 3, f"heartbeatAt values in 25 s: {beats}")
    gaps = [b - a for a, b in itertools.pairwise(beats)]
    checks.that(
        "F13-W",
        all(HEARTBEAT_INTERVAL_S - 2 <= gap <= HEARTBEAT_INTERVAL_S + 2 for gap in gaps),
        f"heartbeat gaps {gaps} s, expected about {HEARTBEAT_INTERVAL_S} s",
    )
    checks.assert_all()
