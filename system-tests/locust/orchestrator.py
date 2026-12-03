"""``Orchestrator``: runs in the Locust master (or a standalone run), never on workers.

Direct join mode (Hao's stub):

1. Refuses to start unless the live ``/healthz`` capacity equals the run file's.
2. Opens the host socket on the target config's ``server.ws_url`` and claims a random
   PIN with any token.
3. Sends the assignment (PIN, ``ws_url``, bots, answer timing) to every worker.
4. Presses ``start`` after ``first_question_after_s``, then ``next`` every
   ``question_interval_s`` (the stub sends no ``host_results`` to wait for).
5. Samples each worker's CPU and user count from Locust's worker reports. A sample
   counts as settled once the worker's user count has held long enough for Locust to
   have measured CPU at that count.

At the end it writes ``results/<run_id>/locust-<run>.json``: the questions sent (with
the stub's ``queued`` count), the CPU samples and, for S1, the most users one worker
ran under ``cpu_target_percent`` (settled samples only).
"""

from __future__ import annotations

import dataclasses
import json
import logging
import random
import time
from typing import Any

import gevent
from locust.runners import CPU_MONITOR_INTERVAL, HEARTBEAT_INTERVAL

from testkit import messages as m
from testkit.http_client import healthz
from testkit.loadgen import RunConfig, max_users_under
from testkit.settings import Settings
from testkit.transport.sync import SyncGameSocket

log = logging.getLogger("orchestrator")

# Each Locust CPU reading is the average over the previous CPU_MONITOR_INTERVAL s. For
# a reading to belong wholly to a user count, the count must hold for up to one full
# interval before the reading's window starts, one more interval until the reading is
# taken, and one HEARTBEAT_INTERVAL until the worker reports it: 21 s in all. Earlier
# samples may pair new users with the old load.
SETTLE_S = 2 * CPU_MONITOR_INTERVAL + HEARTBEAT_INTERVAL
# Locust's first CPU reading is always 0.0 (psutil has no baseline yet), so nothing
# before the second reading counts either.
FIRST_REAL_CPU_S = 2 * CPU_MONITOR_INTERVAL


class Orchestrator:
    def __init__(self, env: Any, run: RunConfig, settings: Settings) -> None:
        self.env, self.run, self.settings = env, run, settings
        self.host: SyncGameSocket | None = None
        self.pin: str | None = None
        self.questions: list[dict[str, Any]] = []
        self.cpu: list[dict[str, Any]] = []
        self.started = 0.0
        self._greenlets: list[gevent.Greenlet] = []

    def start(self) -> None:
        self.started = time.monotonic()
        self._greenlets = [gevent.spawn(self._host_game), gevent.spawn(self._sample_cpu)]

    def stop(self) -> None:
        gevent.killall(self._greenlets)
        if self.host is not None:
            self.host.close()
        self._write_results()

    def _elapsed(self) -> float:
        return round(time.monotonic() - self.started, 1)

    # ---- the game ----

    def _host_game(self) -> None:
        try:
            self._check_capacity()
            direct = self.run.direct
            assert direct is not None
            ws_url = self.settings.server.ws_url
            self.pin = f"{random.randrange(10**6):06d}"
            self.host = SyncGameSocket.connect(ws_url, name="host")
            self.host.send(m.host_claim(self.pin, direct.host_token))
            self.host.expect("claimed", 10)
            self.env.runner.send_message("assign", self._assignment(ws_url))
            log.info("game %s claimed; assignment sent", self.pin)
            gevent.sleep(direct.first_question_after_s)
            command = m.start()
            while True:
                sent = self.host.send(command)
                hq = self.host.expect("host_question", 10)
                self.questions.append({
                    "time_s": self._elapsed(),
                    "qIndex": hq.msg["qIndex"],
                    "queued": hq.msg.get("queued"),  # stub only: sockets the question went to
                    "host_question_ms": round((hq.recv_mono - sent) * 1000, 1),
                })  # fmt: skip
                command = m.next_()
                gevent.sleep(direct.question_interval_s)
        except gevent.GreenletExit:
            raise
        except Exception:
            log.exception("orchestrator stopped the run")
            self.env.runner.quit()

    def _check_capacity(self) -> None:
        live = healthz(self.settings.server.http_url).body or {}
        if live.get("capacity") != self.run.capacity:
            raise RuntimeError(
                f"/healthz capacity {live.get('capacity')}, run file expects {self.run.capacity}"
            )

    def _assignment(self, ws_url: str) -> dict[str, Any]:
        return {
            "pin": self.pin,
            "ws_url": ws_url,
            "bots": self.run.bots_per_game,
            "worker_count": max(getattr(self.env.runner, "worker_count", 1), 1),
            "answers": dataclasses.asdict(self.run.answers),
        }

    # ---- worker CPU ----

    def _sample_cpu(self) -> None:
        runner = self.env.runner
        since: dict[str, tuple[int, float]] = {}  # worker -> (users, when that count began)
        while True:
            gevent.sleep(self.run.cpu_sample_s)
            nodes = getattr(runner, "clients", None)
            if nodes is None:  # standalone run: this process is the only worker
                samples = [("local", runner.user_count, runner.current_cpu_usage)]
            else:
                samples = [
                    (n.id, sum(n.user_classes_count.values()), n.cpu_usage) for n in nodes.values()
                ]
            now = time.monotonic()
            for worker, users, cpu in samples:
                if since.get(worker, (None, 0.0))[0] != users:
                    since[worker] = (users, now)
                self.cpu.append({
                    "time_s": self._elapsed(),
                    "worker": worker,
                    "users": users,
                    "cpu": cpu,
                    "settled": now - since[worker][1] >= SETTLE_S
                    and now - self.started >= FIRST_REAL_CPU_S,
                })  # fmt: skip

    # ---- results ----

    def _write_results(self) -> None:
        limit = self.run.cpu_target_percent
        summary = {
            "run": self.run.name,
            "ids": self.run.ids,
            "run_id": self.settings.run_id,
            "pin": self.pin,
            "cpu_target_percent": limit,
            "bots_per_worker_under_target": max_users_under(
                [(s["users"], s["cpu"]) for s in self.cpu if s["settled"]], limit
            ),
            "questions": self.questions,
            "worker_cpu": self.cpu,
        }
        out = self.settings.results_dir / f"locust-{self.run.name}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(summary, indent=1), encoding="utf-8")
        log.info("wrote %s", out)
