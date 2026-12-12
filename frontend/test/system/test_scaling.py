"""S9 Simple scaling test (aws only): create games that force the fleet to scale out, measure how
long each host waits for a playable game, finish the games, and watch the fleet scale back in.

Scaling follows reserved slots, not connected players (specs/fleet-manager.yaml), so a game's
maxPlayers is what fills a server. That lets these scenarios scale the fleet with only a few
real players per game. With C = the servers' capacity:

  gradual  9 games of C/4 slots, one every 15 s. Four fit on a server, so the fleet steps up
           one server at a time while the spare keeps hosts from waiting.
  burst    3 games of C slots (at most 30,000) at the same moment. Only one fits the spare;
           the other hosts get 503 NO_CAPACITY until new servers boot. Worst-case host delay.
  max      2 games of 30,000 slots (the maximum a game may reserve), the first with
           --scale-max-bots real players. Needs C >= 30,000 (the default t3.large deploy).

Run the small scenarios on a `--small` deploy (capacity 3,000, so games of 750 and 3,000 players
scale the fleet), and `max` on a default deploy. To see scale-in sooner, deploy the Fleet Manager
with FLEET_SETTINGS='{empty_before_drain_sec=120}' (see server/scripts/aws_deploy.sh).

Each scenario saves results/<run>/scaling/<name>.json: per-host timings, a 5-second fleet
timeline, CloudWatch series (Quiz/FleetManager, AWS/AutoScaling, EC2 CPU) and the group's
scaling activities. report.py draws them.
"""
import asyncio
import json
import math
import os
import random
import time

import pytest

from fleetstats import scale_out_events
from harness import Game, terraform_output
from clock import now

pytestmark = pytest.mark.scaling

MAX_GAME_PLAYERS = 30000
BOT_JOIN_BATCH = 50
STEADY_TIMEOUT_SEC = 30 * 60


@pytest.fixture(scope="module")
def fleet(request, stack, recorder):
    pytest.importorskip("boto3")
    from scaling_tools import FleetObserver, fleet_manager_settings

    config = request.config
    asg_name = (config.getoption("--asg-name") or terraform_output("game-servers", "asg_name")
                or "quiz-game-servers")
    fm_name = terraform_output("fleet-manager", "fleet_manager_function_name") or "quiz-fleet-manager"
    settings = fleet_manager_settings(fm_name)
    observer = FleetObserver(asg_name)
    observer.start()
    try:
        deadline = now() + 600
        while True:
            s = observer.latest()
            if s and s["active"] > 0:
                break
            if now() > deadline:
                pytest.fail(f"no ACTIVE game server in {asg_name} after 10 minutes")
            time.sleep(5)
        capacity = max(r["capacity"] for r in s["servers"] if r["status"] == "ACTIVE")
        env = {"observer": observer, "asg_name": asg_name, "fm_name": fm_name, "settings": settings,
               "capacity": capacity, "spare": int(settings.get("SPARE_SERVERS", 1)),
               "empty_before_drain": int(settings.get("EMPTY_BEFORE_DRAIN_SEC", 600)),
               "players": config.getoption("--scale-players-per-game"),
               "max_bots": config.getoption("--scale-max-bots"),
               "hold": config.getoption("--scale-hold-sec"),
               "retry": config.getoption("--host-retry-sec"),
               "max_delay": config.getoption("--max-host-delay-sec"),
               "baseline_mode": config.getoption("--scale-baseline"),
               "selected": {s.strip() for s in config.getoption("--scaling-scenarios").split(",")}}
        recorder.value("S9", "fleet_config", {k: v for k, v in env.items() if k != "observer"} |
                       {"selected": sorted(env["selected"])})
        yield env
    finally:
        observer.stop()


# ─────────────────────────────── hosts and games ───────────────────────────────

async def host_game(stack, env, label, size, n_players, delay):
    """One host: wait `delay`, POST /games until it gets a server (retrying 503), claim it, and
    join n_players bots. Returns a dict of timings (and the Game, for finishing it later)."""
    await asyncio.sleep(delay)
    run = {"label": label, "max_players": size, "players": n_players, "offset_sec": delay,
           "t_request": now(), "attempts": 0, "no_capacity_responses": 0, "game": None}
    try:
        while True:
            run["attempts"] += 1
            resp, ms = await asyncio.to_thread(stack.directory.create_game, stack.quiz_id, size)
            if resp.status_code == 201:
                break
            if resp.status_code == 503:
                run["no_capacity_responses"] += 1
                wait = min(int(resp.headers.get("Retry-After", env["retry"])), env["retry"])
            elif resp.status_code in (429, 500, 502):
                wait = 2
            else:
                raise AssertionError(f"{label}: POST /games -> {resp.status_code} {resp.text}")
            if now() - run["t_request"] > env["max_delay"] + 300:
                raise AssertionError(f"{label}: no capacity after {now() - run['t_request']:.0f} s")
            await asyncio.sleep(wait)
        run["t_created"] = now()
        game = Game(stack, resp.json())
        run["game"], run["pin"], run["ws_url"] = game, game.pin, game.ws_url
        run["server"] = env["observer"].server_for(game.ws_url)
        await game.claim()
        run["t_claimed"] = now()
        names = [f"{label}-bot{i:04d}" for i in range(n_players)]
        for i in range(0, len(names), BOT_JOIN_BATCH):
            await game.join_all(names[i:i + BOT_JOIN_BATCH])
        run["t_players_joined"] = now()
        run["create_wait_sec"] = run["t_created"] - run["t_request"]
        run["host_delay_sec"] = run["t_claimed"] - run["t_request"]
    except Exception as exc:  # noqa: BLE001 - recorded and asserted on after the scenario
        run["error"] = repr(exc)
    return run


