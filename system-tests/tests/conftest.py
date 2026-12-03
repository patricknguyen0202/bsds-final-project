"""Shared pytest setup.

- ``--target=local|aws`` picks ``config/<target>.yaml``; ``--run-slow`` runs ``slow`` tests.
- Skips: ``slow`` without ``--run-slow``, ``aws_only`` on local, ``local_only`` on aws,
  ``needs_gameplay`` while ``server.handler`` is ``stub``. Fixtures skip a test whose
  target is not reachable (``game server not reachable``, ``directory not reachable``,
  ``dynamodb not reachable``), so the suite stays green while the backend is incomplete.
- ``@pytest.mark.test_id("F8", ...)`` ties a test to testing-doc IDs. At the end of a
  run, ``results/<run_id>/pytest-summary.json`` lists every test with its IDs, outcome
  and, for grouped runs, the result of each ID.
"""

from __future__ import annotations

import json
import random
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from botocore.exceptions import BotoCoreError, ClientError

from testkit import messages as m
from testkit.bots.session import GameSession
from testkit.checks import Checks
from testkit.expectations import Expectations, load_expectations
from testkit.http_client import DirectoryClient, healthz, reachable
from testkit.settings import TARGETS, Settings, SettingsError, load_settings
from testkit.transport.aio import AsyncGameSocket
from testkit.whitebox.dynamo import DynamoInspector
from tests.helpers import ConnectionGame, GameFactory, seeded_quiz

