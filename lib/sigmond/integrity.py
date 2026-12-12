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
