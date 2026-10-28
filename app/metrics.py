"""Process resource usage for the admin dashboard (stdlib only, Linux /proc).

Per-worker CPU/RAM is impossible to attribute honestly (workers are asyncio
tasks inside ONE Python process sharing the default thread pool), so we show
what is real: RSS, CPU seconds, CPU % (since process start), thread and open-
file counts.  Per-worker we expose activity metrics (cycles/delivered/errors
/last poll) instead of fake resource splits.

Cross-platform: returns None-ish values on non-Linux rather than failing.
"""
from __future__ import annotations

import os


def _rss_bytes() -> int | None:
    try:
        with open(f"/proc/{os.getpid()}/status", encoding="ascii") as f:
            for line in f:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    return int(parts[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def _cpu_seconds() -> float | None:
    try:
        with open(f"/proc/{os.getpid()}/stat", encoding="ascii") as f:
            data = f.read().rsplit(")", 1)[-1].split()
        # fields after the comm ')' are 1-indexed per the proc(5) manual:
        # utime is field 14 → index 11, stime is field 15 → index 12
        clk = os.sysconf("SC_CLK_TCK")
        return (int(data[11]) + int(data[12])) / clk
    except (OSError, ValueError, IndexError):
        return None


def process_snapshot() -> dict:
    """CPU seconds / percent, RSS, threads, fds, uptime-ish counters."""
    pid = os.getpid()
    rss = _rss_bytes()
    cpu = _cpu_seconds()
    # CPU % relative to process life (uptime in seconds = /proc/<pid> age)
    cpu_pct: float | None = None
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii") as f:
            data = f.read().rsplit(")", 1)[-1].split()
        # starttime is field 22 per proc(5) → index 19 after the ')' split
        age_s = int(data[19]) / os.sysconf("SC_CLK_TCK")
        if cpu is not None and age_s > 1:
            # cap at 100*cpus (multi-core) — clamp for display sanity
            cpu_pct = min(100 * os.cpu_count(), (cpu / age_s) * 100)
    except (OSError, ValueError, IndexError):
        pass

    def _count(path: str) -> int | None:
        try:
            return len(os.listdir(path))
        except OSError:
            return None

    ncpu = os.cpu_count()
    return {
        "pid": pid,
        "rss_bytes": rss,
        "cpu_sec": cpu,
        "cpu_pct": cpu_pct,
        "threads": _count(f"/proc/{pid}/task"),
        "fd_count": _count(f"/proc/{pid}/fd"),
        "ncpu": ncpu,
    }
