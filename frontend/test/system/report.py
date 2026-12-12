"""Draw the charts and the summary for one system test run.

    python test/system/report.py test/results/<run>          # also runs at the end of pytest

Writes <run>/charts/*.png and <run>/report.md. Every chart uses the same light style:
one axis per panel, thin marks, a legend whenever there are two or more series.
"""
import json
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402
from matplotlib.ticker import MaxNLocator  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fleetstats import scale_out_events  # noqa: E402
from recording import load  # noqa: E402

# Reference palette (light mode): text inks, recessive grid, categorical slots 1-4, status.
INK, INK2, GRID, SURFACE = "#191919", "#666666", "#e3e3e3", "#ffffff"
S1, S2, S3, S4 = "#257de0", "#f47230", "#00b894", "#f2a600"
GOOD, BAD, NEUTRAL = "#0aac23", "#dc3c3d", "#9c9c9c"

PASS_CONDITIONS = {
    "F2-B": "201 with a 6-digit PIN, wsUrl, hostToken, claimBy and status CREATED",
    "F3": "GET /games/{pin} returns the right status and joinable for CREATED, LOBBY and PLAYING",
    "F4": "claimed arrives, then lobby about once per second with correct playerCount and connectedCount",
    "F5": "joined returns a token; the lobby count goes up",
    "F6-B": "Every player gets question (with sentAt); the host gets host_question",
    "F7": "answer_ack echoes reqId; host progress.answered goes up",
    "F8": "Points = round(1000 x (1 - responseMs / (2 x timeLimitMs))), clamped to 0..1,000, or 0 if wrong; "
          "tied scores share a rank (1, 2, 2, 4); top5 correct; host_results has the right distribution "
          "and answered; both closedBy values (TIMER, ALL_ANSWERED) occur",
    "F9": "next opens the next question; after the last one, everyone gets final with reason COMPLETED "
          "and sockets close with 1000",
    "F10-B": "GET /games/{pin}/results matches final; lookup returns 410 with status ENDED",
    "F11": "A player who reconnects with the token gets a correct snapshot",
    "F12": "end sends final with reason HOST_ENDED; results are saved",
    "F13-B": "/healthz reports correct capacity, reserved, connections and activeGames",
    "F15": "The frontend terminal client (1 host, 5 bots) plays a full game against the real stack; the host "
           "gets final with reason COMPLETED, every player finishes without an error, and the player count matches",
    "EH1": "Each refused join gets error with the right code and status, echoes reqId and requestType, and closes "
           "with 1000: USERNAME_TAKEN (case-insensitive), INVALID_USERNAME, GAME_FULL at maxPlayers, JOINING_CLOSED "
           "after start; checks run in the spec's order; refused joins take no slot",
    "EH2": "Each refused answer gets error with the right code and status and the socket stays open: WRONG_QUESTION, "
           "ALREADY_ANSWERED, INVALID_RESPONSE_TIME when responseMs > elapsed + 500 (STRICT_TIMING on) or < 0; "
           "within the slack is accepted; refused answers are not counted",
    "S9": "Games force the fleet to scale out with an acceptable delay for every host; once the games "
          "finish, the fleet scales back in",
}
HAND_EDITED_MARK = "<!-- hand-edited"
ORDER = ["F2-B", "F3", "F4", "F5", "F6-B", "F7", "F8", "F9", "F10-B", "F11", "F12", "F13-B", "F15", "EH1", "EH2", "S9"]

plt.rcParams.update({
    "font.size": 10, "axes.titlesize": 12, "axes.labelsize": 10, "figure.facecolor": SURFACE,
    "axes.facecolor": SURFACE, "axes.edgecolor": GRID, "axes.labelcolor": INK2, "text.color": INK,
    "xtick.color": INK2, "ytick.color": INK2, "legend.frameon": False, "lines.linewidth": 2,
    "savefig.facecolor": SURFACE,
})


# ─────────────────────────────── helpers ───────────────────────────────

class Data:
    def __init__(self, records):
        self.metrics = defaultdict(list)   # (test, name) -> [record]
        self.series = {}                   # (test, name) -> points
        self.values = {}                   # (test, name) -> value
        for r in records:
            key = (r["test"], r["name"])
            if r["kind"] == "metric":
                self.metrics[key].append(r)
            elif r["kind"] == "series":
                self.series[key] = r["points"]
            else:
                self.values[key] = r["value"]

    def nums(self, test, name):
        return [r["value"] for r in self.metrics.get((test, name), [])]


def pct(values, q):
    if not values:
        return None
    ordered = sorted(values)
    i = min(len(ordered) - 1, max(0, round(q / 100 * (len(ordered) - 1))))
    return ordered[i]


def style(ax, ygrid=True):
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    ax.spines["left"].set_color(GRID)
    ax.spines["bottom"].set_color(GRID)
    ax.set_axisbelow(True)
    if ygrid:
        ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.tick_params(length=0)


