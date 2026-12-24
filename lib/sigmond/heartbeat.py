"""Station heartbeat assembler — the honest per-station envelope.

Eight fleet defects in a single session were SILENT while some metric
reported success (``docs/PRODUCER-THREAT-MODEL.md``, "Metrics that lie").
The heartbeat is the answer: one JSON envelope per station per interval,
assembled ONLY from signals that cannot lie, in which every block is
able to say "I don't know", and in which "nothing was measured" can
never render as healthy.

Three rules shape everything below.

1. **The assembler's only jobs are honesty and atomicity.**  It does not
   decide whether a station is up — the server derives availability from
   heartbeat ARRIVAL times, never from envelope content, because a host
   that has stopped cannot report that it stopped.
2. **A reader that fails makes its block INDETERMINATE, never absent and
   never healthy.**  Every reader call is wrapped; an exception becomes
   ``verdict=INDETERMINATE`` with the exception in the reason.  A block
   that vanished on failure would let a broken probe read as a clean
   bill of health, which is the exact defect class this exists to catch.
   One exception, and it is a positive fact, not a failure: a block with
   nothing to measure on this station (gaps without hf-timestd, integrity
   without a radiod) raises ``NotApplicable``; the block is left out and
   the envelope's ``not_applicable`` says why.  A check that cannot tell
   (an unreadable directory) never counts as "not applicable".
3. **Verdicts are worst-wins.**  The rollup is the worst block, named,
   with that block's reason — so the one line an operator reads always
   points at the evidence.

``sigmond.heartbeat_schema`` holds the wire contract and is stdlib-only
because it is rsynced verbatim to the server host; THIS module is the
producer side and may use the rest of sigmond freely.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from .doctor import SOFT_FINDING_KINDS
from .heartbeat_schema import BLOCK_NAMES, KIND, PRECEDENCE, SCHEMA_VERSION
from .safe_write import read_nofollow

log = logging.getLogger(__name__)

# --- defaults for the production wiring -----------------------------------

AUTHORITY_PATH = "/run/hf-timestd/authority.json"
# Same freshness window as hamsci_dsp.timing.DEFAULT_FRESHNESS_SEC.
AUTHORITY_FRESHNESS_SEC = 60.0

GAP_TSV_PATH = "/var/log/gap-hourly.tsv"
# Present when hf-timestd is installed: the gap sampler reads its sidecars.
HF_TIMESTD_DIR = "/opt/git/sigmond/hf-timestd"
# radiod@<id>.conf here means this station runs a radiod to watch.
RADIO_CONF_DIR = "/etc/radio"
# The sample-integrity sampler's rows (sigmond.integrity_sources).
INTEGRITY_DIR = "/var/lib/sigmond/integrity"
# The sampler runs every minute; three minutes without a row means it stopped.
INTEGRITY_MAX_AGE_SEC = 180
INTEGRITY_WINDOW_SEC = 3600
# One USB transfer, as sigmond.integrity.TRANSFER_SAMPLES (a test pins the
# match).  Not imported: that module's closure would join smd's preload lists.
INTEGRITY_TRANSFER_SAMPLES = 259_200
# Say "close" when radiod's FFT passed this share of the lag that garbles
# input, as sigmond.fft_late.CLOSE (a test pins the match; not imported, above).
FFT_LAG_CLOSE = 0.8
# Stages a machine plays whose counter is not built yet: listed, never a
# reason for INDETERMINATE.  As integrity_events.DEFERRED_STAGES (a test pins
# the match; not imported, see INTEGRITY_TRANSFER_SAMPLES).
DEFERRED_STAGES = {"client": "stream-quality snapshot, v3.101"}
# Most events the block lists; the totals count them all.
INTEGRITY_EVENTS_LISTED = 50
# Blocks the board shows but the headline ignores.  None now: `integrity`
# was held out (12-12) until Michael set the tolerable loss level, and on
# 12-19 he set it: no level is tolerable.  A single lost transfer or zero
# block turns the headline INVALID for the hour, which is the point.
ROLLUP_EXCLUDED = ()
# 2x the sampler's hourly cadence: one missed run is a hiccup, two means
# the sampler is not running and the last row is no longer evidence.
GAP_ROW_MAX_AGE_SEC = 7200
GAP_ROW_UTC_FORMAT = "%Y-%m-%dT%H:%MZ"
# The integrity rows stamp to the second.
GAP_ROW_UTC_FORMAT_S = "%Y-%m-%dT%H:%M:%SZ"

WATERMARKS_DB = "/var/lib/hs-uploader/watermarks.db"
HS_UPLOADER_SRC = "/opt/git/sigmond/hs-uploader/src"
BACKLOG_TIMEOUT_SEC = 20

SIGMOND_BASE = "/opt/git/sigmond"
MANIFEST_PATH = "/etc/sigmond-appliance/manifest.txt"

# Config contract default.  assemble() substitutes it rather than
# emitting an envelope that fails its own validate(): a heartbeat that
# cannot be validated is dropped at the server, which is silence — the
# exact failure mode this feature exists to remove.
DEFAULT_INTERVAL_SEC = 300

SPOOL_DIR = "/var/lib/sigmond/heartbeat"
SPOOL_MAX_AGE_SEC = 24 * 3600

_EMITTED_AT_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_FILENAME_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"


class NotApplicable(Exception):
    """This station has nothing the block measures: gaps without hf-timestd,
    integrity without a radiod.  ``assemble`` leaves the block out (so it
    cannot drag the headline to INDETERMINATE) and records the reader's
    sentence under the envelope's ``not_applicable``."""


class ReaderUnavailable(Exception):
    """A reader could not measure, and knows exactly why.

    Distinct from every other exception on purpose: ``assemble`` renders
    this one's message VERBATIM as the block's reason (no exception class
    name, no traceback noise), because a reader raising this has already
    written the sentence an operator needs to read.  Anything else that
    escapes a reader is a surprise, and gets the class name attached so
    the surprise is visible.
    """


# The daily drift report (sigmond.drift); fresh for 36 h.
DRIFT_JSON_PATH = "/var/lib/sigmond/drift.json"
DRIFT_FRESH_S = 36 * 3600


@dataclass
class HeartbeatPaths:
    """Where the production readers look.  Every path is overridable so
    tests never touch a real host path."""
    base: str = SIGMOND_BASE
    manifest_path: str = MANIFEST_PATH
    authority_json: str = AUTHORITY_PATH
    gap_tsv: str = GAP_TSV_PATH
    integrity_dir: str = INTEGRITY_DIR
    watermarks_db: str = WATERMARKS_DB
    hs_uploader_src: str = HS_UPLOADER_SRC
    spool_dir: str = SPOOL_DIR
    drift_json: str = DRIFT_JSON_PATH
    hf_timestd_dir: str = HF_TIMESTD_DIR
    radio_conf_dir: str = RADIO_CONF_DIR


# ---------------------------------------------------------------------------
# assemble
# ---------------------------------------------------------------------------

def assemble(now, config: dict, readers, uptime_s: Optional[float] = None) -> dict:
    """Build one heartbeat envelope.  Pure, given its inputs.

    ``now``      datetime (naive is treated as UTC) or epoch seconds.
    ``config``   ``{"station": str, "callsign": str|None, "grid": str|None,
                 "interval_sec": int}``.  ``station`` is REQUIRED and a
                 missing one raises ``ValueError``: a station that does
                 not know its own name cannot be attributed on the board,
                 and a systemd unit failing loudly at that is the design.
                 ``grid`` is truncated to 6 characters — a full Maidenhead
                 grid locates a private residence to a few tens of metres,
                 and the board never needs that.
    ``readers``  bundle of 7 callables (dict or object with attributes),
                 one per name in ``BLOCK_NAMES``.  Each returns its
                 block's raw data or raises.
    ``uptime_s`` passed IN, never read here — ``assemble`` performs no
                 I/O at all, which is what makes it testable.  See
                 ``read_uptime()`` for the production value.
    """
    config = config or {}
    station = config.get("station")
    if not isinstance(station, str) or not station.strip():
        raise ValueError(
            "heartbeat config requires a non-empty 'station' — an "
            "unattributable heartbeat is worse than none")

    emitted = _as_utc(now)

    blocks: Dict[str, dict] = {}
    not_applicable: Dict[str, str] = {}
    for name in BLOCK_NAMES:
        try:
            blocks[name] = _assemble_block(name, readers)
        except NotApplicable as exc:
            not_applicable[name] = str(exc)

    grid = config.get("grid")
    if isinstance(grid, str):
        grid = grid[:6]                     # PII rule; see docstring

    if uptime_s is None:
        uptime_s = config.get("uptime_s")

    interval_sec = config.get("interval_sec")
    if interval_sec is None:
        interval_sec = DEFAULT_INTERVAL_SEC

    return {
        "kind": KIND,
        "schema_version": SCHEMA_VERSION,
        "station": station,
        "callsign": config.get("callsign"),
        "grid": grid,
        "emitted_at": emitted.strftime(_EMITTED_AT_FORMAT),
        "interval_sec": interval_sec,
        "uptime_s": uptime_s,
        "rollup": rollup(blocks),
        "blocks": blocks,
        # Additive: only when some block does not apply here.
        **({"not_applicable": not_applicable} if not_applicable else {}),
    }


def rollup(blocks: dict) -> dict:
    """Worst verdict across ``blocks``, naming the block that earned it.

    Ties resolve to the first block in ``BLOCK_NAMES`` order — a stable,
    declared order, so the same host state always produces the same
    headline rather than one that shuffles with dict iteration.
    """
    present = [n for n in BLOCK_NAMES if isinstance(blocks.get(n), dict)
               and n not in ROLLUP_EXCLUDED]
    if not present:
        return {"verdict": "INDETERMINATE", "reason": "no blocks assembled"}
    worst = max(_rank(blocks[n].get("verdict")) for n in present)
    for name in present:
        verdict = blocks[name].get("verdict")
        if _rank(verdict) != worst:
            continue
        if verdict not in PRECEDENCE:
            # An uninterpretable verdict is reported AS uninterpretable,
            # not passed through: passing it through would put a value
            # outside VERDICTS in the rollup and fail validate(), and
            # dropping it would be worse still.
            return {
                "verdict": "INDETERMINATE",
                "reason": f"{name}: unknown verdict {verdict!r} — "
                          f"{blocks[name].get('reason')}",
            }
        return {
            "verdict": verdict,
            "reason": f"{name}: {blocks[name].get('reason')}",
        }
    # unreachable: `worst` came from this same list
    return {"verdict": "INDETERMINATE", "reason": "no blocks assembled"}


def _rank(verdict) -> int:
    """Precedence of ``verdict``, FAILING CLOSED.

    A verdict this schema does not know — a typo, a block from a newer
    producer, a missing key — ranks as INDETERMINATE, never as VALID.
    Ranking the unknown at 0 (the old default) meant a single misspelt
    verdict could carry a whole station to a green rollup, which is the
    defect class the heartbeat exists to catch, reintroduced inside the
    heartbeat itself.  INDETERMINATE rather than INVALID because "I
    cannot interpret this" is genuinely "could not assess", not
    "measured and bad" — and it is still, correctly, not healthy.
    """
    return PRECEDENCE.get(verdict, PRECEDENCE["INDETERMINATE"])


