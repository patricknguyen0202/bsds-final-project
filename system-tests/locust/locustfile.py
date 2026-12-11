"""Locust entry point for the stress runs.

``--run <name>`` picks ``locust/runs/<name>.yaml`` (or a path to a run file). The master,
or a standalone run, starts the orchestrator; workers run ``PlayerUser``. The load
shape spawns the run's peak users once and keeps them until the orchestrator is done.
The exit code is 0 only if the run completed as designed (``run_problem``), else 1.
``--run-time`` cuts a run short (exit code 1); Locust's warning that it is ignored with
a load shape does not apply here.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from locust.runners import MasterRunner, WorkerRunner
from orchestrator import Orchestrator
from users import PlayerUser, configure, on_assign, on_drop

from locust import LoadTestShape, events
from testkit.loadgen import load_run, peak_users
from testkit.settings import load_settings

__all__ = ["PlayerUser", "RunShape"]

RUNS_DIR = Path(__file__).resolve().parent / "runs"
STATE: dict[str, Any] = {}  # "run", and "orchestrator" on the master


@events.init_command_line_parser.add_listener
def _add_arguments(parser: Any) -> None:
    parser.add_argument("--run", default="smoke", help="run file name or path")


def _run_path(name: str) -> Path:
    path = Path(name)
    return path if path.suffix else RUNS_DIR / f"{name}.yaml"


@events.init.add_listener
def _init(environment: Any, **_: Any) -> None:
    run = load_run(_run_path(environment.parsed_options.run))
    STATE["run"] = run
    if not isinstance(environment.runner, MasterRunner):
        configure(run.target)
        environment.runner.register_message("assign", on_assign)
        environment.runner.register_message("drop", on_drop)
    if not isinstance(environment.runner, WorkerRunner):
        orchestrator = Orchestrator(environment, run, load_settings(run.target))
        STATE["orchestrator"] = orchestrator
        environment.events.test_start.add_listener(lambda **_: orchestrator.start())
        environment.events.test_stop.add_listener(lambda **_: orchestrator.stop())


@events.quitting.add_listener
def _exit_code(environment: Any, **_: Any) -> None:
    orchestrator = STATE.get("orchestrator")
    if orchestrator is None:
        return  # workers: the master's exit code is the one that counts
    problem = orchestrator.problem()
    if problem is None and environment.runner.exceptions:
        problem = f"{len(environment.runner.exceptions)} Python exception(s) in bot code"
    environment.process_exit_code = 1 if problem else 0
    if problem:
        logging.getLogger("orchestrator").error("exit code 1: %s", problem)


class RunShape(LoadTestShape):
    def tick(self) -> tuple[int, float] | None:
        run, orchestrator = STATE.get("run"), STATE.get("orchestrator")
        if run is None or orchestrator is None or orchestrator.done:
            return None
        # Locust ignores --run-time with a load shape, so the shape applies it itself
        run_time = self.runner.environment.parsed_options.run_time
        if run_time and self.get_run_time() >= run_time:
            return None
        return peak_users(run), run.spawn_rate
