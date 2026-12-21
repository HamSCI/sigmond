"""Events by stage, each with its likely causes.

Stdlib only, like the sampler that calls it.  A rule names a likely cause from
evidence in the same minute; nothing here corrects anything.
"""
import json
import os
import re
import stat
from pathlib import Path
from typing import Optional

from . import integrity

CAUSES = ("compaction", "cpu_at_cap", "fragmentation", "sender_buffer",
          "fft_late", "minute_burst", "usb", "restart")

#: Stages the station cannot count yet.  The row and doctor still show them as
#: "not counted"; the verdict and doctor's exit ignore them.  Emptying this
#: dict (v3.101) restores the spec's rule that "not counted" is INDETERMINATE.
DEFERRED_STAGES = {"client": "stream-quality snapshot, v3.101"}

#: An open event closes at the latest this long after it started.
MAX_OPEN_S = 3600.0
#: Two minutes continue one event when their stamps lie this far apart.
CONTINUE_S = 90.0
BURST_SECONDS = 10
MINUTE_S = 60.0

_UNIT = {"usb": "samples", "fft": "blocks"}
_STAGE_ORDER = ("usb", "fft", "sending", "wire", "receive_queue", "client")
_RECEIVER_STAGES = ("usb", "fft", "sending")
_COUNTER = {"receive_queue": "socket_drops", "client": "fill_samples"}
_USB_FIELDS = ("usb_failed_samples", "rob_xfers_short", "fork_xfers_short", "zero_blocks")


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _pos(v) -> bool:
    return _num(v) and v > 0


def _stage(row: dict, name: str) -> dict:
    s = (row.get("stages") or {}).get(name)
    return s if isinstance(s, dict) else {}


def _late_in_burst(radiod_rows: list) -> bool:
    for r in radiod_rows or []:
        for t in (r.get("fft_late_starts") or []) if isinstance(r, dict) else []:
            if _num(t) and 0 <= t % 60 <= BURST_SECONDS:
                return True
    return False


def _restarted(radiod_rows: list, client_lines: list) -> bool:
    for r in radiod_rows or []:
        if isinstance(r, dict) and (_pos(r.get("restarts")) or _pos(r.get("radiod_down_s"))):
            return True
    for c in client_lines or []:
        if not isinstance(c, dict):
            continue
        if _pos(c.get("restarts")):                 # NRestarts rose (sampler's delta)
            return True
        # Down for part of the minute and up now.  A unit stopped all minute
        # (down_s == the minute, or not active) is stopped, not restarted.
        if c.get("active") and _pos(c.get("down_s")) and c["down_s"] < MINUTE_S:
            return True
    return False


def causes_for(stage: str, row: dict, radiod_rows: list, client_lines: list) -> list:
    """The causes whose evidence moved this minute, strongest first."""
    ev = row.get("cause_evidence") or {}
    wire, usb = _stage(row, "wire"), _stage(row, "usb")
    hit = []
    if (_pos(ev.get("compact_stall")) or _pos(ev.get("pgscan_direct"))) \
            and ev.get("thp") != "never":
        hit.append("compaction")
    busy = (_num(ev.get("cpu_busy_max_pct")) and ev["cpu_busy_max_pct"] > 90) or \
           (_num(ev.get("psi_cpu_avg10")) and ev["psi_cpu_avg10"] > 20)
    # None means a guest that cannot see cpufreq (Ruling 9): busy or PSI alone.
    if busy and ev.get("cpu_at_cap") is not False:
        hit.append("cpu_at_cap")
    if _pos(wire.get("reasm_fails")) or _pos(wire.get("reasm_timeout")):
        hit.append("fragmentation")
    if _pos(_stage(row, "sending").get("sndbuf_errors")):
        hit.append("sender_buffer")
    if _pos(_stage(row, "fft").get("garbled_blocks")):
        hit.append("fft_late")
    if _late_in_burst(radiod_rows):
        hit.append("minute_burst")
    if _pos(usb.get("failed_samples")) or _pos(usb.get("short_xfers")):
        hit.append("usb")
    if _restarted(radiod_rows, client_lines):
        hit.append("restart")
    return [c for c in CAUSES if c in hit]