class PrebuiltBlock(dict):
    """A finished block, returned by a reader in place of raw data.  The
    mapper does not run on it.  The cached hourly blocks use this: the
    slow job already mapped them."""


def _assemble_block(name: str, readers) -> dict:
    try:
        reader = _reader(readers, name)
        raw = reader()
        if isinstance(raw, PrebuiltBlock):
            return dict(raw)
        # age_s: null on a block this tick computed.  A cached block
        # carries the seconds since its hourly job wrote it.
        return dict(_MAPPERS[name](raw), age_s=None)
    except NotApplicable:
        raise
    except ReaderUnavailable as exc:
        # Verbatim: the reader already said the useful thing.
        return _block("INDETERMINATE", str(exc))
    except Exception as exc:                      # noqa: BLE001 - deliberate
        return _block(
            "INDETERMINATE",
            f"{name} reader raised {exc.__class__.__name__}: {exc}")


def _reader(readers, name: str) -> Callable[[], Any]:
    if readers is None:
        raise ReaderUnavailable(f"no {name} reader wired")
    if isinstance(readers, dict):
        fn = readers.get(name)
    else:
        fn = getattr(readers, name, None)
    if not callable(fn):
        raise ReaderUnavailable(f"no {name} reader wired")
    return fn


def _block(verdict: str, reason: str, data: Optional[dict] = None) -> dict:
    block = {"verdict": verdict, "reason": reason}
    if data is not None:
        block["data"] = data
    return block


def _as_utc(now) -> datetime:
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    return datetime.fromtimestamp(float(now), tz=timezone.utc)


# ---------------------------------------------------------------------------
# per-block verdict mappings
#
# Every reason string states the EVIDENCE, not a mood: an operator must
# be able to act on the one line the rollup shows without opening the
# envelope.
# ---------------------------------------------------------------------------

def _map_versions(raw) -> dict:
    components = dict((raw or {}).get("components") or {})
    if not components:
        # No versions read is not "no drift" — it is no evidence.
        return _block("INDETERMINATE", "no component versions readable",
                      {"components": {}})
    return _block("VALID",
                  f"{len(components)} component versions read",
                  {"components": components})


def _map_manifest(raw) -> dict:
    raw = raw or {}
    data = {
        "present": bool(raw.get("present")),
        "blessed_source": raw.get("blessed_source"),
        "drift": list(raw.get("drift") or []),
    }
    if not data["present"]:
        # Mirrors smd doctor's honest "unassessed" finding: a host with
        # no usable manifest has no baseline, and reporting silence there
        # would read as "verified clean" when it is really "never
        # checked" — a lie of omission on exactly the boxes least likely
        # to have been looked at recently.
        return _block("INDETERMINATE",
                      "manifest unassessed — host not on a blessed image",
                      data)
    real = [d for d in data["drift"]
            if not (isinstance(d, dict) and d.get("status") == "superset")]
    supers = [d for d in data["drift"]
              if isinstance(d, dict) and d.get("status") == "superset"]
    if real:
        names = ", ".join(_drift_names(real))
        return _block(
            "INVALID",
            f"{len(real)} component(s) drifted from the image "
            f"manifest: {names}",
            data)
    if supers:
        names = ", ".join(_drift_names(supers))
        source = data["blessed_source"] or "the image manifest"
        return _block(
            "VALID",
            f"live components match {source} "
            f"({len(supers)} sanctioned superset: {names})",
            data)
    source = data["blessed_source"] or "the image manifest"
    return _block("VALID", f"live components match {source}", data)


def _drift_names(drift) -> list:
    out = []
    for d in drift:
        if isinstance(d, dict):
            out.append(str(d.get("component", d)))
        else:
            out.append(str(d))
    return out


def _map_timing(raw) -> dict:
    if raw is None:
        # missing == stale == not running, from the consumer's seat.
        return _block("INDETERMINATE", "no timing authority snapshot")
    data = {
        "tier": raw.get("t_level_active"),
        "sigma_ns": raw.get("sigma_ns"),
        "t_level_witnesses": list(raw.get("t_level_witnesses") or []),
        "disagreement_flags": list(raw.get("disagreement_flags") or []),
        "t6_authority_state": raw.get("t6_authority_state"),
        # hf-timestd 2026-10-22 (review-fusion-kalman-20261022.md section
        # 15, step 5): why T3 is dark.  A T3-only station then runs on T2,
        # and the heartbeat must say it was demoted, not merely that T2
        # is active.  None from an older producer.
        "t3_unavailable_reason": raw.get("t3_unavailable_reason"),
        "snapshot_age_s": raw.get("snapshot_age_s"),
        "source": raw.get("source"),
        "a_level": raw.get("a_level"),
        "a_declared": (raw.get("integrity_levels") or {}).get("a_declared"),
        "a_measured": (raw.get("integrity_levels") or {}).get("a_measured"),
        # hf-timestd 2026-12-13: standard timing fields beside the T/A
        # labels.  U is the expanded uncertainty at k = 2.  None from an
        # older producer.
        "time_uncertainty_ns": raw.get("time_uncertainty_ns"),
        "time_source": raw.get("time_source"),
        "clock_state": raw.get("clock_state"),
        "time_method": raw.get("time_method"),
        "frequency_provenance": raw.get("frequency_provenance"),
    }
    levels = _levels_text(data)
    if data["disagreement_flags"]:
        flags = ", ".join(str(f) for f in data["disagreement_flags"])
        return _block("INVALID", f"{levels}, timing sources disagree: {flags}", data)
    if data["source"] == "standalone-fallback":
        # Measured, but not conclusive: the clock is running unwitnessed.
        return _block(
            "INCONCLUSIVE",
            f"{levels}, standalone fallback — no adjudicated timing authority", data)
    # hf-timestd really publishes a fully-formed authority.json with no
    # adjudicated tier and no witnesses while the bootstrap coordinator
    # has probing gated (authority_manager._build_bootstrap_pending_state:
    # t_level_active None, t_level_witnesses [], sigma_ns None).  That is
    # a live file, fresh, schema-v1, with empty disagreement_flags — it
    # would sail straight through every check above and render VALID.
    # It is measured but NOT conclusive: nothing is adjudicating time.
    missing = []
    if data["tier"] in (None, "T0"):
        missing.append("no adjudicated tier")
    if not data["t_level_witnesses"]:
        missing.append("no witnesses")
    if missing:
        return _block("INCONCLUSIVE",
                      f"{levels}, authority present but {' and '.join(missing)}", data)

    sigma = data["sigma_ns"]
    sigma_txt = f"sigma {sigma} ns" if sigma is not None else "sigma unreported"
    t3_txt = (f"; T3 unavailable: {data['t3_unavailable_reason']}"
              if data["t3_unavailable_reason"] else "")
    return _block(
        "VALID",
        f"{levels}, {data['tier']} active, {sigma_txt}, "
        f"{len(data['t_level_witnesses'])} witness(es){t3_txt}",
        data)


def _levels_text(data: dict) -> str:
    """``T6 · A1 (declared A1, measured A1) · U 180 ns``: the board's timing label.

    The A-level comes from gpsdo-monitor's declaration, else the sampler's
    measurement, else hf-timestd's authority (marked ``?``: where no
    gpsdo-monitor runs, that value is a config default, not evidence).
    ``U`` is how far off the time could be (k = 2), when hf-timestd says."""
    tier = data.get("tier") or "T?"
    decl, meas = data.get("a_declared"), data.get("a_measured")
    if decl or meas:
        a = decl or meas
        text = (f"{tier} · {a} (declared {decl or 'none'}, "
                f"measured {meas or 'none'})")
    elif data.get("a_level"):
        text = f"{tier} · {data['a_level']}?"
    else:
        text = f"{tier} · A?"
    u = data.get("time_uncertainty_ns")
    if isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u):
        text += f" · U {_u_text(u)}"
    return text


def _u_text(ns: float) -> str:
    """180 ns, 1.5 µs, 2 ms: at most one decimal, no trailing ``.0``.

    The unit is chosen after rounding, so a value that rounds to 1000 in one
    unit reads as 1 of the next: 999.6 ns is "1 µs", never "1000 ns"."""
    if round(ns) < 1_000:
        return f"{int(round(ns))} ns"
    if round(ns / 1_000, 1) < 1_000:
        value, unit = ns / 1_000, "µs"
    else:
        value, unit = ns / 1_000_000, "ms"
    return f"{value:.1f}".removesuffix(".0") + f" {unit}"


def _map_integrity(raw) -> dict:
    """An hour of sample-integrity rows and loss events -> one verdict.

    Raw with no ``machine`` key comes from a reader that predates the machine
    rows: the radiod judgment alone.  Otherwise the verdict joins that judgment
    (when the machine runs radiod) with the hour's events by stage."""
    if not isinstance(raw, dict) or "machine" not in raw:
        return _map_radiod_integrity(raw)
    now = raw.get("now")
    machine = [r for r in raw.get("machine") or []
               if isinstance(r, dict) and r.get("kind") == "machine"]
    if not machine:
        return _block("INDETERMINATE", "no machine rows in the last hour")
    def stamp(r):
        if "_t" in r:
            return r["_t"]
        try:
            return datetime.strptime(r.get("utc", ""), GAP_ROW_UTC_FORMAT_S
                                     ).replace(tzinfo=timezone.utc).timestamp()
        except (TypeError, ValueError):
            return 0
    last = max(machine, key=stamp)
    if now is not None and now - stamp(last) > INTEGRITY_MAX_AGE_SEC:
        return _block("INDETERMINATE",
                      f"no machine row in the last {INTEGRITY_MAX_AGE_SEC} s")
    role = last.get("role")
    events = [e for e in raw.get("events") or [] if isinstance(e, dict)]
    events.sort(key=lambda e: (str(e.get("t")), str(e.get("end"))), reverse=True)
    by_stage = {}
    for e in events:
        s_ = by_stage.setdefault(str(e.get("stage")), {
            "events": 0, "amount": 0, "unit": e.get("unit"), "causes": [],
            "amounts": {}})
        s_["events"] += 1
        amount = e.get("amount")
        if isinstance(amount, (int, float)) and not isinstance(amount, bool):
            unit = e.get("unit") if isinstance(e.get("unit"), str) and e.get("unit") \
                else "unknown"
            s_["amounts"][unit] = s_["amounts"].get(unit, 0) + amount
        cause = e.get("cause")
        if cause and cause not in s_["causes"]:
            s_["causes"].append(cause)
    for s_ in by_stage.values():
        # One unit: amount and unit say it.  Mixed units (USB counts samples,
        # transfers and blocks) are never summed: amounts lists each.
        if len(s_["amounts"]) == 1:
            s_["unit"], s_["amount"] = next(iter(s_["amounts"].items()))
        elif s_["amounts"]:
            s_["unit"] = s_["amount"] = None
    unnoted = sum(1 for e in events if not e.get("notes"))
    listed = [{"id": e.get("id"), "t": e.get("t"), "end": e.get("end"),
               "stage": e.get("stage"), "counter": e.get("counter"),
               "amount": e.get("amount"), "unit": e.get("unit"),
               "client": e.get("client"), "stream": e.get("stream"),
               "cause": e.get("cause"), "noted": bool(e.get("notes"))}
              for e in events[:INTEGRITY_EVENTS_LISTED]]

    # Stages the machine plays that read not counted: one rule, shared with
    # doctor and align (integrity_machine.blind_stages).  A stage the role
    # plays but the row lacks reads blind: the sampler's counter step failed.
    from sigmond import integrity_machine     # here, not at top: see INTEGRITY_TRANSFER_SAMPLES
    blind, deferred = [], []
    for name in integrity_machine.blind_stages(last):
        (deferred if name in DEFERRED_STAGES else blind).append(name)
    not_counted = list(last.get("not_counted") or [])

    radiod = None
    if any(isinstance(r, dict) and r.get("kind") == "radiod"
           for r in raw.get("rows") or []):
        radiod = _map_radiod_integrity(raw)

    parts = []
    for stage, v in by_stage.items():
        causes = ", ".join(v["causes"]) or "unknown"
        parts.append(f"{stage} {v['events']} events ({causes})")
    reason = ", ".join(parts)
    if parts and unnoted:
        reason += f"; {unnoted} without a note"
    radiod_loss = radiod is not None and radiod["verdict"] == "INVALID"
    if radiod_loss:
        reason = "; ".join(x for x in (reason, radiod["reason"]) if x)
    if events or radiod_loss:
        verdict = "INVALID"
    elif blind or (radiod is not None and radiod["verdict"] == "INDETERMINATE"):
        verdict = "INDETERMINATE"
        reason = "; ".join(x for x in (
            f"{', '.join(blind)} not counted" if blind else "",
            radiod["reason"] if radiod is not None
            and radiod["verdict"] == "INDETERMINATE" else "") if x)
    else:
        verdict = "VALID"
        reason = f"no loss events; {role} stages counted"
        if radiod is not None:
            reason += "; " + radiod["reason"]
    if verdict != "INDETERMINATE" and deferred:
        reason += "; not counted yet: " + ", ".join(
            f"{d} ({DEFERRED_STAGES[d]})" for d in deferred)
    data = dict((radiod or {}).get("data") or {"radiods": {}, "load": None})
    data.update(role=role, events=listed, events_total=len(events),
                events_unnoted=unnoted, by_stage=by_stage,
                not_counted=not_counted)
    return _block(verdict, reason, data)


