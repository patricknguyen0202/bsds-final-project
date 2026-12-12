"""F13-B Health endpoint: /healthz on the game server follows one game through its life.

Expected changes from the starting values (spec x-gameplay.stats):
  host claims a 40-slot game   reserved +40, activeGames +1, connections +1
  3 players join               connections +4
  host starts                  reserved +3 (the reservation shrinks to the player count)
  host ends                    everything back to the starting values
"""
import asyncio

import pytest
import requests

from harness import Game, Stack
from clock import now

MAX_PLAYERS = 40
PLAYERS = ["health_1", "health_2", "health_3"]


def get_health(url):
    resp = requests.get(url, timeout=5)
    assert resp.status_code == 200, f"GET {url} -> {resp.status_code} {resp.text}"
    return resp.json()


async def wait_health(url, label, want, timeout=6.0):
    """Poll /healthz until want(health) is true. Returns the health body."""
    deadline = now() + timeout
    while True:
        health = await asyncio.to_thread(get_health, url)
        if want(health) or now() > deadline:
            return health
        await asyncio.sleep(0.25)


def capacity_from_dynamodb(server_id):
    """The capacity the server registered in the Servers table (aws only), or None."""
    try:
        import boto3
        item = boto3.client("dynamodb").get_item(
            TableName="Servers", Key={"serverId": {"S": server_id}}).get("Item")
        return int(item["capacity"]["N"]) if item else None
    except Exception:  # noqa: BLE001 - no boto3 or no credentials: the check is skipped
        return None


@pytest.mark.feature("F13-B", "Health endpoint")
def test_F13B_health_endpoint(stack, rec):
    steps = []

    async def scenario():
        async with await Game.create(stack, max_players=MAX_PLAYERS) as game:
            url = Stack.health_url(game.ws_url)
            base = await asyncio.to_thread(get_health, url)
            steps.append(("start", base))

            def expect(label, reserved, active, connections):
                return label, (lambda h: h["reserved"] == base["reserved"] + reserved
                               and h["activeGames"] == base["activeGames"] + active
                               and h["connections"] == base["connections"] + connections), \
                    (reserved, active, connections)

            plan = [
                ("host claims", game.claim, expect("host claims", MAX_PLAYERS, 1, 1)),
                ("3 players join", lambda: game.join_all(PLAYERS), expect("3 players join", MAX_PLAYERS, 1, 4)),
                ("host starts", game.start, expect("host starts", len(PLAYERS), 1, 4)),
                ("host ends", game.end, expect("host ends", 0, 0, 0)),
            ]
            for label, action, (_, want, deltas) in plan:
                await action()
                health = await wait_health(url, label, want)
                steps.append((label, health))
                got = (health["reserved"] - base["reserved"], health["activeGames"] - base["activeGames"],
                       health["connections"] - base["connections"])
                assert got == deltas, (f"after '{label}': (reserved, activeGames, connections) changed by "
                                       f"{got}, expected {deltas}")
            return base

    base = asyncio.run(scenario())
    rec.series("health_steps", [
        {"step": label, "reserved": h["reserved"], "activeGames": h["activeGames"],
         "connections": h["connections"], "capacity": h["capacity"], "status": h["status"]}
        for label, h in steps])

    assert base["status"] == "ok" and base["serverId"]
    assert all(h["capacity"] == base["capacity"] for _, h in steps), "capacity changed during the game"
    expected = stack.expected_capacity or capacity_from_dynamodb(base["serverId"])
    rec.value("capacity", {"reported": base["capacity"], "expected": expected})
    if expected is not None:
        assert base["capacity"] == expected, f"capacity {base['capacity']} != {expected}"
    else:
        assert base["capacity"] > 0
    assert 0 <= base["reserved"] <= base["capacity"]