def titled(fig, title, subtitle=None):
    fig.text(0.01, 0.98, title, ha="left", va="top", fontsize=13, fontweight="bold", color=INK)
    if subtitle:
        fig.text(0.01, 0.925, subtitle, ha="left", va="top", fontsize=9.5, color=INK2)


def figure(title, subtitle=None, w=8.5, h=4.4, nrows=1, ncols=1, sharex=False):
    fig, axes = plt.subplots(nrows, ncols, figsize=(w, h), sharex=sharex, squeeze=False)
    titled(fig, title, subtitle)
    for ax in axes.flat:
        style(ax)
    fig.subplots_adjust(top=0.82 if nrows == 1 else 0.88, left=0.09, right=0.97, bottom=0.14,
                        hspace=0.45, wspace=0.3)
    return fig, axes


def bars(ax, labels, values, color=S1, unit="", fmt="{:.0f}"):
    xs = range(len(values))
    ax.bar(xs, values, color=color, width=0.6, edgecolor=SURFACE, linewidth=2)
    ax.set_xticks(list(xs), labels, rotation=30 if max(map(len, labels), default=0) > 8 else 0,
                  ha="right" if max(map(len, labels), default=0) > 8 else "center")
    top = max(values, default=0) or 1
    for x, v in zip(xs, values):
        ax.text(x, v + top * 0.02, fmt.format(v) + unit, ha="center", va="bottom", fontsize=8.5, color=INK)
    ax.set_ylim(0, top * 1.18)


def legend_above(ax, ncol):
    """Legend in a row just above the panel, clear of the data and the phase labels."""
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.01), ncol=ncol, fontsize=8.5, borderaxespad=0.2,
              handlelength=2.2, columnspacing=1.4)


def save(fig, charts_dir, name):
    path = os.path.join(charts_dir, name)
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return name


# ─────────────────────────────── feature charts ───────────────────────────────

def chart_summary(outcomes, charts):
    rows = sorted(outcomes.values(), key=lambda o: (ORDER.index(o["id"]) if o.get("id") in ORDER else 99))
    if not rows:
        return None
    fig, axes = figure("System test results", f"{sum(o['outcome'] == 'passed' for o in rows)} of "
                       f"{len(rows)} passed  ·  bar length = test duration", h=0.42 * len(rows) + 1.6)
    ax = axes[0][0]
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.grid(axis="y", visible=False)
    labels = [f"{o.get('id', '?')}  {o.get('feature', '')}" for o in rows]
    colors = [GOOD if o["outcome"] == "passed" else BAD if o["outcome"] in ("failed", "error") else NEUTRAL
              for o in rows]
    ys = list(range(len(rows)))[::-1]
    ax.barh(ys, [o["duration_sec"] for o in rows], color=colors, height=0.6)
    ax.set_yticks(ys, labels)
    top = max(o["duration_sec"] for o in rows) or 1
    for y, o in zip(ys, rows):
        mark = {"passed": "✓ PASS", "failed": "✗ FAIL", "error": "✗ ERROR"}.get(o["outcome"], "– SKIP")
        ax.text(o["duration_sec"] + top * 0.01, y, f"{mark}  {o['duration_sec']:.1f} s", va="center",
                fontsize=8.5, color=INK)
    ax.set_xlim(0, top * 1.3)
    ax.set_xlabel("seconds")
    fig.subplots_adjust(left=0.32)
    return save(fig, charts, "00_summary.png")


def chart_f2(d, charts):
    lat = d.nums("F2-B", "create_latency_ms")
    if not lat:
        return []
    fig, axes = figure("F2-B  POST /games latency",
                       f"{len(lat)} requests · median {statistics.median(lat):.0f} ms · p95 {pct(lat, 95):.0f} ms")
    ax = axes[0][0]
    bars(ax, [str(i + 1) for i in range(len(lat))], lat)
    ax.axhline(statistics.median(lat), color=INK2, linewidth=1, linestyle="--")
    ax.text(len(lat) - 0.5, statistics.median(lat), " median", va="bottom", ha="right", fontsize=8.5, color=INK2)
    ax.set_xlabel("request")
    ax.set_ylabel("ms")
    return [save(fig, charts, "F2B_create_latency.png")]


def chart_f3(d, charts):
    recs = d.metrics.get(("F3", "lookup_latency_ms"), [])
    if not recs:
        return []
    fig, axes = figure("F3  GET /games/{pin} latency by game status", "one lookup per status")
    bars(axes[0][0], [r["labels"]["phase"] for r in recs], [r["value"] for r in recs], unit=" ms")
    axes[0][0].set_ylabel("ms")
    return [save(fig, charts, "F3_lookup_latency.png")]


