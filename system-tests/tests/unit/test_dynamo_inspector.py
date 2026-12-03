"""Unit tests for testkit/whitebox/dynamo.py, with botocore's Stubber."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from decimal import Decimal

import boto3
import pytest
from botocore.stub import Stubber

from testkit.settings import DynamoSettings, Tables
from testkit.whitebox import dynamo
from testkit.whitebox.dynamo import DynamoInspector, wait_for

pytestmark = pytest.mark.unit

SETTINGS = DynamoSettings(
    region="us-east-1",
    endpoint_url=None,
    tables=Tables(servers="Servers", games="Games", quizzes="Quizzes", results="Results"),
    test_prefix="systest-",
)


@pytest.fixture
def stubbed() -> Iterator[tuple[DynamoInspector, Stubber]]:
    client = boto3.client(
        "dynamodb", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x"
    )
    stubber = Stubber(client)
    with stubber:
        yield DynamoInspector(SETTINGS, client=client), stubber
        stubber.assert_no_pending_responses()


def test_server_row_is_plain_dict(stubbed: tuple[DynamoInspector, Stubber]) -> None:
    inspector, stubber = stubbed
    stubber.add_response(
        "get_item",
        {
            "Item": {
                "serverId": {"S": "local-box"},
                "status": {"S": "ACTIVE"},
                "capacity": {"N": "32000"},
                "reserved": {"N": "0"},
                "address": {"S": "ws://localhost:8090"},
                "heartbeatAt": {"N": "1764700000"},
            }
        },
        {"TableName": "Servers", "Key": {"serverId": {"S": "local-box"}}, "ConsistentRead": True},
    )
    row = inspector.server("local-box")
    assert row == {
        "serverId": "local-box",
        "status": "ACTIVE",
        "capacity": 32000,
        "reserved": 0,
        "address": "ws://localhost:8090",
        "heartbeatAt": 1764700000,
    }
    assert type(row["capacity"]) is int


def test_server_missing_is_none(stubbed: tuple[DynamoInspector, Stubber]) -> None:
    inspector, stubber = stubbed
    stubber.add_response("get_item", {}, None)
    assert inspector.server("i-gone") is None


def test_put_quiz_writes_prefixed_id(
    stubbed: tuple[DynamoInspector, Stubber], monkeypatch: pytest.MonkeyPatch
) -> None:
    inspector, stubber = stubbed
    monkeypatch.setattr(dynamo.uuid, "uuid4", lambda: uuid.UUID(int=0xABCDEF12 << 96))
    quiz = {
        "quizId": "ignored",
        "title": "Test",
        "defaultTimeLimitSec": 5,
        "questions": [
            {"text": "1+1?", "options": ["1", "2", "3", "4"], "correctIndex": 1, "timeLimitSec": 5}
        ],
    }
    expected_id = "systest-test-3q-abcdef12"
    stubber.add_response(
        "put_item",
        {},
        {
            "TableName": "Quizzes",
            "Item": {
                "quizId": {"S": expected_id},
                "title": {"S": "Test"},
                "defaultTimeLimitSec": {"N": "5"},
                "questionCount": {"N": "1"},
                "questions": {
                    "L": [
                        {
                            "M": {
                                "text": {"S": "1+1?"},
                                "options": {
                                    "L": [{"S": "1"}, {"S": "2"}, {"S": "3"}, {"S": "4"}]
                                },
                                "correctIndex": {"N": "1"},
                                "timeLimitSec": {"N": "5"},
                            }
                        }
                    ]
                },
            },
        },
    )
    assert inspector.put_quiz(quiz, name="test-3q") == expected_id


def test_delete_test_items_follows_pages(stubbed: tuple[DynamoInspector, Stubber]) -> None:
    inspector, stubber = stubbed
    scan = {
        "TableName": "Quizzes",
        "FilterExpression": "begins_with(quizId, :p)",
        "ExpressionAttributeValues": {":p": {"S": "systest-"}},
        "ProjectionExpression": "quizId",
    }
    first, second = {"quizId": {"S": "systest-a"}}, {"quizId": {"S": "systest-b"}}
    stubber.add_response("scan", {"Items": [first], "LastEvaluatedKey": first}, scan)
    stubber.add_response("delete_item", {}, {"TableName": "Quizzes", "Key": first})
    stubber.add_response("scan", {"Items": [second]}, {**scan, "ExclusiveStartKey": first})
    stubber.add_response("delete_item", {}, {"TableName": "Quizzes", "Key": second})
    assert inspector.delete_test_items() == 2


def test_delete_test_items_refuses_empty_prefix(
    stubbed: tuple[DynamoInspector, Stubber],
) -> None:
    inspector, _ = stubbed
    with pytest.raises(ValueError, match="empty prefix"):
        inspector.delete_test_items("")


def test_local_endpoint_needs_no_real_credentials() -> None:
    local = DynamoSettings(
        region="us-east-1",
        endpoint_url="http://localhost:8000",
        tables=SETTINGS.tables,
        test_prefix="systest-",
    )
    assert DynamoInspector(local).client.meta.endpoint_url == "http://localhost:8000"


def test_wait_for_polls_until_true() -> None:
    answers = [False, False, True]
    calls = []

    def pred() -> bool:
        calls.append(1)
        return answers[len(calls) - 1]

    elapsed = wait_for(pred, timeout=1.0, interval=0.01)
    assert len(calls) == 3
    assert 0 < elapsed < 1.0


def test_wait_for_times_out() -> None:
    start = time.monotonic()
    with pytest.raises(TimeoutError, match="server DEAD not met within 0.05 s"):
        wait_for(lambda: False, timeout=0.05, interval=0.01, what="server DEAD")
    assert time.monotonic() - start >= 0.05


def test_plain_numbers_recurse() -> None:
    assert dynamo._plain({"a": [Decimal("1"), Decimal("2.5")], "b": "x"}) == {
        "a": [1, 2.5],
        "b": "x",
    }