async def finish_game(run):
    """Play the first question (every bot answers) and end the game, releasing its slots."""
    game = run["game"]
    run["t_finish_start"] = now()
    try:
        if game.players:
            await game.start()
            names = list(game.players)
            questions = await asyncio.gather(*(game.players[n].expect("question", timeout=30) for n in names))

            async def bot_answer(name, question):
                await asyncio.sleep(random.uniform(0.3, 2.0))
                elapsed = int((now() - question["_mono"]) * 1000)
                await game.answer(name, question["q_index"], random.randrange(4), elapsed)

            await asyncio.gather(*(bot_answer(n, q) for n, q in zip(names, questions)))
            await game.host.expect("host_results", timeout=60)
        await game.end()
        run["final_reason"] = game.final["reason"]
    except Exception as exc:  # noqa: BLE001
        run["finish_error"] = repr(exc)
    run["t_final"] = now()


def is_steady(s, spare):
    return (s is not None and s["pending"] == 0 and s["terminating"] == 0 and s["draining"] == 0
            and s["busy"] == 0 and s["in_service"] == s["desired"] and s["active"] == s["desired"]
            and s["empty"] >= min(spare, s["desired"]))


def resting_size(s, spare):
    """The fleet the Fleet Manager settles at with no games: K spares, but never below the group min."""
    return max(s["min"], spare)


def fetch_cloudwatch_settled(asg_name, start, end, wait_sec=240):
    """CloudWatch publishes a minute's points a minute or two late. Poll until the Fleet
    Manager's series reaches the end of the scenario (or wait_sec passes)."""
    from scaling_tools import fetch_cloudwatch
    deadline = now() + wait_sec
    while True:
        cw = fetch_cloudwatch(asg_name, start, end)
        points = cw.get("fm_desiredcapacity", {}).get("points", [])
        if (points and points[-1]["t"] >= end - 90) or now() > deadline:
            return cw
        time.sleep(30)


async def wait_until(observer, predicate, timeout, poll=5):
    deadline = now() + timeout
    while now() < deadline:
        s = observer.latest()
        if predicate(s):
            return s
        await asyncio.sleep(poll)
    return None


# ─────────────────────────────── one scenario ───────────────────────────────