def _cited(cause: str, row: dict, radiod_rows: list, client_lines: list) -> dict:
    ev = row.get("cause_evidence") or {}
    keys = {"compaction": ("compact_stall", "pgscan_direct", "thp"),
            "cpu_at_cap": ("cpu_busy_max_pct", "psi_cpu_avg10", "cpu_at_cap",
                           "freq_cap_mhz", "clock")}.get(cause, ())
    out = {k: ev[k] for k in keys if k in ev}
    if cause == "fragmentation":
        out.update({k: v for k, v in _stage(row, "wire").items()
                    if k in ("reasm_fails", "reasm_timeout")})
    elif cause == "sender_buffer":
        out["sndbuf_errors"] = _stage(row, "sending").get("sndbuf_errors")
    elif cause == "fft_late":
        out["garbled_blocks"] = _stage(row, "fft").get("garbled_blocks")
    elif cause == "minute_burst":
        out["late_seconds"] = sorted({int(t % 60) for r in radiod_rows or []
                                      for t in (r.get("fft_late_starts") or [])
                                      if _num(t) and 0 <= t % 60 <= BURST_SECONDS})
    elif cause == "usb":
        usb = _stage(row, "usb")
        out.update({k: usb.get(k) for k in ("failed_samples", "short_xfers")})
    elif cause == "restart":
        out["restarted"] = True
    return out


def _radiod_addr(stage: str, radiod_rows: list) -> Optional[str]:
    rows = [r for r in radiod_rows or [] if isinstance(r, dict) and r.get("status_addr")]
    if not rows:
        return None
    if stage == "usb":
        weight = lambda r: sum(r[k] for k in _USB_FIELDS if _pos(r.get(k)))
    elif stage == "fft":
        weight = lambda r: r["fft_garbled_blocks"] if _pos(r.get("fft_garbled_blocks")) else 0
    else:
        return rows[0]["status_addr"]
    return max(rows, key=weight)["status_addr"]


def _client_status(client: Optional[str], demand: Optional[dict]) -> Optional[dict]:
    """The client's radiod status address from the newest demand row, else None."""
    clients = (demand or {}).get("clients")
    entry = None
    if isinstance(clients, dict):
        entry = clients.get(client)
    elif isinstance(clients, list):
        entry = next((c for c in clients if isinstance(c, dict)
                      and c.get("client") == client), None)
    addr = None
    if isinstance(entry, dict):
        addr = entry.get("status") or entry.get("radiod_status_dns")
    elif isinstance(entry, str):
        addr = entry
    return {"status": addr} if addr else None


def _id_prefix(machine: str) -> str:
    return str(machine or "").rsplit("-", 1)[-1]


