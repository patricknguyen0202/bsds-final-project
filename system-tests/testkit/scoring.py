"""Scoring oracle: what points, ranks and leaderboards the server should report.

- Points for a correct answer: round(1000 x (1 - responseMs / (2 x timeLimitMs))). A
  wrong or missing answer scores 0 (the caller decides that). Computed in integers,
  rounding an exact .5 up (as Go's math.Round does), so there is no floating-point
  drift. Tests pick response times that avoid exact halves anyway.
- Ranks are competition ranks: tied scores share a rank (1, 2, 2, 4).
- No tie-break order is defined for equal scores, so leaderboards are compared rank by
  rank, each rank as a set, and a tie cut off at the end of a top-N may show any of the
  tied players.
"""

from __future__ import annotations

from typing import Any


def expected_points(response_ms: int, time_limit_ms: int, min_response_ms: int = 0) -> int:
    """Points for one correct answer. Answers faster than ``min_response_ms`` score 0
    (anti-cheat)."""
    if response_ms < min_response_ms:
        return 0
    num = 1000 * (2 * time_limit_ms - response_ms)  # 1000 * (1 - r / 2T) = num / den
    den = 2 * time_limit_ms
    return max(0, (2 * num + den) // (2 * den))  # round half up


def competition_ranks(scores: dict[str, int]) -> dict[str, int]:
    """Rank = 1 + number of players with a strictly higher score."""
    ordered = sorted(scores.values(), reverse=True)
    first_at = {}
    for i, s in enumerate(ordered):
        first_at.setdefault(s, i + 1)
    return {name: first_at[s] for name, s in scores.items()}


def check_leaderboard(actual: list[dict[str, Any]], scores: dict[str, int], n: int) -> list[str]:
    """Errors if ``actual`` is not a correct top-``n`` of ``scores``; empty if it is.

    Checks length, each entry's score and rank, no unknown or duplicate players, ranks in
    order, and that nobody ranked above the last shown entry is missing.
    """
    errors = []
    ranks = competition_ranks(scores)
    want_len = min(n, len(scores))
    if len(actual) != want_len:
        errors.append(f"{len(actual)} entries, expected {want_len}")
    seen: set[str] = set()
    last_rank = 0
    for e in actual:
        name = e.get("username")
        if name not in scores:
            errors.append(f"unknown player {name!r}")
            continue
        if name in seen:
            errors.append(f"{name!r} listed twice")
        seen.add(name)
        if e.get("score") != scores[name] or e.get("rank") != ranks[name]:
            errors.append(
                f"{name!r}: rank {e.get('rank')} score {e.get('score')}, "
                f"expected rank {ranks[name]} score {scores[name]}"
            )
        if e.get("rank", 0) < last_rank:
            errors.append(f"{name!r} out of order (rank {e.get('rank')} after {last_rank})")
        last_rank = max(last_rank, e.get("rank", 0))
    missing = sorted(u for u, r in ranks.items() if r < last_rank and u not in seen)
    if missing:
        errors.append(f"missing players ranked above {last_rank}: {missing}")
    return errors


def leaderboards_equal(a: list[dict[str, Any]], b: list[dict[str, Any]]) -> bool:
    """True if both lists hold the same (username, score) entries at each rank."""

    def groups(entries: list[dict[str, Any]]) -> dict[int, set[tuple[str, int]]]:
        out: dict[int, set[tuple[str, int]]] = {}
        for e in entries:
            out.setdefault(e["rank"], set()).add((e["username"], e["score"]))
        return out

    return len(a) == len(b) and groups(a) == groups(b)
