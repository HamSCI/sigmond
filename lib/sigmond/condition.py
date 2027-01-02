"""The station's condition in one word, for the fleet board: does it work, does
it need someone, or has it stopped recording?

The heartbeat's own rollup (``sigmond.heartbeat.rollup``) takes the worst of
every block.  In the week to 2027-01-02, 22,873 of the fleet's 22,877 rows read
INVALID by that rule, because a file's owner or an old component list weighed as
much as a receiver that had left the bus.  The envelope keeps that rollup: each
block still answers its own question.  The status row sent to sigmondb carries
this word instead.

- ``NOT_RECORDING``  the receiver is gone, or radiod does not run.
- ``ATTENTION``      it records, and something is wrong that someone should mend
                     or know of: a lost instrument, lost samples, sources of time
                     that disagree, uploads given up, a full disk, a client that
                     failed.
- ``UNKNOWN``        nothing says whether it records.
- ``WORKING``        it records, and no fault was seen.

Housekeeping (file owners, untracked files, a component off its release) never
changes the word.  It gets a list of its own.  A block that could not be read
does not change it either, since the upload backlog times out on busy stations
for hours on end; the reason names the block, so the gap shows.

A doctor finding of a kind this module does not know counts as ATTENTION: a new
check must not pass for housekeeping by default.
"""
from __future__ import annotations

import re

WORKING, ATTENTION, NOT_RECORDING, UNKNOWN = (
    "WORKING", "ATTENTION", "NOT_RECORDING", "UNKNOWN")
CONDITIONS = (NOT_RECORDING, ATTENTION, UNKNOWN, WORKING)

#: Doctor findings about the software's files and versions, not its work.
HOUSEKEEPING_KINDS = frozenset({
    "ownership", "untracked", "dirty", "detached", "drift", "off-pin",
    "unpushed", "git", "retired-unit", "unassessed", "venv-skew",
    "venv-unassessable", "native-build", "decoder-unmanaged",
    "sdr-record-unreadable", "sdr-recovered", "qga-dropin-stale"})
#: The reader's own gaps, and states that the instruments below report already.
_ELSEWHERE_KINDS = frozenset({"sdr-lost", "sdr-down-long", "sdr-needs-replug"})

#: A login prompt restarts at every logout: no fault, and no part of the station.
_NOT_OURS = ("getty", "serial-getty", "console-getty")

_NAMES = {"rx888": "RX888", "gpsdo": "GPS clock", "magnetometer": "magnetometer",
          "ts1": "TS-1"}
_STATE_WORDS = {"absent": "missing", "fault": "not working",
                "bootloader": "stuck before it starts", "unlocked": "not locked"}
_CHECKED = ("timing", "gaps", "integrity", "uploads", "doctor", "resources")
REASON_MAX = 120        # what the public board prints (wsprdaemon-server status_shape)


def _block(envelope: dict, name: str) -> dict:
    b = (envelope.get("blocks") or {}).get(name)
    return b if isinstance(b, dict) else {}


def _data(envelope: dict, name: str) -> dict:
    d = _block(envelope, name).get("data")
    return d if isinstance(d, dict) else {}


def _devices(devices) -> dict:
    """type -> its states here.  A magnetometer that was never fitted also
    reads absent; only one seen before is missing."""
    out: dict = {}
    for d in devices or ():
        if not isinstance(d, dict) or d.get("type") not in _NAMES:
            continue
        detail = d.get("detail") if isinstance(d.get("detail"), dict) else {}
        if (d["type"] == "magnetometer" and d.get("state") == "absent"
                and not detail.get("seen_before")):
            continue
        out.setdefault(d["type"], []).append(d.get("state"))
    return out


def _doctor_kinds(envelope: dict) -> list:
    return sorted({str(f.get("kind")) for f in _data(envelope, "doctor").get("findings") or ()
                   if isinstance(f, dict) and f.get("kind")})


def _units(envelope: dict) -> dict:
    s = _data(envelope, "resources").get("services")
    u = s.get("units") if isinstance(s, dict) else None
    return u if isinstance(u, dict) else {}