def minute_events(row: dict, radiod_rows: list, client_lines: list, seq: int,
                  demand: dict = None) -> list:
    """One event per (stage, counter, client) whose delta rose this minute."""
    stages = row.get("stages") or {}
    when = row.get("utc") or ""
    stamp = re.sub(r"[-:]", "", when)
    prefix = _id_prefix(row.get("machine"))
    queue = stages.get("receive_queue") if isinstance(stages.get("receive_queue"), dict) else {}
    client_drop = any(_pos(v) for k, v in queue.items() if k != "rcvbuf_errors")
    out, n = [], seq
    for stage in _STAGE_ORDER:
        counters = stages.get(stage)
        if not isinstance(counters, dict):
            continue
        causes = causes_for(stage, row, radiod_rows, client_lines)
        for counter, amount in counters.items():
            if counter == "worst_lag" or not _pos(amount):
                continue
            client = None
            if stage in ("receive_queue", "client"):
                if counter == "rcvbuf_errors":
                    if client_drop:
                        continue                    # rides as evidence on the client events
                else:
                    client, counter = counter, _COUNTER[stage]
            evidence = {}
            for c in causes:
                evidence.update(_cited(c, row, radiod_rows, client_lines))
            if stage == "fft" and _num(counters.get("worst_lag")):
                evidence["worst_lag"] = counters["worst_lag"]
            if stage == "receive_queue" and client and _pos(queue.get("rcvbuf_errors")):
                evidence["rcvbuf_errors"] = queue["rcvbuf_errors"]
            if stage in _RECEIVER_STAGES:
                addr = _radiod_addr(stage, radiod_rows)
                stream = {"status": addr} if addr else None
            else:
                stream = _client_status(client, demand)
            out.append({
                "id": f"{prefix}-{stamp}-{stage}-{n}", "t": when, "end": when,
                "machine": row.get("machine"), "stage": stage, "counter": counter,
                "amount": amount,
                "unit": "samples" if stage == "client" else _UNIT.get(stage, "packets"),
                "client": client, "stream": stream,
                "cause": causes[0] if causes else "unknown", "causes": causes,
                "evidence": evidence, "note": None})
            n += 1
    return out


def _key(e: dict) -> tuple:
    return (e.get("stage"), e.get("counter"), e.get("client"), e.get("cause"))


def merge(open_events: list, new: list, now: float) -> tuple:
    """(still open, closed).  An event continues when the same stage, counter,
    client and cause fire in the next minute: ``end`` moves, ``amount`` adds."""
    fresh = {_key(e): e for e in new}
    still, closed = [], []
    for e in open_events or []:
        t0 = integrity._utc_epoch(e["t"])
        end = integrity._utc_epoch(e["end"])
        cont = fresh.get(_key(e))
        age_out = t0 is not None and now - t0 >= MAX_OPEN_S
        near = (cont is not None and end is not None
                and 0 < (integrity._utc_epoch(cont["t"]) or 0) - end <= CONTINUE_S)
        if cont is not None and near and not age_out:
            e = dict(e, end=cont["end"], amount=e["amount"] + cont["amount"])
            fresh.pop(_key(e))
            still.append(e)
        else:
            closed.append(e)
    still.extend(fresh.values())
    return still, closed


def event_day(e: dict) -> str:
    return re.sub(r"-", "", (e.get("t") or "")[:10])


#: Mode of every file the sampler writes.  Doctor and align run as the
#: operator, not as the sampler's account, and must read them all.
SHARED_MODE = 0o644


def append_shared(path, text: str) -> None:
    """Append ``text`` to ``path``, which ends mode 0644 whatever the umask."""
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, SHARED_MODE)
    try:
        os.fchmod(fd, SHARED_MODE)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def append_closed(directory: Path, closed: list) -> None:
    """One line per event, in the file of the day it started; never rewritten."""
    for e in closed:
        day = event_day(e)
        if not re.fullmatch(r"\d{8}", day):
            continue
        append_shared(Path(directory) / f"events-{day}.jsonl",
                      json.dumps(e, separators=(",", ":")) + "\n")


NOTES_FILE = "events-notes.jsonl"


def _all_event_ids(directory: Path) -> set:
    ids = set()
    for path in directory.glob("events-*.jsonl"):
        if not re.fullmatch(r"events-\d{8}", path.stem):
            continue
        try:
            lines = path.read_text().splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("id"):
                ids.add(e["id"])
    try:
        state = json.loads((directory / "state.json").read_text())
    except (OSError, ValueError):
        state = {}
    for e in (state.get("_open_events") or []) if isinstance(state, dict) else []:
        if isinstance(e, dict) and e.get("id"):
            ids.add(e["id"])
    return ids


