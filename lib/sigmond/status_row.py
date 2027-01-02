"""The sigmondb.station_status row: one per five-minute heartbeat tick.

``build`` turns the tick's envelope into the row, using exactly the columns
of the design (2026-12-23-station-status-design.md).  Its verdict is the
station's condition (``sigmond.condition``), not the envelope's rollup.  ``insert`` queues it
through the hamsci sink; hs-uploader carries it to wsprdaemon-server.

The tick spawns no subprocess.  Every source here reads files: the
instruments from sysfs and /run, the role and host key from /etc, the
services from the service-events file.  The client states come from
systemctl, so the hourly job (``status_slow``) caches them and ``tick_row``
reads that cache.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

SCHEMA_VERSION = 1
ROW_MAX_BYTES = 8192
CGROUP_ROOT = Path("/sys/fs/cgroup/system.slice")

# Per-column budgets (characters of JSON).  The sum stays well under 8 KB
# beside the fixed columns, so the row never reaches the limit.
_BUDGET = {"blocks_json": 1500, "services_json": 1200, "devices_json": 900,
           "clients_json": 700, "timing_json": 700, "uploads_json": 900}


def _dumps(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, default=str)


def _fit(obj, budget: int) -> str:
    """JSON of ``obj`` within ``budget`` characters.  A dict loses its
    last keys in sorted order, a list its last items, until it fits; the
    truncated form of a dict gains ``"_truncated": <number dropped>``."""
    text = _dumps(obj)
    if len(text) <= budget:
        return text
    if isinstance(obj, dict):
        keys = sorted(obj)
        while keys:
            keys.pop()
            kept = {k: obj[k] for k in keys}
            kept["_truncated"] = len(obj) - len(keys)
            text = _dumps(kept)
            if len(text) <= budget:
                return text
        return _dumps({"_truncated": len(obj)})
    if isinstance(obj, list):
        items = list(obj)
        while items:
            items.pop()
            text = _dumps(items)
            if len(text) + 20 <= budget:
                return text[:-1] + (',' if items else '') + \
                    _dumps({"_truncated": len(obj) - len(items)}) + "]"
        return _dumps([{"_truncated": len(obj)}])
    return _dumps({"_truncated": 1})


def _unit_states(cgroup_root: Path) -> set:
    """Units that have a service cgroup now: running.  A file read."""
    from . import service_events
    return set(service_events._service_dirs(cgroup_root))


def _services(envelope: dict, cgroup_root: Path) -> dict:
    """``{unit: {"state", "restarts_24h"}}``.  The state comes from cgroup
    presence (active or inactive, never failed), and only units listed in
    service-events.json appear.  ``restarts_24h`` counts automatic
    restarts over that file's 24 h window."""
    res = ((envelope.get("blocks") or {}).get("resources") or {})
    units = (((res.get("data") or {}).get("services") or {}).get("units")
             or {})
    if not isinstance(units, dict):
        return {}
    running = _unit_states(cgroup_root) if units else set()
    out = {}
    for unit, ev in units.items():
        ev = ev if isinstance(ev, dict) else {}
        out[str(unit)] = {
            "state": "active" if unit in running else "inactive",
            "restarts_24h": ev.get("auto_restarts")}
    return out


_TIMING_KEYS = ("tier", "sigma_ns", "t6_authority_state", "a_level",
                "a_declared", "a_measured", "time_uncertainty_ns",
                "clock_state", "source", "snapshot_age_s")


def _timing(envelope: dict) -> dict:
    data = (((envelope.get("blocks") or {}).get("timing") or {}).get("data")
            or {})
    return {k: data[k] for k in _TIMING_KEYS if k in data}


_DEST_PREFIX = "wsprdaemon-tar-sftp:"   # uploader_manifest.status_pipeline transport name


