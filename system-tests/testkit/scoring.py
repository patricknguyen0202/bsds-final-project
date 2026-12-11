"""Leaderboard checks for the results the server reports at the end of a game.

- Ranks are competition ranks: tied scores share a rank (1, 2, 2, 4).
- No tie-break order is defined for equal scores, so a tie cut off at the end of a
  top-N may show any of the tied players.
"""

from __future__ import annotations

from typing import Any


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
