"""Plain helpers for the Locust load generator (no Locust import).

- ``RunConfig`` / ``load_run``: one ``locust/runs/<name>.yaml`` file. A run is a list of
  steps; a step plays one or more games at the same time; steps run one after another.
- Slots: Locust spawns ``peak_users`` once. For each step, user ``i`` on worker ``w``
  takes slot ``i * worker_count + w``; slots map in order onto the step's games, and a
  user whose slot is past the step's total sits that step out.
- ``RetryProfile``: how bots retry a lookup or a WebSocket upgrade (``client`` copies
  Jared's ``BackendRouter``; ``backoff`` is exponential backoff with full jitter).
- ``AnswerTiming``: bots report a responseMs drawn uniformly from the given range, and
  skip a question (send no answer) with probability ``skip_rate``.
- ``max_users_under``: the S1 calibration result.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from testkit.settings import ROOT, TARGETS, SettingsError, load_config

QUIZ_DIR = ROOT / "fixtures" / "quizzes"
MAX_PLAYERS = 30_000  # POST /games maxPlayers limit
PLACEMENT_STRATEGIES = ("best_fit", "worst_fit", "round_robin")


@dataclass(frozen=True)
class AnswerTiming:
    min_response_ms: int = 300
    max_response_ms: int = 2000
    skip_rate: float = 0.0  # share of questions a bot does not answer


@dataclass(frozen=True)
class GameSpec:
    players: int
    count: int = 1  # this many games of this size


@dataclass(frozen=True)
class RejoinStorm:
    """After question ``after_question`` (1-based), ``fraction`` of the game's bots drop
    their socket at once and rejoin; the host waits ``wait_s`` before ``next``."""

    after_question: int
    fraction: float
    wait_s: float


@dataclass(frozen=True)
class Step:
    name: str
    games: list[GameSpec]
    pass_fail: bool = False  # the report marks the doc's targets as PASS or FAIL
    retry: str | None = None  # overrides the run's
    join_window_s: float | None = None  # overrides the run's
    rejoin_storm: RejoinStorm | None = None
    create_gap_s: float = 0  # pause between game creates
    answers: AnswerTiming | None = None  # replaces the run's


@dataclass(frozen=True)
class RunConfig:
    name: str
    ids: list[str]  # testing-doc IDs this run covers
    target: str  # config/<target>.yaml
    capacity: int  # every game server's /healthz capacity must equal this
    quiz: str  # fixtures/quizzes/<quiz>.json
    spawn_rate: float  # users started per second while Locust spawns the run's users
    steps: list[Step]
    answers: AnswerTiming = field(default_factory=AnswerTiming)
    retry: str = "client"
    join_window_s: float = 60  # each bot starts its join at a random time in [0, window]
    results_pause_s: float = 3  # host waits this long after host_results before `next`
    cpu_target_percent: float = 70  # S1
    cpu_sample_s: float = 5  # S1
    placement_strategy: str | None = None  # S8: recorded only; the Directory is set apart


def load_run(path: Path) -> RunConfig:
    run = load_config(RunConfig, path)
    name = Path(path).name

    def bad(msg: str) -> SettingsError:
        return SettingsError(f"{name}: {msg}")

    if run.target not in TARGETS:
        raise bad(f"target {run.target!r}, expected one of {TARGETS}")
    if not quiz_path(run.quiz).is_file():
        raise bad(f"no quiz fixture {quiz_path(run.quiz)}")
    check_answers(run.answers, bad)
    if run.placement_strategy not in (None, *PLACEMENT_STRATEGIES):
        raise bad(f"placement_strategy {run.placement_strategy!r}")
    retry_profile(run.retry)
    if not run.steps:
        raise bad("no steps")
    if len({s.name for s in run.steps}) != len(run.steps):
        raise bad("step names must be unique")
    for step in run.steps:
        if not step.games:
            raise bad(f"step {step.name}: no games")
        for g in step.games:
            if not 1 <= g.players <= MAX_PLAYERS or g.count < 1:
                raise bad(f"step {step.name}: players 1 to {MAX_PLAYERS} and count >= 1")
        if step.retry is not None:
            retry_profile(step.retry)
        if step.answers is not None:
            check_answers(step.answers, bad)
        storm = step.rejoin_storm
        if storm and not (0 < storm.fraction <= 0.5 and storm.after_question >= 1):
            raise bad(f"step {step.name}: rejoin_storm needs 0 < fraction <= 0.5")
    return run


def check_answers(answers: AnswerTiming, bad: Callable[[str], SettingsError]) -> None:
    if not 0 <= answers.min_response_ms <= answers.max_response_ms:
        raise bad("answers: need 0 <= min_response_ms <= max_response_ms")
    if not 0 <= answers.skip_rate < 1:
        raise bad("answers: need 0 <= skip_rate < 1")


def quiz_path(quiz: str) -> Path:
    return QUIZ_DIR / f"{quiz}.json"


def load_quiz(quiz: str) -> dict[str, Any]:
    return json.loads(quiz_path(quiz).read_text(encoding="utf-8"))


# ---- steps, games and slots ----


def game_sizes(step: Step) -> list[int]:
    """Players of each game in the step, ``count`` expanded, in order."""
    return [g.players for g in step.games for _ in range(g.count)]


def step_total(step: Step) -> int:
    return sum(game_sizes(step))


def peak_users(run: RunConfig) -> int:
    """Users Locust spawns for the run: the largest step total."""
    return max(step_total(s) for s in run.steps)


def step_retry(run: RunConfig, step: Step) -> str:
    return step.retry or run.retry


def step_join_window_s(run: RunConfig, step: Step) -> float:
    return step.join_window_s if step.join_window_s is not None else run.join_window_s


def step_answers(run: RunConfig, step: Step) -> AnswerTiming:
    return step.answers or run.answers


def slot_of(user_index: int, worker_index: int, worker_count: int) -> int:
    return user_index * worker_count + worker_index


def game_for_slot(slot: int, sizes: list[int]) -> int | None:
    """Index of the game that ``slot`` plays in (games filled in order), or None if the
    slot is past the step's total."""
    for i, size in enumerate(sizes):
        if slot < size:
            return i
        slot -= size
    return None