def _uploads(envelope: dict) -> dict:
    data = (((envelope.get("blocks") or {}).get("uploads") or {}).get("data")
            or {})
    acks: dict = {}
    for c in data.get("cursors") or []:
        if isinstance(c, dict) and c.get("last_ack"):
            # A cursor names its source and its destination; the destination of a
            # sigmond pipeline carries the pipeline's name ("wsprdaemon-tar-sftp:<name>").
            key = str(c.get("dest_id") or "")
            acks[key] = max(acks.get(key, ""), str(c["last_ack"]))
    out = {}
    for p in data.get("pipelines") or []:
        if isinstance(p, dict) and p.get("name"):
            out[str(p["name"])] = {
                "deliverable": p.get("deliverable_count"),
                "dead_letters": p.get("dead_letter_count"),
                "newest_ack": acks.get(_DEST_PREFIX + str(p["name"]))}
    return out


def _blocks(envelope: dict) -> dict:
    out = {}
    for name, b in (envelope.get("blocks") or {}).items():
        if isinstance(b, dict):
            out[name] = {"verdict": b.get("verdict"),
                         "reason": str(b.get("reason") or "")[:120],
                         "age_s": b.get("age_s")}
    return out


def build(envelope: dict, *, coord, devices: list, clients: dict,
          role: Optional[str] = None, machine_id: Optional[Path] = None,
          cgroup_root: Path = CGROUP_ROOT) -> dict:
    """The station_status row for one tick.  Columns as in the design; the
    server adds sender, received_at and ingested_at."""
    from . import condition
    from .coordination import station_designator
    from .drift import publish
    station = station_designator(coord)
    if role is None:
        from . import station_role
        role = station_role.role()
    role = role if role in ("full", "radiod-only") else "full"
    services = _services(envelope, cgroup_root)
    judged = condition.judge(envelope, devices=devices, clients=clients,
                             services=services, role=role)
    blocks = _blocks(envelope)
    # Beside the blocks, whose own verdicts stay as the envelope has them.
    blocks["housekeeping"] = {"n": len(judged["housekeeping"]),
                              "reason": ", ".join(judged["housekeeping"])[:120]}
    grid6, _src = publish.position(coord)
    uptime = envelope.get("uptime_s")
    return {
        "time": envelope.get("emitted_at"),
        "reporter_id": station,
        "station": station,
        "host_key": publish.host_key(machine_id),
        "role": role,
        "rx_call": station,
        "rx_grid": grid6,
        "uptime_s": int(uptime) if isinstance(uptime, (int, float)) else 0,
        "interval_sec": int(envelope.get("interval_sec") or 300),
        "verdict": judged["verdict"],
        "reason": judged["reason"],
        "blocks_json": _fit(blocks, _BUDGET["blocks_json"]),
        "services_json": _fit(services, _BUDGET["services_json"]),
        "devices_json": _fit(list(devices or []), _BUDGET["devices_json"]),
        "clients_json": _fit(dict(clients or {}), _BUDGET["clients_json"]),
        "timing_json": _fit(_timing(envelope), _BUDGET["timing_json"]),
        "uploads_json": _fit(_uploads(envelope), _BUDGET["uploads_json"]),
        "schema_version": SCHEMA_VERSION,
    }


def tick_row(envelope: dict, *, coord, receivers, now: float,
             slow_path: Optional[Path] = None) -> dict:
    """``build`` with the tick's live inputs: devices read now (files
    only), clients from the hourly cache (``{}`` when it has none)."""
    from . import status_slow
    from .drift import instruments
    try:
        devices = instruments.read_station(coord=coord, receivers=receivers)
    except Exception:  # noqa: BLE001 - one source never sinks the row
        devices = []
    kw = {} if slow_path is None else {"path": slow_path}
    return build(envelope, coord=coord, devices=devices,
                 clients=status_slow.cached_clients(now, **kw))


def make_writer():
    """The sink writer for sigmondb.station_status (producer sigmond)."""
    from .hamsci_sink import Writer
    return Writer.from_env(table="station_status", mode="sigmondb",
                           schema_version=SCHEMA_VERSION, producer="sigmond",
                           batch_rows=1)


def insert(row: dict, writer=None) -> bool:
    """Queue ``row`` and flush.  True when the sink holds it."""
    w = writer if writer is not None else make_writer()
    if getattr(w, "is_noop", False):
        return False
    w.insert([row])
    w.flush()
    ok = getattr(w, "buffered", 0) == 0
    close = getattr(w, "close", None)
    if close is not None:
        try:
            close()
        except Exception:  # noqa: BLE001
            pass
    return ok
