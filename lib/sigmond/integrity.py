"""Sample integrity: what happened to each RX888's samples, minute by minute.

Design: docs/superpowers/specs/2026-12-12-sample-integrity-design.md.

This module is PURE: it parses journal lines, works out the A-level and the
input floor, builds one row per radiod per minute and (later) summarizes rows.
All I/O lives in ``sigmond.integrity_sources``.

The rule every function here keeps: a quantity nobody measured is ``None``,
never 0.  A zero means someone counted and found nothing.
"""

from __future__ import annotations

import re
from typing import Optional

#: One USB transfer from the RX888: 2 ms at 129.6 Msps, 4 ms at 64.8 Msps.
#: Host-side checks cannot size a loss more finely than this, because
#: transfers reach radiod with about that much jitter.
TRANSFER_SAMPLES = 259_200

_NUM = r"[-+]?[\d,']+(?:\.\d+)?"


def _num(text: str) -> float:
    return float(text.replace(",", "").replace("'", ""))


def _int(text: str) -> int:
    return int(round(_num(text)))


# The fork's per-minute line (ka9q-radio src/rx888.c, clock-step-logging +
# clock-rate-log).
_RATE = re.compile(
    rf"RX888 measured sample rate: ({_NUM}) Hz vs nominal ({_NUM}) Hz "
    rf"\(({_NUM}) ppm\); USB xfers ok \+(\d+) failed \+(\d+) short \+(\d+) "
    rf"\(missing ({_NUM}) samples\); FX3 PIB errors (n/a|\+\d+)")

# The fork's step line: fires only above clock-step-threshold (default 50 ms).
_STEPPED = re.compile(
    rf"RX888 RTP<->GPS offset STEPPED ({_NUM}) s over ({_NUM}) s "
    rf"\(~({_NUM}) samples (missing|extra); USB xfer failures \+(\d+); "
    rf"cumulative ({_NUM}) s\)")

# The fork's FX3 counter line, logged only when a counter moved.
_FX3 = re.compile(
    r"RX888 FX3 reports PIB errors \+(\d+) \(last arg 0x[0-9a-fA-F]+\), "
    r"streaming faults \+(\d+), boot count (\d+)( \(CHANGED: firmware reset\))?")

# Rob's logging patch on Phil's aa52698c (his 12-12 email).
_ROB = re.compile(
    rf"RX888 loss accounting: USB xfers ok \+(\d+) fail \+(\d+) \(total \d+\) "
    rf"short \+(\d+); host discarded ({_NUM}) samples total; cumulative offset "
    rf"({_NUM}) s = ({_NUM}) samples = {_NUM} xfers since (\d+) s ago")


def parse_line(text) -> Optional[dict]:
    """One journal line -> a dict naming its kind, or None for anything else."""
    if not text:
        return None
    m = _RATE.search(text)
    if m:
        pib = m.group(8)
        return {"kind": "rate", "rate_hz": _num(m.group(1)),
                "nominal_hz": _num(m.group(2)), "ppm": _num(m.group(3)),
                "xfers_ok": int(m.group(4)), "xfers_failed": int(m.group(5)),
                "xfers_short": int(m.group(6)),
                "missing_samples": _int(m.group(7)),
                "fx3_pib": None if pib == "n/a" else int(pib[1:])}
    m = _STEPPED.search(text)
    if m:
        return {"kind": "stepped", "move_s": _num(m.group(1)),
                "over_s": _num(m.group(2)), "samples": _int(m.group(3)),
                "missing": m.group(4) == "missing",
                "usb_failures": int(m.group(5)),
                "cumulative_s": _num(m.group(6))}
    m = _FX3.search(text)
    if m:
        return {"kind": "fx3", "pib": int(m.group(1)), "faults": int(m.group(2)),
                "boot": int(m.group(3)), "reset": bool(m.group(4))}
    m = _ROB.search(text)
    if m:
        return {"kind": "rob", "xfers_ok": int(m.group(1)),
                "xfers_failed": int(m.group(2)), "xfers_short": int(m.group(3)),
                "host_discarded": _int(m.group(4)),
                "cumulative_s": _num(m.group(5)),
                "cumulative_samples": _int(m.group(6)),
                "since_s": int(m.group(7))}
    return None


