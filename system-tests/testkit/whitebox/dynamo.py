"""Read and seed DynamoDB for white-box tests.

Works against DynamoDB Local or AWS: the endpoint and table names come from
``config/<target>.yaml``. Uses the low-level boto3 client so unit tests can stub
it with ``botocore.stub.Stubber``. Items are returned as plain dicts with
DynamoDB numbers turned into ``int`` (or ``float`` when not whole).

Only what the current tests use is here: ``server`` (F13-W), ``put_quiz`` and
``delete_test_items`` (test setup), and ``wait_for``.

Simplified: ``delete_test_items`` only clears the ``Quizzes`` table. Games and
results are written by the Directory and the game servers, not by the tests,
and deleting them by hand could break the storage-spec invariants.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer

from testkit.settings import DynamoSettings

_serializer = TypeSerializer()
_deserializer = TypeDeserializer()


class DynamoInspector:
    """White-box access to the game's DynamoDB tables."""

    def __init__(self, settings: DynamoSettings, client: Any = None) -> None:
        self.settings = settings
        self.tables = settings.tables
        if client is None:
            extra = {}
            if settings.endpoint_url:  # DynamoDB Local accepts any credentials
                extra = {"aws_access_key_id": "local", "aws_secret_access_key": "local"}
            client = boto3.client(
                "dynamodb",
                region_name=settings.region,
                endpoint_url=settings.endpoint_url,
                **extra,
            )
        self.client = client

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

    # ---- test setup (tests may write their own quizzes) ----

    def put_quiz(self, quiz: dict[str, Any], name: str = "quiz") -> str:
        """Write ``quiz`` (fixture JSON) under a fresh test-prefixed ID and return the ID.

        ``questionCount`` is set from ``questions``; any ``quizId`` in the fixture is replaced.
        """
        quiz_id = f"{self.settings.test_prefix}{name}-{uuid.uuid4().hex[:8]}"
        item = {**quiz, "quizId": quiz_id, "questionCount": len(quiz["questions"])}
        self.client.put_item(TableName=self.tables.quizzes, Item=_to_dynamo(item))
        return quiz_id

    def delete_test_items(self, prefix: str | None = None) -> int:
        """Delete every quiz whose ID starts with ``prefix`` (default: the test prefix).

        Returns how many were deleted. An empty prefix is refused, since it would match
        every quiz.
        """
        prefix = self.settings.test_prefix if prefix is None else prefix
        if not prefix:
            raise ValueError("refusing to delete with an empty prefix")
        pages = self.client.get_paginator("scan").paginate(
            TableName=self.tables.quizzes,
            FilterExpression="begins_with(quizId, :p)",
            ExpressionAttributeValues={":p": {"S": prefix}},
            ProjectionExpression="quizId",
        )
        count = 0
        for page in pages:
            for item in page.get("Items", []):
                self.client.delete_item(
                    TableName=self.tables.quizzes, Key={"quizId": item["quizId"]}
                )
                count += 1
        return count


def wait_for(
    pred: Callable[[], Any], timeout: float, interval: float = 1.0, what: str = "condition"
) -> float:
    """Poll ``pred`` until it returns something truthy; return the seconds it took.

    Raises ``TimeoutError`` if it is still falsy after ``timeout`` seconds. ``pred`` is
    always checked at least once, and once more at the deadline.
    """
    start = time.monotonic()
    deadline = start + timeout
    while True:
        if pred():
            return time.monotonic() - start
        now = time.monotonic()
        if now >= deadline:
            raise TimeoutError(f"{what} not met within {timeout:g} s")
        time.sleep(min(interval, deadline - now))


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
