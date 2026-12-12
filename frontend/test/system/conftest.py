"""Fixtures for the system test suite. Run from frontend/:

    pytest test/system --stack localhost                    # local stack (server/scripts/local_stack.sh up)
    pytest test/system --stack aws                          # deployed stack (server/scripts/aws_deploy.sh)
    pytest test/system --stack aws --run-scaling -k S9      # S9 scaling scenarios only

Without --stack every test here is skipped, so a plain `pytest` still runs only the unit tests.
Each run writes its data and charts to test/results/<timestamp>-<stack>/ (see recording.py).
"""
import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from clock import clock  # noqa: E402
from harness import Stack, discover_answer_key, terraform_output  # noqa: E402
from recording import Recorder  # noqa: E402

DEFAULT_LOCAL_URL = "http://localhost:3000"
DEFAULT_LOCAL_CAPACITY = 32000

_state = {"run_dir": None, "outcomes": {}, "started": None}


def _is_system(nodeid):
    return "system/" in nodeid.replace("\\", "/")


def pytest_collection_modifyitems(config, items):
    stack = config.getoption("--stack")
    for item in items:
        if not _is_system(item.nodeid):
            continue
        if stack is None:
            item.add_marker(pytest.mark.skip(reason="system test: pass --stack localhost or --stack aws"))
        elif item.get_closest_marker("scaling") and (stack != "aws" or not config.getoption("--run-scaling")):
            item.add_marker(pytest.mark.skip(reason="scaling test: needs --stack aws --run-scaling"))


def pytest_runtest_logreport(report):
    if not _is_system(report.nodeid) or _state["run_dir"] is None:
        return
    entry = _state["outcomes"].setdefault(report.nodeid, {"outcome": "passed", "duration_sec": 0.0})
    entry["duration_sec"] += report.duration
    if report.when == "call":
        entry["outcome"] = report.outcome            # passed / failed / skipped
    elif report.failed:
        entry["outcome"] = "error"                   # a fixture failed in setup or teardown
    elif report.skipped:
        entry["outcome"] = "skipped"
    if report.failed:
        entry["message"] = str(report.longrepr)[-1500:]


def pytest_sessionfinish(session):
    run_dir = _state["run_dir"]
    if run_dir is None:
        return
    items = {item.nodeid: item for item in session.items if _is_system(item.nodeid)}
    for nodeid, entry in _state["outcomes"].items():
        marker = items.get(nodeid) and items[nodeid].get_closest_marker("feature")
        if marker:
            entry["id"], entry["feature"] = marker.args[0], marker.args[1]
    with open(os.path.join(run_dir, "outcomes.json"), "w") as f:
        json.dump(_state["outcomes"], f, indent=2)
    meta_path = os.path.join(run_dir, "run.json")
    with open(meta_path) as f:
        meta = json.load(f)
    meta["finished"] = datetime.now().isoformat(timespec="seconds")
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)
    # Measure the clock again: if its rate changed during the run, the correction was less exact.
    try:
        meta["clock_end"] = clock.measure(span_sec=5)
    except OSError as exc:
        meta["clock_end"] = {"error": str(exc)}
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)
    start = meta.get("clock") or {}
    if not start.get("calibrated"):
        print(f"\n[system tests] WARNING: the clock could not be calibrated ({start.get('error')}); "
              "timings use this machine's clock as is.")
    elif abs(start["rate"] - 1) > 0.01:
        print(f"\n[system tests] this machine's clock runs at {start['rate']:.3f}x real time; every "
              f"timing was corrected using NTP (end-of-run check: "
              f"{meta['clock_end'].get('rate', float('nan')):.3f}x).")

    if session.config.getoption("--no-report"):
        return
    try:
        import report
    except ImportError as exc:
        print(f"\n[system tests] charts skipped ({exc}). Install: pip install -r requirements.txt")
        return
    try:
        out = report.build(run_dir)
        print(f"\n[system tests] data and charts: {run_dir}\n[system tests] report: {out}")
    except Exception as exc:  # noqa: BLE001 - a chart problem must not hide the test results
        print(f"\n[system tests] report failed: {exc!r}. Data is in {run_dir}; rerun: "
              f"python test/system/report.py {run_dir}")


def _git_sha():
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                              text=True, cwd=HERE, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None


@pytest.fixture(scope="session")
def stack(request):
    config = request.config
    name = config.getoption("--stack")
    base_url = config.getoption("--base-url")
    if name == "localhost":
        base_url = base_url or DEFAULT_LOCAL_URL
    else:
        base_url = (base_url or os.environ.get("DIRECTORY_URL")
                    or terraform_output("directory", "directory_url"))
        if not base_url:
            pytest.exit("--stack aws needs the Directory URL: --base-url, DIRECTORY_URL, "
                        "or a deployed infra/directory", returncode=2)
    capacity = config.getoption("--expected-capacity")
    if capacity is None and name == "localhost":
        capacity = DEFAULT_LOCAL_CAPACITY
    s = Stack(name=name, base_url=base_url, quiz_id=config.getoption("--quiz"),
              expected_capacity=capacity)

    try:
        resp, _ = s.directory.list_quizzes()
    except Exception as exc:  # noqa: BLE001
        pytest.exit(f"cannot reach the Directory at {base_url}: {exc}", returncode=2)
    if resp.status_code != 200:
        pytest.exit(f"GET {base_url}/quizzes returned {resp.status_code}: {resp.text[:200]}. "
                    "Is the stack up? (local: server/scripts/local_stack.sh up)", returncode=2)
    if s.quiz_id not in {q["quizId"] for q in resp.json().get("quizzes", [])}:
        pytest.exit(f"quiz {s.quiz_id!r} is not in GET /quizzes; pass --quiz", returncode=2)
    return s


@pytest.fixture(scope="session")
def recorder(request, stack):
    root = request.config.getoption("--results-dir") or str(HERE.parent / "results")
    run_dir = os.path.join(root, f"{datetime.now():%Y%m%d-%H%M%S}-{stack.name}")
    os.makedirs(run_dir, exist_ok=True)
    _state["run_dir"] = run_dir
    # Measure this machine's clock against NTP; from here on every timing the suite records is
    # corrected for its drift (clock.py). Done before anything is measured.
    clock_info = clock.calibrate()
    with open(os.path.join(run_dir, "run.json"), "w") as f:
        json.dump({"stack": stack.name, "directory_url": stack.base_url, "quiz": stack.quiz_id,
                   "git": _git_sha(), "started": datetime.now().isoformat(timespec="seconds"),
                   "clock": clock_info}, f, indent=2)
    return Recorder(run_dir)


@pytest.fixture
def rec(request, recorder):
    """A recorder bound to the test's feature ID (from @pytest.mark.feature)."""
    marker = request.node.get_closest_marker("feature")
    return recorder.for_test(marker.args[0] if marker else request.node.name)


@pytest.fixture(scope="session")
def answer_key(stack, recorder):
    """Correct option and time limit of every question, learned by playing one game."""
    started = time.monotonic()
    key = asyncio.run(discover_answer_key(stack))
    recorder.value("setup", "answer_key", key)
    recorder.metric("setup", "answer_key_game_sec", time.monotonic() - started, "s")
    return key
