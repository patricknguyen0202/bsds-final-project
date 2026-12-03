"""Base pytest setup.

- ``--target=local|aws`` picks ``config/<target>.yaml``; ``--run-slow`` runs ``slow`` tests.
- Skips: ``slow`` without ``--run-slow``, ``aws_only`` on local, ``local_only`` on aws.
- ``@pytest.mark.test_id("F8", ...)`` ties a test to testing-doc IDs. At the end of a
  run, ``results/<run_id>/pytest-summary.json`` lists every test with its IDs and outcome.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from testkit.settings import TARGETS, Settings, SettingsError, load_settings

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


@pytest.fixture(scope="session")
def settings(pytestconfig: pytest.Config) -> Settings:
    """Settings of the target this run uses."""
    return pytestconfig.stash[SETTINGS_KEY]


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    target = config.stash[SETTINGS_KEY].target
    run_slow = config.getoption("--run-slow")
    test_ids = config.stash[TEST_IDS_KEY]
    for item in items:
        test_ids[item.nodeid] = [i for m in item.iter_markers("test_id") for i in m.args]
        if "slow" in item.keywords and not run_slow:
            item.add_marker(pytest.mark.skip(reason="slow test: use --run-slow"))
        if "aws_only" in item.keywords and target != "aws":
            item.add_marker(pytest.mark.skip(reason="aws only"))
        if "local_only" in item.keywords and target != "local":
            item.add_marker(pytest.mark.skip(reason="local only"))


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
    if report.when == "call" and report.user_properties:
        entry["properties"] = dict(report.user_properties)  # e.g. per-ID results of a grouped run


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
