"""Plain helpers for the Locust load generator (no Locust import).

- ``RunConfig`` / ``load_run``: one ``locust/runs/<name>.yaml`` file.
- ``AnswerTiming``: stress bots report a responseMs drawn uniformly from 300-2000 ms
  (so a big game's answers land within about 2 s).
- ``users_at``: the step load shape. ``max_users_under``: the S1 calibration result.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from testkit.settings import TARGETS, SettingsError, load_config

JOIN_MODES = ("direct",)  # the `directory` join mode is not written yet


@dataclass(frozen=True)
class AnswerTiming:
    min_response_ms: int = 300
    max_response_ms: int = 2000


@dataclass(frozen=True)
class DirectMode:
    """Join without the Directory, against Hao's stub: a random PIN on the target
    config's ``server.ws_url``."""

    host_token: str = "loadgen-host-token"  # the stub accepts any token
    first_question_after_s: float = 10
    question_interval_s: float = 20  # the stub sends no host_results, so `next` is timed


@dataclass(frozen=True)
class RunConfig:
    name: str
    ids: list[str]  # testing-doc IDs this run covers
    target: str  # config/<target>.yaml gives the server URLs
    join_mode: str
    capacity: int  # must equal the live /healthz capacity
    bots_per_game: int  # one game per run
    step_users: list[int]  # total users at each step
    step_hold_s: float  # how long each step lasts
    spawn_rate: float  # users started per second while a step ramps up
    answers: AnswerTiming = field(default_factory=AnswerTiming)
    direct: DirectMode | None = None
    cpu_target_percent: float = 70
    cpu_sample_s: float = 5


def load_run(path: Path) -> RunConfig:
    run = load_config(RunConfig, path)
    if run.target not in TARGETS:
        raise SettingsError(f"{path}: target {run.target!r}, expected one of {TARGETS}")
    if run.join_mode not in JOIN_MODES:
        raise SettingsError(f"{path}: join_mode {run.join_mode!r} is not written yet")
    if run.join_mode == "direct" and run.direct is None:
        raise SettingsError(f"{path}: direct mode needs a `direct` section")
    if max(run.step_users) > run.bots_per_game:
        raise SettingsError(f"{path}: more users than bots_per_game")
    return run


def users_at(step_users: list[int], step_hold_s: float, run_time_s: float) -> int | None:
    """Target user count at ``run_time_s``; None once the last step is over."""
    step = int(run_time_s // step_hold_s)
    return step_users[step] if step < len(step_users) else None


def max_users_under(samples: list[tuple[int, float]], cpu_limit: float) -> int:
    """S1: the most users one worker ran while its CPU stayed under ``cpu_limit`` percent.
    ``samples`` are (users on the worker, CPU percent)."""
    return max((users for users, cpu in samples if cpu < cpu_limit), default=0)
