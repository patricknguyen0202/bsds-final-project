"""A host on localhost can create a game."""
import re

import main
from BackendRouter import BackendRouter


def test_host_creates_game_on_localhost(local_backend):
    main.backend = BackendRouter("localhost")

    game = main.create_game("cs6650-week1")

    assert game is not None, "the host could not create a game"
    assert re.fullmatch(r"[A-Z0-9]{6}", game.pin)
    assert game.status.value == "CREATED"
    assert game.ws_url.startswith("ws://localhost:")
