"""Saves what the system tests measure, so report.py can chart it afterwards.

One run is one folder, results/<timestamp>-<stack>/:
  run.json            stack, Directory URL, git commit, start and end time
  measurements.jsonl  one JSON object per line (see Recorder)
  outcomes.json       pass / fail / skip and duration of every test
  scaling/<name>.json the S9 scenarios' timelines and CloudWatch data
  charts/*.png        drawn by report.py
  report.md           summary table, drawn by report.py
"""
import json
import os
import threading
from clock import now


class Recorder:
    """Appends records to measurements.jsonl. Thread-safe.

    Each record is {"test": "F6-B", "kind": "metric" | "series" | "value", "name": ..., ...}:
      metric  one number:  value, unit, labels
      series  a list of points (dicts), e.g. a timeline
      value   any JSON value, e.g. a transcript or a comparison table
    """

    def __init__(self, run_dir):
        self.run_dir = run_dir
        os.makedirs(run_dir, exist_ok=True)
        self._path = os.path.join(run_dir, "measurements.jsonl")
        self._lock = threading.Lock()

    def _write(self, record):
        record["t"] = now()
        line = json.dumps(record, default=str)
        with self._lock, open(self._path, "a") as f:
            f.write(line + "\n")

    def metric(self, test, name, value, unit="", **labels):
        self._write({"test": test, "kind": "metric", "name": name, "value": value,
                     "unit": unit, "labels": labels})

    def series(self, test, name, points):
        self._write({"test": test, "kind": "series", "name": name, "points": list(points)})

    def value(self, test, name, value):
        self._write({"test": test, "kind": "value", "name": name, "value": value})

    def for_test(self, test_id):
        return BoundRecorder(self, test_id)


class BoundRecorder:
    """A Recorder that already knows the test ID: rec.metric("join_ms", 12.5, "ms")."""

    def __init__(self, recorder, test_id):
        self._r = recorder
        self.test_id = test_id
        self.run_dir = recorder.run_dir

    def metric(self, name, value, unit="", **labels):
        self._r.metric(self.test_id, name, value, unit, **labels)

    def series(self, name, points):
        self._r.series(self.test_id, name, points)

    def value(self, name, value):
        self._r.value(self.test_id, name, value)


def load(run_dir):
    """Read measurements.jsonl back as a list of records."""
    path = os.path.join(run_dir, "measurements.jsonl")
    if not os.path.exists(path):
        return []
    with open(path) as f:
        return [json.loads(line) for line in f if line.strip()]