def add_note(directory: str, event_id: str, text: str, author: str, now: float) -> None:
    """Append a note beside the events; the event files are never rewritten."""
    d = Path(directory)
    if event_id not in _all_event_ids(d):
        raise KeyError(event_id)
    note = {"id": event_id, "t": integrity._utc_text(now), "author": author, "note": text}
    line = (json.dumps(note, separators=(",", ":")) + "\n").encode("utf-8")
    # The directory belongs to the sampler's account.  Root never writes inside
    # it (a planted link could make root write, or chown, a file of its
    # choosing): a child drops to the directory's owner first.  When root owns
    # the directory there is no boundary to cross, and root writes directly.
    if os.geteuid() == 0:
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            owner = os.fstat(dfd).st_uid
        finally:
            os.close(dfd)
        if owner != 0:
            _in_child(lambda: _write_note(d, line, _drop_to_owner))
            return
    _write_note(d, line, None)


def _drop_to_owner(st) -> None:
    """Give up root: groups, then gid, then uid, to the directory's owner."""
    os.setgroups([])
    os.setgid(st.st_gid)
    os.setuid(st.st_uid)


def _in_child(fn) -> None:
    """Run ``fn`` in a forked child; raise OSError unless it exits 0."""
    pid = os.fork()
    if pid == 0:
        code = 1
        try:
            fn()
            code = 0
        except BaseException:           # noqa: BLE001 - any refusal is a failure
            pass
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    if status != 0:
        raise OSError(f"could not append to {NOTES_FILE} as the directory's owner")


def _write_note(d, line: bytes, drop) -> None:
    """Append one line.  ``drop(dir_stat)`` runs after the directory is open
    and before the notes file is: nothing is opened with the higher privilege."""
    dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if drop is not None:
            drop(os.fstat(dfd))
        fd = os.open(NOTES_FILE,
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o664, dir_fd=dfd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise OSError(f"{NOTES_FILE} is not a plain single-link file")
            if st.st_uid == os.geteuid() and st.st_mode & SHARED_MODE != SHARED_MODE:
                # A tight umask must not hide the notes from other readers.
                os.fchmod(fd, (st.st_mode | SHARED_MODE) & 0o777)
            os.write(fd, line)
        finally:
            os.close(fd)
    finally:
        os.close(dfd)


def notes_by_event(directory: str) -> dict:
    """Notes per event id, oldest first (file order)."""
    out = {}
    try:
        lines = (Path(directory) / NOTES_FILE).read_text().splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            n = json.loads(line)
        except ValueError:
            continue
        if isinstance(n, dict) and n.get("id"):
            out.setdefault(n["id"], []).append(n)
    return out


def read_events(directory: str, since: float, until: float) -> list:
    """Events overlapping [since, until], plus those still open (``"open": true``).

    Each carries its ``notes`` (oldest first); a noted event still counts."""
    out = _read_events(directory, since, until)
    notes = notes_by_event(directory)
    for e in out:
        e["notes"] = list(notes.get(e.get("id"), []))
    return out


def _read_events(directory: str, since: float, until: float) -> list:
    """Raises OSError or ValueError when an events file or state.json exists
    but cannot be read: a reader blind to the open events must never answer
    "no events".  A file that vanished (pruned meanwhile) reads as absent."""
    d = Path(directory)
    out = []

    def inside(e):
        t0 = integrity._utc_epoch(e.get("t"))
        end = integrity._utc_epoch(e.get("end")) or t0
        return t0 is not None and t0 <= until and end >= since

    for path in sorted(d.glob("events-*.jsonl")):
        if not re.fullmatch(r"events-\d{8}", path.stem):
            continue
        try:
            lines = path.read_text().splitlines()
        except FileNotFoundError:
            continue
        for line in lines:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and inside(e):
                out.append(e)
    try:
        state = json.loads((d / "state.json").read_text())
    except FileNotFoundError:
        state = {}
    for e in (state.get("_open_events") or []) if isinstance(state, dict) else []:
        if isinstance(e, dict) and inside(e):
            out.append(dict(e, open=True))
    return out