def _unit_name(unit: str) -> str:
    """"radiod" of "radiod@AC0G-B4.service"."""
    return re.split(r"[@.]", str(unit), maxsplit=1)[0]


def judge(envelope: dict, *, devices, clients: dict, services: dict,
          role: str = "full") -> dict:
    """``{"verdict", "reason", "housekeeping"}``.

    ``services`` is the row's ``{unit: {"state", ...}}``; ``clients`` its
    ``{client: state}``.  ``role`` is named for the radio hosts to come: both
    roles record, so both need a receiver."""
    from .service_events import RESTART_STORM
    have = _devices(devices)
    clients = clients if isinstance(clients, dict) else {}
    services = services if isinstance(services, dict) else {}
    stopped, wrong = [], []

    rx = have.pop("rx888", [])
    radiods = {u: s for u, s in services.items()
               if str(u).startswith("radiod@") and isinstance(s, dict)}
    radiod_up = any(s.get("state") == "active" for s in radiods.values())
    if rx and "ok" not in rx:
        if "fault" in rx:
            wrong.append("RX888 slow on USB")
        elif set(rx) <= {"absent", "bootloader"}:
            stopped.append(f"RX888 {_STATE_WORDS[rx[0]]}")
    if radiods and not radiod_up:
        stopped.append("radiod not running")

    for kind, states in have.items():
        bad = [s for s in states if s in _STATE_WORDS]
        if bad and "ok" not in states:
            wrong.append(f"{_NAMES[kind]} {_STATE_WORDS[bad[0]]}")
    # Nothing to lose without a receiver: the loss is the fault above.
    if not stopped and "INVALID" in (_block(envelope, "gaps").get("verdict"),
                     _block(envelope, "integrity").get("verdict")):
        wrong.append("lost samples in the last hour")
    if _block(envelope, "timing").get("verdict") == "INVALID":
        wrong.append("sources of time disagree")
    if _block(envelope, "uploads").get("verdict") == "INVALID":
        wrong.append("uploads given up")
    units = _units(envelope)
    if _block(envelope, "resources").get("verdict") == "INVALID":
        wrong.append("out of disk or memory")
    for client, state in sorted(clients.items()):
        if state == "failed":
            wrong.append(f"{client} failed")
    for unit, ev in sorted(units.items()):
        if not isinstance(ev, dict) or _unit_name(unit) in _NOT_OURS:
            continue
        if ev.get("memcg_oom"):
            wrong.append(f"{_unit_name(unit)} killed for memory")
        elif (ev.get("auto_restarts") or 0) > RESTART_STORM:
            wrong.append(f"{_unit_name(unit)} keeps restarting")
    kinds = _doctor_kinds(envelope)
    house = [k for k in kinds if k in HOUSEKEEPING_KINDS or k.endswith("-unassessed")]
    wrong += [f"doctor: {k}" for k in kinds
              if k not in house and k not in _ELSEWHERE_KINDS]
    if _block(envelope, "manifest").get("verdict") == "INVALID":
        house.append("release")

    blind = [n for n in _CHECKED if _block(envelope, n).get("verdict") == "INDETERMINATE"]
    if stopped:
        verdict, said = NOT_RECORDING, stopped + wrong
    elif wrong:
        verdict, said = ATTENTION, wrong
    elif not radiod_up and "ok" not in rx:
        verdict, said = UNKNOWN, ["no receiver or radiod to judge by"]
    else:
        verdict, said = WORKING, ["no fault seen"]
    return {"verdict": verdict, "reason": _reason(said, blind), "housekeeping": house}


def _reason(said: list, blind: list) -> str:
    """The faults, worst first, then what could not be checked.  Plain words
    only, and no longer than the board prints: what does not fit is counted."""
    said = [re.sub(r"[^A-Za-z0-9 ,:;()_+-]", "-", s) for s in dict.fromkeys(said)]
    tail = f"; not checked: {', '.join(blind)}" if blind else ""
    for n in range(len(said), 0, -1):
        more = f" (+{len(said) - n} more)" if n < len(said) else ""
        text = "; ".join(said[:n]) + more
        if len(text + tail) <= REASON_MAX:
            return text + tail
    return (said[0] if said else "")[:REASON_MAX]