SETTINGS_KEY = pytest.StashKey[Settings]()
TEST_IDS_KEY = pytest.StashKey[dict[str, list[str]]]()
RESULTS_KEY = pytest.StashKey[dict[str, dict[str, Any]]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("system-tests")
    group.addoption("--target", choices=TARGETS, default="local", help="config/<target>.yaml")
    group.addoption("--run-slow", action="store_true", help="run tests marked slow")


def pytest_configure(config: pytest.Config) -> None:
    try:
        config.stash[SETTINGS_KEY] = load_settings(config.getoption("--target"))
    except SettingsError as e:
        raise pytest.UsageError(f"bad config: {e}") from e
    config.stash[TEST_IDS_KEY] = {}
    config.stash[RESULTS_KEY] = {}


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    settings = config.stash[SETTINGS_KEY]
    run_slow = config.getoption("--run-slow")
    test_ids = config.stash[TEST_IDS_KEY]
    skips = {
        "slow": (not run_slow, "slow test: use --run-slow"),
        "aws_only": (settings.target != "aws", "aws only"),
        "local_only": (settings.target != "local", "local only"),
        "needs_gameplay": (
            settings.server.handler == "stub",
            "needs the gameplay handler; server.handler is stub",
        ),
    }
    for item in items:
        test_ids[item.nodeid] = [i for mk in item.iter_markers("test_id") for i in mk.args]
        for marker, (skip, reason) in skips.items():
            if skip and marker in item.keywords:
                item.add_marker(pytest.mark.skip(reason=reason))


# ---- shared fixtures ----


@pytest.fixture(scope="session")
def settings(pytestconfig: pytest.Config) -> Settings:
    """Settings of the target this run uses."""
    return pytestconfig.stash[SETTINGS_KEY]


@pytest.fixture(scope="session")
def expectations() -> Expectations:
    return load_expectations()


@pytest.fixture(scope="session")
def game_server(settings: Settings) -> dict[str, Any]:
    """The configured game server's ``/healthz`` body; skips unless it answers 200 ``ok``
    (503 while starting or draining counts as not ready)."""
    try:
        r = healthz(settings.server.http_url)
    except httpx.HTTPError as e:
        pytest.skip(f"game server not reachable: {settings.server.http_url} ({e})")
    if r.status != 200 or not isinstance(r.body, dict) or r.body.get("status") != "ok":
        pytest.skip(f"game server not reachable: /healthz {r.status} {r.body}")
    return r.body


@pytest.fixture(scope="session")
def directory(settings: Settings) -> str:
    """The Directory API base URL; skips if ``GET /quizzes`` gets no HTTP answer."""
    why = reachable(settings.directory.url, "/quizzes")
    if why:
        pytest.skip(f"directory not reachable: {settings.directory.url} ({why})")
    return settings.directory.url


@pytest.fixture(scope="session")
def dynamo(settings: Settings) -> DynamoInspector:
    """DynamoDB inspector; skips if the Quizzes table cannot be read."""
    inspector = DynamoInspector(settings.dynamodb)
    try:
        inspector.client.describe_table(TableName=settings.dynamodb.tables.quizzes)
    except (BotoCoreError, ClientError) as e:
        pytest.skip(f"dynamodb not reachable: {e}")
    return inspector


@pytest.fixture
def checks(request: pytest.FixtureRequest) -> Iterator[Checks]:
    """Per-ID soft checks for a grouped run, from the test's ``test_id`` marker."""
    ids = [i for mk in request.node.iter_markers("test_id") for i in mk.args]
    c = Checks(ids)
    yield c
    request.node.user_properties.append(("checks", c.summary()))


@pytest.fixture
async def game_factory(
    expectations: Expectations,
    game_server: dict[str, Any],
    directory: str,
    dynamo: DynamoInspector,
) -> AsyncIterator[GameFactory]:
    """``await make(quiz="test-3q", max_players=None, claim=True, players=())``: seeds the
    quiz (tests may write their own quizzes), creates the game, claims it and joins the
    players. Teardown ends every game still running, closes sockets, deletes the quizzes."""
    sessions: list[GameSession] = []
    with ExitStack() as quizzes:
        async with DirectoryClient(directory) as client:

            async def make(
                quiz: str = "test-3q",
                max_players: int | None = None,
                claim: bool = True,
                players: tuple[str, ...] | list[str] = (),
            ) -> GameSession:
                quiz_id, data = quizzes.enter_context(seeded_quiz(dynamo, quiz))
                s = await GameSession.new(
                    client, data, quiz_id, min_response_ms=expectations.scoring_min_response_ms,
                    max_players=max_players, claim=claim, players=players,
                )  # fmt: skip
                sessions.append(s)
                return s

            yield make
            for s in sessions:
                await s.close()


@pytest.fixture
async def connection_game(
    settings: Settings, game_server: dict[str, Any], request: pytest.FixtureRequest
) -> AsyncIterator[ConnectionGame]:
    """A claimed game for connection-level tests. Against the stub (any PIN works) it is a
    random PIN claimed with any token; against the real handler it is a game created
    through the Directory. The host socket stays open for the whole test: the stub forgets
    a PIN (and its rejoin tokens) once nobody is connected to it."""
    if settings.server.handler == "stub":
        pin = f"{random.randrange(10**6):06d}"
        host = await AsyncGameSocket.connect(settings.server.ws_url, name="host")
        await host.send(m.host_claim(pin, "stub-host-token"))
        await host.expect("claimed")
        yield ConnectionGame(settings.server.ws_url, pin, host)
        await host.close()
        return

    url = request.getfixturevalue("directory")
    dynamo: DynamoInspector = request.getfixturevalue("dynamo")
    with seeded_quiz(dynamo) as (quiz_id, data):
        async with DirectoryClient(url) as client:
            s = await GameSession.new(client, data, quiz_id)
            assert s.host is not None and s.host.sock is not None
            yield ConnectionGame(s.ws_url, s.pin, s.host.sock)
            await s.close()


# ---- result summary ----


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> pytest.TestReport:
    report = yield
    _record(item.config.stash[RESULTS_KEY], report)
    return report


def _record(results: dict[str, dict[str, Any]], report: pytest.TestReport) -> None:
    """Fold setup/call/teardown reports into one outcome per test."""
    entry = results.setdefault(report.nodeid, {"outcome": "passed", "duration_s": 0.0})
    entry["duration_s"] = round(entry["duration_s"] + report.duration, 3)
    if report.failed:
        entry["outcome"] = "failed" if report.when == "call" else "error"
    elif report.skipped:
        entry["outcome"] = "skipped"
        if isinstance(report.longrepr, tuple):
            entry["reason"] = report.longrepr[2].removeprefix("Skipped: ")
    if report.user_properties:
        entry["properties"] = dict(report.user_properties)  # e.g. per-ID checks, timings


def pytest_sessionfinish(session: pytest.Session) -> None:
    config = session.config
    results = config.stash[RESULTS_KEY]
    if not results:  # nothing ran (e.g. --collect-only): write nothing
        return
    settings = config.stash[SETTINGS_KEY]
    test_ids = config.stash[TEST_IDS_KEY]
    summary = {
        "run_id": settings.run_id,
        "target": settings.target,
        "server_handler": settings.server.handler,
        "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "tests": [
            {"nodeid": nodeid, "test_ids": test_ids.get(nodeid, []), **entry}
            for nodeid, entry in results.items()
        ],
    }
    settings.results_dir.mkdir(parents=True, exist_ok=True)
    out = settings.results_dir / "pytest-summary.json"
    out.write_text(json.dumps(summary, indent=2), encoding="utf-8")
