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