# ---------------------------------------------------------------------------
# A-level and the input floor
# ---------------------------------------------------------------------------

#: T-levels whose host clock holds well enough to measure a rate against.
GOOD_HOST_T_LEVELS = ("T4", "T5", "T6")

#: A governed RX888 against a disciplined host holds within this (ppm).
A1_PPM_LIMIT = 0.1

#: Fewest minutes of rate data before the measured A-level means anything.
MIN_RATE_MINUTES = 10

#: Freshness when a gpsdo-monitor report gives no probe interval.
DEFAULT_GPSDO_FRESH_S = 60.0


def _utc_epoch(text) -> Optional[float]:
    from datetime import datetime, timezone
    if not isinstance(text, str):
        return None
    for fmt in ("%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S.%fZ"):
        try:
            return datetime.strptime(text, fmt).replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def declared_a_level(reports, radiod_id: str, now: float) -> dict:
    """The A-level gpsdo-monitor declares for ``radiod_id``.

    A report counts only when it is schema v1, fresh (under three probe
    intervals old) and names this radiod in ``governs``.  No such report means
    "not declared", never A0: absence of a GPSDO report is not evidence that the
    RX888 runs on its crystal.
    """
    claims = []
    for rep in reports or []:
        if not isinstance(rep, dict) or rep.get("schema") != "v1":
            continue
        written = _utc_epoch(rep.get("written_utc"))
        if written is None:
            continue
        interval = rep.get("probe_interval_sec")
        fresh_s = (3.0 * float(interval) if isinstance(interval, (int, float))
                   and interval > 0 else DEFAULT_GPSDO_FRESH_S)
        if now - written > fresh_s:
            continue
        governs = rep.get("governs") or []
        if not isinstance(governs, list):
            continue
        ids = {g.split(":", 1)[1] if g.startswith("radiod:") else g
               for g in governs if isinstance(g, str)}
        if radiod_id not in ids:
            continue
        device = rep.get("device") if isinstance(rep.get("device"), dict) else {}
        claims.append((str(device.get("serial") or "?"), rep.get("a_level_hint")))
    if not claims:
        return {"a_level": None, "serial": None, "note": "not declared"}
    if len(claims) > 1:
        return {"a_level": None, "serial": None,
                "note": "ambiguous: " + ", ".join(s for s, _ in claims)}
    serial, hint = claims[0]
    if hint not in ("A0", "A1"):
        return {"a_level": None, "serial": serial,
                "note": f"unrecognized hint {hint!r}"}
    return {"a_level": hint, "serial": serial, "note": f"gpsdo {serial}"}


def measured_a_level(ppm_values, t_level) -> dict:
    """The A-level the RX888's own rate shows against the host clock.

    Below T4 the host clock wanders as much as a crystal would, so the answer
    there is "not measured", not a guess.
    """
    if t_level not in GOOD_HOST_T_LEVELS:
        return {"a_level": None, "median_ppm": None,
                "note": "not measured below T4"}
    vals = sorted(float(v) for v in (ppm_values or []) if v is not None)
    if len(vals) < MIN_RATE_MINUTES:
        return {"a_level": None, "median_ppm": None, "note": "too few minutes"}
    n = len(vals)
    median = vals[n // 2] if n % 2 else (vals[n // 2 - 1] + vals[n // 2]) / 2
    level = "A1" if abs(median) <= A1_PPM_LIMIT else "A0"
    return {"a_level": level, "median_ppm": round(median, 4),
            "note": f"median {median:+.3f} ppm over {n} min"}


def input_floor(t_level, a_level) -> dict:
    """The smallest input loss this station can see, and whether it can keep
    a running total (A1 and T4 or better) or sees steps only."""
    return {"floor_samples": TRANSFER_SAMPLES,
            "total": a_level == "A1" and t_level in GOOD_HOST_T_LEVELS}
