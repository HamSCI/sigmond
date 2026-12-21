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

from . import fft_late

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
# clock-rate-log).  The older fork (slipfix, on AC0G-B4) ends "(zero-filled N
# samples)" with no FX3 field.  Since rx888 2591a1a5 the numbers are padded to
# fixed widths (runs of spaces) and the line ends "; FX3 DMA <ppm> ppm" (or
# "n/a"): the rate the FX3 itself moved samples at, from its DMA buffer count.
_RATE = re.compile(
    rf"RX888 measured sample rate:\s+({_NUM}) Hz vs nominal\s+({_NUM}) Hz\s+"
    rf"\(\s*({_NUM}) ppm\);\s+USB xfers ok\s+\+(\d+)\s+failed\s+\+(\d+)\s+short\s+\+(\d+)\s+"
    rf"\((?:missing|zero-filled)\s+({_NUM}) samples\)"
    rf"(?:; FX3 PIB errors (n/a|\+\d+))?(?:\s*; FX3 DMA\s+(n/a|{_NUM} ppm))?")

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


# radiod stopping: systemd's own line (journalctl -u matches it by UNIT=) and
# rx888.c's "rx888 stopped".  A STEPPED line near one is the sample count
# stopping while the clock runs on, not loss.
_STOPPING = re.compile(r"\bStopping radiod@\S+")
_RX888_STOPPED = re.compile(r"(?:^|\s)rx888 stopped\s*$")

#: A STEPPED line this close (s) to radiod stopping is a shutdown artifact.
SHUTDOWN_STEP_WINDOW_S = 2.0


def parse_line(text) -> Optional[dict]:
    """One journal line -> a dict naming its kind, or None for anything else."""
    if not text:
        return None
    m = _RATE.search(text)
    if m:
        pib = m.group(8) or "n/a"          # the older fork form has no FX3 field
        return {"kind": "rate", "rate_hz": _num(m.group(1)),
                "nominal_hz": _num(m.group(2)), "ppm": _num(m.group(3)),
                "xfers_ok": int(m.group(4)), "xfers_failed": int(m.group(5)),
                "xfers_short": int(m.group(6)),
                "missing_samples": _int(m.group(7)),
                "fx3_pib": None if pib == "n/a" else int(pib[1:]),
                "fx3_dma_ppm": (None if not m.group(9) or m.group(9) == "n/a"
                                else _num(m.group(9).split()[0]))}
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
    if _STOPPING.search(text):
        return {"kind": "stop", "what": "systemd stopping"}
    if _RX888_STOPPED.search(text):
        return {"kind": "stop", "what": "rx888 stopped"}
    return fft_late.parse(text)


def split_shutdown_steps(steps, stop_times, window=SHUTDOWN_STEP_WINDOW_S):
    """(real steps, shutdown artifacts): a step within ``window`` seconds of
    radiod stopping is the count halting while the clock runs on.  A step or
    stop with no time is never paired: an untimed step stays a step."""
    stops = [t for t in stop_times if isinstance(t, (int, float))]
    real, shutdown = [], []
    for s in steps:
        t = s.get("t")
        if isinstance(t, (int, float)) and any(abs(t - x) <= window for x in stops):
            shutdown.append(s)
        else:
            real.append(s)
    return real, shutdown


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


def config_a_level(reference) -> dict:
    """The A-level sigmond's own config declares for a radiod.

    ``[radiod.<id>] reference`` in coordination.toml: "gpsdo:<serial>" for a
    GPSDO this host's gpsdo-monitor cannot see (another host, a splitter), or
    "crystal".  Health is not visible from here, so the note says whose word
    it is."""
    ref = (reference or "").strip()
    if not ref:
        return {"a_level": None, "note": "no config line"}
    if ref == "crystal":
        return {"a_level": "A0", "note": "config: crystal"}
    if ref.startswith("gpsdo:") and len(ref) > len("gpsdo:"):
        return {"a_level": "A1",
                "note": f"config: gpsdo {ref[len('gpsdo:'):]} (health not visible here)"}
    return {"a_level": None, "note": f"unrecognized config reference {ref!r}"}


