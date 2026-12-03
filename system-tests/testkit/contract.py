"""The API contract, read at import time from ``../api.yaml`` (repo root).

api.yaml is never copied into system-tests, so the tests always follow the current
contract. Message and HTTP-body checks use JSON Schema (Draft 2020-12) over the
whole document, so ``$ref: '#/components/schemas/...'`` resolves as written.

Values that api.yaml states only in prose (timings, the error-code-to-status map)
are constants here.
"""

from __future__ import annotations

from functools import cache
from typing import Any

import yaml
from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from testkit.settings import ROOT

API_YAML = ROOT.parent / "api.yaml"
_URI = "urn:quiz-api"

DOC: dict[str, Any] = yaml.safe_load(API_YAML.read_text(encoding="utf-8"))
_REGISTRY = Registry().with_resource(
    _URI, Resource.from_contents(DOC, default_specification=DRAFT202012)
)
_SCHEMAS: dict[str, Any] = DOC["components"]["schemas"]
_WS: dict[str, Any] = DOC["x-websocket"]


# server message type -> schema name, from x-websocket
SERVER_MESSAGE_SCHEMAS: dict[str, str] = {
    t: e["schema"]["$ref"].rsplit("/", 1)[-1] for t, e in _WS["serverMessages"].items()
}
ABNORMAL_CLOSE = 1006  # seen by the client when the socket ends with no close frame
NORMAL_CLOSE = 1000

# The HTTP-like `status` of each WebSocket error code. api.yaml states these only
# as comments next to WsErrorCode, so they are written out here.
WS_ERROR_STATUS: dict[str, int] = {
    "INVALID_MESSAGE": 400,
    "INVALID_CHOICE": 400,
    "INVALID_USERNAME": 400,
    "INVALID_RESPONSE_TIME": 422,
    "INVALID_TOKEN": 401,
    "NOT_HOST": 403,
    "NOT_PLAYER": 403,
    "GAME_NOT_FOUND": 404,
    "WRONG_SERVER": 404,
    "USERNAME_TAKEN": 409,
    "GAME_FULL": 409,
    "JOINING_CLOSED": 409,
    "WRONG_PHASE": 409,
    "WRONG_QUESTION": 409,
    "ALREADY_ANSWERED": 409,
    "DEADLINE_PASSED": 410,
    "GAME_FINISHED": 410,
    "RATE_LIMITED": 429,
    "INTERNAL": 500,
}
# Fail at import if api.yaml's error codes or statuses no longer match the map above.
_codes = set(_SCHEMAS["WsErrorCode"]["enum"])
_statuses = set(_SCHEMAS["WsError"]["properties"]["status"]["enum"])
_missing, _extra = _codes - set(WS_ERROR_STATUS), set(WS_ERROR_STATUS) - _codes
_unknown = set(WS_ERROR_STATUS.values()) - _statuses
if _missing or _extra or _unknown:
    raise RuntimeError(
        f"WS_ERROR_STATUS is out of date with api.yaml: missing codes {sorted(_missing)}, "
        f"extra codes {sorted(_extra)}, unknown statuses {sorted(_unknown)}"
    )

# ---- values stated in prose (api.yaml) or fixed in the server's ws.DefaultConfig ----
# (answer grace is a setting: config/<target>.yaml timing.answer_grace_ms)
PONG_WAIT_S = 45  # read deadline after each pong or message; then TCP drop, client sees 1006
LOBBY_INTERVAL_S = 1.0  # `lobby` about once per second
HEARTBEAT_INTERVAL_S = 10
TOP5_SIZE = 5
FINAL_LEADERBOARD_MAX = 10


@cache
def _validator(schema_name: str) -> Draft202012Validator:
    if schema_name not in _SCHEMAS:
        raise KeyError(f"api.yaml has no schema {schema_name!r}")
    ref = {"$ref": f"{_URI}#/components/schemas/{schema_name}"}
    return Draft202012Validator(ref, registry=_REGISTRY)


def schema_errors(schema_name: str, instance: Any) -> list[str]:
    """Errors of ``instance`` against ``components/schemas/<schema_name>``; empty if valid."""
    errors = _validator(schema_name).iter_errors(instance)
    return [f"{'/'.join(map(str, e.absolute_path)) or '<root>'}: {e.message}" for e in errors]


def validate_server_message(msg: Any) -> list[str]:
    """Schema errors of a server -> client message (looked up by its ``type``)."""
    if not isinstance(msg, dict) or not isinstance(msg.get("type"), str):
        return [f"server message is not an object with a string `type`: {msg!r}"]
    name = SERVER_MESSAGE_SCHEMAS.get(msg["type"])
    if name is None:
        return [f"unknown server message type {msg['type']!r}"]
    return schema_errors(name, msg)
