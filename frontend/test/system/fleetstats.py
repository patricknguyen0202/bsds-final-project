"""Numbers derived from an S9 fleet timeline (shared by test_scaling.py and report.py)."""


def scale_out_events(timeline, t0):
    """Each time desired capacity went up: when, from/to, and when that many servers were ready
    (ACTIVE in the Servers table, i.e. booted, pulled the image and registered)."""
    events, prev = [], None
    for i, s in enumerate(timeline):
        if prev is not None and s["desired"] > prev["desired"] and s["t"] >= t0:
            ready = next((x["t"] for x in timeline[i:] if x["active"] >= s["desired"]), None)
            events.append({"raised_at": s["t"] - t0, "from": prev["desired"], "to": s["desired"],
                           "ready_at": (ready - t0) if ready else None,
                           "ready_after_sec": (ready - s["t"]) if ready else None})
        prev = s
    return events
