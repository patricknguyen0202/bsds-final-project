"""``Orchestrator``: runs in the Locust master (or a standalone run), never on workers.

Per run:

1. Seed the run's quiz in DynamoDB; wait until Locust has spawned the run's users.
2. For each step:
   - create the step's games with ``POST /games`` (503 NO_CAPACITY: wait Retry-After,
     at most 5 attempts); check each server's ``/healthz`` capacity equals the run
     file's; read ``Servers.reserved``;
   - claim every game with its ``hostToken``; send ``assign`` to every worker;
   - play each game in its own greenlet: ``start`` once the lobby is full (or the join
     window plus 60 s has passed), then per question wait for ``host_results``, send
     ``drop`` to the workers if the step has a rejoin storm after this question, pause,
     ``next``; after ``final``, fetch the results and read ``Servers.reserved`` again;
   - sample ``/healthz`` of every server in use every 5 s.
3. Delete the quiz, write ``results/<run_id>/orchestrator.json`` and set ``done`` (the
   load shape then stops the run).

``completed`` is set only when every step finished; Locust's exit code comes from
``run_problem`` (0: the run completed as designed, 1: it did not).

Worker CPU comes from Locust's worker reports during the whole run. A sample counts
for S1 (``settled``) once its step has been playing for ``SETTLE_S`` and until the
step ends. S1's result is the most bots per worker whose settled samples all stayed
under ``cpu_target_percent``.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any

import gevent
from locust.runners import CPU_MONITOR_INTERVAL, HEARTBEAT_INTERVAL

from testkit import messages as m
from testkit.http_client import NO_RESPONSE, DirectoryClient, healthz, healthz_url, retryable
from testkit.loadgen import (
    RunConfig,
    Step,
    game_sizes,
    load_quiz,
    max_users_under,
    peak_users,
    retry_profile,
    step_answers,
    step_join_window_s,
    step_retry,
)
from testkit.settings import Settings, directory_url_missing
from testkit.transport.sync import SyncGameSocket, now_ms
from testkit.whitebox.dynamo import DynamoInspector

log = logging.getLogger("orchestrator")

# Each Locust CPU reading is the average over the previous CPU_MONITOR_INTERVAL s. For
# a reading to belong wholly to a load, the load must hold for up to one full interval
# before the reading's window starts, one more interval until the reading is taken,
# and one HEARTBEAT_INTERVAL until the worker reports it: 21 s in all.
SETTLE_S = 2 * CPU_MONITOR_INTERVAL + HEARTBEAT_INTERVAL
# Locust's first CPU reading is always 0.0 (psutil has no baseline yet).
FIRST_REAL_CPU_S = 2 * CPU_MONITOR_INTERVAL

CREATE_ATTEMPTS = 5
CREATE_RETRY_S = 2.0  # between create attempts when there is no Retry-After
NO_CAPACITY_WAIT_S = 60.0  # 503 NO_CAPACITY without Retry-After
CLAIM_TIMEOUT_S = 10
LOBBY_EXTRA_S = 60  # wait this long past the join window for a full lobby
QUESTION_EXTRA_S = 30  # wait this long past a question's time limit for host_results
RESULTS_FETCH_S = 30
HEALTHZ_SAMPLE_S = 5
SPAWN_EXTRA_S = 120


class RunError(Exception):
    """Stops the run with a plain message (no traceback)."""


@dataclass
class Game:
    players: int
    pin: str
    ws_url: str
    host_token: str
    server_id: str | None = None
    host: SyncGameSocket | None = None
    record: dict[str, Any] = field(default_factory=dict)


@dataclass
class StepState:
    number: int
    step: Step
    bots_per_worker: int = 0
    playing_since: float | None = None  # monotonic, the step's first `start`
    ended: bool = False
    record: dict[str, Any] = field(default_factory=dict)


def run_problem(completed: bool, error: str | None, steps: list[dict[str, Any]]) -> str | None:
    """Why the run did not complete as designed, or None if it did. Bot-level failures
    are not counted here: report.py judges them against the targets."""
    if error:
        return f"run stopped: {error}"
    if not completed:
        return "run did not finish (stopped before the last step ended)"
    for step in steps:
        if step.get("error"):
            return f"step {step.get('name')}: {step['error']}"
    for step in steps:
        for game in step.get("games", []):
            if game.get("error"):
                name, players = step.get("name"), game.get("players")
                return f"step {name}, game of {players} players: {game['error']}"
    return None


class Orchestrator:
    def __init__(self, env: Any, run: RunConfig, settings: Settings) -> None:
        self.env, self.run, self.settings = env, run, settings
        self.directory = DirectoryClient(settings.directory.url)
        self.dynamo = DynamoInspector(settings.dynamodb)
        self.done = False  # read by the load shape
        self.completed = False  # every step finished (set only at the end of _main)
        self.quiz_id: str | None = None
        self.questions = len(load_quiz(run.quiz)["questions"])
        self.steps: list[dict[str, Any]] = []
        self.cpu: list[dict[str, Any]] = []
        self.current: StepState | None = None
        self.error: str | None = None
        self.started = 0.0
        self._hosts: list[SyncGameSocket] = []
        self._greenlets: list[gevent.Greenlet] = []
        self._stopped = False

    # ---- Locust hooks ----

    def start(self) -> None:
        self.started = time.monotonic()
        self._greenlets = [gevent.spawn(self._main), gevent.spawn(self._sample_cpu)]

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        gevent.killall(self._greenlets)
        self._close_hosts()
        if self.quiz_id is not None:
            try:
                self.dynamo.delete_quiz(self.quiz_id)
            except Exception as e:  # noqa: BLE001 - recorded, the results still get written
                log.warning("could not delete quiz %s: %s", self.quiz_id, e)
        self._write_results()
        self.directory.close()

    def problem(self) -> str | None:
        """Why the run did not complete as designed (exit code 1), or None."""
        return run_problem(self.completed, self.error, self.steps)

    # ---- the run ----

    def _main(self) -> None:
        try:
            if directory_url_missing(self.settings):  # before anything is written
                raise RunError(
                    "config/aws.yaml: directory.url is a placeholder; set DIRECTORY_URL"
                    " (printed at the end of aws_deploy.sh)"
                )
            self._seed_quiz()
            self._wait_for_users()
            for number, step in enumerate(self.run.steps, 1):
                self._play_step(number, step)
            self.completed = True
        except gevent.GreenletExit:
            raise
        except RunError as e:
            self.error = str(e)
            log.error("run stopped: %s", e)
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
            log.exception("run stopped")
        finally:
            self.done = True

    def _seed_quiz(self) -> None:
        try:
            self.quiz_id = self.dynamo.put_quiz(load_quiz(self.run.quiz), self.run.quiz)
        except Exception as e:
            where = self.settings.dynamodb.endpoint_url or "AWS"
            raise RunError(f"could not seed the quiz in DynamoDB ({where}): {e}") from e

    def _wait_for_users(self) -> None:
        peak = peak_users(self.run)
        timeout = peak / self.run.spawn_rate + SPAWN_EXTRA_S
        deadline = time.monotonic() + timeout
        while self.env.runner.user_count < peak:
            if time.monotonic() > deadline:
                raise RunError(
                    f"only {self.env.runner.user_count} of {peak} users after {timeout:.0f} s"
                )
            gevent.sleep(1)
        log.info("%d users spawned on %d worker(s)", peak, self._worker_count())

    def _worker_count(self) -> int:
        return max(getattr(self.env.runner, "worker_count", 1), 1)

    # ---- one step ----

    def _play_step(self, number: int, step: Step) -> None:
        state = StepState(number, step)
        state.record = {"name": step.name, "number": number, "games": [], "healthz": []}
        self.steps.append(state.record)
        self.current = state
        log.info("step %d (%s): creating %d game(s)", number, step.name, len(game_sizes(step)))
        state.record["started_ms"] = now_ms()
        games = self._create_games(step, state.record)
        games = [g for g in games if self._prepare(g)]
        if not games:
            state.record["error"] = "no game could be created and claimed"
            state.ended = True
            return
        state.bots_per_worker = round(sum(g.players for g in games) / self._worker_count())
        window = step_join_window_s(self.run, step)
        self.env.runner.send_message("assign", self._assignment(state, games, window))
        state.record["assigned_ms"] = now_ms()
        sampler = gevent.spawn(self._sample_healthz, games, state.record["healthz"])
        players = [gevent.spawn(self._play_game, state, g, window) for g in games]
        timeout = window + LOBBY_EXTRA_S + QUESTION_EXTRA_S * self.questions + 120
        gevent.joinall(players, timeout=timeout)
        if any(not p.dead for p in players):
            state.record["error"] = f"step timeout after {timeout:.0f} s"
            gevent.killall(players)
        sampler.kill()
        state.ended = True
        state.record["ended_ms"] = now_ms()
        for g in games:
            if g.host is not None:
                g.host.close()

    def _assignment(self, state: StepState, games: list[Game], window: float) -> dict[str, Any]:
        return {
            "step": state.number,
            "step_name": state.step.name,
            "run_id": self.settings.run_id,
            "directory_url": self.settings.directory.url,  # workers use the master's URL
            "worker_count": self._worker_count(),
            "games": [{"pin": g.pin, "ws_url": g.ws_url, "players": g.players} for g in games],
            "retry": step_retry(self.run, state.step),
            "join_window_s": window,
            "answers": dataclasses.asdict(step_answers(self.run, state.step)),
        }

    def _create_games(self, step: Step, record: dict[str, Any]) -> list[Game]:
        games = []
        for i, players in enumerate(game_sizes(step)):
            if i and step.create_gap_s:
                gevent.sleep(step.create_gap_s)
            game = self._create(players)
            record["games"].append(game.record if isinstance(game, Game) else game)
            if isinstance(game, Game):
                games.append(game)
        return games

    def _create(self, players: int) -> Game | dict[str, Any]:
        """A created game, or the record of one that could not be created."""
        record: dict[str, Any] = {"players": players, "create_attempts": 0, "create_503": 0}
        assert self.quiz_id is not None
        for attempt in range(1, CREATE_ATTEMPTS + 1):
            record["create_attempts"] = attempt
            res = self.directory.create_game(self.quiz_id, players)
            if res.status == 201:
                body = res.body
                record.update(pin=body["pin"], gameId=body["gameId"], wsUrl=body["wsUrl"])
                record["created_ms"] = now_ms()
                game = Game(players, body["pin"], body["wsUrl"], body["hostToken"])
                game.record = record
                return game
            if not retryable(res.status):
                raise RunError(f"POST /games answered {res.status}: {res.body}")
            if res.status == 503:
                record["create_503"] += 1
                wait = res.retry_after or NO_CAPACITY_WAIT_S
            else:
                wait = res.retry_after or CREATE_RETRY_S
            record["last_status"] = res.status
            record["last_body"] = res.body
            if attempt < CREATE_ATTEMPTS:
                gevent.sleep(wait)
        if record.get("last_status") == NO_RESPONSE:
            raise RunError(
                f"Directory not reachable at {self.settings.directory.url}: {record['last_body']}"
            )
        record["error"] = f"not created after {CREATE_ATTEMPTS} attempts"
        log.warning("game of %d players not created: %s", players, record.get("last_body"))
        return record

    def _prepare(self, game: Game) -> bool:
        """Check the server's capacity, read Servers.reserved, claim the game."""
        live = healthz(healthz_url(game.ws_url))
        capacity = live.body.get("capacity") if isinstance(live.body, dict) else None
        if capacity != self.run.capacity:
            raise RunError(
                f"{game.ws_url}: /healthz capacity {capacity}, run file expects {self.run.capacity}"
            )
        row = self.dynamo.game(game.pin) or {}
        game.server_id = row.get("serverId")
        game.record["serverId"] = game.server_id
        game.record["reserved_after_create"] = self._reserved(game.server_id)
        try:
            game.host = SyncGameSocket.connect(game.ws_url, name=f"host-{game.pin}")
            self._hosts.append(game.host)
            game.host.send(m.host_claim(game.pin, game.host_token))
            game.host.expect("claimed", CLAIM_TIMEOUT_S)
        except Exception as e:  # noqa: BLE001 - recorded, the game is left out
            game.record["error"] = f"claim failed: {type(e).__name__}: {e}"
            log.warning("game %s: %s", game.pin, game.record["error"])
            return False
        game.record["claimed_ms"] = now_ms()
        return True

    def _reserved(self, server_id: str | None) -> int | None:
        row = self.dynamo.server(server_id) if server_id else None
        return row.get("reserved") if row else None

    # ---- one game ----

    def _play_game(self, state: StepState, game: Game, window: float) -> None:
        rec = game.record
        try:
            self._play(state, game, window)
        except gevent.GreenletExit:
            raise
        except Exception as e:  # noqa: BLE001 - recorded per game; other games go on
            rec["error"] = f"{type(e).__name__}: {e}"
            log.warning("game %s: %s", game.pin, rec["error"])
        if game.host is not None:
            game.host.close()
        rec["results"] = self._fetch_results(game.pin)
        rec["reserved_after_end"] = self._reserved(game.server_id)

    def _play(self, state: StepState, game: Game, window: float) -> None:
        host, rec = game.host, game.record
        assert host is not None
        lobby = self._wait_for_lobby(host, game.players, window + LOBBY_EXTRA_S)
        rec["lobby_player_count"] = lobby
        storm = state.step.rejoin_storm
        rec["questions"] = questions = []
        command = m.start()
        while True:
            sent_ms, sent = now_ms(), host.send(command)
            if state.playing_since is None:
                state.playing_since = time.monotonic()
                state.record["playing_ms"] = sent_ms
            if command["type"] == "start":
                rec["start_ms"] = sent_ms
            reply = host.expect(("host_question", "final"), QUESTION_EXTRA_S)
            if reply.type == "final":
                break
            hq = reply.msg
            q: dict[str, Any] = {
                "qIndex": hq["qIndex"],
                "sent_ms": sent_ms,
                "host_question_ms": round((reply.recv_mono - sent) * 1000, 1),
            }
            questions.append(q)
            hr = host.expect("host_results", hq["timeLimitMs"] / 1000 + QUESTION_EXTRA_S)
            q["host_results_ms"] = hr.recv_wall_ms
            for key in ("answered", "playerCount", "closedBy", "distribution"):
                q[key] = hr.msg.get(key)
            if storm and len(questions) == storm.after_question:
                drop = {"step": state.number, "pin": game.pin, "fraction": storm.fraction}
                self.env.runner.send_message("drop", drop)
                q["storm_sent_ms"] = now_ms()
                gevent.sleep(storm.wait_s)
            gevent.sleep(self.run.results_pause_s)
            command = m.next_()
        final = reply.msg
        rec["final"] = {
            "received_ms": reply.recv_wall_ms,
            "reason": final.get("reason"),
            "playerCount": final.get("playerCount"),
            "leaderboard": final.get("leaderboard"),
        }

    def _wait_for_lobby(self, host: SyncGameSocket, players: int, timeout: float) -> int:
        """The lobby's playerCount once it reaches ``players`` or ``timeout`` passes."""
        count = 0
        deadline = time.monotonic() + timeout
        while count < players and time.monotonic() < deadline:
            try:
                lobby = host.expect("lobby", min(5.0, max(0.1, deadline - time.monotonic())))
            except TimeoutError:
                continue
            count = lobby.msg.get("playerCount", count)
        if count == 0:
            raise RunError("no player joined")  # `start` would be refused with WRONG_PHASE
        return count

    def _fetch_results(self, pin: str) -> dict[str, Any]:
        deadline = time.monotonic() + RESULTS_FETCH_S
        while True:
            res = self.directory.results(pin, 100)
            if res.status == 200 or time.monotonic() > deadline:
                return {"status": res.status, "body": res.body, "fetched_ms": now_ms()}
            gevent.sleep(2)

    # ---- samplers ----

    def _sample_healthz(self, games: list[Game], out: list[dict[str, Any]]) -> None:
        servers = {healthz_url(g.ws_url): g.server_id for g in games}
        while True:
            for url, server_id in servers.items():
                res = healthz(url)
                body = res.body if isinstance(res.body, dict) else {}
                out.append({
                    "time_ms": now_ms(),
                    "serverId": body.get("serverId", server_id),
                    "status": res.status,
                    "connections": body.get("connections"),
                    "reserved": body.get("reserved"),
                    "activeGames": body.get("activeGames"),
                })  # fmt: skip
            gevent.sleep(HEALTHZ_SAMPLE_S)

    def _sample_cpu(self) -> None:
        runner = self.env.runner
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
            state = self.current
            settled = (
                state is not None
                and not state.ended
                and state.playing_since is not None
                and now - state.playing_since >= SETTLE_S
                and now - self.started >= FIRST_REAL_CPU_S
            )
            for worker, users, cpu in samples:
                self.cpu.append({
                    "time_ms": now_ms(),
                    "worker": worker,
                    "users": users,
                    "cpu": cpu,
                    "step": state.step.name if state else None,
                    "bots_per_worker": state.bots_per_worker if state else 0,
                    "settled": settled,
                })  # fmt: skip

    # ---- results ----

    def _close_hosts(self) -> None:
        for host in self._hosts:
            host.close()

    def _write_results(self) -> None:
        retries = {step_retry(self.run, s) for s in self.run.steps}
        out: dict[str, Any] = {
            "run": dataclasses.asdict(self.run),
            "run_id": self.settings.run_id,
            "target": self.settings.target,
            "directory": self.settings.directory.url,
            "retry_profiles": {r: dataclasses.asdict(retry_profile(r)) for r in sorted(retries)},
            "worker_count": self._worker_count(),
            "quiz_id": self.quiz_id,
            "error": self.error,
            "completed": self.completed,
            "steps": self.steps,
            "worker_cpu": self.cpu,
        }
        if "S1" in self.run.ids:
            limit = self.run.cpu_target_percent
            settled = [(s["bots_per_worker"], s["cpu"]) for s in self.cpu if s["settled"]]
            out["s1"] = {
                "cpu_target_percent": limit,
                "bots_per_worker_under_target": max_users_under(settled, limit),
            }
        path = self.settings.results_dir / "orchestrator.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(out, indent=1), encoding="utf-8")
        log.info("wrote %s", path)
