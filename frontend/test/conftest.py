"""Shared pytest setup: put src/ on the import path and run the local backend for the tests."""
import os
import subprocess
import sys
import time
import urllib.request

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "src"))

LOCAL_SERVER = os.path.join(HERE, "local_server.py")
REST_URL = "http://localhost:8080"


@pytest.fixture(scope="session")
def local_backend():
    """Start local_server.py for the test session, and stop it afterwards."""
    proc = subprocess.Popen([sys.executable, LOCAL_SERVER])
    deadline = time.monotonic() + 10
    try:
        while True:
            try:
                urllib.request.urlopen(REST_URL + "/healthz", timeout=1).close()
                break
            except OSError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("local backend did not start on localhost:8080")
                time.sleep(0.2)
        yield REST_URL
    finally:
        proc.terminate()
        proc.wait(timeout=5)


# ----- System test suite (test/system): options -----
# Registered here because pytest only reads options from conftest files it loads at startup.

def pytest_addoption(parser):
    group = parser.getgroup("system", "System test suite (test/system)")
    group.addoption("--stack", choices=["localhost", "aws"], default=None,
                    help="run the system tests against this stack (without it they are skipped)")
    group.addoption("--base-url", default=None,
                    help="Directory API URL (default: localhost http://localhost:3000; aws $DIRECTORY_URL "
                         "or the infra/directory Terraform output)")
    group.addoption("--quiz", default="cs6650-week1", help="quiz used by the tests")
    group.addoption("--results-dir", default=None,
                    help="where each run's data and charts go (default frontend/test/results)")
    group.addoption("--no-report", action="store_true", help="do not draw the charts at the end")
    group.addoption("--expected-capacity", type=int, default=None,
                    help="capacity /healthz must report (default 32000 on localhost; read from DynamoDB on aws)")
    group.addoption("--run-scaling", action="store_true",
                    help="also run the S9 scaling scenarios (aws only, takes 20-60 minutes)")
    group.addoption("--scaling-scenarios", default="gradual,burst,max",
                    help="comma-separated S9 scenarios: gradual, burst, max")
    group.addoption("--asg-name", default=None,
                    help="game server Auto Scaling group (default: infra/game-servers Terraform output)")
    group.addoption("--scale-players-per-game", type=int, default=3,
                    help="real bot players joined to each scaling game")
    group.addoption("--scale-max-bots", type=int, default=300,
                    help="bot players joined to the first game of the max-capacity scenario")
    group.addoption("--scale-hold-sec", type=int, default=60,
                    help="how long the scaled-out fleet is held before the games finish")
    group.addoption("--host-retry-sec", type=int, default=10,
                    help="longest wait between a host's POST /games retries after 503 NO_CAPACITY")
    group.addoption("--scale-baseline", choices=["resting", "current"], default="resting",
                    help="S9 starts and ends at the resting fleet (max(group min, spare servers)), or "
                         "at whatever steady size the fleet has when a scenario starts")
    group.addoption("--max-host-delay-sec", type=int, default=420,
                    help="S9 fails if any host waits longer than this for a playable game")
