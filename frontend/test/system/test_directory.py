"""F2-B Create game and F3 Lookup: the Directory API's game routes."""
import asyncio
import re
from datetime import datetime, timezone

import pytest

from harness import PIN_RE, Game
from clock import now

CREATE_SAMPLES = 10


def _end_games(stack, created):
    """Claim and end games created only to test the API, so their slots are released."""
    async def run():
        for body in created:
            async with Game(stack, body) as game:
                await game.claim()
                await game.end()
    asyncio.run(run())


@pytest.mark.feature("F2-B", "Create game")
def test_F2B_create_game(stack, rec):
    created = []
    try:
        for i in range(CREATE_SAMPLES):
            before = datetime.fromtimestamp(now(), timezone.utc)
            resp, ms = stack.directory.create_game(stack.quiz_id, max_players=20)
            rec.metric("create_latency_ms", ms, "ms", sample=i, status=resp.status_code)
            assert resp.status_code == 201, resp.text
            body = resp.json()
            created.append(body)

            assert PIN_RE.match(body["pin"]), body["pin"]
            assert re.match(r"^ws://[^/]+/ws$", body["wsUrl"]), body["wsUrl"]
            assert isinstance(body["hostToken"], str) and len(body["hostToken"]) >= 16
            assert body["status"] == "CREATED"
            assert body["quizId"] == stack.quiz_id and body["maxPlayers"] == 20
            assert resp.headers.get("Location") == f"/games/{body['pin']}"

            claim_by = datetime.fromisoformat(body["claimBy"].replace("Z", "+00:00"))
            ahead = (claim_by - before).total_seconds()
            rec.metric("claim_by_ahead_sec", ahead, "s", sample=i)
            assert 0 < ahead <= 11 * 60, f"claimBy {body['claimBy']} is {ahead:.0f} s ahead (spec: 600)"

        assert len({b["pin"] for b in created}) == len(created), "two games got the same PIN"

        # The error responses the spec lists for POST /games.
        for label, payload, status, code in [
            ("maxPlayers 0", {"quizId": stack.quiz_id, "maxPlayers": 0}, 400, "VALIDATION_ERROR"),
            ("maxPlayers 30001", {"quizId": stack.quiz_id, "maxPlayers": 30001}, 400, "VALIDATION_ERROR"),
            ("missing quizId", {"maxPlayers": 10}, 400, "VALIDATION_ERROR"),
            ("unknown quiz", {"quizId": "no-such-quiz", "maxPlayers": 10}, 404, "NOT_FOUND"),
        ]:
            resp, ms = stack.directory.request("POST", "/games", json=payload)
            rec.metric("error_case_status", resp.status_code, "", case=label, expected=status)
            assert resp.status_code == status, f"{label}: {resp.status_code} {resp.text}"
            assert resp.json()["error"] == code, f"{label}: {resp.text}"
    finally:
        _end_games(stack, created)


@pytest.mark.feature("F3", "Lookup")
def test_F3_lookup(stack, rec):
    async def lookup(pin, phase, want_status, want_joinable, timeout=5.0):
        """GET /games/{pin} until it shows want_status (DynamoDB writes may lag a little)."""
        started = now()
        while True:
            resp, ms = await asyncio.to_thread(stack.directory.get_game, pin)
            body = resp.json()
            if resp.status_code == 200 and body.get("status") == want_status:
                break
            if now() - started > timeout:
                raise AssertionError(f"{phase}: GET /games/{pin} -> {resp.status_code} {body}")
            await asyncio.sleep(0.2)
        visible_ms = (now() - started) * 1000
        rec.metric("lookup_latency_ms", ms, "ms", phase=phase)
        rec.metric("status_visible_after_ms", visible_ms, "ms", phase=phase)
        assert body["pin"] == pin and body["wsUrl"].startswith("ws://")
        assert body["joinable"] is want_joinable, f"{phase}: joinable={body['joinable']}"

    async def scenario():
        async with await Game.create(stack, max_players=10) as game:
            await lookup(game.pin, "CREATED", "CREATED", False)
            await game.claim()
            await lookup(game.pin, "LOBBY", "LOBBY", True)
            await game.join("looker")
            await game.start()
            await lookup(game.pin, "PLAYING", "PLAYING", False)

    asyncio.run(scenario())

    resp, ms = stack.directory.get_game("000000")
    rec.metric("lookup_latency_ms", ms, "ms", phase="unknown PIN")
    # 000000 is a valid PIN that is almost certainly unused; accept 404, or 410 if it was played.
    assert resp.status_code in (404, 410), resp.text
    resp, _ = stack.directory.get_game("12ab56")
    assert resp.status_code == 400, resp.text