def chart_f4(d, charts):
    pts = d.series.get(("F4", "lobby_messages"))
    if not pts:
        return []
    events = d.series.get(("F4", "lobby_events"), [])
    gaps = d.nums("F4", "lobby_interval_sec")
    fig, axes = figure("F4  Lobby messages to the host",
                       f"{len(pts)} lobby messages · median interval {statistics.median(gaps):.2f} s "
                       f"(spec: 1 s)", nrows=2, h=6.4)
    ax = axes[0][0]
    t = [p["t"] for p in pts]
    ax.step(t, [p["player_count"] for p in pts], where="post", color=S1, label="playerCount")
    ax.step(t, [p["connected_count"] for p in pts], where="post", color=S2, label="connectedCount",
            linestyle=(0, (4, 2)))
    ax.plot(t, [p["player_count"] for p in pts], "o", color=S1, markersize=5, markeredgecolor=SURFACE)
    for e in events:
        ax.axvline(e["t"], color=NEUTRAL, linewidth=1, linestyle=":")
        ax.text(e["t"], ax.get_ylim()[1], " " + e["label"], rotation=90, va="top", ha="right",
                fontsize=7.5, color=INK2)
    ax.set_ylabel("players")
    ax.set_xlabel("seconds after claimed")
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.legend(loc="lower right")
    ax2 = axes[1][0]
    bars(ax2, [str(i + 1) for i in range(len(gaps))], gaps, color=S3, fmt="{:.2f}", unit=" s")
    ax2.axhline(1.0, color=INK2, linewidth=1, linestyle="--")
    ax2.set_xlabel("gap between consecutive lobby messages")
    ax2.set_ylabel("seconds")
    return [save(fig, charts, "F4_lobby.png")]


def grouped(ax, labels, series, unit=""):
    """series: [(name, values, color)]. Two-bar groups with a 2px gap, legend above."""
    n = len(series)
    width = 0.8 / n
    for i, (name, values, color) in enumerate(series):
        xs = [x - 0.4 + width * (i + 0.5) for x in range(len(labels))]
        ax.bar(xs, values, width=width, color=color, edgecolor=SURFACE, linewidth=2, label=name)
        for x, v in zip(xs, values):
            ax.text(x, v, f"{v:.0f}{unit}", ha="center", va="bottom", fontsize=7.5, color=INK)
    ax.set_xticks(range(len(labels)), labels, rotation=20, ha="right")
    ax.legend(loc="upper left", ncol=n)
    ax.set_ylim(0, max((max(v, default=0) for _, v, _ in series), default=1) * 1.25 or 1)


def chart_f5(d, charts):
    joins = d.metrics.get(("F5", "join_latency_ms"), [])
    lobby = {r["labels"]["player"]: r["value"] for r in d.metrics.get(("F5", "lobby_count_latency_ms"), [])}
    if not joins:
        return []
    names = [r["labels"]["player"] for r in joins]
    short = [n.replace("joiner_", "p") for n in names]
    fig, axes = figure("F5  Join", f"{len(names)} players joining one at a time", ncols=2, w=10.5)
    bars(axes[0][0], short, [r["value"] for r in joins], fmt="{:.1f}")
    axes[0][0].set_title("connect + join → joined (ms)", loc="left", fontsize=10, color=INK2)
    bars(axes[0][1], short, [lobby.get(n, 0) for n in names], color=S2)
    axes[0][1].set_title("joined → host's lobby shows the new count (ms)\nlobby is sent once per second",
                         loc="left", fontsize=10, color=INK2)
    return [save(fig, charts, "F5_join.png")]


def chart_f6(d, charts):
    recs = sorted(d.metrics.get(("F6-B", "start_to_question_ms"), []), key=lambda r: r["value"])
    if not recs:
        return []
    spread = d.nums("F6-B", "broadcast_spread_ms")
    ahead = d.nums("F6-B", "server_clock_ahead_ms")
    clock_note = f" · server clock ≈ {statistics.median(ahead):+.0f} ms vs real time" if ahead else ""
    fig, axes = figure("F6-B  Question broadcast: start → each player's question",
                       f"{len(recs)} players · spread first-to-last {spread[0]:.1f} ms{clock_note}")
    bars(axes[0][0], [r["labels"]["player"].replace("starter_", "p") for r in recs],
         [r["value"] for r in recs], fmt="{:.1f}")
    axes[0][0].set_ylabel("ms after the host sent start")
    return [save(fig, charts, "F6B_broadcast.png")]


def chart_f7(d, charts):
    acks = d.metrics.get(("F7", "answer_ack_ms"), [])
    prog = d.series.get(("F7", "progress"), [])
    if not acks:
        return []
    fig, axes = figure("F7  Answers: ack latency and host progress",
                       f"median ack {statistics.median([r['value'] for r in acks]):.1f} ms", ncols=2, w=10)
    bars(axes[0][0], [r["labels"]["player"].replace("answerer_", "p") for r in acks],
         [r["value"] for r in acks], fmt="{:.1f}")
    axes[0][0].set_title("answer → answer_ack (ms)", loc="left", fontsize=10, color=INK2)
    ax = axes[0][1]
    if prog:
        ax.step([p["t"] for p in prog], [p["answered"] for p in prog], where="post", color=S1)
        ax.plot([p["t"] for p in prog], [p["answered"] for p in prog], "o", color=S1, markersize=6,
                markeredgecolor=SURFACE)
    ax.set_title("progress.answered seen by the host", loc="left", fontsize=10, color=INK2)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    ax.set_xlabel("seconds after the question opened")
    return [save(fig, charts, "F7_answers.png")]