def _map_radiod_integrity(raw) -> dict:
    """An hour of per-radiod sample-integrity rows -> one verdict.

    A loss event: an input minute whose shortfall passes the floor (against
    zero where the station keeps a running total, against the hour's median
    where it sees steps only, so a crystal's steady drift is not loss), or any
    failed transfer, FX3 overflow, zero block, garbled input block, client fill
    or radiod downtime.
    """
    rows = [r for r in (raw or {}).get("rows") or []
            if isinstance(r, dict) and r.get("kind") == "radiod"]
    if not rows:
        return _block("INDETERMINATE", "no integrity rows in the last hour")
    by = {}
    for r in rows:
        by.setdefault(str(r.get("radiod")), []).append(r)

    def total(vals):
        vals = [v for v in vals if v is not None]
        return sum(vals) if vals else None

    radiods, parts, any_loss, any_blind = {}, [], False, False
    for rid in sorted(by):
        rs = by[rid]
        last = rs[-1]
        floor = last.get("floor_samples") or INTEGRITY_TRANSFER_SAMPLES
        keeps_total = bool(last.get("floor_total"))
        ok = [r["input_shortfall_samples"] for r in rs
              if r.get("ruler_state") == "ok"
              and r.get("input_shortfall_samples") is not None]
        if keeps_total or not ok:
            base = 0
        else:
            srt = sorted(ok)
            base = srt[len(srt) // 2]
        steps = _persistent_steps([s - base for s in ok], floor)
        # Rob's running total (positive = samples lost, Rob 12-12): a check
        # inside radiod, so its floor is one transfer.  Its minute-to-minute
        # change is the series; a radiod restart re-bases it (a drop), which
        # the envelope reads as a fall, never as loss.
        rob = [r.get("input_total_samples") for r in rs
               if r.get("input_total_samples") is not None]
        rob_d = [b - a for a, b in zip(rob, rob[1:])]
        if rob_d and not keeps_total:
            # Steps only: take out the hour's typical minute (clock walk).
            srt = sorted(rob_d)
            rob_d = [d - srt[len(srt) // 2] for d in rob_d]
        rob_steps = (_persistent_steps(rob_d, INTEGRITY_TRANSFER_SAMPLES)
                     if len(rob) > 1 else None)
        ruler, coverage = _hour_ruler(rs)
        fork = _fork_steps(rs)
        fork_fx3 = _fork_fx3(rs) if ruler == "fork" else None
        ppm = sorted(p for r in rs for p in r.get("fork_ppm") or []
                     if isinstance(p, (int, float)))
        status_lost = sum(steps) if ok else None
        d = {
            "minutes": len(rs), "ok_minutes": len(ok),
            "loss_minutes": len(steps),
            "rob_loss_minutes": len(rob_steps) if rob_steps is not None else None,
            "rob_lost_samples": sum(rob_steps) if rob_steps is not None else None,
            "input_lost_samples": status_lost,
            "baseline_samples": base if ok else None,
            "usb_failed_samples": total(r.get("usb_failed_samples") for r in rs),
            "fx3_pib": total(r.get("fx3_pib") for r in rs),
            "rob_xfers_failed": total(r.get("rob_xfers_failed") for r in rs),
            "rob_xfers_short": total(r.get("rob_xfers_short") for r in rs),
            "zero_blocks": total(r.get("zero_blocks") for r in rs),
            # None: this radiod has no counter (ka9q/ka9q-radio#326), so
            # garbled input can be neither shown nor ruled out.
            "fft_garbled_blocks": total(r.get("fft_garbled_blocks") for r in rs),
            "fft_garbled_s": total(r.get("fft_garbled_s") for r in rs),
            "fft_late_minutes": total((r["fft_late_episodes"] or 0) > 0 for r in rs
                                      if r.get("fft_late_episodes") is not None),
            "fft_minutes": sum(r.get("fft_garbled_blocks") is not None for r in rs),
            "fft_worst_lag": max(_nums(r.get("fft_worst_lag") for r in rs), default=None),
            "fft_lag_limit": next((r["fft_lag_limit"] for r in reversed(rs)
                                   if r.get("fft_lag_limit")), None),
            "client_fill_samples": total(r.get("client_fill_samples") for r in rs),
            "radiod_down_s": total(r.get("radiod_down_s") for r in rs),
            "restarts": total(r.get("restarts") for r in rs),
            "floor_samples": floor, "floor_total": keeps_total,
            "ruler": ruler,
            "a_declared": last.get("a_declared"), "a_measured": last.get("a_measured"),
            "a_disagree": last.get("a_disagree"),
            "causes": _unique(c for r in rs for c in r.get("causes") or [])[:10],
            # 12-14: which ruler judged the hour, and the status ruler's own
            # reading, kept for information when an in-radiod ruler outranks it.
            "ruler_coverage": coverage,
            "status_lost_samples": status_lost,
            "status_loss_minutes": len(steps) if ok else None,
            "status_ok_minutes": len(ok),
            "fork_rate_minutes": fork["minutes"],
            "fork_xfers_failed": total(r.get("fork_xfers_failed") for r in rs),
            "fork_xfers_short": total(r.get("fork_xfers_short") for r in rs),
            "steps_lost_samples": fork["lost"],
            "steps_extra": fork["extra"],
            "shutdown_steps": fork["shutdown"],
            "fork_ppm_median": ppm[len(ppm) // 2] if ppm else None,
            "fork_ppm_max_abs": max(abs(p) for p in ppm) if ppm else None,
            "fork_fx3": fork_fx3,
        }
        if ruler == "fork":
            d.update(input_lost_samples=fork["lost"], loss_minutes=fork["loss_minutes"],
                     ok_minutes=fork["minutes"], floor_samples=INTEGRITY_TRANSFER_SAMPLES)
        elif ruler == "rob":
            d.update(input_lost_samples=d["rob_lost_samples"],
                     loss_minutes=d["rob_loss_minutes"], ok_minutes=len(rob),
                     floor_samples=INTEGRITY_TRANSFER_SAMPLES)
        _radiod_load(d, rs)
        radiods[rid] = d
        input_loss = (bool(steps) if ruler == "status"
                      else (d["input_lost_samples"] or 0) > 0)
        # The fork ruler judges alone only when its rate lines carried an FX3
        # count for every minute it covers.  STEPPED fires only past the clock
        # step threshold (50 ms) and never adds up smaller moves, so without
        # FX3 a sub-threshold overflow is invisible to it, and the status
        # ruler's verdict stands beside it (the behaviour before 24c2d6b).
        status_says = ruler == "fork" and fork_fx3 is False and bool(steps)
        input_loss = input_loss or status_says
        loss = input_loss or bool(rob_steps) or any((d[k] or 0) > 0 for k in (
            "usb_failed_samples", "fx3_pib", "zero_blocks", "fft_garbled_blocks",
            "rob_xfers_failed",
            "client_fill_samples", "radiod_down_s", "fork_xfers_failed",
            "fork_xfers_short"))
        any_loss = any_loss or loss
        # Blind when no minute measured, or when the newest minute could not
        # read radiod's status (a radiod that just stopped answering).
        measured = bool(ok) if ruler == "status" else True
        any_blind = (any_blind or not measured
                     or last.get("ruler_state") == "no-status")

        lag, lag_limit = d["fft_worst_lag"], d["fft_lag_limit"]
        close = bool(lag and lag_limit and not d["fft_garbled_blocks"]
                     and lag > FFT_LAG_CLOSE * lag_limit)

        def show(v, fmt="{:g}"):
            return "?" if v is None else fmt.format(v)
        if ruler == "status":
            head = (f"{rid}: input {show(d['input_lost_samples'] if ok else None)} smp "
                    f"(floor {_floor_text(last, floor)}, ")
        elif ruler == "fork" and not fork_fx3:
            head = (f"{rid}: input {show(d['input_lost_samples'])} smp "
                    f"(fork (no FX3), floor {FORK_STEP_THRESHOLD_MS:g} ms steps + "
                    f"status {_floor_text(last, floor)}, ")
        else:
            label = "fork+fx3" if ruler == "fork" else ruler
            head = (f"{rid}: input {show(d['input_lost_samples'])} smp "
                    f"({label}, floor {_floor_text({}, INTEGRITY_TRANSFER_SAMPLES)}, ")
        parts.append(
            head + f"{'total' if keeps_total else 'steps'}) · "
            f"zeros {show(d['zero_blocks'])} blk · "
            f"garbled {show(d['fft_garbled_blocks'])} blk · "
            f"down {show(d['radiod_down_s'], '{:.0f}')} s"
            + "".join(f" · {word} {d[k]:g}{unit}" for k, word, unit in _EXTRA_LOSS
                      if (d[k] or 0) > 0)
            + (f" · fft lag {lag:.1f} of {lag_limit:g} blk, close" if close else "")
            + (f" · status {d['status_lost_samples']:g} smp past its floor "
               f"(no FX3 count, so the status ruler judges too)"
               if status_says else ""))
    reason = "; ".join(parts)
    data = {"radiods": radiods, "load": _load_summary((raw or {}).get("load"))}
    if any_loss:
        return _block("INVALID", reason, data)
    if any_blind:
        return _block("INDETERMINATE", reason, data)
    return _block("VALID", reason, data)


#: Loss terms the reason prints only when nonzero, so an INVALID hour always
#: names its cause: (data key, word, unit).
_EXTRA_LOSS = (
    ("rob_lost_samples", "rob total", " smp"),
    ("usb_failed_samples", "usb failed", " smp"),
    ("fx3_pib", "fx3 overflow", ""),
    ("rob_xfers_failed", "xfers failed", ""),
    ("fork_xfers_failed", "fork xfers failed", ""),
    ("fork_xfers_short", "fork xfers short", ""),
    ("client_fill_samples", "client fill", " smp"),
)

#: ka9q-radio's default clock-step-threshold: the fork logs STEPPED only for a
#: move past it, per ~1 s interval (rx888.c), and never sums smaller moves.
FORK_STEP_THRESHOLD_MS = 50


def _fork_fx3(rows) -> bool:
    """True when every fork minute of the hour carried an FX3 count.  A row
    from before fork_fx3 existed counts when its fx3_pib is a number."""
    fork = [r for r in rows if _row_source(r) == "fork"]
    if not fork:
        return False
    return all((r["fork_fx3"] is True) if "fork_fx3" in r
               else (r.get("fx3_pib") is not None) for r in fork)


#: Share of the hour's running minutes an in-radiod ruler must cover before it
#: judges the hour.  The rate line lands once a minute and the sampler runs
#: once a minute, so a few minutes see none and the next sees two.
IN_RADIOD_RULER_COVERAGE = 0.75

#: A STEPPED line this close (s) to radiod stopping is a shutdown artifact
#: (as sigmond.integrity.SHUTDOWN_STEP_WINDOW_S; not imported, see above).
SHUTDOWN_STEP_WINDOW_S = 2.0


def _nums(values):
    return [v for v in values if isinstance(v, (int, float)) and not isinstance(v, bool)]


def _mean(values):
    vals = _nums(values)
    return round(sum(vals) / len(vals), 2) if vals else None


def _radiod_load(d: dict, rows) -> None:
    """radiod's CPU (% of one core) and channel count over the hour."""
    cpu = _nums(r.get("radiod_cpu_pct") for r in rows)
    ch = _nums(r.get("channels") for r in rows)
    d["radiod_cpu_pct_mean"] = _mean(cpu)
    d["radiod_cpu_pct_max"] = max(cpu) if cpu else None
    d["channels"] = ch[-1] if ch else None
    d["channels_max"] = max(ch) if ch else None


def _load_summary(rows):
    """An hour of the sampler's ``load`` lines -> one load object, or None
    when the sampler wrote none (an older sampler).  Load never moves the
    verdict; it sits beside it so a loss can be tied to what the box did."""
    rows = [r for r in rows or [] if isinstance(r, dict)]
    if not rows:
        return None

    def col(key):
        return [r.get(key) for r in rows]

    def total(key):
        vals = _nums(col(key))
        return sum(vals) if vals else None

    cores = _nums(col("cores"))
    per_core = {}
    for r in rows:
        busy = r.get("cpu_core_busy_pct")
        if isinstance(busy, list):
            for i, v in enumerate(busy):
                if isinstance(v, (int, float)):
                    per_core.setdefault(i, []).append(v)
    core_means = {i: sum(v) / len(v) for i, v in per_core.items()}
    busiest = max(core_means, key=core_means.get) if core_means else None
    mem = _nums(col("mem_available_mb"))
    rx = _nums(col("net_rx_Bps"))
    ifaces = [i for i in col("net_iface") if isinstance(i, str)]
    out = {
        "minutes": len(rows),
        "cores": cores[-1] if cores else None,
        "cpu_busy_mean_pct": _mean(col("cpu_busy_mean_pct")),
        "cpu_busy_max_pct": max(_nums(col("cpu_busy_max_pct")), default=None),
        "cpu_busiest_core": busiest,
        "cpu_busiest_core_mean_pct": (round(core_means[busiest], 2)
                                      if busiest is not None else None),
        "cpu_steal_mean_pct": _mean(col("cpu_steal_pct")),
        "cpu_steal_max_pct": max(_nums(col("cpu_steal_pct")), default=None),
        "mem_available_min_mb": min(mem) if mem else None,
    }
    for res in ("cpu", "memory", "io"):
        out[f"psi_{res}_some_avg60_mean"] = _mean(col(f"psi_{res}_some_avg60"))
        stall = total(f"psi_{res}_some_stall_ms")
        out[f"psi_{res}_some_stall_s"] = round(stall / 1000.0, 3) if stall is not None else None
    out.update({
        "udp_in_errors": total("udp_in_errors"),
        "udp_rcvbuf_errors": total("udp_rcvbuf_errors"),
        "udp_sndbuf_errors": total("udp_sndbuf_errors"),
        "net_iface": ifaces[-1] if ifaces else None,
        "net_rx_Bps_mean": _mean(rx),
        "net_rx_Bps_max": max(rx) if rx else None,
        "net_rx_drops": total("net_rx_drops"),
        "clients": sorted({c for r in rows for c in r.get("clients") or []
                           if isinstance(c, str)}),
    })
    return out


def _row_source(row: dict):
    """The in-radiod source a minute row heard: "fork", "rob" or None.  Rows
    written before 12-14 always say ruler "status"; their journal_source says
    which line was there."""
    if row.get("ruler") in ("fork", "rob"):
        return row["ruler"]
    if row.get("fork_rate_lines"):
        return "fork"
    src = row.get("journal_source")
    return src if src in ("fork", "rob") else None


def _hour_ruler(rows):
    """(ruler, coverage) for an hour of one radiod's rows.

    An in-radiod ruler (the fork's rate and STEPPED lines, else Rob's line)
    judges the hour when it covers IN_RADIOD_RULER_COVERAGE of the minutes
    radiod ran; otherwise the status ruler does, as on a stock radiod."""
    up = [r for r in rows if r.get("ruler_state") != "down"] or rows
    srcs = [_row_source(r) for r in up]
    for name in ("fork", "rob"):
        cover = round(min(1.0, srcs.count(name) / len(up)), 3)
        if cover >= IN_RADIOD_RULER_COVERAGE:
            return name, cover
    return "status", round(sum(1 for s in srcs if s) / len(up), 3)


def _fork_steps(rows) -> dict:
    """The fork's STEPPED lines over the hour: samples missing, the minutes
    they fell in, extra-sample steps (a host-clock step, not loss), and
    shutdown artifacts (a step within SHUTDOWN_STEP_WINDOW_S of radiod
    stopping, paired across minute rows here as the row pairs within one)."""
    stops = [t for r in rows for t in r.get("stops") or []
             if isinstance(t, (int, float))]
    lost = extra = loss_minutes = 0
    shutdown = sum(len(r.get("shutdown_steps") or []) for r in rows)
    for r in rows:
        hit = False
        for s in r.get("steps") or []:
            if not isinstance(s, dict):
                continue
            t = s.get("t")
            if isinstance(t, (int, float)) and any(
                    abs(t - x) <= SHUTDOWN_STEP_WINDOW_S for x in stops):
                shutdown += 1
            elif s.get("missing"):
                lost += int(s.get("samples") or 0)
                hit = True
            else:
                extra += 1
        loss_minutes += hit
    return {"lost": lost, "extra": extra, "shutdown": shutdown,
            "loss_minutes": loss_minutes,
            "minutes": sum(1 for r in rows if _row_source(r) == "fork")}


#: Minutes a step must hold before it counts: a read that lands late by a
#: millisecond or two reads as a shortfall, and gives it back the next minute.
INTEGRITY_CONFIRM_MIN = 3


def _floor_text(row: dict, floor) -> str:
    """The floor as the reason shows it: ms when the row knows its rate."""
    ms = row.get("floor_ms")
    if isinstance(ms, (int, float)):
        return f"{ms:g} ms"
    return f"{floor / INTEGRITY_TRANSFER_SAMPLES:g} xfer"


def _persistent_steps(excess, floor) -> list:
    """Sizes of the input losses in a series of per-minute shortfalls.

    A loss moves the running total up and keeps it there; jitter moves it and
    gives it back.  So the cumulative series is read through a three-minute
    lower envelope, and only a rise of that envelope larger than the floor
    counts.  The last two minutes wait for the next heartbeat to confirm."""
    total, cum = 0, []
    for e in excess:
        total += e
        cum.append(total)
    n = INTEGRITY_CONFIRM_MIN
    env = [min(cum[i:i + n]) for i in range(0, len(cum) - n + 1)]
    steps, level = [], 0
    for e in env:
        if e - level > floor:
            steps.append(e - level)
            level = e
        elif e < level:
            level = e
    return steps


def _map_gaps(raw) -> dict:
    raw = raw or {}
    gaps = _as_int(raw.get("gaps"))
    rate = _as_float(raw.get("rate"))
    data = {
        "row_utc": raw.get("row_utc"),
        "gaps": gaps,
        "channel_hours": _as_float(raw.get("channel_hours")),
        "gap_rate": rate,
        "row_age_s": raw.get("row_age_s"),
    }

    age = raw.get("row_age_s")
    if age is None:
        return _block("INDETERMINATE",
                      "gap-hourly row age unknown (unparseable row timestamp)",
                      data)
    if age < 0:
        # A row stamped in the future means the sampler's clock and ours
        # disagree; its age is not evidence of anything, and a negative
        # age would sail through the freshness gate below.
        return _block("INDETERMINATE",
                      "gap row is future-stamped (clock step?)", data)
    if age > GAP_ROW_MAX_AGE_SEC:
        return _block(
            "INDETERMINATE",
            f"gap-hourly row is {float(age):.0f}s old "
            f"(> {GAP_ROW_MAX_AGE_SEC}s, 2x the hourly cadence) — the "
            f"sampler is not running",
            data)
    if gaps is None:
        # The sampler writes literal "NA" rather than a lying 0.00 when
        # the window held no sidecars at all.  Honour that.
        return _block("INDETERMINATE",
                      "no channels measured last sampled hour", data)
    if gaps > 0:
        rate_txt = f"{rate:.2f}" if rate is not None else "NA"
        return _block("INVALID",
                      f"{gaps} gap events (rate {rate_txt}/ch-hr)", data)
    hours = data["channel_hours"]
    hours_txt = f"{hours:.2f}" if hours is not None else "?"
    return _block("VALID",
                  f"0 gap events over {hours_txt} channel-hours", data)


def _map_uploads(raw) -> dict:
    raw = raw or {}
    # readable:false responses OMIT pipelines/cursors entirely — this
    # branch MUST fire before anything touches them.
    if not raw.get("readable"):
        return _block("INDETERMINATE",
                      raw.get("reason") or "upload backlog unreadable")
    pipelines = list(raw.get("pipelines") or [])
    data = {"pipelines": pipelines, "cursors": list(raw.get("cursors") or [])}
    # Dead letters whose pipeline the manifest no longer builds (after the
    # v3.73 key split, those under psk-pskreporter).  Absent from an older
    # hs-uploader's summary, and then absent here: no count was taken.
    orphans = _as_int(raw.get("orphaned_dead_letters"))
    if orphans is not None:
        data["orphaned_dead_letters"] = orphans
    # sigmond#53: the site's outbound-uploads policy rides beside the
    # backlog (default_readers merges it in).  Policy never hides a real
    # backlog — it rewords the idle case and annotates the others.
    policy = raw.get("policy")
    if isinstance(policy, dict):
        data["policy"] = policy
    disabled = isinstance(policy, dict) and not policy.get("enabled", True)

    # v3.72 #1: a dead letter never leaves the store on its own, so counting
    # every one kept a station INVALID for good after a bring-up hiccup, and
    # that verdict hid a live fault (B4's RX888 off the bus 10 h, 2026-10-14).
    # Only RECENT ones condemn; old ones ride along as a note.  A payload from
    # an hs-uploader that predates the recent count keeps the old rule.
    def _recent(p):
        n = _as_int(p.get("dead_letter_recent_count"))
        return _as_int(p.get("dead_letter_count")) if n is None else n

    dead = [p for p in pipelines if _recent(p) or 0]
    if dead:
        named = ", ".join(f"{p.get('name')}({_recent(p)})" for p in dead)
        return _block("INVALID", _policy_suffix(
            f"dead letters in {named}", disabled), data)
    old = [p for p in pipelines if _as_int(p.get("dead_letter_count")) or 0]
    history = "; ".join(
        f"{_as_int(p.get('dead_letter_count'))} old dead letters in "
        f"{p.get('name')}, newest {str(p.get('dead_letter_newest') or '?')[:10]}"
        for p in old)

    retrying = [p for p in pipelines if _as_int(p.get("deliverable_count")) or 0]
    if retrying:
        total = sum(_as_int(p.get("deliverable_count")) or 0 for p in retrying)
        named = ", ".join(str(p.get("name")) for p in retrying)
        return _block("INCONCLUSIVE", _policy_suffix(
            f"{total} deliverables retrying ({named})", disabled), data)
    # No pipeline holds a recent dead letter or a retry.  `pipelines` may
    # still list idle ones: hs-uploader now lists every pipeline the daemon
    # knew at its last start (pipeline_state), with zero counts.
    if disabled and policy.get("mode") == "discard":
        why = str(policy.get("reason") or "").strip()
        return _block("VALID",
                      f"discard mode ({why}) — data acked locally, nothing shipped"
                      if why else "discard mode — data acked locally, nothing shipped",
                      data)
    if disabled:
        why = str(policy.get("reason") or "").strip()
        return _block("VALID",
                      f"uploads disabled by policy ({why}) — heartbeat only"
                      if why else "uploads disabled by policy — heartbeat only",
                      data)
    # Arrival counts only here: a station that ships nothing (above), or
    # one with a recent dead letter or a retry, keeps its old text.
    # A loss after handoff is information, not a verdict (ruling R11): once
    # a day arrived, it belongs to the repository.
    arrivals, lost, failed, parts = _arrival_view(pipelines)
    base = f"no backlog; {history}" if history else "no backlog, no dead letters"
    if arrivals:
        data["arrival"] = arrivals
    if lost:
        parts = parts + ["arrival lost after handoff (repository side): "
                         + "; ".join(lost)]
    # kind "receipt": missing or corrupt at the gateway is our side of the
    # boundary, so it reads as a failed handoff, not a repository loss.
    if failed:
        parts = parts + ["handoff to the gateway failed: " + "; ".join(failed)]
    return _block("VALID", "; ".join([base] + parts), data)


def _unconfirmed_text(name, arr):
    """"<name> a, b, c, +N more", or None when nothing is unconfirmed.
    N counts from ``unconfirmed_count`` when it is a sane int."""
    un = arr.get("unconfirmed")
    miss = ([d for d in un if isinstance(d, str)]
            if isinstance(un, (list, tuple)) else [])
    if not miss:
        return None
    total = arr.get("unconfirmed_count")
    if (not isinstance(total, int) or isinstance(total, bool)
            or total < len(miss)):
        total = len(miss)
    shown = ", ".join(miss[:3])
    if total > 3:
        shown += f", +{total - 3} more"
    return f"{name} {shown}"


def _arrival_view(pipelines):
    """(arrivals, lost, failed, texts) from the pipelines' optional `arrival`.

    ``lost`` comes from kind "listing" (lost after handoff, repository
    side); ``failed`` from kind "receipt" (the handoff to the gateway
    failed).  Malformed input counts as absent; this never raises."""
    try:
        arrivals, lost, failed, confirmed, unchecked = {}, [], [], [], []
        for p in pipelines:
            arr = p.get("arrival") if isinstance(p, dict) else None
            if not isinstance(arr, dict):
                continue
            name = str(p.get("name"))
            kind = arr.get("kind")
            if kind == "none":
                arrivals[name] = arr
                unchecked.append(name)
            elif kind in ("listing", "receipt"):
                arrivals[name] = arr
                text = _unconfirmed_text(name, arr)
                if text:
                    (lost if kind == "listing" else failed).append(text)
                through = arr.get("confirmed_through")
                if isinstance(through, str) and through:
                    confirmed.append(
                        f"arrival confirmed through {through} ({name})")
        texts = list(confirmed)
        if unchecked:
            texts.append("arrival not checkable: " + ", ".join(unchecked))
        return arrivals, lost, failed, texts
    except Exception:
        return {}, [], [], []


def _policy_suffix(reason: str, disabled: bool) -> str:
    return (f"{reason} (uploads disabled by policy; leftovers)"
            if disabled else reason)


# The board prints a block's reason and drops its data, so an RX888 finding
# carries its detail into the reason: how often, and when, in UTC.
_SDR_REASON_MAX = 200


def _printable(text, limit: int) -> str:
    return "".join(c if " " <= c <= "~" else "?" for c in str(text or ""))[:limit]


def _map_doctor(raw) -> dict:
    clean, findings = raw
    findings = list(findings or [])
    data = {
        "clean": clean,
        "findings": [
            {
                "component": getattr(f, "component", None),
                "kind": getattr(f, "kind", None),
                "detail": getattr(f, "detail", None),
            }
            for f in findings
        ],
    }
    kinds = _unique([str(getattr(f, "kind", "?")) for f in findings])
    if clean is None:
        # At least one check family could not be examined at all.  That
        # outranks the findings we DID collect: an incomplete sweep can
        # never be reported as a complete one.  The findings still ride
        # along in `data` so nothing collected is lost.
        unassessed = _unique([k for k in kinds if k.endswith("-unassessed")])
        detail = f" ({', '.join(unassessed)})" if unassessed else ""
        return _block("INDETERMINATE",
                      f"doctor could not assess every check family{detail}",
                      data)
    if findings:
        # A block whose findings are all soft (an RX888 that came back) reads
        # INCONCLUSIVE: the station works, and someone should know what it
        # took.  Any other finding beside it keeps INVALID.
        verdict = ("INCONCLUSIVE" if all(k in SOFT_FINDING_KINDS for k in kinds)
                   else "INVALID")
        reason = f"{len(findings)} doctor finding(s): {', '.join(kinds)}"
        sdr = [f for f in findings if str(getattr(f, "kind", "")).startswith("sdr-")]
        if sdr:
            reason += f" ({_printable(getattr(sdr[0], 'detail', ''), _SDR_REASON_MAX)})"
        return _block(verdict, reason, data)
    if clean is False:
        # Contradictory input: not-clean is only ever set alongside at
        # least one finding.  Fail toward caution rather than pick the
        # half of the answer that reads healthy.
        return _block("INDETERMINATE",
                      "doctor reported not-clean but no findings", data)
    return _block("VALID", "deploy trees clean — no doctor findings", data)


def _map_resources(raw) -> dict:
    raw = raw or {}
    llc_raw = raw.get("llc") or {}
    llc = {"available": bool(llc_raw.get("available"))}
    if llc_raw.get("radiod_occupancy_mib") is not None:
        llc["radiod_occupancy_mib"] = llc_raw["radiod_occupancy_mib"]

    irqs = raw.get("irqs") or {}
    # First probe after boot has no previous snapshot, so there is no
    # delta and observed_cores is empty.  Report that rather than
    # guessing; a cumulative count reads a boot transient as permanent
    # drift (see local_resources._summarise_irq).
    irq_delta = bool(irqs) and all(
        bool((h or {}).get("delta_available")) for h in irqs.values())

    data = {
        "llc": llc,
        "irq": {"delta_available": irq_delta},
        # Context only.  The `gaps` BLOCK is the honest loss verdict for
        # this station; this number is here to correlate loss with cache
        # and IRQ placement, and must never be read as the verdict.
        "gap_rate_per_channel_hour":
            (raw.get("radiod") or {}).get("gap_rate_per_channel_hour"),
    }

    # sigmond#49: filesystem headroom.  On 2026-08-21 a 100 %-full disk
    # (empty venv, ENOSPC storm) read "resources VALID" on the board — the
    # probe carried no disk numbers at all.  Judge BOTH percent and absolute
    # headroom: a 4 TB disk at 96 % is fine, a 20 GB root with 300 MiB left
    # is about to fail writes.  Worst filesystem decides.
    disks = [d for d in (raw.get("disk") or []) if isinstance(d, dict)]
    data["disk"] = disks
    disk_verdict, disk_note = _judge_disk(disks)
    errors = list(raw.get("errors") or [])
    if disk_verdict == "INVALID":
        verdict, reason = "INVALID", disk_note
    elif errors:
        verdict, reason = ("INCONCLUSIVE",
                           f"resource probe incomplete: {'; '.join(errors)}")
    elif disk_verdict == "INCONCLUSIVE":
        verdict, reason = "INCONCLUSIVE", disk_note
    else:
        verdict = "VALID"
        reason = (
            f"host resource counters read (llc "
            f"{'available' if llc['available'] else 'unavailable'}, irq delta "
            f"{'available' if irq_delta else 'unavailable'}"
            + (f"; {disk_note}" if disk_note else "") + ")")

    # The storage ledger's worst stage.  A reader that ran sets the key:
    # a dict when the status file was fresh, None when it was missing,
    # unreadable or stale (INDETERMINATE, never VALID).  An absent key
    # means no reader asked, and the ledger adds nothing.
    if "storage" in raw:
        storage = raw["storage"]
        if isinstance(storage, dict) and storage.get("worst_stage") in _STORAGE_VERDICT:
            data["storage"] = storage
            s_verdict = _STORAGE_VERDICT[storage["worst_stage"]]
            s_note = f"storage ledger {storage['worst_stage']}"
        else:
            s_verdict = "INDETERMINATE"
            s_note = "storage ledger status missing, unreadable or stale"
        if PRECEDENCE[s_verdict] > PRECEDENCE[verdict]:
            verdict, reason = s_verdict, s_note
        elif s_verdict != "VALID" and s_verdict == verdict:
            reason = f"{reason}; {s_note}"

    # Restarts and memory kills (sigmond-service-events.timer).  Same rule as
    # the storage ledger: an absent key adds nothing; None (missing or stale)
    # is INDETERMINATE, never VALID.
    if "services" in raw:
        v_verdict, v_note = _services_verdict(raw["services"])
        if isinstance(raw["services"], dict):
            data["services"] = raw["services"]
        if PRECEDENCE[v_verdict] > PRECEDENCE[verdict]:
            verdict, reason = v_verdict, v_note
        elif v_verdict != "VALID" and v_verdict == verdict:
            reason = f"{reason}; {v_note}"
    return _block(verdict, reason, data)


def _services_verdict(doc) -> tuple:
    from .service_events import PEAK_WARN_PCT, RESTART_STORM
    if not isinstance(doc, dict):
        return "INDETERMINATE", "service events missing, unreadable or stale"
    if doc.get("error"):
        return "INDETERMINATE", f"service events could not be read: {doc['error']}"
    if doc.get("global_oom"):
        return "INVALID", f"the machine ran out of memory {len(doc['global_oom'])} time(s) in 24 h"
    hits = []
    for name, u in sorted((doc.get("units") or {}).items()):
        pct = u.get("peak_pct")
        if (u.get("memcg_oom") or u.get("auto_restarts", 0) > RESTART_STORM
                or (pct is not None and pct > PEAK_WARN_PCT)):
            hits.append(name)
    if hits:
        return "INCONCLUSIVE", f"memory kills, restart storms or near-cap memory: {', '.join(hits)}"
    return "VALID", "no restarts or memory kills"


_STORAGE_VERDICT = {
    "OK": "VALID",
    "WATCH": "INCONCLUSIVE", "TIGHTEN": "INCONCLUSIVE", "DEMAND": "INCONCLUSIVE",
    "FINAL": "INVALID", "FAULT": "INVALID",
}
STORAGE_STATUS_MAX_AGE_S = 600
# Same file as sigmond.storage.tick.STATUS_PATH (a test pins the match).
# Not imported: that module's closure would join smd's preload lists.
STORAGE_STATUS_PATH = Path("/run/sigmond/storage-status.json")


# Thresholds — percent OR absolute headroom, whichever is worse.
DISK_INVALID_PCT = 97.0
DISK_INVALID_MIN_AVAIL_BYTES = 512 * 2**20
DISK_PRESSURE_PCT = 90.0
DISK_PRESSURE_MIN_AVAIL_BYTES = 2 * 2**30


def _judge_disk(disks: list) -> tuple:
    """(verdict, note) for the worst filesystem in ``disks``; ("VALID",
    "disk / 64%") when healthy, ("VALID", "") when no disk data at all."""
    worst = None
    worst_rank = 0
    for d in disks:
        pct = _as_float(d.get("pct_used"))
        avail = _as_int(d.get("avail_bytes"))
        if pct is None and avail is None:
            continue
        rank = 0
        if (pct is not None and pct >= DISK_INVALID_PCT) or \
           (avail is not None and avail < DISK_INVALID_MIN_AVAIL_BYTES):
            rank = 2
        elif (pct is not None and pct >= DISK_PRESSURE_PCT) or \
             (avail is not None and avail < DISK_PRESSURE_MIN_AVAIL_BYTES):
            rank = 1
        if worst is None or rank > worst_rank or \
           (rank == worst_rank and (pct or 0) > (_as_float(worst.get("pct_used")) or 0)):
            worst, worst_rank = d, rank
    if worst is None:
        return "VALID", ""
    pct = _as_float(worst.get("pct_used"))
    avail = _as_int(worst.get("avail_bytes"))
    where = f"{worst.get('path')} {pct:.0f}%" if pct is not None else str(worst.get("path"))
    head = f", {avail / 2**20:.0f} MiB free" if avail is not None else ""
    if worst_rank == 2:
        return "INVALID", f"disk nearly full: {where}{head}"
    if worst_rank == 1:
        return "INCONCLUSIVE", f"disk pressure: {where}{head}"
    return "VALID", f"disk {where}"


_MAPPERS = {
    "versions": _map_versions,
    "manifest": _map_manifest,
    "timing": _map_timing,
    "gaps": _map_gaps,
    "integrity": _map_integrity,
    "uploads": _map_uploads,
    "doctor": _map_doctor,
    "resources": _map_resources,
}


def _as_int(value) -> Optional[int]:
    """int(value), or None for "NA"/None/anything unparseable.

    Never 0 on failure: a zero here is the lie the whole feature exists
    to remove.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _unique(items) -> list:
    seen = set()
    out = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# gap-hourly TSV
# ---------------------------------------------------------------------------

def parse_gap_row(text: str, now: Optional[float] = None) -> dict:
    """Parse the LAST data row of a gap-hourly TSV.

    Format contract with ``sigmond.gap_hourly`` (its ``HEADER`` and
    ``build_row``)::

        # utc\tgaps\tchannel_hours\tgaps_per_ch_hr\tgrape_running
        2026-08-20T13:00Z\t0\t6.00\t0.00\t1
        2026-08-20T14:00Z\tNA\t0.00\tNA\t0

    ``gaps`` and ``gaps_per_ch_hr`` are the literal string ``NA`` when
    the trailing hour contained no sidecars at all — the sampler refuses
    to write a 0.00 rate it did not measure, and this parser preserves
    that by returning ``None`` for both.

    Raises ``ReaderUnavailable`` when there is no data row to read.
    """
    now = time.time() if now is None else now
    rows = [
        line for line in (text or "").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if not rows:
        return _no_data_rows()

    fields = rows[-1].split("\t")
    if len(fields) < 4:
        raise ReaderUnavailable(
            f"gap-hourly row malformed ({len(fields)} field(s), expected 5)")

    row_utc = fields[0].strip()
    try:
        stamp = datetime.strptime(row_utc, GAP_ROW_UTC_FORMAT).replace(
            tzinfo=timezone.utc)
        row_age_s = now - stamp.timestamp()
    except ValueError:
        row_age_s = None

    return {
        "row_utc": row_utc,
        "gaps": _as_int(fields[1]),
        "channel_hours": _as_float(fields[2]),
        "rate": _as_float(fields[3]),
        "row_age_s": row_age_s,
    }


def _no_data_rows() -> dict:
    raise ReaderUnavailable("gap-hourly TSV has no data rows")


# ---------------------------------------------------------------------------
# default (production) readers
# ---------------------------------------------------------------------------

def default_readers(paths: Optional[HeartbeatPaths] = None,
                    doctor_reader: Optional[Callable[[], Any]] = None,
                    uploads_policy: Optional[dict] = None,
                    slow: bool = False) -> dict:
    """The seven production readers.

    ``doctor_reader`` is INJECTED, not built here: ``collect_findings()``
    lives in ``bin/smd`` (it is coupled to smd-local helpers — see
    task-6's report), and ``bin/smd`` is not an importable module.
    heartbeat.py must never import it or load it via SourceFileLoader:
    that would make the library depend on the CLI.  The production caller
    is ``smd admin heartbeat emit``, which runs INSIDE bin/smd and passes
    ``collect_findings`` straight in.  With no reader wired the doctor
    block reads INDETERMINATE, which is the truth.

    ``uploads_policy`` (sigmond#53) is the site's ``[uploads]`` policy as a
    dict (``{"enabled": bool, "reason": str}``), merged into the uploads
    reader's raw result so the mapper can render "disabled by policy".

    ``slow=True`` is the five-minute tick: the versions, manifest, uploads
    and doctor readers return the hourly job's cached blocks
    (``status_slow``), and no reader spawns a subprocess.  The hourly job
    itself calls with ``slow=False``.
    """
    paths = paths or HeartbeatPaths()

    def _uploads():
        # sigmond#53: carry the site's uploads policy beside the backlog so
        # _map_uploads can say "disabled by policy" instead of "unsure".
        raw = _read_backlog(paths)
        if uploads_policy is not None and isinstance(raw, dict):
            raw = dict(raw)
            raw["policy"] = dict(uploads_policy)
        return raw

    readers = {
        "versions": lambda: _read_versions(paths),
        "manifest": lambda: _read_manifest(paths),
        "timing": lambda: _with_levels(_read_authority(paths.authority_json),
                                       paths.integrity_dir),
        "gaps": lambda: _read_gaps(paths),
        "integrity": lambda: _read_integrity_here(paths),
        "uploads": _uploads,
        "doctor": doctor_reader or _doctor_not_wired,
        "resources": lambda: _read_resources(spawn=not slow),
    }
    if slow:
        from . import status_slow
        cache: dict = {}

        def _cached(name):
            def read():
                if not cache:
                    cache.update(status_slow.cached_blocks(time.time()))
                return PrebuiltBlock(cache[name])
            return read
        for name in status_slow.SLOW_BLOCKS:
            readers[name] = _cached(name)
    return readers


def _doctor_not_wired():
    raise ReaderUnavailable("doctor findings not wired")


def _read_versions(paths: HeartbeatPaths) -> dict:
    """Live component HEADs — the same call ``smd version`` makes."""
    from .doctor import component_checkouts
    from .provenance import component_versions
    return {"components": component_versions(component_checkouts(paths.base))}


def _read_manifest(paths: HeartbeatPaths) -> dict:
    """Manifest drift, with smd doctor's honest "unassessed" semantics.

    ``present`` is NOT "the file exists" — it is "the manifest can be
    trusted enough to compare against", the same test
    ``manifest_drift()`` applies internally
    (``doctor._parse_manifest_components``: header missing, or fewer than
    the row floor, both count as untrustworthy).  Reused rather than
    re-derived, so this block and ``smd doctor`` can never disagree about
    the same file.
    """
    from .doctor import (component_checkouts, _parse_manifest_components,
                         manifest_drift_text, sha_contained)
    from .provenance import component_versions

    from_report = _manifest_from_drift_json(paths.drift_json)
    if from_report is not None:
        return from_report
    try:
        text = Path(paths.manifest_path).read_text()
    except OSError:
        text = None

    usable = text is not None and _parse_manifest_components(text) is not None
    if not usable:
        return {"present": False, "blessed_source": paths.manifest_path,
                "drift": []}
    live = component_versions(component_checkouts(paths.base))
    # Ancestry hook: a 'moved' component whose live commit provably
    # CONTAINS the manifest one is the sanctioned contains-pin case
    # (B4's ka9q-radio fork merge) and comes back status='superset'
    # instead — carried as data, not treated as drift by the mapper.
    # sha_contained fails closed, so an unprovable pair stays 'moved'.
    anc = lambda n, m, l: sha_contained(n, m, l, base=str(paths.base))
    return {
        "present": True,
        "blessed_source": paths.manifest_path,
        "drift": manifest_drift_text(live, text, ancestry=anc),
    }


# drift report source-item fix -> manifest drift status.  A source item
# carries no status of its own; its fix names it (sigmond.drift.source._MAP).
def _source_status(fix: str) -> Optional[str]:
    from .drift.source import _MAP
    for status, (_sev, f) in _MAP.items():
        if f == fix:
            return {"forward": "moved", "refuse": "moved", "diverged": "moved",
                    "ahead": "superset", "missing": "manifest_only",
                    "stray": "live_only", "local": "moved"}.get(status)
    return None


def _short_or_none(s: str) -> Optional[str]:
    s = (s or "").strip()
    return None if s in ("", "none") else s


def _manifest_from_drift_json(path: str, now: Optional[float] = None
                              ) -> Optional[dict]:
    """The manifest block from a fresh drift report's source items, or None
    (absent, unreadable, older than 36 h, or no release record) so the
    caller computes it as before.  Accepted items still count: accepting a
    difference does not make the commits equal."""
    try:
        doc = json.loads(Path(path).read_text())
        made = datetime.strptime(str(doc["generated_at"]),
                                 "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    now = time.time() if now is None else now
    if not isinstance(doc, dict) or now - made.timestamp() > DRIFT_FRESH_S:
        return None
    if doc.get("baseline") not in ("blessed", "candidate") or not doc.get("release"):
        return None
    entries = [(i.get("subject"), i.get("fix"), i.get("detail"))
               for i in doc.get("items") or []
               if isinstance(i, dict) and i.get("kind") == "source"]
    for a in doc.get("accepted") or []:
        key = str(a.get("key", "")) if isinstance(a, dict) else ""
        if key.startswith("source:"):
            entries.append((key[len("source:"):], a.get("fix"), ""))
    drift = []
    for comp, fix, detail in entries:
        status = _source_status(str(fix or ""))
        if not comp or comp == "baseline" or status is None:
            continue
        live, _sep, target = str(detail or "").partition(";")[0].partition(" -> ")
        if live.strip() and live.strip() == target.strip():
            continue  # a locally managed component sitting at its pin
        drift.append({"component": comp, "status": status,
                      "manifest": _short_or_none(target),
                      "live": _short_or_none(live)})
    return {"present": True,
            "blessed_source": f"{path} ({doc['baseline']} {doc['release']})",
            "drift": drift}


def _read_authority(path: str = AUTHORITY_PATH,
                    freshness_sec: float = AUTHORITY_FRESHNESS_SEC,
                    now: Optional[float] = None) -> dict:
    """Read /run/hf-timestd/authority.json directly (stdlib only).

    Ports the semantics of ``hamsci_dsp.timing.AuthorityReader`` (see
    ``hamsci-dsp/src/hamsci_dsp/timing.py``), which is the REFERENCE
    IMPLEMENTATION for this file's schema-v1 contract
    (``hf-timestd/docs/METROLOGY.md`` §4.5.2).  We do not import it:
    sigmond stays stdlib-only so the heartbeat can be emitted on a host
    where hamsci-dsp is absent or broken — the heartbeat has to work
    hardest exactly when other things do not.

    One deliberate difference from the reference: AuthorityReader returns
    None on every failure path, which is right for a client that just
    needs to fall back to the system clock.  Here the DIFFERENCE between
    "no file" and "stale" is the operator's whole diagnosis, so each
    failure raises ``ReaderUnavailable`` with its own sentence.

    Freshness is measured from the file's mtime rather than the
    reference's ``utc_published`` field: a writer that hangs mid-publish
    leaves a fresh timestamp inside a file nobody is updating, and mtime
    cannot be faked by stale content.
    """
    now = time.time() if now is None else now
    try:
        stat = os.stat(path)
    except FileNotFoundError:
        raise ReaderUnavailable("authority.json missing")
    except OSError as exc:
        raise ReaderUnavailable(
            f"authority.json unreadable ({exc.__class__.__name__})")

    age = now - stat.st_mtime
    if age > freshness_sec:
        raise ReaderUnavailable(f"authority.json stale ({age:.0f}s old)")

    # Unparseable is NOT ReaderUnavailable: a corrupt authority file is a
    # surprise, and assemble() attaches the exception class so it reads
    # as one instead of as a tidy expected state.
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    if data.get("schema") != "v1":
        raise ReaderUnavailable(
            f"authority.json unsupported schema {data.get('schema')!r}")

    return {
        "source": "hf-timestd-authority",
        "t_level_active": data.get("t_level_active"),
        "sigma_ns": data.get("sigma_ns"),
        "t_level_witnesses": list(data.get("t_level_witnesses") or []),
        "disagreement_flags": list(data.get("disagreement_flags") or []),
        # Additive v1 extension; absent when the producer publishes none.
        "t6_authority_state": data.get("t6_authority_state"),
        # Additive v1 extension (hf-timestd 2026-10-22); absent while T3
        # is available and from older producers.
        "t3_unavailable_reason": data.get("t3_unavailable_reason"),
        "snapshot_age_s": age,
        # hf-timestd's A-level.  Where gpsdo-monitor is absent it is a config
        # default, so the timing label marks it with "?".
        "a_level": data.get("a_level"),
        # hf-timestd 2026-12-13: the standard timing fields _map_timing
        # reads (U at k = 2 and its sources).  Absent from older producers.
        # Dropped here before the v3.97 canary, which hid U on the board.
        "time_uncertainty_ns": data.get("time_uncertainty_ns"),
        "time_source": data.get("time_source"),
        "clock_state": data.get("clock_state"),
        "time_method": data.get("time_method"),
        "frequency_provenance": data.get("frequency_provenance"),
    }


# The newest parse of the integrity day files, reused within a tick.  The
# three readers that want the rows each ask with their own clock, a few
# milliseconds apart, so the entry covers a margin around the window and each
# caller filters it down to its own.
_INTEGRITY_MARGIN_SEC = 120
_integrity_cache: dict = {}

# A row that opens `{"kind": ..., "utc": "<stamp>"` with no brace or bracket
# before the stamp: the stamp is then the row's own, not a nested one.
_INTEGRITY_UTC_RE = re.compile(
    r'\{[^{}\[\]]*?"utc": ?"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"')


_STAMP_FIELDS = ((0, 4), (5, 7), (8, 10), (11, 13), (14, 16), (17, 19))


def _utc_epoch_s(text) -> float:
    """Epoch seconds of a GAP_ROW_UTC_FORMAT_S stamp.  Raises TypeError or
    ValueError for anything strptime rejects.  The usual fixed-width stamp
    skips strptime, which costs ~30 us a call."""
    if (isinstance(text, str) and len(text) == 20 and text.isascii()
            and text[4] == "-" and text[7] == "-" and text[10] == "T"
            and text[13] == ":" and text[16] == ":" and text[19] == "Z"
            and all(text[a:b].isdigit() for a, b in _STAMP_FIELDS)):
        try:
            return datetime(int(text[0:4]), int(text[5:7]), int(text[8:10]),
                            int(text[11:13]), int(text[14:16]), int(text[17:19]),
                            tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass            # strptime decides below, and raises the same way
    return datetime.strptime(text, GAP_ROW_UTC_FORMAT_S
                             ).replace(tzinfo=timezone.utc).timestamp()


def _stamp_s(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime(GAP_ROW_UTC_FORMAT_S)


def _parse_integrity_file(path: Path, lo: float, hi: float) -> list:
    """Rows of one day file with lo < t <= hi.  A line whose own stamp lies
    outside that range is dropped before json.loads: the stamp format is
    fixed-width, so stamps compare as text."""
    try:
        text = path.read_text()
    except FileNotFoundError:
        return []
    first = _stamp_s(math.floor(lo) + 1)      # t is whole seconds: t > lo
    last = _stamp_s(math.floor(hi))           # and t <= hi
    match = _INTEGRITY_UTC_RE.match
    rows = []
    for line in text.splitlines():
        m = match(line)
        if m is not None and not first <= m.group(1) <= last:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        try:
            t = _utc_epoch_s(row.get("utc", ""))
        except (TypeError, ValueError):
            continue
        if lo < t <= hi:
            row["_t"] = t
            rows.append(row)
    return rows


def _integrity_rows(directory: str, now: float) -> list:
    """Rows from the last INTEGRITY_WINDOW_SEC, from today's and yesterday's
    files, oldest first.

    Each file is parsed once per tick (see _integrity_cache), only lines
    stamped near the window are decoded, and yesterday's file stays unread
    once the window starts after midnight."""
    from datetime import timedelta
    day = datetime.fromtimestamp(now, tz=timezone.utc)
    midnight = day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    start = now - INTEGRITY_WINDOW_SEC
    names = []
    if start - _INTEGRITY_MARGIN_SEC < midnight:
        names.append((day - timedelta(days=1)).strftime("%Y%m%d"))
    names.append(day.strftime("%Y%m%d"))

    stats = []
    for name in names:
        try:
            st = os.stat(Path(directory, f"{name}.jsonl"))
            stats.append((name, st.st_mtime_ns, st.st_size))
        except FileNotFoundError:
            stats.append((name, None, None))
    key = (directory, tuple(stats))
    hit = _integrity_cache.get("entry")
    if (hit is not None and hit["key"] == key
            and hit["lo"] <= start and now + 60 <= hit["hi"]):
        rows = hit["rows"]
    else:
        lo = start - _INTEGRITY_MARGIN_SEC
        hi = now + 60 + _INTEGRITY_MARGIN_SEC
        rows = []
        for name in names:
            rows += _parse_integrity_file(Path(directory, f"{name}.jsonl"), lo, hi)
        _integrity_cache["entry"] = {"key": key, "lo": lo, "hi": hi, "rows": rows}
    return [dict(r) for r in rows if start < r["_t"] <= now + 60]


def _read_integrity(directory: str = INTEGRITY_DIR,
                    now: Optional[float] = None) -> dict:
    now = time.time() if now is None else now
    if not os.path.isdir(directory):
        raise ReaderUnavailable(f"{directory} missing — integrity sampler never ran")
    from sigmond import integrity_events      # here, not at top: see INTEGRITY_TRANSFER_SAMPLES
    every = _integrity_rows(directory, now)
    rows = [r for r in every if r.get("kind") == "radiod"]
    machine = [r for r in every if r.get("kind") == "machine"]
    # The machine row is the sampler's per-minute heartbeat; a sampler that
    # predates it has radiod rows only, and they keep the reader fresh.
    newest = max((r["_t"] for r in (machine or rows)), default=None)
    if newest is None or now - newest > INTEGRITY_MAX_AGE_SEC:
        raise ReaderUnavailable(
            f"integrity sampler has no row in the last {INTEGRITY_MAX_AGE_SEC} s")
    out = {"rows": rows, "now": now,
           "load": [r for r in every if r.get("kind") == "load"]}
    if machine:
        out["machine"] = machine
        out["events"] = integrity_events.read_events(
            directory, now - INTEGRITY_WINDOW_SEC, now)
    return out


def _with_levels(raw, directory: str, now: Optional[float] = None):
    """Add the sampler's newest declared and measured A-level to the timing
    reader's result, so the timing label can lead with both levels."""
    if not isinstance(raw, dict):
        return raw
    now = time.time() if now is None else now
    levels = None
    try:
        rows = [r for r in _integrity_rows(directory, now)
                if r.get("kind") == "radiod"
                and now - r["_t"] <= INTEGRITY_MAX_AGE_SEC]
    except OSError:
        rows = []
    for r in sorted(rows, key=lambda r: str(r.get("radiod"))):
        if r.get("a_declared") or r.get("a_measured"):
            levels = {"a_declared": r.get("a_declared"),
                      "a_measured": r.get("a_measured")}
            break
    return dict(raw, integrity_levels=levels)


def gaps_not_applicable(paths: Optional[HeartbeatPaths] = None) -> Optional[str]:
    """Why the gaps block does not apply here, or None when it does.  The gap
    sampler counts hf-timestd's sidecars; without hf-timestd it has none."""
    paths = paths or HeartbeatPaths()
    if not os.path.isdir(paths.hf_timestd_dir):
        return "no hf-timestd on this station"
    return None


def _read_gaps(paths: HeartbeatPaths) -> dict:
    why = gaps_not_applicable(paths)
    if why:
        raise NotApplicable(why)
    return _read_gap_tsv(paths.gap_tsv)


def _integrity_events_this_hour(directory: str) -> bool:
    """True when the hour holds an event, or when the events cannot be read:
    role "none" reads n/a only when it hides no loss (C7)."""
    from sigmond import integrity_events      # here, not at top: see INTEGRITY_TRANSFER_SAMPLES
    now = time.time()
    try:
        return bool(integrity_events.read_events(directory, now - INTEGRITY_WINDOW_SEC, now))
    except (OSError, ValueError):
        return True


def _read_integrity_here(paths: HeartbeatPaths) -> dict:
    # Not applicable: the newest machine row says role "none".  Where no
    # machine row exists (a sampler not yet upgraded), keep the older rule: no
    # radiod conf, nothing to measure, so an un-upgraded client machine does not
    # read INDETERMINATE.
    try:
        machine = [r for r in _integrity_rows(paths.integrity_dir, time.time())
                   if r.get("kind") == "machine"]
    except OSError:
        machine = []
    if machine:
        if max(machine, key=lambda r: r["_t"]).get("role") == "none" \
                and not _integrity_events_this_hour(paths.integrity_dir):
            raise NotApplicable("no role on this machine")
        return _read_integrity(paths.integrity_dir)
    try:
        names = os.listdir(paths.radio_conf_dir)
    except FileNotFoundError:
        names = []
    except OSError:
        # Cannot tell: measure, and let the reader say what it finds.
        names = ["radiod@?.conf"]
    if not any(n.startswith("radiod@") and n.endswith(".conf") for n in names):
        raise NotApplicable("no radiod on this station")
    return _read_integrity(paths.integrity_dir)


def _read_gap_tsv(path: str = GAP_TSV_PATH, now: Optional[float] = None) -> dict:
    try:
        text = Path(path).read_text()
    except FileNotFoundError:
        raise ReaderUnavailable(f"{path} missing — gap sampler never ran")
    except OSError as exc:
        raise ReaderUnavailable(
            f"{path} unreadable ({exc.__class__.__name__})")
    return parse_gap_row(text, now)


def _read_backlog(paths: HeartbeatPaths, timeout: int = BACKLOG_TIMEOUT_SEC) -> dict:
    """Ask hs-uploader's own backlog module, out-of-process.

    ``python -m hs_uploader.backlog <db>`` is stdlib-only by design and
    prints exactly one JSON object, so this needs no venv and no import
    of hs-uploader into sigmond's interpreter — the uploader can be a
    different Python, mid-upgrade, or broken, without taking the whole
    heartbeat down with it.

    ``smd check`` reaches this in-process, often as root, so the child runs
    with ``-P`` from ``cwd="/"`` (ruling C14-1, the class C23 closed): a
    ``hs_uploader/`` in the caller's directory never loads.  ``-P``, not
    ``-I``, because the child finds hs-uploader through the PYTHONPATH set
    here, which sigmond itself chooses.
    """
    env = dict(os.environ)
    env["PYTHONPATH"] = paths.hs_uploader_src
    cmd = [sys.executable, "-P", "-m", "hs_uploader.backlog",
           str(paths.watermarks_db)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=timeout, check=False, env=env,
                              cwd="/")
    except subprocess.TimeoutExpired:
        raise ReaderUnavailable(f"hs_uploader.backlog timed out after {timeout}s")
    except OSError as exc:
        raise ReaderUnavailable(
            f"hs_uploader.backlog could not run ({exc.__class__.__name__}: {exc})")
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip().splitlines()
        tail = detail[-1] if detail else "no stderr"
        raise ReaderUnavailable(
            f"hs_uploader.backlog exited {proc.returncode}: {tail}")
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise ReaderUnavailable(f"hs_uploader.backlog output unparseable: {exc}")


def _no_output(*_args) -> str:
    return ""


def _read_resources(spawn: bool = True) -> dict:
    """Fields dict from the local_resources probe.

    ``spawn=False`` (the five-minute tick) keeps the probe from running
    ethtool and dmesg.  Their output fills ``nics`` and ``usb``, which
    ``_map_resources`` does not read.

    NOTE the probe persists a /proc snapshot for the next run's delta
    math; that is its normal contract (rates need two samples) and the
    heartbeat's steady cadence is a good driver for it.
    """
    from .discovery import local_resources
    from .environment import load_environment

    extra = {} if spawn else {"run_ethtool": _no_output, "read_dmesg": _no_output}
    observations = local_resources.probe(load_environment(), **extra)
    if not observations:
        raise ReaderUnavailable("local_resources probe returned nothing")
    fields = dict(observations[0].fields)
    _add_storage(fields)
    fields["services"] = _read_service_events()
    return fields


def _read_service_events(path=None, now=None) -> Optional[dict]:
    from . import service_events
    return service_events.read_status(path or service_events.STATUS_PATH, now)


STORAGE_TIMER = "sigmond-storage.timer"


SYSTEMD_UNIT_DIRS = ("/etc/systemd/system", "/run/systemd/system")


def _storage_timer_enabled(unit_dirs=SYSTEMD_UNIT_DIRS) -> bool:
    """sigmond-storage.timer installed and enabled, read from the
    ``timers.target.wants`` link ``systemctl enable`` leaves, so no
    subprocess runs.  Any failure to look counts as absent."""
    for d in unit_dirs:
        try:
            if os.path.lexists(os.path.join(d, "timers.target.wants", STORAGE_TIMER)):
                return True
        except OSError:
            continue
    return False


def _add_storage(fields: dict, timer_enabled=None, read=None) -> None:
    """Set fields["storage"] only on a station whose ledger timer runs.
    Where the timer is absent the key stays out entirely, so the station
    keeps the verdict it had before the ledger existed; a missing status
    file there is no fault."""
    timer_enabled = _storage_timer_enabled if timer_enabled is None else timer_enabled
    read = _read_storage_status if read is None else read
    if timer_enabled():
        fields["storage"] = read()


def _read_storage_status(path=None, now=None) -> Optional[dict]:
    """The storage ledger's worst stage, and each store's stage and days of
    coverage, as the heartbeat block carries them,
    or None when the status file is missing, unreadable, unparseable or
    older than STORAGE_STATUS_MAX_AGE_S.  Reads without following links."""
    if path is None:
        path = STORAGE_STATUS_PATH
    now = time.time() if now is None else now
    try:
        text = read_nofollow(path)
        if text is None:
            return None
        doc = json.loads(text)
        stamp = datetime.fromisoformat(
            str(doc["generated_at"]).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            return None
        age = now - stamp.timestamp()
        if age > STORAGE_STATUS_MAX_AGE_S or age < -STORAGE_STATUS_MAX_AGE_S:
            return None
        stage = doc["worst_stage"]
        if stage not in _STORAGE_VERDICT:
            return None
        stores = [{"name": st.get("name"), "used_pct": st.get("used_pct"),
                   "stage": st.get("stage"), "days": st.get("days")}
                  for st in doc.get("stores") or [] if isinstance(st, dict)]
        return {"worst_stage": stage, "stores": stores,
                "alarms": len(doc.get("alarms") or [])}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def read_uptime(path: str = "/proc/uptime") -> Optional[float]:
    """Host uptime in seconds, or None.  None, never 0: a fabricated
    zero would read as "just rebooted" on the board."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


# ---------------------------------------------------------------------------
# spool
# ---------------------------------------------------------------------------

def write_tick(envelope: dict, spool_dir=SPOOL_DIR) -> Path:
    """Atomically write one heartbeat to the spool; return its path.

    Atomic because a separate uploader reads this directory: a reader
    that catches a half-written file would ship a truncated envelope, and
    a truncated envelope is a lie in the shape of a fact.  Write to
    ``<name>.tmp``, flush, fsync, ``os.replace`` — the rename is the
    commit point, so a crash leaves either nothing or a complete file.

    Also prunes: see ``prune_spool``.
    """
    spool = Path(spool_dir)
    spool.mkdir(parents=True, exist_ok=True)

    station = str(envelope.get("station") or "unknown")
    stamp = _stamp_for(envelope)
    name = f"{_safe_component(station)}_{stamp}.json"
    final = spool / name
    tmp = spool / f"{name}.tmp"

    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(envelope, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            # 0644 whatever the umask: sftp carries this mode to WD30, whose
            # ingest reads it as another user (2026-12-05 mode-600 outage).
            os.fchmod(fh.fileno(), 0o644)
            os.fsync(fh.fileno())
        os.replace(tmp, final)
    except Exception:
        # Never leave a .tmp behind un-noted: an orphan accumulates
        # silently and the next operator inherits a spool full of
        # fragments with no record of why.
        try:
            tmp.unlink()
        except OSError as unlink_exc:
            log.warning("heartbeat: orphaned temp file %s (%s)", tmp, unlink_exc)
        raise

    pruned = prune_spool(spool)
    if pruned:
        log.info("heartbeat: pruned %d spooled tick(s) older than %dh",
                 pruned, SPOOL_MAX_AGE_SEC // 3600)
    return final


def prune_spool(spool_dir, max_age_s: int = SPOOL_MAX_AGE_SEC,
                now: Optional[float] = None) -> int:
    """Delete spooled ticks older than ``max_age_s``; return the count.

    The spool must stay bounded across a long server outage, and when it
    has to be bounded the NEWEST ticks are the valuable ones — nobody
    diagnoses a live station from yesterday's heartbeat, but a full
    filesystem takes the station itself down.  Age is by mtime, which
    for a spool file is its write time.
    """
    now = time.time() if now is None else now
    cutoff = now - max_age_s
    pruned = 0
    try:
        entries = list(Path(spool_dir).glob("*.json"))
    except OSError:
        return 0
    for path in entries:
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                pruned += 1
        except OSError:
            continue        # raced with the uploader; it will age out again
    return pruned


def _stamp_for(envelope: dict) -> str:
    emitted = envelope.get("emitted_at")
    try:
        return datetime.strptime(
            str(emitted), _EMITTED_AT_FORMAT).strftime(_FILENAME_STAMP_FORMAT)
    except (TypeError, ValueError):
        return datetime.now(timezone.utc).strftime(_FILENAME_STAMP_FORMAT)


def _safe_component(value: str) -> str:
    """Filename-safe station name.

    A station name arrives from config and lands in a path; a '/' in it
    would write outside the spool.  Substitute rather than reject, so a
    surprising name costs a mangled filename and not a lost heartbeat.

    A LEADING DOT IS REPLACED, not merely allowed through.  The server
    ingest deliberately skips dotfiles, so a station configured as
    ``.b4`` would spool, upload and be ignored on arrival — every hop
    reporting success while the station was permanently invisible on the
    board.  That is the exact silent-failure shape this whole feature
    exists to remove, so it is closed here, at the only place that
    turns a station name into a filename.
    """
    safe = "".join(
        c if (c.isalnum() or c in "._-") else "-" for c in value) or "unknown"
    # Every leading dot: "..b4" is as invisible as ".b4".
    stripped = safe.lstrip(".")
    if stripped != safe:
        safe = "_" * (len(safe) - len(stripped)) + stripped
    return safe or "unknown"