# ---- retry profiles ----


@dataclass(frozen=True)
class RetryProfile:
    """How a bot retries a lookup or a WebSocket upgrade after 429, 5xx or no answer."""

    name: str
    max_retries: int
    exponential: bool  # False: wait Retry-After, or default_wait_s if there is none
    default_wait_s: float = 1.0
    base_s: float = 0.5  # exponential: wait in [0, min(cap_s, base_s * 2 ** (retry - 1))]
    cap_s: float = 8.0
    give_up_s: float | None = None  # no retry whose wait would end past this many seconds


RETRY_PROFILES = {
    p.name: p
    for p in (
        RetryProfile("client", max_retries=5, exponential=False),
        RetryProfile("backoff", max_retries=5, exponential=True, give_up_s=30),
    )
}


def retry_profile(name: str) -> RetryProfile:
    try:
        return RETRY_PROFILES[name]
    except KeyError:
        raise SettingsError(f"retry {name!r}, expected one of {sorted(RETRY_PROFILES)}") from None


def next_wait(profile: RetryProfile, retry: int, retry_after: float | None) -> float:
    """Seconds to wait before retry number ``retry`` (1 for the first retry).

    ``client``: the server's Retry-After, or ``default_wait_s``. ``backoff``: full jitter,
    with Retry-After as the minimum.
    """
    if not profile.exponential:
        return retry_after if retry_after is not None else profile.default_wait_s
    ceiling = min(profile.cap_s, profile.base_s * 2 ** (retry - 1))
    return max(random.uniform(0, ceiling), retry_after or 0.0)


# ---- S1 ----


def max_users_under(samples: list[tuple[int, float]], cpu_limit: float) -> int:
    """S1: the most bots one worker ran while every sample at that load stayed under
    ``cpu_limit`` percent. ``samples`` are (bots per worker, CPU percent)."""
    worst: dict[int, float] = {}
    for users, cpu in samples:
        worst[users] = max(cpu, worst.get(users, cpu))
    return max((users for users, cpu in worst.items() if cpu < cpu_limit), default=0)