def chart_f8(d, charts):
    checks = d.values.get(("F8", "points_checks"))
    closings = d.values.get(("F8", "closings"), [])
    if not checks:
        return []
    bad = sum(1 for c in checks if c["expected"] != c["actual"])
    fig, axes = figure("F8  Scoring and question close",
                       f"{len(checks)} point checks · {bad} mismatches · closedBy seen: "
                       f"{', '.join(sorted({c['closed_by'] for c in closings}))}", ncols=2, w=10.5)
    ax = axes[0][0]
    ax.plot([0, 1000], [0, 1000], color=NEUTRAL, linewidth=1, linestyle="--")
    right = [c for c in checks if c["correct"]]
    wrong = [c for c in checks if not c["correct"]]
    ax.plot([c["expected"] for c in right], [c["actual"] for c in right], "o", color=S1, markersize=8,
            markeredgecolor=SURFACE, markeredgewidth=2, label="correct answer")
    ax.plot([c["expected"] for c in wrong], [c["actual"] for c in wrong], "s", color=S2, markersize=8,
            markeredgecolor=SURFACE, markeredgewidth=2, label="wrong or no answer")
    ax.set_xlabel("expected points (formula)")
    ax.set_ylabel("points the server gave")
    ax.set_title("every point on the dashed line = exact match", loc="left", fontsize=10, color=INK2)
    ax.legend(loc="upper left")
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax2 = axes[0][1]
    if closings:
        colors = [S1 if c["closed_by"] == "ALL_ANSWERED" else S2 for c in closings]
        xs = range(len(closings))
        ax2.bar(xs, [c["close_after_ms"] / 1000 for c in closings], color=colors, width=0.6)
        ax2.set_xticks(list(xs), [f"Q{c['q'] + 1}\n{c['closed_by']}" for c in closings])
        for x, c in zip(xs, closings):
            ax2.plot([x - 0.35, x + 0.35], [c["time_limit_ms"] / 1000] * 2, color=INK2, linewidth=1)
            ax2.text(x, c["close_after_ms"] / 1000, f"{c['close_after_ms'] / 1000:.1f} s", ha="center",
                     va="bottom", fontsize=8.5)
        ax2.set_ylabel("seconds from open to close")
        ax2.set_title("grey tick = question time limit", loc="left", fontsize=10, color=INK2)
    return [save(fig, charts, "F8_scoring.png")]


def chart_f9(d, charts):
    host = d.metrics.get(("F9", "next_to_host_question_ms"), [])
    if not host:
        return []
    players = defaultdict(list)
    for r in d.metrics.get(("F9", "next_to_question_ms"), []):
        players[r["labels"]["q"]].append(r["value"])
    qs = [r["labels"]["q"] for r in host]
    fig, axes = figure("F9  next → next question opens",
                       f"final arrived {d.nums('F9', 'next_to_final_ms')[0]:.1f} ms after the last next"
                       if d.nums("F9", "next_to_final_ms") else None)
    grouped(axes[0][0], [f"Q{q + 1}" for q in qs],
            [("host_question", [r["value"] for r in host], S1),
             ("question (mean over players)", [statistics.mean(players[q]) for q in qs], S2)], unit="")
    axes[0][0].set_ylabel("ms")
    return [save(fig, charts, "F9_next.png")]


def chart_final_vs_saved(d, charts, test, title, after_metric):
    cmp_ = d.values.get((test, "final_vs_saved"))
    if not cmp_:
        return []
    names = [e["username"] for e in cmp_["final"]]
    saved = {e["username"]: e["score"] for e in cmp_["saved"]}
    after = d.nums(test, after_metric)
    fig, axes = figure(title, f"results readable {after[0] / 1000:.2f} s after the game ended" if after else None)
    grouped(axes[0][0], names, [("score in final", [e["score"] for e in cmp_["final"]], S1),
                                ("score in GET /results", [saved.get(n, 0) for n in names], S2)])
    axes[0][0].set_ylabel("points")
    return [save(fig, charts, f"{test.replace('-', '')}_persistence.png")]


def chart_f11(d, charts):
    recs = d.metrics.get(("F11", "rejoin_latency_ms"), [])
    if not recs:
        return []
    fig, axes = figure("F11  Rejoin: new socket → snapshot", "three reconnect situations")
    bars(axes[0][0], [r["labels"]["case"] for r in recs], [r["value"] for r in recs], unit=" ms")
    axes[0][0].set_ylabel("ms")
    fig.subplots_adjust(bottom=0.3)
    return [save(fig, charts, "F11_rejoin.png")]


