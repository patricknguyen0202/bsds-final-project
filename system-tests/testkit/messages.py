"""Builders for every client -> server WebSocket message, each with a fresh ``reqId``.

To send something malformed (bad JSON, a missing field), build the dict by hand or
pass a string to ``AsyncGameSocket.send``, which sends strings as they are.
"""

from __future__ import annotations

import itertools
import os
from typing import Any

_counter = itertools.count(1)
_prefix = os.urandom(3).hex()


def new_req_id() -> str:
    """A short unique reqId (the contract allows up to 64 characters)."""
    return f"r{_prefix}-{next(_counter)}"


def _msg(type_: str, **fields: Any) -> dict[str, Any]:
    return {"type": type_, "reqId": new_req_id(), **fields}


def host_claim(pin: str, host_token: str) -> dict[str, Any]:
    return _msg("host_claim", pin=pin, hostToken=host_token)


def join(pin: str, username: str) -> dict[str, Any]:
    return _msg("join", pin=pin, username=username)


def rejoin(pin: str, token: str) -> dict[str, Any]:
    return _msg("rejoin", pin=pin, token=token)


def start() -> dict[str, Any]:
    return _msg("start")


def next_() -> dict[str, Any]:
    return _msg("next")


def end() -> dict[str, Any]:
    return _msg("end")


def answer(q_index: int, choice: int, response_ms: int) -> dict[str, Any]:
    return _msg("answer", qIndex=q_index, choice=choice, responseMs=response_ms)