def combine_declared(gpsdo: dict, config: dict) -> dict:
    """One declared A-level from the local gpsdo-monitor and the config line.

    The local gpsdo-monitor wins: it sees the device's health.  The config
    line fills in where no local file speaks.  A disagreement is reported,
    never resolved silently."""
    out = dict(gpsdo)
    c = (config or {}).get("a_level")
    g = gpsdo.get("a_level")
    out["config_disagrees"] = bool(g and c and g != c)
    if not g and c:
        out["a_level"] = c
        out["note"] = config["note"]
    return out


def reference_for(radiods: dict, radiod_id: str, status_addr: str) -> str:
    """The config reference for a radiod, matched by id, status name, or the
    radiod@<id>.conf it runs (coordination keys radiods either way)."""
    conf = f"radiod@{radiod_id}.conf"
    for key, r in (radiods or {}).items():
        if (key == radiod_id or key == status_addr
                or str(r.get("radio_conf", "")).endswith("/" + conf)):
            return str(r.get("reference", "") or "")
    return ""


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


#: The status ruler's floor, measured on B4 (12-12, an hour of one-minute
#: reads): radiod stamps GPS_TIME when its status thread answers, so each read
#: lands up to a few ms late.  A 3-minute envelope with a 5 ms floor gave no
#: false step in that hour and caught injected 5 and 10 ms steps.  Finer
#: floors need a ruler inside radiod (the fork's rate line, Rob's line).
STATUS_RULER_FLOOR_S = 0.005


def input_floor(t_level, a_level, samprate=None) -> dict:
    """The smallest input loss this station can see, and whether it can keep
    a running total (A1 and T4 or better) or sees steps only.

    With the sample rate known, the floor is the status ruler's (5 ms), never
    below one USB transfer."""
    out = {"floor_samples": TRANSFER_SAMPLES,
           "total": a_level == "A1" and t_level in GOOD_HOST_T_LEVELS}
    if samprate:
        out["floor_samples"] = max(TRANSFER_SAMPLES,
                                   int(round(STATUS_RULER_FLOOR_S * samprate)))
        out["floor_ms"] = round(1000.0 * out["floor_samples"] / samprate, 3)
    return out


# ---------------------------------------------------------------------------
# The minute row
# ---------------------------------------------------------------------------

#: A gap between two status reads longer than this means radiod (or the
#: sampler) was away; the ruler starts again instead of judging the gap.
MAX_RULER_GAP_S = 600.0


