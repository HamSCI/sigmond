"""Journal lines per unit per hour, and which units flood.

sigmond-service-events.timer counts what arrived since its last pass, every
5 minutes, into the `log_lines` section of /run/sigmond/service-events.json.
The daily drift report turns a flood into a fault, and the fleetboard alarms
on a fault, so a new flood shows the day it starts.

The bound comes from seven stations sampled 2026-12-16: the busiest healthy
unit wrote about 3,400 lines an hour, the one flooding unit over 200,000.
"""
from __future__ import annotations

import json
import subprocess
from collections import Counter
from datetime import datetime, timezone
from typing import Optional

from .drift.model import Item

FLOOD_LINES_PER_H = 10_000
FLOOD_HOURS = 3            # an align or a restart can fill one hour; a fault goes on
WINDOW_H = 24
FIRST_READ_S = 300         # the first pass, and one after a long gap
MAX_GAP_S = 900
KEEP_LINES = 1_000         # a finished hour drops units below this
MAX_LINES = 50_000         # per pass; a worse flood counts as this many


def _hour(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H")


def count(prev: Optional[dict], now: float, run=subprocess.run) -> dict:
    """``prev`` (the last pass's section, or None) with the new lines added."""
    prev = prev or {}
    until = int(now)
    since = prev.get("read_to")
    if not isinstance(since, int) or not 0 <= until - since <= MAX_GAP_S:
        since = until - FIRST_READ_S
    this = _hour(now)
    first = _hour(now - WINDOW_H * 3600)
    hours = {}
    for h, units in (prev.get("hours") or {}).items():
        kept = {u: n for u, n in units.items() if h == this or n >= KEEP_LINES}
        if h >= first and kept:
            hours[h] = kept
    try:
        p = run(["journalctl", "-o", "json", "--no-pager", "-n", str(MAX_LINES),
                 f"--since=@{since}", f"--until=@{until}",
                 "--output-fields=_SYSTEMD_UNIT"],
                capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError((p.stderr or "").strip()[:200]
                               or f"journalctl exited {p.returncode}")
    except (OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        return {"read_to": prev.get("read_to"), "hours": hours,
                "error": f"{type(exc).__name__}: {exc}"}
    new: Counter = Counter()
    for ln in (p.stdout or "").splitlines():
        try:
            d = json.loads(ln)
            t = int(d["__REALTIME_TIMESTAMP"]) / 1e6
        except (ValueError, KeyError, TypeError):
            continue
        if since < t <= until:          # both ends of journalctl's range include
            new[_hour(t), str(d.get("_SYSTEMD_UNIT") or "kernel")] += 1
    for (h, unit), n in new.items():
        by_unit = hours.setdefault(h, {})
        by_unit[unit] = by_unit.get(unit, 0) + n
    return {"read_to": until, "hours": hours, "error": None}


def floods(section: Optional[dict]) -> dict:
    """{unit: (hours over the bound, its busiest hour's lines)}."""
    over: dict = {}
    for units in ((section or {}).get("hours") or {}).values():
        for unit, n in units.items():
            if n > FLOOD_LINES_PER_H:
                over.setdefault(unit, []).append(n)
    return {u: (len(ns), max(ns)) for u, ns in sorted(over.items())
            if len(ns) >= FLOOD_HOURS}


def drift_items(status: Optional[dict]) -> list:
    """One fault per flooding unit.  The subject is not the bare unit name, so
    an exception for the unit file does not hide its flood."""
    return [Item("unit", "fault", f"log flood {u}",
                 f"{u} wrote over {FLOOD_LINES_PER_H:,} log lines an hour in "
                 f"{n} of the last {WINDOW_H} hours (most: {peak:,})",
                 "journalctl -k -n 50" if u == "kernel" else f"journalctl -u {u} -n 50")
            for u, (n, peak) in floods((status or {}).get("log_lines")).items()]
