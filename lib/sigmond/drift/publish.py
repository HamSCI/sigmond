"""Publish a drift report: /var/lib/sigmond/drift.json and one sigmondb row.

`smd align --report` (the daily timer) and the end of `smd align --apply`
call ``publish``.  The JSON file always lands first.  The sink row is best
effort: a sink that cannot take it costs one printed line, never the file.

The row also names the station: a stable ``host_key`` (it survives a
rename), the hostname, and one entry per receiver with its grid6.  Only the
grid6 leaves the station here; no latitude or longitude is in the row.

Schema 2 (2026-12-08) makes the row the station's own report.  It keeps
every schema-1 column and adds, all as strings: ``station`` (the
designator; ``reporter_id`` carries the same value), ``site_name``,
``role``, ``rx_call`` (= station) and ``rx_grid`` (hs-uploader names the
tar's site directory from these two), ``following_json``,
``versions_json``, ``instruments_json``, ``clients_json`` and
``actions_json``.  wsprdaemon-server's ingest is built to these names.

A station writes schema 2 only when its installed hs-uploader manifest
accepts 2 for station_drift (``row_schema``).  Until a render widens it
(an `smd update` that only pulls code renders nothing), the row stays
schema 1 with the old columns, so hs-uploader never stalls the pipeline on
a stale-schema row.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import tempfile
import tomllib
from pathlib import Path
from typing import Optional

DRIFT_JSON = Path("/var/lib/sigmond/drift.json")
MACHINE_ID = Path("/etc/machine-id")
SCHEMA_VERSION = 2
MAX_FAULTS = 50
DETAIL_MAX = 200


def host_key(machine_id: Optional[Path] = None) -> str:
    """First 12 hex digits of sha256 of the machine id; '' when unreadable."""
    path = Path(machine_id) if machine_id is not None else MACHINE_ID
    try:
        text = path.read_text().strip()
    except OSError:
        return ""
    if not text:
        return ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _ascii(s) -> str:
    return str(s).encode("ascii", "replace").decode("ascii")


def maidenhead(lat: float, lon: float) -> str:
    """Six-character grid square for a position."""
    lon = min(max(lon + 180.0, 0.0), 359.999999)
    lat = min(max(lat + 90.0, 0.0), 179.999999)
    f_lon, f_lat = int(lon // 20), int(lat // 10)
    s_lon, s_lat = int((lon % 20) // 2), int(lat % 10)
    ss_lon = int(((lon % 2) * 12) // 1)
    ss_lat = int(((lat % 1) * 24) // 1)
    return (chr(65 + f_lon) + chr(65 + f_lat) + str(s_lon) + str(s_lat)
            + chr(97 + ss_lon) + chr(97 + ss_lat))


LOCATION_MARKER = "# GPSDO location authority"


def _marker_on_grid_line(profile: Optional[Path]) -> bool:
    """True when site-profile's grid_square line carries the marker that
    sigmond-location-check writes when the GPSDO set the location."""
    if profile is None:
        from sigmond import site_profile
        profile = site_profile.SITE_PROFILE_PATH
    try:
        text = Path(profile).read_text()
    except OSError:
        return False
    for line in text.splitlines():
        if re.match(r"\s*grid_square\s*=", line):
            return LOCATION_MARKER in line
    return False


def _profile_location_source(profile: Optional[Path]) -> str:
    """The site-profile [station] location_source, or ''."""
    if profile is None:
        from sigmond import site_profile
        profile = site_profile.SITE_PROFILE_PATH
    try:
        with open(profile, "rb") as f:
            st = tomllib.load(f).get("station", {})
    except (OSError, tomllib.TOMLDecodeError):
        return ""
    v = str(st.get("location_source", "") or "").strip().lower()
    return v if v in ("gpsdo", "operator") else ""


def _pos_source(coord, profile) -> str:
    """location_source (profile, then coordination [host]) first; the
    sigmond-location-check marker second; else operator."""
    src = _profile_location_source(profile)
    if not src:
        v = (getattr(getattr(coord, "host", None), "location_source", "")
             or "").strip().lower()
        src = v if v in ("gpsdo", "operator") else ""
    if src:
        return src
    return "gpsdo" if _marker_on_grid_line(profile) else "operator"


pos_source = _pos_source


def position(coord, *, profile: Optional[Path] = None) -> tuple:
    """(grid6, pos_source) for this host.

    pos_source reads the ``location_source`` key (site-profile [station],
    then coordination [host]); without one, ``gpsdo`` when
    sigmond-location-check marked the grid_square line
    (``# GPSDO location authority``); else ``operator``.  A live GPS fix does not decide it: the fix can drop at
    timer time.  grid6 comes from lat/lon when coordination holds them,
    else from the grid (shorter than six characters stays as typed)."""
    host = getattr(coord, "host", None)
    lat = float(getattr(host, "lat", 0.0) or 0.0)
    lon = float(getattr(host, "lon", 0.0) or 0.0)
    grid = (getattr(host, "grid", "") or "").strip()
    src = _pos_source(coord, profile)
    if lat or lon:
        return maidenhead(lat, lon), src
    return grid[:6], src


def _radiod_of(coord, name: str):
    """The coordination radiod a receiver's ``radiod`` names: by key, id or
    status DNS name."""
    name = (name or "").strip()
    if not name:
        return None
    radiods = getattr(coord, "radiods", {}) or {}
    if name in radiods:
        return radiods[name]
    for rd in radiods.values():
        if name in (getattr(rd, "id", ""), getattr(rd, "status_dns", "")):
            return rd
        try:
            if name.lower() == (rd.effective_status_dns or "").lower():
                return rd
        except Exception:  # noqa: BLE001
            pass
    return None


def _instrument(coord, radiod: str = "", kiwisdr: str = "") -> str:
    """"kiwisdr" for a Kiwi receiver, "rx888" when its radiod names an SDR
    serial in coordination, else ""."""
    if (kiwisdr or "").strip():
        return "kiwisdr"
    rd = _radiod_of(coord, radiod)
    return "rx888" if rd is not None and getattr(rd, "sdr_serial", "") else ""


def receiver_identity(station: str, *, coord, receivers,
                      profile: Optional[Path] = None) -> list:
    """One {reporter_id, radiod_id, grid6, pos_source, instrument} per
    receiver served.

    The receivers come from the site profile's [[receiver]] list; a host
    with none serves one, named by ``station``."""
    from sigmond.instance import display_reporter_id, parse_user_reporter_id
    grid6, src = position(coord, profile=profile)
    out = []
    for r in receivers or ():
        rid = (getattr(r, "reporter_id", "") or "").strip()
        if not rid:
            continue
        try:
            rid = display_reporter_id(parse_user_reporter_id(rid))
        except ValueError:
            pass
        out.append({"reporter_id": rid,
                    "radiod_id": getattr(r, "radiod", "") or "",
                    "grid6": grid6, "pos_source": src,
                    "instrument": _instrument(
                        coord, getattr(r, "radiod", "") or "",
                        getattr(r, "kiwisdr", "") or "")})
    if not out:
        radiods = list(getattr(coord, "radiods", {}) or {})
        first = radiods[0] if radiods else ""
        out.append({"reporter_id": station, "radiod_id": first,
                    "grid6": grid6, "pos_source": src,
                    "instrument": _instrument(coord, first)})
    return out


def _live_instruments(coord, receivers) -> list:
    from sigmond.drift import instruments
    return instruments.read_station(coord=coord, receivers=receivers)


def _live_versions(want: dict) -> dict:
    from sigmond.drift import facts
    return facts.live_versions(want)


def _live_clients() -> dict:
    from sigmond.drift import facts
    return facts.clients(facts.live_units_by_client())


def _live_role() -> str:
    from sigmond import station_role
    return station_role.role()


def _guard(fn, default):
    try:
        return fn()
    except Exception:  # noqa: BLE001 - one fact never sinks the row
        return default


def _following(report) -> dict:
    f = getattr(report, "following", None)
    if isinstance(f, dict) and f.get("release"):
        return {"release": str(f.get("release")),
                "candidate": bool(f.get("candidate"))}
    return {"release": report.release or "",
            "candidate": report.baseline == "candidate"}


def manifest_files() -> list:
    """The manifest files hs-uploader actually reads for sigmond: the
    legacy pipelines.toml and pipelines.d/sigmond.toml."""
    from sigmond.uploader_manifest import MANIFEST_PATH, PIPELINES_D
    return [MANIFEST_PATH, PIPELINES_D / "sigmond.toml"]


def row_schema(files=None) -> int:
    """2 when an installed manifest's station_drift pipeline accepts schema
    2, else 1 (no manifest, an unreadable one, or one that accepts only 1)."""
    files = manifest_files() if files is None else files
    for f in files:
        try:
            with open(f, "rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError):
            continue
        for p in data.get("pipeline", []) or []:
            src = p.get("source") if isinstance(p, dict) else None
            if (isinstance(src, dict) and src.get("table") == "station_drift"
                    and 2 in (src.get("accepted_schema_versions") or [])):
                return 2
    return 1


def _legacy_name(coord) -> str:
    """The name a schema-1 row filed under: the reporter call, else the
    hostname (what an older manifest's tar receiver was rendered from)."""
    try:
        from sigmond.uploader_manifest import reporter_call
        name = reporter_call(coord)
        if name:
            return name
    except Exception:  # noqa: BLE001
        pass
    return socket.gethostname()


def build_row(report, *, machine_id: Optional[Path] = None, coord=None,
              receivers=None, hostname: Optional[str] = None,
              profile: Optional[Path] = None, instruments=None,
              versions=None, clients=None, role: Optional[str] = None,
              schema_version: int = SCHEMA_VERSION,
              legacy_name: Optional[str] = None) -> dict:
    """The row.  Schema 2 by default: ``instruments``, ``versions``,
    ``clients`` and ``role`` left None are read from the live station; a
    reader that fails leaves its column empty rather than losing the row.
    ``schema_version=1`` gives the old columns only, filed under
    ``legacy_name`` (default: the reporter call, else the hostname)."""
    if schema_version == 1:
        name = legacy_name if legacy_name is not None else _legacy_name(coord)
        return _row_v1(report, name, machine_id=machine_id, coord=coord,
                       receivers=receivers, hostname=hostname,
                       profile=profile)
    faults = []
    for it in report.faults()[:MAX_FAULTS]:
        faults.append({"kind": it.kind, "subject": it.subject,
                       "detail": _ascii(it.detail)[:DETAIL_MAX],
                       "fix": _ascii(it.fix), "key": it.key})
    n_fault = sum(1 for i in report.items if i.severity == "fault")
    n_drift = sum(1 for i in report.items if i.severity == "drift")
    if instruments is None:
        instruments = _guard(lambda: _live_instruments(coord, receivers), [])
    if versions is None:
        want = dict((getattr(report, "following", None) or {})
                    .get("components") or {})
        versions = _guard(lambda: _live_versions(want), {})
    if clients is None:
        clients = _guard(_live_clients, {})
    if role is None:
        role = _guard(_live_role, "full")
    role = role if role in ("full", "radiod-only") else "full"
    site_name = getattr(getattr(coord, "site", None), "name", "") or ""
    grid6, _src = position(coord, profile=profile)
    return {
        "time": report.generated_at,
        "reporter_id": report.station,
        "host_key": host_key(machine_id),
        "hostname": hostname if hostname is not None else socket.gethostname(),
        "receivers_json": json.dumps(
            receiver_identity(report.station, coord=coord, receivers=receivers,
                              profile=profile), sort_keys=True),
        "release": report.release,
        "baseline": report.baseline,
        "n_fault": n_fault,
        "n_drift": n_drift,
        "n_accepted": len(report.accepted),
        "counts_json": json.dumps(report.counts(), sort_keys=True),
        "faults_json": json.dumps(faults),
        "reminders_json": json.dumps(list(report.reminders), default=str),
        "schema_version": SCHEMA_VERSION,
        "station": report.station,
        "site_name": _ascii(site_name),
        "role": role,
        "rx_call": report.station,
        "rx_grid": grid6,
        "following_json": json.dumps(_following(report), sort_keys=True),
        "versions_json": json.dumps(versions, sort_keys=True),
        "instruments_json": json.dumps(instruments, default=str),
        "clients_json": json.dumps(clients, sort_keys=True),
        "actions_json": json.dumps([
            {"fix": _ascii(a["fix"]), "subjects": [_ascii(x) for x in a["subjects"]],
             "count": a["count"]} for a in report.actions()]),
    }


def _row_v1(report, name: str, *, machine_id, coord, receivers, hostname,
            profile) -> dict:
    faults = [{"kind": it.kind, "subject": it.subject,
               "detail": _ascii(it.detail)[:DETAIL_MAX],
               "fix": _ascii(it.fix), "key": it.key}
              for it in report.faults()[:MAX_FAULTS]]
    rx = [{k: v for k, v in r.items() if k != "instrument"}
          for r in receiver_identity(name, coord=coord, receivers=receivers,
                                     profile=profile)]
    return {
        "time": report.generated_at,
        "reporter_id": name,
        "host_key": host_key(machine_id),
        "hostname": hostname if hostname is not None else socket.gethostname(),
        "receivers_json": json.dumps(rx, sort_keys=True),
        "release": report.release,
        "baseline": report.baseline,
        "n_fault": sum(1 for i in report.items if i.severity == "fault"),
        "n_drift": sum(1 for i in report.items if i.severity == "drift"),
        "n_accepted": len(report.accepted),
        "counts_json": json.dumps(report.counts(), sort_keys=True),
        "faults_json": json.dumps(faults),
        "reminders_json": json.dumps(list(report.reminders), default=str),
        "schema_version": 1,
    }


def write_json_atomic(report, path: Optional[Path] = None) -> Path:
    """Write report.to_json() beside ``path`` then rename over it (0644)."""
    path = Path(path) if path is not None else DRIFT_JSON
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(report.to_json(), f, indent=2, ensure_ascii=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path


def make_writer(schema_version: int = SCHEMA_VERSION):
    """The sink writer for sigmondb.station_drift (producer sigmond)."""
    from sigmond.hamsci_sink import Writer
    return Writer.from_env(table="station_drift", mode="sigmondb",
                           schema_version=schema_version, producer="sigmond",
                           batch_rows=1)


def insert_row(row: dict, writer=None) -> bool:
    """Queue ``row`` and flush.  True when the sink holds it."""
    w = (writer if writer is not None else
         make_writer(schema_version=row.get("schema_version", SCHEMA_VERSION)))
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


def publish(report, *, path: Optional[Path] = None, writer=None,
            machine_id: Optional[Path] = None, coord=None, receivers=None,
            hostname: Optional[str] = None, profile: Optional[Path] = None,
            say=print) -> bool:
    """Write drift.json, then insert the row.  The file's failure raises;
    the row's failure says one line.  True when both landed."""
    write_json_atomic(report, path)
    try:
        if coord is None:
            from sigmond.coordination import load_coordination
            coord = load_coordination()
        if receivers is None:
            from sigmond.receivers import load_receivers
            receivers = load_receivers()
        row = build_row(report, machine_id=machine_id, coord=coord,
                        receivers=receivers, hostname=hostname,
                        profile=profile, schema_version=row_schema())
        if insert_row(row, writer):
            return True
        say("smd align --report: no sigmondb sink took the row; "
            "drift.json is written")
    except Exception as exc:  # noqa: BLE001
        say(f"smd align --report: sigmondb row failed: {_ascii(exc)}; "
            "drift.json is written")
    return False
