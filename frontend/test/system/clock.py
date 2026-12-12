"""Real time for the system tests, corrected for a drifting local clock.

Some machines' clocks run a few percent fast or slow. WSL2 is a known case, especially after the
laptop sleeps: on the machine this suite was written on, the clock ran about 6% slow. Every
duration the suite reports, and every timestamp it lines up with CloudWatch, would be off by that
much.

calibrate() measures the local monotonic clock against NTP over a few seconds. now() then
returns an estimate of real epoch time: the NTP time at calibration plus the local monotonic time
since then, divided by the measured rate. Use now() for every measurement, both durations and
timestamps.
"""
import socket
import struct
import time

# Tried in order; any of them is fine (all are synchronized to UTC within milliseconds). One
# failing server, or a dropped UDP packet, must not leave a whole run uncorrected.
NTP_SERVERS = ("time.cloudflare.com", "time.google.com", "time.aws.com", "pool.ntp.org")
NTP_EPOCH_OFFSET = 2208988800  # seconds from 1900-01-01 (NTP) to 1970-01-01 (Unix)


def _ntp_sample(server):
    """One NTP query: (server time at the round trip's midpoint, local monotonic at the midpoint,
    local wall clock at the midpoint, round-trip seconds)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(3)
        m0, w0 = time.monotonic(), time.time()
        s.sendto(b"\x1b" + 47 * b"\0", (server, 123))
        data, _ = s.recvfrom(48)
        m1, w1 = time.monotonic(), time.time()
    secs, frac = struct.unpack("!II", data[40:48])
    return secs - NTP_EPOCH_OFFSET + frac / 2**32, (m0 + m1) / 2, (w0 + w1) / 2, m1 - m0


def _best_sample(samples):
    """Query the servers until `samples` answers arrive (at most 3 tries per server), and return
    the answer with the shortest round trip, which has the smallest timing error."""
    answers, failures = [], []
    for server in NTP_SERVERS:
        for _ in range(3):
            if len(answers) >= samples:
                break
            try:
                answers.append((*_ntp_sample(server), server))
            except OSError as exc:
                failures.append(f"{server}: {exc}")
            time.sleep(0.2)
        if len(answers) >= samples:
            break
    if not answers:
        raise OSError("no NTP server answered (" + "; ".join(failures[-4:]) + ")")
    return min(answers, key=lambda a: a[3])


class TrueClock:
    def __init__(self):
        # (real epoch at anchor, local monotonic at anchor, local seconds per real second)
        self._params = (time.time(), time.monotonic(), 1.0)
        self.info = {"calibrated": False}

    def now(self):
        anchor_real, anchor_mono, rate = self._params  # one read, so a recalibration is atomic
        return anchor_real + (time.monotonic() - anchor_mono) / rate

    def measure(self, span_sec=10.0, samples=3):
        """Measure the local clock against NTP without changing now(). Returns a dict."""
        a = _best_sample(samples)
        time.sleep(span_sec)
        b = _best_sample(samples)
        real = b[0] - a[0]
        return {"rate": (b[1] - a[1]) / real, "wall_offset_ms": (b[2] - b[0]) * 1000,
                "span_sec": real, "max_rtt_ms": max(a[3], b[3]) * 1000, "ntp_time": b[0],
                "mono_at_ntp_time": b[1], "servers": sorted({a[4], b[4]})}

    def calibrate(self, span_sec=10.0, samples=3):
        """Measure, then make now() follow NTP time at the measured rate. If NTP cannot be
        reached, or the rate is implausible, now() keeps its previous calibration."""
        try:
            m = self.measure(span_sec, samples)
        except OSError as exc:
            self.info = {**self.info, "error": str(exc)}
            return self.info
        if not 0.8 < m["rate"] < 1.2:
            self.info = {**self.info, "error": f"implausible clock rate {m['rate']:.3f}; not applied"}
            return self.info
        self._params = (m["ntp_time"], m["mono_at_ntp_time"], m["rate"])
        self.info = {"calibrated": True, "rate": m["rate"], "wall_offset_ms": m["wall_offset_ms"],
                     "span_sec": m["span_sec"], "max_rtt_ms": m["max_rtt_ms"],
                     "server": ", ".join(m["servers"]),
                     "at": m["ntp_time"]}
        return self.info


clock = TrueClock()


def now():
    """Real epoch seconds (NTP-corrected once calibrate() has run)."""
    return clock.now()
