"""Metrics and pass/fail for one stress run, from its results folder only (no AWS call).

    python tools/report.py <run_id>        # or a path to the results folder

Reads ``orchestrator.json`` and every ``worker-*-joins/questions/rejoins.csv`` in the
folder (CSVs copied in from several load generators are fine). Per game:

- Question delivery p99 (receive time minus ``sentAt``) < 500 ms
- Question spread (per question, last minus first receive; worst question) < 1 s
- Answer ack p99 (answered questions only) < 300 ms
- Results spread (as question spread, for ``results``) < 1 s
- Join p95 (lookup start to ``joined``, bots never throttled) < 2 s
- Player-facing failure rate (failed join, a drop with no successful rejoin, or a
  question without its results, over the game's players) < 3%; bots that saw a 1013
  close are counted on their own line
- Answered vs acks (per question, ``host_results.answered`` minus bots with an ack) = 0
- Leaderboard errors (the fetched results against the bots' own scores, and
  ``playerCount`` against the joined bots) = 0
- Scores changed by a storm rejoin (ST3) = 0

Steps with ``pass_fail: true`` show PASS or FAIL against each target; other steps show
the values only. Also recorded: 429s and % of bots throttled, 4008 closes, failure
causes, rejoin p50/p95, ``closedBy`` counts (TIMER vs ALL_ANSWERED), skipped answers
per question (runs with ``skip_rate``), game creates and 503s, servers used and peak
connections per server.

For S8 runs (``placement_strategy`` set) it also prints a short summary: servers used,
peak connections per server, 503 NO_CAPACITY answers, and question delivery p99 and
spread per game.

Writes ``report.json`` into the folder and prints a plain text table.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # testkit without install

from testkit.scoring import check_leaderboard  # noqa: E402
from testkit.settings import RESULTS_DIR  # noqa: E402

# (key, label, target, unit); "lt": value < target passes, "eq": value == target passes
TARGETS = [
    ("question_delivery_p99_ms", "Question delivery p99", "lt", 500, "ms"),
    ("question_spread_ms", "Question spread (worst)", "lt", 1000, "ms"),
    ("answer_ack_p99_ms", "Answer ack p99", "lt", 300, "ms"),
    ("results_spread_ms", "Results spread (worst)", "lt", 1000, "ms"),
    ("join_p95_ms", "Join p95 (not throttled)", "lt", 2000, "ms"),
    ("failure_rate_pct", "Player-facing failure rate", "lt", 3, "%"),
    ("answered_vs_acks", "Answered vs acks (worst)", "eq", 0, ""),
    ("leaderboard_errors", "Leaderboard errors", "eq", 0, ""),
    ("storm_score_changes", "Scores changed by storm rejoin", "eq", 0, ""),
]


def num(value: Any) -> float | None:
    if value in (None, ""):
        return None
    return float(value)


def percentile(values: list[float], p: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p / 100 * len(ordered)) - 1)]


def read_rows(folder: Path, kind: str) -> dict[tuple[int, str], list[dict[str, str]]]:
    """Rows of every worker's ``<kind>`` CSV, grouped by (step, pin)."""
    out: dict[tuple[int, str], list[dict[str, str]]] = defaultdict(list)
    for path in sorted(folder.glob(f"worker-*-{kind}.csv")):
        with path.open(newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                out[(int(row["step"]), row["pin"])].append(row)
    return out


def spread(rows: list[dict[str, str]], column: str) -> float | None:
    """Worst question: max minus min of ``column`` among rows of the same question."""
    by_q: dict[str, list[float]] = defaultdict(list)
    for r in rows:
        v = num(r[column])
        if v is not None:
            by_q[r["q_index"]].append(v)
    return max((max(v) - min(v) for v in by_q.values()), default=None)


def game_report(
    step: dict[str, Any],
    game: dict[str, Any],
    joins: list[dict[str, str]],
    questions: list[dict[str, str]],
    rejoins: list[dict[str, str]],
) -> dict[str, Any]:
    players = game["players"]
    joined = [j for j in joins if j["joined_ms"]]

    delivery = [
        num(q["question_recv_ms"]) - num(q["sent_at"])
        for q in questions
        if q["question_recv_ms"] and q["sent_at"]
    ]
    acks = [num(q["ack_ms"]) for q in questions if q["ack_ms"] and not q["ack_error"]]
    join_ms = [
        num(j["joined_ms"]) - num(j["started_ms"])
        for j in joined
        if (num(j["throttled"]) or 0) == 0
    ]

    no_results = {q["bot"] for q in questions if q["question_recv_ms"] and not q["results_recv_ms"]}
    failed = {
        j["bot"] for j in joins if j["failure_cause"] or j["rejoin_failed"] == "1"
    } | no_results
    saw_1013 = {j["bot"] for j in joins if (num(j["closes_1013"]) or 0) > 0}

    skipped = Counter(
        q["q_index"] for q in questions if q["question_recv_ms"] and not q["response_ms"]
    )
    acked = Counter(q["q_index"] for q in questions if q["ack_ms"] and not q["ack_error"])
    host_questions = game.get("questions", [])
    diffs = {
        str(hq["qIndex"]): (hq.get("answered") or 0) - acked[str(hq["qIndex"])]
        for hq in host_questions
    }

    lb_errors = leaderboard_errors(game, joined)

    storm = [r for r in rejoins if r["cause"] == "STORM" and r["ok"] == "1"]
    storm_changes = sum(1 for r in storm if num(r["snapshot_score"]) != num(r["score_before"]))
    ok_rejoins = [num(r["done_ms"]) - num(r["started_ms"]) for r in rejoins if r["ok"] == "1"]

    metrics = {
        "question_delivery_p99_ms": percentile(delivery, 99),
        "question_spread_ms": spread(questions, "question_recv_ms"),
        "answer_ack_p99_ms": percentile(acks, 99),
        "results_spread_ms": spread(questions, "results_recv_ms"),
        "join_p95_ms": percentile(join_ms, 95),
        "failure_rate_pct": 100 * len(failed) / players if players else None,
        "answered_vs_acks": max((abs(d) for d in diffs.values()), default=None),
        "leaderboard_errors": len(lb_errors),
        "storm_score_changes": storm_changes if storm else None,
    }
    throttled_429 = sum(int(num(j["throttled"]) or 0) for j in joins) + sum(
        int(num(r["throttled"]) or 0) for r in rejoins
    )
    causes = Counter(j["failure_cause"] for j in joins if j["failure_cause"])
    causes.update(f"rejoin {r['cause']}" for r in rejoins if r["ok"] != "1")
    recorded = {
        "players": players,
        "joined": len(joined),
        "failed_bots": len(failed),
        "bots_with_1013": len(saw_1013),
        "failed_bots_with_1013": len(failed & saw_1013),
        "questions_without_results": len(no_results),
        "http_429": throttled_429,
        "bots_throttled_pct": 100
        * sum(1 for j in joins if (num(j["throttled"]) or 0) > 0)
        / players,
        "closes_4008": sum(1 for j in joins if j["failure_cause"] == "CLOSE_4008")
        + sum(1 for r in rejoins if r["cause"] == "CLOSE_4008"),
        "failure_causes": dict(causes),
        "rejoins": len(rejoins),
        "rejoin_p50_ms": percentile(ok_rejoins, 50),
        "rejoin_p95_ms": percentile(ok_rejoins, 95),
        "closed_by": dict(Counter(hq.get("closedBy") for hq in host_questions)),
        "questions_received": sum(1 for q in questions if q["question_recv_ms"]),
        "skipped_answers": sum(skipped.values()),
        "skipped_answers_per_question": dict(sorted(skipped.items(), key=lambda kv: int(kv[0]))),
        "answered_vs_acks_per_question": diffs,
        "leaderboard_error_list": lb_errors[:20],
        "create_attempts": game.get("create_attempts"),
        "create_503": game.get("create_503"),
        "server": game.get("serverId"),
        "reserved_after_create": game.get("reserved_after_create"),
        "reserved_after_end": game.get("reserved_after_end"),
        "error": game.get("error"),
    }
    return {
        "step": step["name"],
        "step_number": step["number"],
        "pin": game.get("pin"),
        "pass_fail": False,
        "metrics": metrics,
        "recorded": recorded,
    }


def leaderboard_errors(game: dict[str, Any], joined: list[dict[str, str]]) -> list[str]:
    fetched = game.get("results") or {}
    body = fetched.get("body")
    if fetched.get("status") != 200 or not isinstance(body, dict):
        return [f"results fetch answered {fetched.get('status')}"]
    scores = {j["bot"]: int(num(j["final_score"]) or num(j["last_score"]) or 0) for j in joined}
    errors = check_leaderboard(body.get("leaderboard", []), scores, 100)
    if body.get("playerCount") != len(joined):
        errors.append(f"playerCount {body.get('playerCount')}, {len(joined)} bots joined")
    return errors


def judge(value: float | None, op: str, target: float) -> str:
    if value is None:
        return "n/a"
    ok = value < target if op == "lt" else value == target
    return "PASS" if ok else "FAIL"


def build(folder: Path) -> dict[str, Any]:
    orch = json.loads((folder / "orchestrator.json").read_text(encoding="utf-8"))
    run = orch["run"]
    pass_fail_steps = {s["name"] for s in run["steps"] if s.get("pass_fail")}
    joins, questions, rejoins = (read_rows(folder, k) for k in ("joins", "questions", "rejoins"))
    games, not_created = [], []
    for step in orch["steps"]:
        for game in step["games"]:
            if not game.get("pin") or "claimed_ms" not in game:
                not_created.append({"step": step["name"], **game})
                continue
            key = (step["number"], game["pin"])
            rep = game_report(step, game, joins[key], questions[key], rejoins[key])
            if step["name"] in pass_fail_steps:
                rep["pass_fail"] = True
                rep["results"] = {k: judge(rep["metrics"][k], op, t) for k, _, op, t, _ in TARGETS}
            games.append(rep)
    servers = servers_per_step(orch)
    s8 = None
    if run.get("placement_strategy"):
        s8 = allocation_summary(run["placement_strategy"], orch, games, servers)
    return {
        "run_id": orch["run_id"],
        "run": run["name"],
        "ids": run["ids"],
        "placement_strategy": run.get("placement_strategy"),
        "worker_count": orch["worker_count"],
        "error": orch.get("error"),
        "s1": orch.get("s1"),
        "games": games,
        "games_not_played": not_created,
        "servers": servers,
        "s8": s8,
    }


def allocation_summary(
    strategy: str, orch: dict[str, Any], games: list[dict[str, Any]], servers: dict[str, Any]
) -> dict[str, Any]:
    """S8: where the games landed and what that did to each server."""
    used = sorted({sid for s in servers.values() for sid in s["servers_used"]})
    peak: dict[str, int] = {}
    for s in servers.values():
        for sid, n in s["peak_connections"].items():
            peak[sid] = max(peak.get(sid, 0), n)
    return {
        "placement_strategy": strategy,
        "servers_used": used,
        "peak_connections": peak,
        "no_capacity_503": sum(g.get("create_503") or 0 for s in orch["steps"] for g in s["games"]),
        "games": [
            {
                "pin": g["pin"],
                "players": g["recorded"]["players"],
                "server": g["recorded"]["server"],
                "question_delivery_p99_ms": g["metrics"]["question_delivery_p99_ms"],
                "question_spread_ms": g["metrics"]["question_spread_ms"],
            }
            for g in games
        ],
    }


def servers_per_step(orch: dict[str, Any]) -> dict[str, Any]:
    """Per step: servers used and peak connections per server (from /healthz samples)."""
    out = {}
    for step in orch["steps"]:
        peak: dict[str, int] = {}
        for s in step.get("healthz", []):
            if s.get("connections") is not None:
                sid = s["serverId"] or "?"
                peak[sid] = max(peak.get(sid, 0), s["connections"])
        used = sorted({g["serverId"] for g in step["games"] if g.get("serverId")})
        out[step["name"]] = {"servers_used": used, "peak_connections": peak}
    return out


def fmt(value: Any, unit: str = "") -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        value = f"{value:.1f}"
    return f"{value} {unit}".strip()


def print_report(rep: dict[str, Any]) -> None:
    print(f"Run {rep['run']} ({', '.join(rep['ids']) or 'no doc ID'})  {rep['run_id']}")
    print(f"workers: {rep['worker_count']}")
    if rep["placement_strategy"]:
        print(f"placement strategy: {rep['placement_strategy']}")
    if rep["error"]:
        print(f"RUN ERROR: {rep['error']}")
    if rep["s1"]:
        s1 = rep["s1"]
        print(
            f"S1: {s1['bots_per_worker_under_target']} bots per worker under "
            f"{s1['cpu_target_percent']}% CPU"
        )
    for g in rep["games"]:
        r = g["recorded"]
        print()
        print(
            f"step {g['step']}  game {g['pin']}  players {r['players']}  joined {r['joined']}"
            f"  server {r['server']}" + ("  [pass/fail]" if g["pass_fail"] else "")
        )
        for key, label, op, target, unit in TARGETS:
            want = f"{'<' if op == 'lt' else '='} {target} {unit}".strip()
            verdict = g["results"][key] if g["pass_fail"] else ""
            print(f"  {label:32} {fmt(g['metrics'][key], unit):>12}   {want:10} {verdict}")
        print(
            f"  failed bots {r['failed_bots']} (with a 1013 close: {r['failed_bots_with_1013']};"
            f" bots that saw 1013: {r['bots_with_1013']})"
        )
        print(
            f"  429s {r['http_429']} ({fmt(r['bots_throttled_pct'], '%')} of bots throttled),"
            f" 4008 closes {r['closes_4008']}, creates {r['create_attempts']}"
            f" (503: {r['create_503']})"
        )
        print(
            f"  rejoins {r['rejoins']} (p50 {fmt(r['rejoin_p50_ms'], 'ms')},"
            f" p95 {fmt(r['rejoin_p95_ms'], 'ms')}), closedBy {r['closed_by']}"
        )
        if r["skipped_answers"]:
            share = 100 * r["skipped_answers"] / r["questions_received"]
            print(
                f"  skipped answers {r['skipped_answers']} of {r['questions_received']}"
                f" questions received ({share:.1f}%),"
                f" per question {r['skipped_answers_per_question']}"
            )
        if r["failure_causes"]:
            print(f"  failure causes {r['failure_causes']}")
        if r["error"]:
            print(f"  game error: {r['error']}")
    for g in rep["games_not_played"]:
        print(f"\nstep {g['step']}: game of {g.get('players')} not played: {g.get('error')}")
    print()
    for step, s in rep["servers"].items():
        peak = s["peak_connections"]
        print(f"servers, step {step}: used {s['servers_used']}, peak connections {peak}")
    s8 = rep["s8"]
    if s8:
        print()
        print(
            f"S8 {s8['placement_strategy']}: {len(s8['servers_used'])} server(s) used,"
            f" peak connections {s8['peak_connections']}, 503 NO_CAPACITY {s8['no_capacity_503']}"
        )
        for g in s8["games"]:
            print(
                f"  game {g['pin']}  {g['players']:>5} players on {g['server']}:"
                f" delivery p99 {fmt(g['question_delivery_p99_ms'], 'ms')},"
                f" spread {fmt(g['question_spread_ms'], 'ms')}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("run", help="run_id (a folder in results/) or a path to the folder")
    args = parser.parse_args(argv)
    folder = Path(args.run)
    if not folder.is_dir():
        folder = RESULTS_DIR / args.run
    if not (folder / "orchestrator.json").is_file():
        parser.error(f"no orchestrator.json in {folder}")
    rep = build(folder)
    (folder / "report.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
    print_report(rep)
    return 0


if __name__ == "__main__":
    sys.exit(main())
