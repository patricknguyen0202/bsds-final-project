"""T3, socket part: a player that stops answering pings is dropped and can rejoin.

Runs against Hao's stub today: the drop, the 1006 the client sees and the rejoin
are all produced by the connection layer. The host-view part of T3 (the host's
connectedCount drops) needs gameplay and is in ``test_run_rejoin``. Hao's Go unit
tests cover the same layer in-process; this test checks the running server from
outside, at contract timing (about 50 s).
"""

from __future__ import annotations

import asyncio
import time

import pytest

from testkit import messages as m
from testkit.checks import Checks
from testkit.http_client import healthz
from testkit.settings import Settings
from testkit.transport.aio import AsyncGameSocket
from testkit.transport.faults import suppress_pongs
from tests.helpers import DROP_WINDOW_S, ConnectionGame, check_drop

pytestmark = [pytest.mark.connection, pytest.mark.run_rejoin]


@pytest.mark.test_id("T3")
async def test_missed_pongs_drop_then_rejoin(
    settings: Settings,
    connection_game: ConnectionGame,
    checks: Checks,
    record_property,
) -> None:
    g = connection_game
    sock = await AsyncGameSocket.connect(g.ws_url, name="t3_bot")
    await sock.send(m.join(g.pin, "t3_bot"))
    joined = (await sock.expect("joined")).msg

    # The server's open-socket count in /healthz shows when it drops us. This is only a
    # measurement: other clients connecting at the same time would blur it.
    url = settings.server.http_url
    before = (await asyncio.to_thread(healthz, url)).body.get("connections")
    suppress_pongs(sock)  # and send nothing: any message would reset the 45 s deadline
    silent_at = time.monotonic()
    dropped_after = None
    while time.monotonic() - silent_at < DROP_WINDOW_S[1]:
        await asyncio.sleep(1)
        now = (await asyncio.to_thread(healthz, url)).body.get("connections")
        if before is not None and now is not None and now < before:
            dropped_after = round(time.monotonic() - silent_at, 1)
            break
    record_property("t3_drop_after_s", dropped_after)
    await check_drop(checks, "T3", dropped_after, sock)

    again = await AsyncGameSocket.connect(g.ws_url, name="t3_rejoin")
    await again.send(m.rejoin(g.pin, joined["token"]))
    snapshot = (await again.expect("snapshot")).msg
    checks.equal("T3", snapshot["username"], "t3_bot", "snapshot after rejoin")
    checks.no_errors(
        "T3", sock.schema_violations + again.schema_violations, "messages match api.yaml"
    )
    await again.close()
    checks.assert_all()
