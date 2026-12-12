"""Read and seed DynamoDB for the stress runs.

Works against DynamoDB Local or AWS: the endpoint and table names come from
``config/<target>.yaml``. Uses the low-level boto3 client. Items are returned as
plain dicts with DynamoDB numbers turned into ``int`` (or ``float`` when not whole).

Only what the runs use is here: ``server`` (``Servers.reserved`` checks), ``game``
(which server a game landed on) and ``put_quiz`` / ``delete_quiz`` (the run's quiz).

The runs write and delete only their own quizzes (IDs start with the test prefix).
Games and results are written by the Directory and the game servers and are never
deleted by hand.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

from testkit.settings import DynamoSettings

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


class DynamoInspector:
    """White-box access to the game's DynamoDB tables."""

    def __init__(self, settings: DynamoSettings) -> None:
        self.settings = settings
        self.tables = settings.tables
        extra = {}
        if settings.endpoint_url:  # DynamoDB Local accepts any credentials
            extra = {"aws_access_key_id": "local", "aws_secret_access_key": "local"}
        self.client = boto3.client(
            "dynamodb", region_name=settings.region, endpoint_url=settings.endpoint_url, **extra
        )

    # ---- reads ----

    def server(self, server_id: str) -> dict[str, Any] | None:
        """The ``Servers`` row for ``server_id``, or None if there is none."""
        resp = self.client.get_item(
            TableName=self.tables.servers,
            Key={"serverId": {"S": server_id}},
            ConsistentRead=True,
        )
        item = resp.get("Item")
        return _from_dynamo(item) if item else None

    def game(self, pin: str) -> dict[str, Any] | None:
        """The ``Games`` row for ``pin``, or None if there is none."""
        resp = self.client.get_item(
            TableName=self.tables.games, Key={"pin": {"S": pin}}, ConsistentRead=True
        )
        item = resp.get("Item")
        return _from_dynamo(item) if item else None

    # ---- run setup (runs write only their own quizzes) ----

    def put_quiz(self, quiz: dict[str, Any], name: str = "quiz") -> str:
        """Write ``quiz`` (fixture JSON) under a fresh test-prefixed ID and return the ID.

        ``questionCount`` is set from ``questions``; any ``quizId`` in the fixture is replaced.
        """
        quiz_id = f"{self.settings.test_prefix}{name}-{uuid.uuid4().hex[:8]}"
        item = {**quiz, "quizId": quiz_id, "questionCount": len(quiz["questions"])}
        self.client.put_item(TableName=self.tables.quizzes, Item=_to_dynamo(item))
        return quiz_id

    def delete_quiz(self, quiz_id: str) -> None:
        """Delete the quiz ``quiz_id`` (one that ``put_quiz`` wrote)."""
        self.client.delete_item(TableName=self.tables.quizzes, Key={"quizId": {"S": quiz_id}})


def _to_dynamo(item: dict[str, Any]) -> dict[str, Any]:
    return {k: _serializer.serialize(v) for k, v in item.items()}


def _from_dynamo(item: dict[str, Any]) -> dict[str, Any]:
    return {k: _plain(_deserializer.deserialize(v)) for k, v in item.items()}


def _plain(value: Any) -> Any:
    """Turn DynamoDB ``Decimal`` numbers into int/float, recursing into lists and maps."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value