def chart_errors(d, charts, test_id, title):
    """One bar per refused message: send → error latency, labelled with the case and the code."""
    cases = d.values.get((test_id, "cases"))
    if not cases:
        return []
    fig, axes = figure(title, f"{len(cases)} refused messages · send → error", h=0.32 * len(cases) + 1.8)
    ax = axes[0][0]
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.grid(axis="y", visible=False)
    codes = sorted({c["code"] for c in cases})
    palette = dict(zip(codes, [S1, S2, S3, S4]))
    ys = list(range(len(cases)))[::-1]
    ax.barh(ys, [c["ms"] for c in cases], color=[palette[c["code"]] for c in cases], height=0.6)
    ax.set_yticks(ys, [c["case"] for c in cases])
    top = max(c["ms"] for c in cases) or 1
    for y, c in zip(ys, cases):
        ax.text(c["ms"] + top * 0.01, y, f"{c['code']}  {c['ms']:.1f} ms", va="center", fontsize=8.5, color=INK)
    ax.set_xlim(0, top * 1.6)
    ax.set_xlabel("ms")
    fig.subplots_adjust(left=0.22)
    return [save(fig, charts, f"{test_id}_errors.png")]


def chart_f13(d, charts):
    steps = d.series.get(("F13-B", "health_steps"))
    if not steps:
        return []
    labels = [s["step"] for s in steps]
    fig, axes = figure("F13-B  /healthz through one game",
                       f"capacity {steps[0]['capacity']} slots (unchanged at every step)", ncols=3, w=11, h=3.8)
    for ax, key, color in zip(axes[0], ["reserved", "connections", "activeGames"], [S1, S2, S3]):
        vals = [s[key] for s in steps]
        ax.plot(range(len(vals)), vals, "-o", color=color, markersize=7, markeredgecolor=SURFACE)
        for x, v in enumerate(vals):
            ax.text(x, v, f" {v}", fontsize=8.5, va="bottom")
        ax.set_xticks(range(len(labels)), labels, rotation=35, ha="right", fontsize=8)
        ax.set_title(key, loc="left", fontsize=10, color=INK2)
        ax.yaxis.set_major_locator(MaxNLocator(integer=True))
        ax.margins(y=0.25)
    fig.subplots_adjust(bottom=0.32)
    return [save(fig, charts, "F13B_health.png")]


def chart_f15(d, charts):
    finals = d.values.get(("F15", "player_finals"))
    if not finals:
        return []
    dur = d.nums("F15", "game_duration_sec")
    fig, axes = figure("F15  Frontend client: 1 host + 5 bots, full game",
                       f"game took {dur[0]:.1f} s · every player finished with reason COMPLETED" if dur else None)
    bars(axes[0][0], [f"{f['player']}\n(rank {f['rank']})" for f in finals], [f["score"] for f in finals])
    axes[0][0].set_ylabel("final score")
    return [save(fig, charts, "F15_interop.png")]


# ─────────────────────────────── scaling charts ───────────────────────────────

