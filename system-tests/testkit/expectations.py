"""Typed access to ``config/expectations.yaml``: expected values for behavior the
contract does not settle yet (anti-cheat, late answers)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from testkit.settings import CONFIG_DIR, SettingsError, load_config

ANTI_CHEAT_MODES = ("zero_points", "reject")


@dataclass(frozen=True)
class Expectations:
    # Too-fast correct answer: `zero_points` = answer_ack and 0 points (testing doc),
    # `reject` = error INVALID_RESPONSE_TIME (contract comment).
    anti_cheat_mode: str
    min_response_ms: int
    late_answer_codes: list[str]  # any of these passes for an answer past deadline + grace

    @property
    def scoring_min_response_ms(self) -> int:
        """The minimum responseMs the scoring oracle applies (0 when too-fast answers are
        rejected instead, since a rejected answer is never scored)."""
        return self.min_response_ms if self.anti_cheat_mode == "zero_points" else 0


def load_expectations(path: Path = CONFIG_DIR / "expectations.yaml") -> Expectations:
    exp = load_config(Expectations, path)
    if exp.anti_cheat_mode not in ANTI_CHEAT_MODES:
        raise SettingsError(
            f"{Path(path).name}: anti_cheat_mode is {exp.anti_cheat_mode!r}, "
            f"expected one of {ANTI_CHEAT_MODES}"
        )
    return exp
