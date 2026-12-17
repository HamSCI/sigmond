"""Did radiod garble its own input?  Read from radiod's journal for `smd status`.

radiod's front end can overwrite input its FFT has not read yet, when the FFT
falls behind.  Every channel then gets a wrong block at full strength, and
radiod's FILTER_DROPS stays at 0.  The fleet's radiod (ka9q/ka9q-radio#326)
logs it: "FFT LATE" for each episode, "FFT margin" once a minute.

A radiod without that counter says nothing, and then neither "clean" nor
"garbled" is known.  This module says so rather than call it clean.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Callable, Iterable, List, Optional, Tuple

WINDOW_MIN = 24 * 60
#: Warn when the worst lag passed this share of the limit and nothing was lost.
CLOSE = 0.8
#: GPS epoch as a Unix time, less the 18 leap seconds since (none added since 2017).
GPS_TO_UNIX_S = 315_964_800 - 18

_LATE = re.compile(
    r"FFT LATE: (\d+) input blocks overwritten before the FFT read them, "
    r"over ([\d.,]+) s from GPS time (\d+) ns; worst lag ([\d.,]+) blocks, limit ([\d.,]+)")
_MARGIN = re.compile(r"FFT margin: worst lag ([\d.,]+) of ([\d.,]+) blocks in (\d+) blocks")


def _f(text: str) -> float:
    return float(text.replace(",", "."))        # radiod formats in the host's locale


def parse(line: str) -> Optional[dict]:
    """One log line -> a dict naming its kind, or None for anything else.

    The margin line's "overwritten +N" is left out: it repeats the blocks the
    FFT LATE lines already gave, so adding both would count them twice."""
    m = _LATE.search(line)
    if m:
        return {"kind": "fft_late", "blocks": int(m.group(1)), "seconds": _f(m.group(2)),
                "start": int(m.group(3)) / 1e9 + GPS_TO_UNIX_S,
                "worst_lag": _f(m.group(4)), "limit": _f(m.group(5))}
    m = _MARGIN.search(line)
    if m:
        return {"kind": "fft_margin", "worst_lag": _f(m.group(1)), "limit": _f(m.group(2))}
    return None


def summarize(lines: Iterable[str]) -> Optional[dict]:
    """One radiod's log lines -> counts, or None when it has no counter."""
    minutes = blocks = episodes = 0
    seconds = worst = limit = 0.0
    last = None
    for line in lines:
        p = parse(line)
        if p is None:
            continue
        worst, limit = max(worst, p["worst_lag"]), p["limit"]
        if p["kind"] == "fft_late":
            episodes += 1
            blocks += p["blocks"]
            seconds += p["seconds"]
            last = p["start"]
        else:
            minutes += 1
    if not minutes and not episodes:
        return None
    return {"minutes": minutes, "episodes": episodes, "blocks": blocks,
            "seconds": seconds, "worst": worst, "limit": limit, "last": last}


def _span(minutes: int) -> str:
    return f"{minutes} min" if minutes < 120 else f"{minutes / 60:.0f} h"


def lines_for(unit: str, s: Optional[dict]) -> List[Tuple[str, str]]:
    """(level, text) rows for one radiod."""
    name = unit.removesuffix(".service")
    if s is None:
        return [("info", f"{name}: this radiod does not report garbled blocks, so none can be ruled out")]
    if s["episodes"]:
        when = datetime.fromtimestamp(s["last"], timezone.utc).strftime("%m-%d %H:%M:%S UTC")
        times = "once" if s["episodes"] == 1 else f"{s['episodes']} times"
        return [
            ("warn", f"{name} garbled {s['blocks']} blocks, {times} in the last {_span(max(s['minutes'], 1))} "
                     f"({s['seconds']:.1f} s in all); last at {when}"),
            ("info", "       every channel got wrong data in those moments: radiod's FFT fell "
                     f"{s['worst']:.1f} blocks behind, limit {s['limit']:.1f}"),
            ("info", "       usual cause: the other programs' memory traffic.  "
                     "See docs/PACKET-LOSS-DIAGNOSTICS.md, \"Garbled input blocks\""),
        ]
    text = (f"{name}: no garbled blocks in the last {_span(s['minutes'])}; "
            f"FFT at most {s['worst']:.1f} blocks behind, limit {s['limit']:.1f}")
    if s["limit"] and s["worst"] > CLOSE * s["limit"]:
        return [("warn", text + " -- close")]
    return [("ok", text)]


def status_lines(units: Iterable[str], read: Optional[Callable] = None) -> List[Tuple[str, str]]:
    """Rows for every local radiod unit; [] when there is none."""
    from .commands.check import Unreadable, read_journal
    read = read or read_journal
    out: List[Tuple[str, str]] = []
    for unit in sorted(set(units)):
        try:
            out += lines_for(unit, summarize(read([unit], WINDOW_MIN)))
        except Unreadable:
            out.append(("info", f"{unit.removesuffix('.service')}: cannot read its log "
                                "(run: sudo smd status)"))
    return out
