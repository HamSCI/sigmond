"""``smd doctor loss``: the machine's loss events and what it was asked to carry.

Pure text builders over the rows and events the sampler wrote
(``integrity_machine``, ``integrity_capacity``, ``integrity_events``).  Stdlib
only.  Nothing here corrects anything: it reports, and says whether anything
needs a person (exit 1) or not (exit 0).
"""
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import integrity, integrity_events
from .integrity_capacity import UNMEASURED
from .integrity_events import DEFERRED_STAGES
from .integrity_machine import STAGES_BY_ROLE, blind_stages, stage_blind

# The reserve limits, from docs/HOST-CAPACITY-PLANNING.md section 5 ("The
# reserve: when do we call a machine full?").  Proposals there; the data may
# move them.  Doctor reports against them and never changes them.
LIMIT_CLIENT_CPU_PCT = 60      # client CPUs, average: 60 % of the logical CPUs the clients may use
LIMIT_MEM_FREE_PCT = 33        # memory: a third free
LIMIT_LINK_PCT = 50            # network: half the link

INTEGRITY_DIR = "/var/lib/sigmond/integrity"
#: `smd doctor loss`'s default window; `smd align --verify` judges coverage
#: over no more than this, so one old uncounted minute cannot fail it forever.
DEFAULT_HOURS = 24.0
SINCE_FORMAT = "%Y-%m-%dT%H:%MZ"

_STAGES = ("usb", "fft", "sending", "wire", "receive_queue", "client")
_LABEL = {"usb": "USB", "fft": "FFT", "sending": "sending", "wire": "wire",
          "receive_queue": "receive queue", "client": "client gaps"}
_UNIT = {"usb": "samples", "fft": "blocks", "client": "samples"}
_NEEDS_RADIOD = ("usb", "fft", "sending")
_W = (17, 8, 15, 27)            # stage, events, amount, cause columns


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _newest(rows: list, kind: str) -> Optional[dict]:
    mine = [r for r in rows if isinstance(r, dict) and r.get("kind") == kind]
    return max(mine, key=lambda r: r.get("utc") or "") if mine else None


def _line(*cells) -> str:
    out = "".join(str(c).ljust(w) for c, w in zip(cells, _W))
    out += "".join(str(c) for c in cells[len(_W):])
    return out.rstrip()


def _short_radiod(status: str) -> str:
    return re.sub(r"-(?:hf-)?status$", "", str(status).split(".")[0])


def _header(machine: str, role: str, demand: Optional[dict], hours: float) -> str:
    what = role
    if role == "client":
        names = sorted({_short_radiod(s["status"])
                        for s in ((demand or {}).get("streams_in") or {}).values()
                        if isinstance(s, dict) and s.get("status")})
        if names:
            what = f"client; radiod on {', '.join(names)}"
    return f"Loss, {machine} ({what}), last {hours:g} h"


def _gbps(mbps) -> str:
    return f"{mbps / 1000:g} Gb/s" if mbps >= 1000 else f"{mbps:g} Mb/s"


def _demand_line(demand: Optional[dict]) -> tuple:
    """(text, bytes per second in)."""
    if not demand:
        return "Demand   not measured yet", None
    ins = [s for s in (demand.get("streams_in") or {}).values() if isinstance(s, dict)]
    streams = sum(s["channels"] for s in ins if _num(s.get("channels")))
    rate = sum(s["bytes_per_s"] for s in ins if _num(s.get("bytes_per_s")))
    work = demand.get("work") or {}
    cores = sum(v for v in work.values() if _num(v))
    unmeasured = sum(1 for v in work.values() if v == UNMEASURED)
    text = (f"Demand   {streams} streams in, {rate / 1e6:.1f} MB/s; "
            f"{len(work)} client instances, {cores:.1f} cores")
    if unmeasured:
        text += f" ({unmeasured} unmeasured)"
    return text, rate