def chart_scaling(res, charts):
    name = res["scenario"]
    t0 = res["phases"]["t_start"]
    tl = res["timeline"]
    if not tl:
        return []
    m = lambda t: (t - t0) / 60  # noqa: E731 - minutes since the scenario started
    out = []
    summary = res["summary"]
    if "scale_out_events" not in summary:  # runs saved before this was recorded
        summary["scale_out_events"] = scale_out_events(tl, t0)
    ready = ", ".join(f"{e['ready_after_sec']:.0f} s" for e in summary["scale_out_events"]
                      if e.get("ready_after_sec") is not None) or "n/a"

    fig, axes = figure(f"S9 {name}: fleet size and reserved slots",
                       f"capacity {res['capacity']} slots per server · "
                       f"{summary['baseline_desired']} → {summary['peak_active_servers']} servers · "
                       f"each new server ready after {ready} · "
                       f"back to {summary['baseline_desired']} after {fmt_sec(summary['scale_in_sec'])}",
                       nrows=2, h=7, w=10, sharex=True)
    fig.subplots_adjust(top=0.84, hspace=0.5, bottom=0.1)
    ax = axes[0][0]
    t = [m(s["t"]) for s in tl]
    ax.step(t, [s["desired"] for s in tl], where="post", color=S1, label="desired capacity")
    ax.step(t, [s["in_service"] for s in tl], where="post", color=S2, label="instances in service",
            linestyle=(0, (4, 2)))
    ax.step(t, [s["busy"] for s in tl], where="post", color=S3, label="busy servers (reserved > 0)")
    ax.set_ylabel("servers")
    legend_above(ax, 3)
    ax.set_ylim(0, max(s["desired"] for s in tl) + 1)
    ax.yaxis.set_major_locator(MaxNLocator(integer=True))
    shade_phases(ax, res, m)
    ax2 = axes[1][0]
    ax2.step(t, [s["reserved_total"] for s in tl], where="post", color=S1, label="reserved slots")
    ax2.step(t, [s["capacity_total"] for s in tl], where="post", color=S2, label="capacity of ACTIVE servers",
             linestyle=(0, (4, 2)))
    ax2.set_ylabel("player slots")
    ax2.set_xlabel("minutes since the scenario started  (▲ = a game was created)")
    legend_above(ax2, 2)
    ax2.set_ylim(0, max(max(s["capacity_total"], s["reserved_total"]) for s in tl) * 1.15 or 1)
    shade_phases(ax2, res, m, labels=False)
    for g in res["games"]:
        if "t_created" in g:
            ax2.plot(m(g["t_created"]), 0, "^", color=INK2, markersize=7, clip_on=False)
    out.append(save(fig, charts, f"S9_{name}_timeline.png"))

    games = [g for g in res["games"] if "host_delay_sec" in g]
    if games:
        fig, axes = figure(f"S9 {name}: how long each host waited for a playable game",
                           f"POST /games (with 503 retries) → host_claim accepted · "
                           f"{res['summary']['hosts_that_waited']} of {len(games)} hosts got 503 NO_CAPACITY first")
        ax = axes[0][0]
        xs = range(len(games))
        colors = [S2 if g["no_capacity_responses"] else S1 for g in games]
        ax.bar(xs, [g["host_delay_sec"] for g in games], color=colors, width=0.6, edgecolor=SURFACE, linewidth=2)
        for x, g in zip(xs, games):
            ax.text(x, g["host_delay_sec"], f"{g['host_delay_sec']:.1f} s", ha="center", va="bottom", fontsize=8)
        ax.set_xticks(list(xs), [g["label"] for g in games], rotation=30, ha="right")
        ax.set_ylabel("seconds")
        ax.legend(handles=[Patch(color=S1, label="placed at once"),
                           Patch(color=S2, label="waited for a new server (got 503 first)")], loc="upper left")
        ax.margins(y=0.2)
        out.append(save(fig, charts, f"S9_{name}_host_delay.png"))

    cw = res.get("cloudwatch") or {}
    if cw:
        fig, axes = figure(f"S9 {name}: CloudWatch (1-minute points)",
                           "Fleet Manager metrics (Quiz/FleetManager) · Auto Scaling group · game server CPU",
                           nrows=3, h=8.5, w=10, sharex=True)
        fig.subplots_adjust(top=0.86, hspace=0.55, bottom=0.08)
        panels = [
            (axes[0][0], [("fm_activeservers", "ActiveServers", S1), ("fm_busyservers", "BusyServers", S2),
                          ("fm_emptyservers", "EmptyServers", S3), ("fm_desiredcapacity", "DesiredCapacity", S4)],
             "servers"),
            (axes[1][0], [("asg_groupinserviceinstances", "InService", S1),
                          ("asg_grouppendinginstances", "Pending", S2),
                          ("asg_groupterminatinginstances", "Terminating", S3)], "instances"),
            (axes[2][0], [("ec2_cpu", "CPU % (group average)", S1)], "CPU %"),
        ]
        for ax, series, ylabel in panels:
            drawn, top = 0, 0
            for key, label, color in series:
                pts = cw.get(key, {}).get("points", [])
                if pts:
                    ax.plot([m(p["t"]) for p in pts], [p["value"] for p in pts], "-o", color=color,
                            markersize=4, label=label)
                    drawn += 1
                    top = max(top, max(p["value"] for p in pts))
            ax.set_ylabel(ylabel)
            if ylabel != "CPU %":  # counts: whole numbers from zero
                ax.set_ylim(0, top + 1)
                ax.yaxis.set_major_locator(MaxNLocator(integer=True))
            if drawn > 1:
                legend_above(ax, 4)
            elif drawn == 1:
                only = next(label for key, label, _ in series if cw.get(key, {}).get("points"))
                ax.set_title(only, loc="left", fontsize=9, color=INK2)
            else:
                ax.text(0.5, 0.5, "no datapoints in this window", transform=ax.transAxes, ha="center",
                        color=INK2)
            shade_phases(ax, res, m, labels=False)
        axes[2][0].set_xlabel("minutes since the scenario started")
        out.append(save(fig, charts, f"S9_{name}_cloudwatch.png"))
    return out


def shade_phases(ax, res, m, labels=True):
    p = res["phases"]
    spans = [("placing games", p.get("t_start"), p.get("t_all_placed")),
             ("finishing games", p.get("t_finish"), p.get("t_finished"))]
    for label, a, b in spans:
        if a and b:
            ax.axvspan(m(a), m(b), color="#f0f0f0", zorder=0)
            if labels:
                ax.text(m(a), ax.get_ylim()[1] * 0.98, " " + label, va="top", fontsize=7.5, color=INK2)
    if p.get("t_scaled_in"):
        x = m(p["t_scaled_in"])
        ax.axvline(x, color=NEUTRAL, linewidth=1, linestyle=":")
        if labels:
            left, right = ax.get_xlim()
            near_edge = x > left + 0.85 * (right - left)  # keep the label inside the plot
            ax.text(x, ax.get_ylim()[1] * 0.98, ("scaled back in " if near_edge else " scaled back in"),
                    va="top", ha="right" if near_edge else "left", fontsize=7.5, color=INK2)


