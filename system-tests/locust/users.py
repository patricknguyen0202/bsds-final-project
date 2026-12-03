"""``PlayerUser``: one stress bot (runs on the Locust workers).

It waits for the orchestrator's assignment, takes a slot in the run's one game, joins
(direct mode: straight to the game server's ``ws_url``), then answers every question with the run's
answer timing until ``final`` or the end of the run. A dropped socket is reported as a
``disconnect`` failure and the bot stops (auto-rejoin is not written yet).
"""

from __future__ import annotations

import itertools
import random
import time
from typing import Any

import gevent
from events import fire
from gevent.event import Event
from locust.exception import StopUser

from locust import User, constant, task
from testkit import messages as m
from testkit.loadgen import AnswerTiming
from testkit.transport.aio import SocketClosed, UpgradeRejected
from testkit.transport.sync import SyncGameSocket

ASSIGN_TIMEOUT_S = 120
JOIN_TIMEOUT_S = 10
ACK_TIMEOUT_S = 5
IDLE_TIMEOUT_S = 60  # how long a bot waits for the next message before checking again

# Set by the orchestrator's "assign" message, once per worker process.
ASSIGNMENT: dict[str, Any] = {}
ASSIGNED = Event()


def on_assign(environment: Any, msg: Any, **_: Any) -> None:
    ASSIGNMENT.update(msg.data)
    ASSIGNED.set()


class PlayerUser(User):
    wait_time = constant(1)
    _numbers = itertools.count()  # user index on this worker

    def on_start(self) -> None:
        self.index = next(PlayerUser._numbers)
        self.rng = random.Random()
        self.sock: SyncGameSocket | None = None

    def on_stop(self) -> None:
        if self.sock is not None:
            self.sock.close()

    @task
    def play(self) -> None:
        if not ASSIGNED.wait(ASSIGN_TIMEOUT_S):
            fire(self.environment, "join", 0, "NO_ASSIGNMENT")
            raise StopUser()
        a = ASSIGNMENT
        worker = getattr(self.environment.runner, "worker_index", 0)
        # Workers take turns, so slots fill in order however many users each one runs
        if self.index * a["worker_count"] + worker >= a["bots"]:
            raise StopUser()  # more users than slots: this one sits out
        self.join(a["ws_url"], a["pin"], f"bot-{worker}-{self.index}")
        self.answer_loop(AnswerTiming(**a["answers"]))

    def join(self, ws_url: str, pin: str, username: str) -> None:
        start = time.monotonic()
        error = None
        try:
            self.sock = SyncGameSocket.connect(ws_url, name=username)
            self.sock.send(m.join(pin, username))
            reply = self.sock.expect(("joined", "error"), JOIN_TIMEOUT_S).msg
            if reply["type"] == "error":
                error = f"ERROR_{reply.get('code')}"
        except UpgradeRejected as e:
            error = f"WS_{e.status}"
        except SocketClosed as e:
            error = f"CLOSE_{e.info.code}"
        except TimeoutError:
            error = "TIMEOUT"
        except Exception as e:  # noqa: BLE001 - refused, reset, closed while sending
            error = type(e).__name__
        fire(self.environment, "join", (time.monotonic() - start) * 1000, error)
        if error:
            raise StopUser()

    def answer_loop(self, timing: AnswerTiming) -> None:
        assert self.sock is not None
        while True:
            try:
                got = self.sock.recv(IDLE_TIMEOUT_S)
            except TimeoutError:
                continue
            except SocketClosed as e:
                fire(self.environment, "disconnect", 0, f"CLOSE_{e.info.code}")
                raise StopUser() from None
            if got.type == "final":
                raise StopUser()
            if got.type == "question":
                fire(self.environment, "question_delivery", got.recv_wall_ms - got.msg["sentAt"])
                self.answer(got, timing)

    def answer(self, question: Any, timing: AnswerTiming) -> None:
        """Wait ``responseMs`` after the question arrived, answer, and time the ack."""
        assert self.sock is not None
        response_ms = self.rng.randint(timing.min_response_ms, timing.max_response_ms)
        choice = self.rng.randrange(4)  # direct mode: Hao's stub has no answer key
        gevent.sleep(max(0.0, question.recv_mono + response_ms / 1000 - time.monotonic()))
        sent = self.sock.send(m.answer(question.msg["qIndex"], choice, response_ms))
        try:
            reply = self.sock.expect(("answer_ack", "error"), ACK_TIMEOUT_S)
        except TimeoutError:
            fire(self.environment, "answer_ack", ACK_TIMEOUT_S * 1000, "TIMEOUT")
            return
        except SocketClosed:
            return  # reported by answer_loop
        error = f"ERROR_{reply.msg.get('code')}" if reply.type == "error" else None
        fire(self.environment, "answer_ack", (reply.recv_mono - sent) * 1000, error)