def _supply_line(supply: Optional[dict]) -> str:
    if not supply:
        return "Supply   not measured yet"
    parts = []
    cpus = f"{supply['cpus']} CPUs" if supply.get("cpus") else "CPUs unknown"
    if supply.get("freq_cap_mhz"):
        cpus += f", cap {supply['freq_cap_mhz']} MHz"
    parts.append(cpus)
    total, low = supply.get("mem_total_mb"), supply.get("mem_available_low_mb")
    if _num(total):
        mem = f"{total / 1024:.1f} GB"
        if _num(low):
            mem += f", {low / 1024:.1f} free"
        parts.append(mem)
    nets = [f"{n} {_gbps(v['speed_mbps'])}, MTU {v.get('mtu')}"
            for n, v in sorted((supply.get("interfaces") or {}).items())
            if isinstance(v, dict) and _num(v.get("speed_mbps"))]
    if nets:
        parts.append(" / ".join(nets))
    if supply.get("thp"):
        parts.append(f"THP {supply['thp']}")
    return "Supply   " + "; ".join(parts)


def _reserve_line(supply: Optional[dict], rate) -> str:
    if not supply:
        return "Reserve  not measured yet"

    def cell(name, value, limit, suffix, floor=False):
        if value is None:
            return f"{name} n/a (limit {limit})"
        v = round(value)
        bad = v < limit if floor else v > limit
        mark = (", under" if floor else ", over") if bad else ""
        return f"{name} {v} %{suffix} (limit {limit}{mark})"

    cpu = supply.get("client_cpu_avg")
    total, low = supply.get("mem_total_mb"), supply.get("mem_available_low_mb")
    free = low / total * 100 if _num(total) and total and _num(low) else None
    speeds = [v["speed_mbps"] for v in (supply.get("interfaces") or {}).values()
              if isinstance(v, dict) and _num(v.get("speed_mbps"))]
    link = rate * 8 / (max(speeds) * 1e6) * 100 if rate is not None and speeds else None
    return "Reserve  " + " · ".join([
        cell("clients", cpu if _num(cpu) else None, LIMIT_CLIENT_CPU_PCT, " avg"),
        cell("memory", free, LIMIT_MEM_FREE_PCT, " free", floor=True),
        cell("link", link, LIMIT_LINK_PCT, "")])


