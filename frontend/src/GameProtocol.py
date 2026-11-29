"""Wire format for the game WebSocket protocol (see api.yaml, x-websocket).

Code uses snake_case keys everywhere. The wire uses the spec's camelCase keys,
so encode() and decode() convert between the two. Message `type` values are unchanged.
"""
import json
import re

# Close codes (x-websocket.closeCodes)
NORMAL_CLOSE = 1000
GOING_AWAY = 1001
POLICY_VIOLATION = 1008
INVALID_TOKEN = 4001
GAME_NOT_FOUND = 4004
NO_FIRST_MESSAGE = 4008
SUPERSEDED = 4009

USERNAME_PATTERN = r"^[A-Za-z0-9_ .-]{1,20}$"


def _to_camel(name):
    first, *rest = name.split("_")
    return first + "".join(part[:1].upper() + part[1:] for part in rest)


def _to_snake(name):
    return re.sub(r"[A-Z]", lambda m: "_" + m.group(0).lower(), name)


def _convert_keys(value, key_fn):
    if isinstance(value, dict):
        return {key_fn(k): _convert_keys(v, key_fn) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_convert_keys(v, key_fn) for v in value]
    return value


def encode(message):
    """Python dict (snake_case keys) -> JSON text frame (camelCase keys)."""
    return json.dumps(_convert_keys(message, _to_camel))


def decode(text):
    """JSON text frame (camelCase keys) -> Python dict (snake_case keys)."""
    return _convert_keys(json.loads(text), _to_snake)