def fmt_sec(v):
    return "n/a" if v is None else f"{v / 60:.1f} min" if v >= 120 else f"{v:.0f} s"


# ─────────────────────────────── report ───────────────────────────────

def key_numbers(d, test_id, scaling):
    n = lambda name: d.nums(test_id, name)  # noqa: E731
    med = lambda xs: f"{statistics.median(xs):.1f}" if xs else "n/a"  # noqa: E731
    if test_id == "F2-B":
        return f"median {med(n('create_latency_ms'))} ms, p95 {pct(n('create_latency_ms'), 95) or 0:.1f} ms"
    if test_id == "F3":
        return f"median lookup {med(n('lookup_latency_ms'))} ms"
    if test_id == "F4":
        return (f"median lobby interval {med(n('lobby_interval_sec'))} s; changes shown within "
                f"{max(n('lobby_reflect_ms'), default=0):.0f} ms")
    if test_id == "F5":
        return f"median join {med(n('join_latency_ms'))} ms"
    if test_id == "F6-B":
        return (f"{len(n('start_to_question_ms'))} players, spread {med(n('broadcast_spread_ms'))} ms, "
                f"median start→question {med(n('start_to_question_ms'))} ms; server clock "
                f"{med(n('server_clock_ahead_ms'))} ms off real time")
    if test_id == "F7":
        return f"median ack {med(n('answer_ack_ms'))} ms"
    if test_id == "F8":
        checks = d.values.get(("F8", "points_checks"), [])
        closed = sorted({c["closed_by"] for c in d.values.get(("F8", "closings"), [])})
        return f"{len(checks)} point checks, {sum(c['expected'] != c['actual'] for c in checks)} mismatches; closedBy {closed}"
    if test_id == "F9":
        return f"median next→question {med(n('next_to_question_ms'))} ms"
    if test_id == "F10-B":
        return f"results readable {med(n('results_available_after_final_ms'))} ms after final"
    if test_id == "F11":
        return f"median rejoin {med(n('rejoin_latency_ms'))} ms"
    if test_id == "F12":
        return f"results saved {med(n('results_saved_after_ms'))} ms after end"
    if test_id == "F13-B":
        cap = d.values.get(("F13-B", "capacity"), {})
        return f"capacity {cap.get('reported')} (expected {cap.get('expected')})"
    if test_id == "F15":
        return f"full game in {med(n('game_duration_sec'))} s"
    if test_id in ("EH1", "EH2"):
        cases = d.values.get((test_id, "cases"), [])
        counts = defaultdict(int)
        for c in cases:
            counts[c["code"]] += 1
        return (f"{len(cases)} refused: " + ", ".join(f"{k} ×{v}" for k, v in sorted(counts.items()))
                + f"; median {med(n('reject_ms'))} ms")
    if test_id == "S9":
        return "; ".join(f"{r['scenario']}: peak {r['summary']['peak_active_servers']} servers, max host "
                         f"delay {r['summary']['max_host_delay_sec']:.0f} s" for r in scaling) or "not run"
    return ""