def _causes(events: list) -> list:
    counts = {}
    for e in events:
        c = e.get("cause") or "unknown"
        counts[c] = counts.get(c, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


def _cause_text(events: list) -> str:
    return ", ".join(f"{c} ({n})" for c, n in _causes(events))


def _uncounted(stage: str, row: dict) -> list:
    """What a stage the machine plays could not count: client names for the
    client stage, else ``[stage]`` when ``integrity_machine.stage_blind``
    says so (the rule the heartbeat and align share)."""
    if stage == "client":
        return [n.partition(":")[2] or n for n in row.get("not_counted") or []]
    if stage_blind(stage, (row.get("stages") or {}).get(stage)):
        return [stage]
    return []


def _amounts(events: list) -> dict:
    """Totals per unit, in first-seen order: never a sum across units."""
    out = {}
    for e in events:
        if _num(e.get("amount")):
            unit = e.get("unit") or "unknown"     # as the heartbeat: never a guess
            out[unit] = out.get(unit, 0) + e["amount"]
    return out


def _epoch(r: dict) -> Optional[float]:
    return integrity._utc_epoch(r.get("utc")) if isinstance(r, dict) else None


def coverage(rows: list, start: float, end: float) -> dict:
    """How much of [start, end] the machine rows counted.

    ``missing``: minutes with no machine row, from the gaps between rows (and
    from ``start`` to the first); the gap after the newest row belongs to the
    freshness check.  ``blind``: rows in which a stage the role plays read not
    counted (``integrity_machine.blind_stages``), deferred stages excepted;
    ``blind_stages`` names them.  Shared by ``smd doctor loss`` and ``smd
    align --verify``."""
    times = sorted(t for t in (_epoch(r) for r in rows
                               if isinstance(r, dict) and r.get("kind") == "machine")
                   if t is not None and start <= t <= end)
    if not times:
        return {"missing": int(max(0.0, end - start) // 60), "blind": 0, "blind_stages": []}
    missing = 0
    for a, b in zip([start] + times, times):
        missing += max(0, int((b - a + 30) // 60) - 1)
    blind, names = 0, []
    for r in rows:
        if not (isinstance(r, dict) and r.get("kind") == "machine"):
            continue
        t = _epoch(r)
        if t is None or not start <= t <= end:
            continue
        hit = [s for s in blind_stages(r) if s not in DEFERRED_STAGES]
        if hit:
            blind += 1
            names += [s for s in hit if s not in names]
    return {"missing": missing, "blind": blind, "blind_stages": names}


def first_counted(rows: list, start: float, end: float) -> Optional[float]:
    """The stamp of the first machine row in [start, end] whose played stages
    all counted (deferred stages excepted), or None."""
    best = None
    for r in rows:
        if not (isinstance(r, dict) and r.get("kind") == "machine"):
            continue
        t = _epoch(r)
        if t is None or not start <= t <= end:
            continue
        if any(s not in DEFERRED_STAGES for s in blind_stages(r)):
            continue
        best = t if best is None or t < best else best
    return best


def coverage_text(cov: dict) -> str:
    """'' when every minute was counted, else what was not."""
    parts = []
    if cov["missing"]:
        parts.append(f"{cov['missing']} minutes without a machine row")
    if cov["blind"]:
        parts.append(f"{cov['blind']} minutes with a stage not counted "
                     f"({', '.join(cov['blind_stages'])})")
    return "; ".join(parts)


def _max_row_age() -> float:
    from .heartbeat import INTEGRITY_MAX_AGE_SEC     # the heartbeat's own limit
    return INTEGRITY_MAX_AGE_SEC


def report(rows: list, events: list, hours: float, machine: str,
           window: Optional[tuple] = None) -> tuple:
    """(text, exit code) for the window the caller read.

    ``window`` = (start, end) when the window ends now: then the newest
    machine row must be fresh, and every minute of the window counted
    (``coverage``); either failing exits 1."""
    mrow = _newest(rows, "machine")
    if mrow is None:
        return (f"Loss, {machine}, last {hours:g} h\n\n"
                "No machine row in the window: nothing counted.", 1)
    demand, supply = _newest(rows, "demand"), _newest(rows, "supply")
    role = mrow.get("role") or "none"
    plays = STAGES_BY_ROLE.get(role, ())
    demand_text, rate = _demand_line(demand)
    out = [_header(machine, role, demand, hours), "",
           demand_text, _supply_line(supply), _reserve_line(supply, rate), "",
           _line("Stage", "events", "amount", "cause", "noted")]
    by_stage = {s: [e for e in events if e.get("stage") == s] for s in _STAGES}
    fail = False
    not_counted = []
    for stage in _STAGES:
        label = _LABEL[stage]
        if stage not in plays:
            if stage == "sending":
                continue
            out.append(_line(label, "-", "(no radiod here)" if stage in _NEEDS_RADIOD
                             else "(no clients here)"))
            continue
        evs = by_stage[stage]
        missing = _uncounted(stage, mrow)
        deferred = stage in DEFERRED_STAGES
        if missing:
            not_counted.append((stage, missing, deferred))
            if not deferred:
                fail = True
        totals = _amounts(evs) or {_UNIT.get(stage, "packets"): 0}
        cause = _cause_text(evs)
        if stage == "client" and evs and cause and \
                {c for c, _ in _causes(evs)} == {c for c, _ in _causes(by_stage["receive_queue"])}:
            cause = "(same as above)"
        amount = ", ".join(f"{n:,} {u}" for u, n in totals.items())
        if missing and stage != "client" and not evs:
            amount = "not counted"
        noted = f"{sum(1 for e in evs if e.get('notes'))} of {len(evs)}" if evs else ""
        out.append(_line(label, len(evs), amount, cause, noted))
        if stage in ("receive_queue", "client"):
            names = sorted({e["client"] for e in evs if e.get("client")},
                           key=lambda n: (-sum(e["amount"] for e in evs
                                               if e.get("client") == n), n))
            for n in names:
                mine = [e for e in evs if e.get("client") == n]
                out.append(_line("  " + n, len(mine),
                                 ", ".join(f"{v:,}" for v in _amounts(mine).values()),
                                 ", ".join(c for c, _ in _causes(mine))))
        if stage == "client" and missing:
            why = ("no stream-quality snapshot yet" if deferred else "no counter yet")
            out.append("  " + ", ".join(missing).ljust(_W[0] - 2) + f"not counted ({why})")
    unnoted = sum(1 for e in events if not e.get("notes"))
    tail = f"{len(events)} events, {unnoted} without a note."
    pieces = []
    for stage, names, _ in not_counted:
        pieces.append(f"{_LABEL[stage]} for {', '.join(names)}" if stage == "client"
                      else _LABEL[stage])
    if pieces:
        tail += "  Not counted: " + "; ".join(pieces) + "."
    if window is not None:
        start, end = window
        newest = _epoch(mrow)
        limit = _max_row_age()
        lines = []
        if newest is None or end - newest > limit:
            fail = True
            lines.append(f"Sampler  newest machine row {mrow.get('utc')}, older than "
                         f"{limit:g} s: the sampler stopped, so nothing says there was no loss")
        gaps = coverage_text(coverage(rows, start, end))
        if gaps:
            fail = True
            lines.append(f"Counted  {gaps}")
        else:
            lines.append("Counted  every minute of the window")
        out += [""] + lines
    out += ["", tail]
    return "\n".join(out), 1 if (unnoted or fail) else 0


def fleet_line(events: list) -> Optional[str]:
    """One ``    loss: ...`` line for `smd fleet doctor`, which reads finding
    kinds from lines of that shape; None when every event carries a note."""
    bare = [e for e in events if not e.get("notes")]
    if not bare:
        return None
    stages = []
    for e in bare:
        if e.get("stage") not in stages:
            stages.append(e.get("stage"))
    return f"    loss: {len(bare)} events without a note ({', '.join(map(str, stages))})"


# -- reading the files -------------------------------------------------------

def read_rows(directory: str, since: float, until: float) -> list:
    """Rows stamped within [since, until], oldest first, from the day files."""
    import json
    rows = []
    day = datetime.fromtimestamp(since, tz=timezone.utc).date()
    last = datetime.fromtimestamp(until, tz=timezone.utc).date()
    while day <= last:
        try:
            lines = (Path(directory) / f"{day:%Y%m%d}.jsonl").read_text().splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            t = integrity._utc_epoch(r.get("utc")) if isinstance(r, dict) else None
            if t is not None and since <= t <= until + 60:
                rows.append(r)
        day += timedelta(days=1)
    return rows


def run(directory: str, hours: float, since: Optional[str], now: float,
        machine: str, kind_line: bool = False) -> tuple:
    """Read the window and build the report.  Never raises on a missing dir."""
    start = now - hours * 3600
    if since:
        try:
            start = datetime.strptime(since, SINCE_FORMAT).replace(
                tzinfo=timezone.utc).timestamp()
        except ValueError:
            return (f"--since wants UTC like 2026-12-19T21:30Z, not {since!r}", 2)
        hours = max(0.0, (now - start) / 3600)
    if not os.path.isdir(directory):
        return (f"Loss, {machine}: {directory} is missing; the integrity sampler never "
                "ran here.  Nothing counted.", 1)
    rows = read_rows(directory, start, now)
    try:
        events = integrity_events.read_events(directory, start, now)
    except (OSError, ValueError) as exc:
        return (f"Loss, {machine}: cannot read the events in {directory} "
                f"({exc.__class__.__name__}: {exc}).  Nothing can be said about loss.", 1)
    mrow = _newest(rows, "machine")
    if mrow and mrow.get("machine"):
        machine = mrow["machine"]
    text, rc = report(rows, events, hours, machine, window=(start, now))
    if kind_line and fleet_line(events):
        text += "\n\n" + fleet_line(events)
    return text, rc


def add_note(directory: str, event_id: str, text: str, author: str,
             now: Optional[float] = None) -> int:
    """Write a note beside the event; 0 on success, 2 on an unknown id or a
    blank note (a blank note would clear the "no note" count and say nothing)."""
    if not str(text or "").strip():
        print("smd doctor loss: a blank note says nothing; write what you learned",
              file=sys.stderr)
        return 2
    try:
        integrity_events.add_note(directory, event_id, text, author,
                                  time.time() if now is None else now)
    except KeyError:
        print(f"smd doctor loss: no event {event_id!r} in {directory}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"smd doctor loss: cannot write the note: {exc}", file=sys.stderr)
        return 1
    return 0