def _utc_text(now: float) -> str:
    from datetime import datetime, timezone
    return datetime.fromtimestamp(now, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


def _drops_delta(old: dict, new: dict):
    """Zero blocks since the last read, summed over the channels that have a
    baseline; None when none has one.

    A channel with no baseline (first read, or newly seen) counts nothing: its
    counter holds the channel's whole lifetime, not this minute.  A counter
    that went down means radiod recreated that channel: its new count started
    from zero, so the whole new count is this interval's."""
    total, counted = 0, False
    for ssrc, n in new.items():
        before = old.get(ssrc)
        if n is None or before is None:
            continue
        counted = True
        total += n if n < before else n - before
    return total if counted else None


def _sidecar_fill(sidecars):
    """(fill samples, fill runs, spans, rejected) from hf-timestd sidecars.

    A sidecar or run that does not parse is counted as rejected and skipped:
    one malformed file must never stop the sampler."""
    fill = runs = rejected = 0
    spans = []
    for sc in sidecars:
        if not isinstance(sc, dict):
            rejected += 1
            continue
        fr = sc.get("fill_runs") or []
        if not isinstance(fr, list):
            rejected += 1
            fr = []
        for run in fr:
            try:
                a, b = int(run[0]), int(run[1])
            except (TypeError, ValueError, IndexError, KeyError):
                rejected += 1
                continue
            fill += b - a
            runs += 1
        try:
            start = int(sc.get("minute_boundary"))
            spans.append([start, start + int(sc.get("file_duration_sec"))])
        except (TypeError, ValueError):
            pass
    return fill, runs, spans, rejected


def build_row(radiod_id, now, prev, status, drops, journal, sidecars,
              downtime, t_level, declared, measured):
    """One minute of one radiod, and the state the next minute needs.

    ``status``  {"gps_time_ns", "input_samples", "samprate"} or None.
    ``drops``   {ssrc: FILTER_DROPS} for every channel, or None this minute.
    ``journal`` parsed lines (parse_line) from radiod's journal this minute.
    ``sidecars`` hf-timestd sidecar dicts that closed this minute.
    ``downtime`` {"radiod_down_s", "restarts", "causes", "status_error"?}.
    """
    prev = dict(prev) if isinstance(prev, dict) else None
    downtime = downtime or {}
    journal = [j for j in (journal or []) if isinstance(j, dict)]
    rates = [j for j in journal if j.get("kind") == "rate"]
    robs = [j for j in journal if j.get("kind") == "rob"]
    steps = [j for j in journal if j.get("kind") == "stepped"]
    fx3s = [j for j in journal if j.get("kind") == "fx3"]
    lates = [j for j in journal if j.get("kind") == "fft_late"]
    # Either line proves this radiod has the counter; with neither, garbled
    # input is unknown, not zero.
    ffts = lates + [j for j in journal if j.get("kind") == "fft_margin"]
    stops = [j["t"] for j in journal if j.get("kind") == "stop"
             and isinstance(j.get("t"), (int, float))]
    last_stop = (prev or {}).get("last_stop_t")
    steps, shutdown_steps = split_shutdown_steps(
        steps, stops + ([last_stop] if isinstance(last_stop, (int, float)) else []))

    # --- the status ruler: INPUT_SAMPLES against GPS_TIME -----------------
    shortfall = ppm = None
    restarted = bool(downtime.get("restarts")) or bool(downtime.get("radiod_down_s"))
    if status is None:
        ruler_state = "no-status"
    elif prev is None or prev.get("gps_time_ns") is None:
        ruler_state = "first"
    elif restarted or (prev.get("ssrc") is not None
                       and status.get("ssrc") != prev.get("ssrc")):
        # A restart inside the minute, or a different reference channel: the
        # two reads do not share a sample count, whatever their difference.
        ruler_state = "re-based"
    else:
        d_gps_s = (status["gps_time_ns"] - prev["gps_time_ns"]) / 1e9
        d_samples = status["input_samples"] - prev["input_samples"]
        if d_samples < 0 or d_gps_s <= 0 or d_gps_s > MAX_RULER_GAP_S:
            ruler_state = "re-based"
        else:
            ruler_state = "ok"
            expected = d_gps_s * status["samprate"]
            shortfall = int(round(expected - d_samples))
            ppm = -1e6 * shortfall / expected if expected else None

    # The ruler: a check inside radiod outranks the status ruler, which reads
    # the host clock through radiod's status thread (5-12 ms/h of noise on B4
    # and SIGMA, 12-14).  The status shortfall is still computed and carried.
    # One precedence for both fields, fork > rob > status (review of 24c2d6b,
    # #5: journal_source once preferred rob while ruler preferred fork).
    ruler = "fork" if rates else ("rob" if robs else "status")
    journal_source = ruler if ruler != "status" else None

    # --- radiod's zero blocks ---------------------------------------------
    old_drops = (prev or {}).get("drops") or {}
    if drops is None:
        zero_blocks = None
        new_drops = dict(old_drops)
    else:
        zero_blocks = _drops_delta(old_drops, drops)
        # Merge: a channel missing from this read keeps its baseline.
        new_drops = {**old_drops, **{k: v for k, v in drops.items() if v is not None}}

    # --- client fills from hf-timestd sidecars ----------------------------
    if sidecars:
        client_fill, client_runs, spans, rejected = _sidecar_fill(sidecars)
    else:
        client_fill = client_runs = spans = None
        rejected = 0

    a_decl = (declared or {}).get("a_level")
    a_meas = (measured or {}).get("a_level")
    a_disagree = (a_decl != a_meas) if (a_decl and a_meas) else None
    samprate = (status or {}).get("samprate") or (prev or {}).get("samprate")
    floor = input_floor(t_level, a_decl or a_meas, samprate)

    causes = list(downtime.get("causes") or [])
    for s in steps:
        causes.append("step %+.3f s (%s)" % (
            s["move_s"], "usb failure" if s["usb_failures"] else "no usb failure"))
    for s in shutdown_steps:
        causes.append("shutdown step %+.3f s (not loss)" % s["move_s"])
    for f in fx3s:
        if f.get("reset"):
            causes.append("fx3 firmware reset")
        if f.get("pib"):
            causes.append(f"fx3 overflow +{f['pib']}")
    for f in lates:
        causes.append("fft late: %d input blocks garbled (%g of %g blocks behind)" % (
            f["blocks"], f["worst_lag"], f["limit"]))

    row = {
        "kind": "radiod",
        "utc": _utc_text(now),
        "radiod": radiod_id,
        "ruler": ruler,
        "journal_source": journal_source,
        "ruler_state": ruler_state,
        "input_shortfall_samples": shortfall,
        "input_ppm": ppm,
        "input_total_samples": robs[-1]["cumulative_samples"] if robs else None,
        "rob_xfers_failed": sum(r["xfers_failed"] for r in robs) if robs else None,
        "rob_xfers_short": sum(r["xfers_short"] for r in robs) if robs else None,
        "usb_failed_samples": sum(r["missing_samples"] for r in rates) if rates else None,
        "fx3_pib": (sum(r["fx3_pib"] for r in rates if r["fx3_pib"] is not None)
                    if any(r["fx3_pib"] is not None for r in rates) else None),
        "steps": steps,
        "shutdown_steps": shutdown_steps,
        "stops": stops,
        "fork_rate_lines": len(rates),
        # True when every rate line this minute carried an FX3 count, False
        # when any read "n/a" or had no FX3 field (the slipfix fork, SDDC 2.2
        # firmware), None with no rate line.  Without it an FX3 overflow below
        # the 50 ms step threshold shows nowhere in the fork's lines.
        "fork_fx3": (all(r["fx3_pib"] is not None for r in rates)
                     if rates else None),
        "fork_xfers_failed": sum(r["xfers_failed"] for r in rates) if rates else None,
        "fork_xfers_short": sum(r["xfers_short"] for r in rates) if rates else None,
        "fork_ppm": [r["ppm"] for r in rates],
        # Input the FFT read after the front end had overwritten it: every
        # channel got a wrong block at full strength.  No other field shows it.
        "fft_garbled_blocks": sum(f["blocks"] for f in lates) if ffts else None,
        "fft_garbled_s": round(sum(f["seconds"] for f in lates), 2) if ffts else None,
        "fft_late_episodes": len(lates) if ffts else None,
        "fft_late_starts": [f["start"] for f in lates],
        "fft_worst_lag": max(f["worst_lag"] for f in ffts) if ffts else None,
        "fft_lag_limit": ffts[-1]["limit"] if ffts else None,
        "zero_blocks": zero_blocks,
        "client_fill_samples": client_fill,
        "client_fill_runs": client_runs,
        "sidecar_spans": spans,
        "sidecars_rejected": rejected,
        "radiod_down_s": downtime.get("radiod_down_s"),
        "restarts": downtime.get("restarts"),
        "status_error": downtime.get("status_error"),
        "causes": causes,
        "t_level": t_level,
        "a_declared": a_decl,
        "a_measured": a_meas,
        "a_disagree": a_disagree,
        "floor_samples": floor["floor_samples"],
        "floor_total": floor["total"],
        "floor_ms": floor.get("floor_ms"),
    }
    if status is not None:
        new_prev = {"gps_time_ns": status["gps_time_ns"],
                    "input_samples": status["input_samples"],
                    "ssrc": status.get("ssrc"),
                    "samprate": status.get("samprate")}
    else:
        new_prev = {"gps_time_ns": (prev or {}).get("gps_time_ns"),
                    "input_samples": (prev or {}).get("input_samples"),
                    "ssrc": (prev or {}).get("ssrc"),
                    "samprate": (prev or {}).get("samprate")}
    new_prev["drops"] = new_drops
    new_prev["last_stop_t"] = max(stops) if stops else last_stop
    new_prev["rob_cumulative_samples"] = (
        robs[-1]["cumulative_samples"] if robs
        else (prev or {}).get("rob_cumulative_samples"))
    return row, new_prev