def build(run_dir):
    charts = os.path.join(run_dir, "charts")
    os.makedirs(charts, exist_ok=True)
    d = Data(load(run_dir))
    outcomes = {}
    path = os.path.join(run_dir, "outcomes.json")
    if os.path.exists(path):
        with open(path) as f:
            outcomes = json.load(f)
    meta = {}
    if os.path.exists(os.path.join(run_dir, "run.json")):
        with open(os.path.join(run_dir, "run.json")) as f:
            meta = json.load(f)
    scaling = []
    scaling_dir = os.path.join(run_dir, "scaling")
    if os.path.isdir(scaling_dir):
        for fname in sorted(os.listdir(scaling_dir)):
            if fname.endswith(".json"):
                with open(os.path.join(scaling_dir, fname)) as f:
                    scaling.append(json.load(f))

    per_test = {
        "F2-B": chart_f2(d, charts), "F3": chart_f3(d, charts), "F4": chart_f4(d, charts),
        "F5": chart_f5(d, charts), "F6-B": chart_f6(d, charts), "F7": chart_f7(d, charts),
        "F8": chart_f8(d, charts), "F9": chart_f9(d, charts),
        "F10-B": chart_final_vs_saved(d, charts, "F10-B", "F10-B  final vs saved results", "results_available_after_final_ms"),
        "F11": chart_f11(d, charts),
        "F12": chart_final_vs_saved(d, charts, "F12", "F12  Host end: final vs saved results", "results_saved_after_ms"),
        "F13-B": chart_f13(d, charts), "F15": chart_f15(d, charts),
        "EH1": chart_errors(d, charts, "EH1", "EH1  Join errors"),
        "EH2": chart_errors(d, charts, "EH2", "EH2  Answer errors"),
        "S9": [c for res in scaling for c in chart_scaling(res, charts)],
    }
    summary = chart_summary(outcomes, charts)

    by_id = defaultdict(list)
    for o in outcomes.values():
        by_id[o.get("id")].append(o)

    lines = [f"# System test report: {meta.get('stack', '?')}", "",
             f"- Directory: `{meta.get('directory_url', '?')}`",
             f"- Quiz: `{meta.get('quiz', '?')}` · git `{meta.get('git', '?')}`",
             f"- Run: {meta.get('started', '?')} → {meta.get('finished', '?')}"]
    clock = meta.get("clock") or {}
    end = meta.get("clock_end") or {}
    if clock.get("calibrated"):
        line = (f"- Clock: this machine's clock ran at {clock['rate']:.3f}× real time "
                f"(wall clock {clock['wall_offset_ms']:+.0f} ms off); every timing below is corrected "
                f"against NTP ({clock['server']})")
        if "rate" in end:
            line += f". End-of-run check: {end['rate']:.3f}×"
            if abs(end["rate"] - clock["rate"]) > 0.005:
                line += f" (the rate changed by {abs(end['rate'] - clock['rate']) * 100:.1f}%, so long timings may be off by up to that much)"
        lines.append(line)
    elif clock:
        lines += ["", f"> ⚠️ **The clock could not be calibrated** ({clock.get('error')}). Timings use "
                  "this machine's clock as is, which may run fast or slow (WSL2 often does)."]
    lines.append("")
    if summary:
        lines += [f"![summary](charts/{summary})", ""]
    lines += ["| ID | Feature | Pass condition | Result | Key numbers | Charts |",
              "|---|---|---|---|---|---|"]
    for test_id in ORDER:
        runs = by_id.get(test_id, [])
        if not runs and not per_test.get(test_id):
            continue
        result = ", ".join(sorted({r["outcome"] for r in runs})) or "not run"
        icon = "✅" if runs and all(r["outcome"] == "passed" for r in runs) else \
            "❌" if any(r["outcome"] in ("failed", "error") for r in runs) else "➖"
        feature = runs[0].get("feature", "") if runs else ""
        links = " ".join(f"[{i + 1}](charts/{c})" for i, c in enumerate(per_test.get(test_id, [])))
        lines.append(f"| {test_id} | {feature} | {PASS_CONDITIONS.get(test_id, '')} | {icon} {result} | "
                     f"{key_numbers(d, test_id, scaling)} | {links} |")
    failures = [o for o in outcomes.values() if o["outcome"] in ("failed", "error")]
    if failures:
        lines += ["", "## Failures", ""]
        for o in failures:
            lines += [f"### {o.get('id', '?')} {o.get('feature', '')}", "", "```",
                      o.get("message", "")[-1200:], "```", ""]
    if scaling:
        lines += ["", "## S9 scaling scenarios", "",
                  "| Scenario | Capacity/server | Games | Servers (start → peak) | New server ready after "
                  "| Max host delay | Hosts that waited | Scale-in |",
                  "|---|---|---|---|---|---|---|---|"]
        for r in scaling:
            s = r["summary"]
            if "scale_out_events" not in s:  # runs saved before this was recorded
                s["scale_out_events"] = scale_out_events(r["timeline"], r["phases"]["t_start"])
            ready = ", ".join(f"{e['ready_after_sec']:.0f} s" for e in s.get("scale_out_events", [])
                              if e.get("ready_after_sec") is not None) or "n/a"
            lines.append(f"| {r['scenario']} | {r['capacity']} | {s['games']} | "
                         f"{s['baseline_desired']} → {s['peak_active_servers']} | {ready} | "
                         f"{s['max_host_delay_sec']:.1f} s | {s['hosts_that_waited']} | {fmt_sec(s['scale_in_sec'])} |")
        lines.append("")
        fm = scaling[0].get("fleet_manager_settings", {})
        if fm:
            lines.append("Fleet Manager settings: " + ", ".join(f"`{k}={v}`" for k, v in sorted(fm.items())
                                                                 if k.endswith(("_SEC", "SERVERS", "PER_RUN"))))
            lines.append("")
        for c in per_test["S9"]:
            lines += [f"![{c}](charts/{c})", ""]
    lines += ["", "## All charts", ""]
    for test_id in ORDER:
        for c in per_test.get(test_id, []):
            if test_id != "S9":
                lines += [f"![{c}](charts/{c})", ""]
    out = os.path.join(run_dir, "report.md")
    # A report.md that was edited by hand (marked on its first line) is never overwritten.
    if os.path.exists(out):
        with open(out) as f:
            if f.readline().startswith(HAND_EDITED_MARK):
                out = os.path.join(run_dir, "report_generated.md")
    with open(out, "w") as f:
        f.write("\n".join(lines) + "\n")
    return out


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python test/system/report.py <run directory>")
    print(build(sys.argv[1]))