def run_scenario(env, stack, rec, name, games, servers_needed):
    from scaling_tools import scaling_activities

    observer = env["observer"]
    if servers_needed + env["spare"] > (observer.latest() or {}).get("max", 0):
        pytest.skip(f"{name} needs {servers_needed} busy servers + {env['spare']} spare, "
                    f"more than the group's max size")

    def settled(s):
        if not is_steady(s, env["spare"]):
            return False
        return env["baseline_mode"] == "current" or s["desired"] <= resting_size(s, env["spare"])

    async def scenario():
        baseline = await wait_until(observer, settled, STEADY_TIMEOUT_SEC)
        assert baseline, ("the fleet did not settle at its resting size before the scenario "
                          "(see --scale-baseline and FLEET_SETTINGS empty_before_drain_sec)")
        phases = {"t_start": now()}
        runs = await asyncio.gather(*(host_game(stack, env, label, size, players, delay)
                                      for label, size, players, delay in games))
        phases["t_all_placed"] = now()
        ok = [r for r in runs if r["game"] is not None and "error" not in r]
        try:
            await asyncio.sleep(env["hold"])
            phases["t_finish"] = now()
            await asyncio.gather(*(finish_game(r) for r in ok))
            phases["t_finished"] = now()
        finally:
            for r in runs:  # never leave reserved slots behind
                if r["game"] is not None:
                    await r["game"].cleanup()
        peak = max(s["active"] for s in observer.between(phases["t_start"], now()))
        timeout = env["empty_before_drain"] + 120 * max(peak, 1) + 300
        back = await wait_until(
            observer, lambda s: s is not None and s["busy"] == 0 and s["pending"] == 0
            and s["draining"] == 0 and s["terminating"] == 0 and s["desired"] <= baseline["desired"],
            timeout)
        phases["t_scaled_in"] = now() if back else None
        phases["t_end"] = now()
        return baseline, runs, phases

    # Recalibrate before the scenario: the drift rate itself can wander over a long run.
    from clock import clock
    calibration = clock.calibrate()
    baseline, runs, phases = asyncio.run(scenario())
    t0, t_end = phases["t_start"], phases["t_end"]
    timeline = observer.between(t0 - 60, t_end)
    peak_active = max(s["active"] for s in timeline)
    peak_desired = max(s["desired"] for s in timeline)
    first_peak = next((s["t"] for s in timeline if s["active"] == peak_active and s["t"] >= t0), None) \
        if peak_active > baseline["active"] else None  # None: the fleet never grew

    result = {
        "scenario": name, "capacity": env["capacity"], "fleet_manager_settings": env["settings"],
        "clock_calibration": calibration,
        "asg_name": env["asg_name"], "baseline": {k: v for k, v in baseline.items() if k != "servers"},
        "phases": phases, "servers_needed": servers_needed,
        "games": [{k: v for k, v in r.items() if k != "game"} for r in runs],
        "timeline": timeline, "observer_errors": observer.errors[-20:],
        "summary": {
            "games": len(runs), "games_failed": sum(1 for r in runs if "error" in r),
            "peak_active_servers": peak_active, "peak_desired": peak_desired,
            "baseline_desired": baseline["desired"],
            "scale_out_sec": (first_peak - t0) if first_peak else None,
            "scale_in_sec": (phases["t_scaled_in"] - phases["t_finished"]) if phases["t_scaled_in"] else None,
            "max_host_delay_sec": max((r.get("host_delay_sec", 0) for r in runs), default=0),
            "hosts_that_waited": sum(1 for r in runs if r["no_capacity_responses"] > 0),
            "scale_out_events": scale_out_events(timeline, t0),
        },
    }
    try:
        result["cloudwatch"] = fetch_cloudwatch_settled(env["asg_name"], t0 - 120, t_end)
        result["scaling_activities"] = scaling_activities(env["asg_name"], t0 - 120)
    except Exception as exc:  # noqa: BLE001 - the timeline above still has the data
        result["cloudwatch_error"] = repr(exc)

    out_dir = os.path.join(rec.run_dir, "scaling")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, f"{name}.json"), "w") as f:
        json.dump(result, f, indent=1, default=str)
    for r in runs:
        if "host_delay_sec" in r:
            rec.metric("host_delay_sec", r["host_delay_sec"], "s", scenario=name, game=r["label"],
                       waited=r["no_capacity_responses"] > 0)
    rec.value(f"summary_{name}", result["summary"])

    failed = [f"{r['label']}: {r['error']}" for r in runs if "error" in r]
    assert not failed, "hosts that never got a game: " + "; ".join(failed)
    finish_failed = [f"{r['label']}: {r['finish_error']}" for r in runs if "finish_error" in r]
    assert not finish_failed, "games that did not finish: " + "; ".join(finish_failed)
    slow = [f"{r['label']} {r['host_delay_sec']:.0f} s" for r in runs if r["host_delay_sec"] > env["max_delay"]]
    assert not slow, f"hosts waited longer than {env['max_delay']} s: {slow}"
    assert peak_active >= min(servers_needed, baseline["max"]), \
        f"the fleet peaked at {peak_active} servers, expected at least {servers_needed}"
    assert phases["t_scaled_in"], "the fleet did not scale back in after the games finished"
    return result


# ─────────────────────────────── scenarios ───────────────────────────────

def _selected(env, name):
    if name not in env["selected"]:
        pytest.skip(f"scenario {name} not in --scaling-scenarios")


@pytest.mark.feature("S9", "Simple scaling test")
def test_S9_gradual_scale_out(fleet, stack, rec):
    _selected(fleet, "gradual")
    size = max(1, fleet["capacity"] // 4)
    games = [(f"gradual-{i + 1}", size, fleet["players"], i * 15) for i in range(9)]
    run_scenario(fleet, stack, rec, "gradual", games, servers_needed=math.ceil(9 / (fleet["capacity"] // size)))


@pytest.mark.feature("S9", "Simple scaling test")
def test_S9_burst_of_large_games(fleet, stack, rec):
    _selected(fleet, "burst")
    size = min(fleet["capacity"], MAX_GAME_PLAYERS)
    games = [(f"burst-{i + 1}", size, fleet["players"], 0) for i in range(3)]
    run_scenario(fleet, stack, rec, "burst", games, servers_needed=3)


@pytest.mark.feature("S9", "Simple scaling test")
def test_S9_max_capacity_games(fleet, stack, rec):
    _selected(fleet, "max")
    if fleet["capacity"] < MAX_GAME_PLAYERS:
        pytest.skip(f"servers hold {fleet['capacity']} players; the max scenario needs a default "
                    f"(t3.large, 32,000) deploy")
    games = [("max-1", MAX_GAME_PLAYERS, fleet["max_bots"], 0),
             ("max-2", MAX_GAME_PLAYERS, fleet["players"], 20)]
    run_scenario(fleet, stack, rec, "max", games, servers_needed=2)
