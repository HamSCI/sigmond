"""The hourly slow job of the station heartbeat.

``smd admin heartbeat emit`` runs every five minutes and must stay cheap.
The heavy readers (the doctor, component versions, manifest drift and the
uploader backlog) run here, once an hour.  ``run`` writes their finished
blocks to ``SLOW_PATH``; the tick reads them back with ``cached_blocks``.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Callable, Optional

SLOW_PATH = Path("/run/sigmond/status-slow.json")
MAX_AGE_S = 7200
SLOW_BLOCKS = ("versions", "manifest", "uploads", "doctor")


def run(now: float, path: Path = SLOW_PATH, *, paths=None,
        doctor_reader: Optional[Callable] = None,
        uploads_policy: Optional[dict] = None, coord=None) -> dict:
    """Run the four heavy readers once and write their blocks to ``path``.

    ``doctor_reader`` and ``uploads_policy`` come from ``bin/smd``, as for
    ``default_readers``.  ``coord``, when given, lets the job resolve the
    station's reporter call (``reporter_call`` lists instances through
    systemctl, which the tick may not do).  Returns the document written.
    """
    from . import heartbeat as HB
    readers = HB.default_readers(paths, doctor_reader=doctor_reader,
                                 uploads_policy=uploads_policy, slow=False)
    blocks = {}
    for name in SLOW_BLOCKS:
        block = HB._assemble_block(name, readers)
        block.pop("age_s", None)        # the age is computed at read time
        blocks[name] = block
    try:
        clients = _live_clients()
    except Exception:  # noqa: BLE001 - the clients never sink the blocks
        clients = {}
    doc = {"written_at": now, "blocks": blocks, "clients": clients}
    if coord is not None:
        try:
            from .uploader_manifest import reporter_call
            doc["reporter"] = reporter_call(coord)
        except Exception:  # noqa: BLE001 - the tick falls back to the config
            pass
    _write_atomic(Path(path), doc)
    return doc


def _live_clients() -> dict:
    """Each client's state, from systemctl: the hourly job may spawn, the
    tick may not."""
    from .drift import facts
    return facts.clients(facts.live_units_by_client())


def cached_clients(now: float, path: Path = SLOW_PATH,
                   max_age_s: int = MAX_AGE_S) -> dict:
    """The cached client states, or ``{}`` when the file is missing,
    unreadable or older than ``max_age_s``."""
    try:
        doc = json.loads(Path(path).read_text())
        if now - float(doc["written_at"]) > max_age_s:
            return {}
        clients = doc.get("clients")
        return dict(clients) if isinstance(clients, dict) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def cheap_reporter(coord) -> Optional[str]:
    """``reporter_call`` without its instance listing: the operator's
    ``[station] uploader_call``, else the coordination ``[host].call``."""
    chosen = (getattr(coord.station, "uploader_call", "") or "").strip()
    return chosen or coord.host.call or None


def cached_reporter(now: float, coord, path: Optional[Path] = None,
                    max_age_s: int = MAX_AGE_S) -> Optional[str]:
    """The tick's reporter call, spawning nothing.  The operator's
    ``uploader_call`` wins, as in ``reporter_call``; then the hourly job's
    answer; when that is missing, unreadable or older than ``max_age_s``,
    ``[host].call``."""
    chosen = (getattr(coord.station, "uploader_call", "") or "").strip()
    if chosen:
        return chosen
    try:
        doc = json.loads(Path(SLOW_PATH if path is None else path).read_text())
        if now - float(doc["written_at"]) <= max_age_s:
            call = doc.get("reporter")
            if isinstance(call, str) and call:
                return call
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return cheap_reporter(coord)


def _write_atomic(path: Path, doc: dict) -> None:
    """Temp file in the same directory, then ``os.replace``.  The parent is
    created only where we may write, so a test or a dev box without
    /run/sigmond fails with the OSError, not a surprise mkdir."""
    parent = path.parent
    if not parent.exists() and os.access(parent.parent, os.W_OK):
        parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fchmod(fh.fileno(), 0o644)
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cached_blocks(now: float, path: Path = SLOW_PATH,
                  max_age_s: int = MAX_AGE_S) -> dict:
    """The four cached blocks, each with ``age_s``.  A missing, unreadable
    or too-old file gives INDETERMINATE blocks, never the last good
    verdict: a stale VALID would read as current."""
    def all_blocks(reason, age):
        return {n: {"verdict": "INDETERMINATE", "reason": reason, "age_s": age}
                for n in SLOW_BLOCKS}

    try:
        doc = json.loads(Path(path).read_text())
        written = float(doc["written_at"])
        stored = doc["blocks"]
        if not isinstance(stored, dict):
            raise TypeError
    except FileNotFoundError:
        return all_blocks("no hourly check yet", None)
    except (OSError, ValueError, KeyError, TypeError):
        return all_blocks("hourly check unreadable", None)

    age = max(0, int(now - written))
    if age > max_age_s:
        return all_blocks("hourly check stale", age)
    out = {}
    for name in SLOW_BLOCKS:
        b = stored.get(name)
        if isinstance(b, dict) and b.get("verdict"):
            out[name] = dict(b, age_s=age)
        else:
            out[name] = {"verdict": "INDETERMINATE",
                         "reason": "hourly check left this block out", "age_s": age}
    return out
