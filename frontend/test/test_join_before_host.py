"""Joining before the host connects behaves like the real game server (specs/gameplay-websocket.yaml).

The real server only learns about a game from its first host_claim, so a join sent while the game
is CREATED gets GAME_NOT_FOUND and close 4004. The player client waits for the host instead of
failing. These tests use the in-process fake backend, so no server needs to be running.
"""
import asyncio
import re

import pytest

import GameProtocol as proto
from BackendRouter import BackendRouter
from BackendTypes import GameRejectedError, GameStatus
from GameConnection import SocketClosed
from GameSessions import HostSession, PlayerSession


def test_fake_pins_are_six_digits():
    backend = BackendRouter("fake")
    pins = {backend.create_game("cs6650-week1").pin for _ in range(50)}
    assert all(re.fullmatch(r"[0-9]{6}", pin) for pin in pins)


def test_join_before_host_claim_is_game_not_found():
    async def scenario():
        backend = BackendRouter("fake")
        game = backend.create_game("cs6650-week1")
        conn = await backend.open_game_socket(game.ws_url)
        await conn.send({"type": "join", "pin": game.pin, "username": "early_bird"})
        reply = await conn.recv()
        with pytest.raises(SocketClosed) as closed:
            await conn.recv()
        return reply, closed.value.code

    reply, close_code = asyncio.run(scenario())
    assert reply["type"] == "error"
    assert reply["code"] == "GAME_NOT_FOUND"
    assert reply["status"] == 404
    assert close_code == proto.GAME_NOT_FOUND


def test_player_waits_for_host_then_joins():
    async def scenario():
        backend = BackendRouter("fake")
        game = backend.create_game("cs6650-week1")
        events = []
        player = PlayerSession(backend, game.pin, "patient_pat", host_poll_sec=0.05,
                               on_event=lambda who, msg: events.append(msg["type"]))
        join_task = asyncio.create_task(player.join())

        await asyncio.sleep(0.2)  # the player is polling while the game is CREATED
        assert not join_task.done()
        assert backend.get_game(game.pin).status is GameStatus.CREATED

        host = HostSession(await backend.open_game_socket(game.ws_url), game.pin, game.host_token)
        await host.claim()
        joined = await asyncio.wait_for(join_task, 2)
        return joined, events

    joined, events = asyncio.run(scenario())
    assert joined["type"] == "joined"
    assert joined["username"] == "patient_pat"
    assert events.count("waiting_for_host") == 1


def test_player_gives_up_if_host_never_connects():
    async def scenario():
        backend = BackendRouter("fake")
        game = backend.create_game("cs6650-week1")
        player = PlayerSession(backend, game.pin, "too_early", host_wait_sec=0.2, host_poll_sec=0.05)
        await player.join()

    with pytest.raises(GameRejectedError) as rejected:
        asyncio.run(scenario())
    assert rejected.value.code == "HOST_NOT_CONNECTED"
