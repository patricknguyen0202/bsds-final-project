"""Locust entry point for the stress runs.

``--run <name>`` picks ``locust/runs/<name>.yaml`` (or a path to a run file). The master,
or a standalone run, starts the orchestrator; workers run ``PlayerUser``. The load
shape steps through the run file's ``step_users``, holding each for ``step_hold_s``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from locust.runners import MasterRunner, WorkerRunner
from orchestrator import Orchestrator
from users import PlayerUser, on_assign

from locust import LoadTestShape, events
from testkit.loadgen import RunConfig, load_run, users_at
from testkit.settings import load_settings

__all__ = ["PlayerUser", "StepShape"]

RUNS_DIR = Path(__file__).resolve().parent / "runs"
RUN: dict[str, RunConfig] = {}  # the run file of this process


@events.init_command_line_parser.add_listener
def _add_arguments(parser: Any) -> None:
    parser.add_argument("--run", default="s1-calibration", help="run file name or path")


def _run_path(name: str) -> Path:
    path = Path(name)
    return path if path.suffix else RUNS_DIR / f"{name}.yaml"


@events.init.add_listener
def _init(environment: Any, **_: Any) -> None:
    run = load_run(_run_path(environment.parsed_options.run))
    RUN["run"] = run
    if not isinstance(environment.runner, MasterRunner):
        environment.runner.register_message("assign", on_assign)
    if not isinstance(environment.runner, WorkerRunner):
        orchestrator = Orchestrator(environment, run, load_settings(run.target))
        environment.events.test_start.add_listener(lambda **_: orchestrator.start())
        environment.events.test_stop.add_listener(lambda **_: orchestrator.stop())


class StepShape(LoadTestShape):
    def tick(self) -> tuple[int, float] | None:
        run = RUN.get("run")
        if run is None:
            return None
        users = users_at(run.step_users, run.step_hold_s, self.get_run_time())
        return None if users is None else (users, run.spawn_rate)
