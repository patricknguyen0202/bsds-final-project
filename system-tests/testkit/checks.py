"""``Checks``: soft assertions keyed by testing-doc ID, for grouped runs.

A grouped run checks many IDs in one test. ``checks.that("F5", cond, msg)`` records a
result without stopping, so one failing ID does not hide the others; ``assert_all()``
fails once with a per-ID table. An ID with no check at all counts as a failure, so a
run that stopped early cannot look like a pass. The per-ID summary is also written to
``pytest-summary.json`` (through the ``checks`` fixture).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


class Checks:
    def __init__(self, ids: Iterable[str]) -> None:
        self._checked: dict[str, int] = {i: 0 for i in ids}
        self._failures: dict[str, list[str]] = {i: [] for i in self._checked}

    def that(self, test_id: str, cond: Any, msg: str) -> bool:
        """Record one check for ``test_id``; returns ``bool(cond)``."""
        if test_id not in self._checked:
            raise KeyError(f"{test_id} is not in this test's test_id marker")
        self._checked[test_id] += 1
        if not cond:
            self._failures[test_id].append(msg)
        return bool(cond)

    def equal(self, test_id: str, actual: Any, expected: Any, what: str) -> bool:
        return self.that(test_id, actual == expected, f"{what}: {actual!r}, expected {expected!r}")

    def no_errors(self, test_id: str, errors: list[str], what: str) -> bool:
        return self.that(test_id, not errors, f"{what}: {'; '.join(errors)}")

    def summary(self) -> dict[str, str]:
        out = {}
        for i, n in self._checked.items():
            if self._failures[i]:
                out[i] = "failed: " + " | ".join(self._failures[i])
            else:
                out[i] = f"passed ({n} checks)" if n else "not checked"
        return out

    def assert_all(self) -> None:
        bad = {i: s for i, s in self.summary().items() if not s.startswith("passed")}
        if bad:
            lines = "\n".join(f"  {i}: {s}" for i, s in bad.items())
            raise AssertionError(f"{len(bad)} test ID(s) did not pass:\n{lines}")
