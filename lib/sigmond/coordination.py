"""Sigmond coordination config.

`/etc/sigmond/coordination.toml` is the authoritative source for everything
that no single client owns: station identity, the named radiod instances
(local or remote), CPU budget for the local host, and the registry of
client instances bound to those radiods.

A client's own native config file remains authoritative for that client.
Sigmond reads this file, runs harmonization rules, and writes the
flattened view to `/etc/sigmond/coordination.env` which clients consume
via systemd `EnvironmentFile=-`.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from .paths import COORDINATION_PATH


@dataclass
class Host:
    call: str = ""
    grid: str = ""
    lat:  float = 0.0
    lon:  float = 0.0
    # "gpsdo" or "operator": where lat/lon/grid came from.  "" = unrecorded.
    location_source: str = ""


@dataclass
class Station:
    """Non-secret per-site identity beyond call/grid — published from
    site-profile.toml by `smd config render`. Additive to [host]; the existing
    identity path (config identity/refresh) never touches this block."""
    psws_id: str = ""
    instrument_id: str = ""
    # Site-wide reporter identity (e.g. "AC0G/S") — the ONE id every
    # upload path (wsprdaemon rx_sign, PSKReporter receiver, wsprnet)
    # defaults to.  Clients read STATION_REPORTER_ID; the per-service
    # *_call keys below remain narrower overrides.  HamSCI/sigmond#38.
    reporter_id: str = ""
    wsprnet_call: str = ""
    pskreporter_call: str = ""
    # retired 2026-11-13; read so old files load, ignored
    wsprnet_proxy: bool = False
    # The name this machine uploads under (hs-uploader [identity] call).
    # Operator's choice; blank derives it (uploader_manifest.reporter_call).
    # A host decoding for several radiods names itself, e.g. KFS-MAIN.
    uploader_call: str = ""
    # The station designator names this sigmond install (AC0G-B1), whatever
    # clients it runs, or none.  The station's own report travels under it,
    # never under a reporter id.  Blank: station_designator() derives one.
    designator: str = ""


@dataclass
class Fleet:
    """``[fleet]``: whether this station takes part in the fleet.  On by
    default.  ``participate = false`` renders no sigmond pipeline: the
    station's report stays on the station (drift.json only)."""
    participate: bool = True


@dataclass
class Site:
    """``[site]``: the site this station stands on.  Only its name today."""
    name: str = ""


@dataclass
class Radiod:
    id: str
    host: str = "localhost"
    status_dns: str = ""
    samprate_hz: int = 0
    cores: str = ""
    radio_conf: str = ""
    # USB iSerial of the locally-attached SDR this instance owns.  Empty
    # for remote radiods or when the operator declined to lock the
    # binding (radiod will then bind to the first matching frontend).
    # Lets `smd config init radiod` recognise on re-run that this
    # physical SDR is already named, and only prompt when a *new*
    # serial appears on the USB bus.
    sdr_serial: str = ""
    # What clocks this radiod's SDR, when no gpsdo-monitor on THIS host says
    # so: "gpsdo:<serial>" (a GPSDO on another host or behind a splitter) or
    # "crystal".  The integrity sampler reads it as the declared A-level.
    reference: str = ""

    @property
    def effective_status_dns(self) -> str:
        """The radiod's status/control mDNS name.

        Normally the ``status_dns`` field.  But coordination keys radiods two
        ways: ``smd config register-radiod`` writes a short ``id`` WITH a
        ``status_dns`` field, while the bring-up path keys the block by the full
        status DNS and leaves the field empty.  In that second form the ``id``
        IS the status DNS — fall back to it.  Without this, single-radiod
        ``_resolve_radiod_status`` returned '' and config-init never learned the
        radiod address (greenfield: wspr-recorder came up with a placeholder)."""
        if self.status_dns:
            return self.status_dns
        return self.id if self.id.endswith(".local") else ""

    @property
    def is_local(self) -> bool:
        return self.host in ("localhost", "127.0.0.1", "::1", "")


@dataclass
class Heartbeat:
    """``[heartbeat]`` — fleet situational-awareness heartbeat config
    (sigmond#task-8, PRODUCER-THREAT-MODEL.md).  Keys are FIXED, shared
    with the manifest-rendering side that turns ``host``/``port``/
    ``sftp_user``/``remote_path`` into an actual sftp delivery pipeline;
    ``sigmond.heartbeat.assemble`` itself only consumes ``station`` and
    ``interval_sec`` (``enabled`` gates whether ``smd admin heartbeat
    emit`` runs at all). Absent ``[heartbeat]`` parses to every default
    below, i.e. disabled — greenfield hosts never emit until an operator
    opts in."""
    enabled:      bool = False
    station:      str  = ""
    host:         str  = ""
    port:         int  = 22
    sftp_user:    str  = "hamsci-hb"
    remote_path:  str  = "incoming"
    interval_sec: int  = 300


@dataclass
class Uploads:
    """``[uploads]`` — site-level OUTBOUND-UPLOADS POLICY (sigmond#53).
    ``enabled = false`` makes ``sigmond.uploader_manifest`` render the
    heartbeat pipeline ONLY (a station without an antenna or PSWS identity
    must not ship junk to shared gateways), and every surface that reads
    it says "disabled by policy" — never INCONCLUSIVE.  The heartbeat is
    never subject to this switch.  Absent ``[uploads]`` parses to enabled:
    today's behaviour on every existing host.  ``reason`` is free text,
    echoed verbatim on the fleetboard and in the manifest header.

    ``mode`` names the three operator modes (tasks/plan-upload-control.md):
    ``upload`` (store and ship), ``hold`` (store, ship nothing — today's
    ``enabled = false``) and ``discard`` (ship nothing and keep no backlog,
    for bench provisioning of a machine bound for another site).  ``enabled``
    stays for every existing reader and means ``mode == "upload"``.  A file
    that names no mode derives it from ``enabled``."""
    enabled: bool = True
    reason:  str  = ""
    mode:    str  = ""
    # True when coordination.toml carried an [uploads] table.  bring-up reads
    # it to tell a first install (no table) from a host whose operator, or an
    # earlier run, already decided (AC0G-B2, 2026-11-05).
    declared: bool = False

    def __post_init__(self):
        if self.mode not in UPLOAD_MODES:
            self.mode = "upload" if self.enabled else "hold"
        self.enabled = self.mode == "upload"


UPLOAD_MODES = ("upload", "hold", "discard")


@dataclass
class Cpu:
    suite_cores:           str = ""
    worker_cores:          str = ""
    reserved_cpus:         str = ""
    owns_timestd_affinity: bool = True


@dataclass
class ClientInstance:
    client_type: str              # "hf-timestd", "psk-recorder", "ka9q-web", ...
    instance:    str = "default"
    radiod_id:   Optional[str] = None
    extras:      dict = field(default_factory=dict)

    @property
    def unit_name(self) -> str:
        # Systemd sanitization: instance names should be %i-safe.
        return f"{self.client_type}@{self.instance}"


@dataclass
class DiskBudget:
    root_path:    str = "/var"
    warn_percent: int = 80


@dataclass
class TimingAuthority:
    """CLIENT-CONTRACT.md §18 — pointer to the timing-authority service
    a client may subscribe to for authority-corrected UTC labelling.

    The contract publishes two scopes:

    - **station-wide** (`TIMING_AUTHORITY*` env keys, used by non-radiod
      clients per §18.3 and as a fallback by radiod-substrate clients);
    - **per-radiod** (`RADIOD_<id>_TIMING_AUTHORITY*`, parallel to §8
      chain-delay distribution, used by radiod-substrate clients).

    Both are operator-declared in ``coordination.toml``.  A later phase
    may auto-populate from any client's inventory that reports
    ``provides_timing_calibration: true``; today's adapter just emits
    what the operator declared.  Empty fields → no env key emitted.

    The dataclass treats ``source`` and ``endpoint`` as the required
    pair: a TimingAuthority with one but not the other is incomplete
    and emits nothing (an operator declared the block but didn't
    finish filling it in — surfacing that as a validate-time warning
    is a future enhancement).  ``tier_min`` is optional — its absence
    means "the client decides" per §18.3.
    """
    source:   str = ""    # e.g. "hf-timestd@bee3"
    endpoint: str = ""    # URI: unix://, tcp://, etc.
    tier_min: str = ""    # operator's floor: "T4", "T5", "T6", ...

    @property
    def is_declared(self) -> bool:
        """True when the pair sigmond needs to emit env keys is present."""
        return bool(self.source and self.endpoint)


@dataclass
class Coordination:
    host:    Host                  = field(default_factory=Host)
    station: Station               = field(default_factory=Station)
    radiods: dict                  = field(default_factory=dict)   # id -> Radiod
    cpu:     Cpu                   = field(default_factory=Cpu)
    clients: list                  = field(default_factory=list)   # list[ClientInstance]
    disk_budget: DiskBudget        = field(default_factory=DiskBudget)
    timing_authority: TimingAuthority = field(default_factory=TimingAuthority)
    per_radiod_timing_authority: dict = field(default_factory=dict)  # radiod_id -> TimingAuthority
    heartbeat: Heartbeat            = field(default_factory=Heartbeat)
    uploads:   Uploads              = field(default_factory=Uploads)
    fleet:     Fleet                = field(default_factory=Fleet)
    site:      Site                 = field(default_factory=Site)
    source_path: Optional[Path]    = None

    def instances_of(self, client_type: str) -> list:
        return [c for c in self.clients if c.client_type == client_type]

    def instances_bound_to(self, radiod_id: str) -> list:
        return [c for c in self.clients if c.radiod_id == radiod_id]

    def local_radiods(self) -> list:
        return [r for r in self.radiods.values() if r.is_local]

    def resolve_radiod(self, radiod_id: Optional[str]) -> Optional[Radiod]:
        if not radiod_id:
            return None
        return self.radiods.get(radiod_id)


def load_coordination(path: Path = COORDINATION_PATH) -> Coordination:
    """Load coordination.toml, or return empty defaults when absent."""
    import tomllib

    if not path.exists():
        return Coordination()

    with open(path, 'rb') as f:
        raw = tomllib.load(f)

    return parse_coordination(raw, source_path=path)


def parse_coordination(raw: dict, source_path: Optional[Path] = None) -> Coordination:
    """Parse a pre-loaded TOML dict into a Coordination object."""
    host_raw = raw.get('host', {}) or {}
    host = Host(
        call=host_raw.get('call', ''),
        grid=host_raw.get('grid', ''),
        lat=float(host_raw.get('lat', 0.0) or 0.0),
        lon=float(host_raw.get('lon', 0.0) or 0.0),
        location_source=str(host_raw.get('location_source', '') or ''),
    )

    station_raw = raw.get('station', {}) or {}
    station = Station(
        psws_id=str(station_raw.get('psws_id', '') or ''),
        instrument_id=str(station_raw.get('instrument_id', '') or ''),
        reporter_id=str(station_raw.get('reporter_id', '') or ''),
        wsprnet_call=str(station_raw.get('wsprnet_call', '') or ''),
        wsprnet_proxy=bool(station_raw.get('wsprnet_proxy', False)),
        pskreporter_call=str(station_raw.get('pskreporter_call', '') or ''),
        uploader_call=str(station_raw.get('uploader_call', '') or ''),
        designator=str(station_raw.get('designator', '') or '').strip(),
    )

    radiods: dict = {}
    for rid, rcfg in (raw.get('radiod', {}) or {}).items():
        rcfg = rcfg or {}
        radiods[rid] = Radiod(
            id=rid,
            host=rcfg.get('host', 'localhost'),
            status_dns=rcfg.get('status_dns', ''),
            samprate_hz=int(rcfg.get('samprate_hz', 0) or 0),
            cores=rcfg.get('cores', ''),
            radio_conf=rcfg.get('radio_conf', ''),
            sdr_serial=str(rcfg.get('sdr_serial', '') or '').strip(),
            reference=str(rcfg.get('reference', '') or '').strip(),
        )

    cpu_raw = raw.get('cpu', {}) or {}
    cpu = Cpu(
        suite_cores=cpu_raw.get('suite_cores', ''),
        worker_cores=cpu_raw.get('worker_cores', ''),
        reserved_cpus=cpu_raw.get('reserved_cpus', ''),
        owns_timestd_affinity=bool(cpu_raw.get('owns_timestd_affinity', True)),
    )

    clients: list = []
    clients_raw = raw.get('clients', {}) or {}
    for ctype, entries in clients_raw.items():
        if not isinstance(entries, list):
            continue
        for entry in entries:
            entry = entry or {}
            instance_name = entry.get('instance', 'default')
            radiod_id     = entry.get('radiod_id')
            extras = {k: v for k, v in entry.items()
                      if k not in ('instance', 'radiod_id')}
            clients.append(ClientInstance(
                client_type=ctype,
                instance=instance_name,
                radiod_id=radiod_id,
                extras=extras,
            ))

    disk_raw = raw.get('disk_budget', {}) or {}
    disk = DiskBudget(
        root_path=disk_raw.get('root_path', '/var'),
        warn_percent=int(disk_raw.get('warn_percent', 80) or 80),
    )

    # [timing_authority] — station-wide pointer (CLIENT-CONTRACT §18.3).
    # [timing_authority.per_radiod.<id>] — per-radiod overrides.  Both
    # default to empty TimingAuthority instances (is_declared = False),
    # which render_env treats as "do not emit."
    ta_raw = raw.get('timing_authority', {}) or {}
    station_wide = TimingAuthority(
        source=str(ta_raw.get('source', '') or ''),
        endpoint=str(ta_raw.get('endpoint', '') or ''),
        tier_min=str(ta_raw.get('tier_min', '') or ''),
    )
    per_radiod_raw = ta_raw.get('per_radiod', {}) or {}
    per_radiod: dict = {}
    for rid, entry in per_radiod_raw.items():
        entry = entry or {}
        per_radiod[rid] = TimingAuthority(
            source=str(entry.get('source', '') or ''),
            endpoint=str(entry.get('endpoint', '') or ''),
            tier_min=str(entry.get('tier_min', '') or ''),
        )

    hb_raw = raw.get('heartbeat', {}) or {}
    heartbeat = Heartbeat(
        enabled=bool(hb_raw.get('enabled', False)),
        station=str(hb_raw.get('station', '') or ''),
        host=str(hb_raw.get('host', '') or ''),
        port=int(hb_raw.get('port', 22) or 22),
        sftp_user=str(hb_raw.get('sftp_user', '') or '') or 'hamsci-hb',
        remote_path=str(hb_raw.get('remote_path', '') or '') or 'incoming',
        interval_sec=int(hb_raw.get('interval_sec', 300) or 300),
    )

    up_raw = raw.get('uploads', {}) or {}
    uploads = Uploads(
        declared='uploads' in raw,
        enabled=bool(up_raw.get('enabled', True)),
        reason=str(up_raw.get('reason', '') or ''),
        mode=str(up_raw.get('mode', '') or '').strip().lower(),
    )

    fleet_raw = raw.get('fleet', {}) or {}
    fleet = Fleet(participate=bool(fleet_raw.get('participate', True)))
    site_raw = raw.get('site', {}) or {}
    site = Site(name=str(site_raw.get('name', '') or '').strip())

    return Coordination(
        host=host,
        station=station,
        radiods=radiods,
        cpu=cpu,
        clients=clients,
        disk_budget=disk,
        timing_authority=station_wide,
        per_radiod_timing_authority=per_radiod,
        heartbeat=heartbeat,
        uploads=uploads,
        fleet=fleet,
        site=site,
        source_path=source_path,
    )


# ---------------------------------------------------------------------------
# The station designator
# ---------------------------------------------------------------------------

# No '_': the server reads a site name KFS_EM38 as call KFS + grid EM38
# when the row's rx_grid is empty, and rejects every row.
DESIGNATOR_RE = re.compile(r'[A-Z0-9][A-Z0-9-]{0,31}')


def normalize_designator(name: str) -> str:
    """``name`` upper-cased, with every character outside [A-Z0-9-] as
    ``-``: a ``/`` or ``=`` (the server splits a callsign there) and a
    ``_`` (it splits a call from a grid there)."""
    s = (name or '').strip().upper()
    return re.sub(r'[^A-Z0-9-]', '-', s)


def station_designator(coord: Optional['Coordination'], *,
                       hostname: Optional[str] = None) -> str:
    """The name this station reports under: ``[station] designator``, else
    ``[heartbeat] station``, else the hostname (first label) upper-cased.
    Never a reporter id: that names a receiver, not the station."""
    for v in (getattr(getattr(coord, 'station', None), 'designator', ''),
              getattr(getattr(coord, 'heartbeat', None), 'station', '')):
        name = normalize_designator(v or '')
        if name:
            return name
    if hostname is None:
        import socket
        hostname = socket.gethostname()
    return normalize_designator((hostname or '').split('.')[0])


def _set_table_keys(text: str, table: str, keys: dict) -> str:
    """``text`` with the named top-level keys of ``[table]`` set (a str is
    quoted, a bool written true/false, None removes the line); a missing
    table is appended.  Every other line stays as it was."""
    def _fmt(v):
        return 'true' if v is True else 'false' if v is False else toml_str(v)
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith('\n'):
        lines[-1] += '\n'
    head = next((i for i, ln in enumerate(lines)
                 if re.match(r'\s*\[\s*' + re.escape(table) + r'\s*\]\s*(#.*)?$',
                             ln.rstrip('\n'))), None)
    if head is None:
        add = [f'{k} = {_fmt(v)}\n' for k, v in keys.items() if v is not None]
        if not add:
            return text
        sep = '\n' if ''.join(lines).strip() else ''
        return ''.join(lines) + sep + f'[{table}]\n' + ''.join(add)
    end = head + 1
    while end < len(lines) and not lines[end].lstrip().startswith('['):
        end += 1
    body = lines[head + 1:end]
    for k, v in keys.items():
        pat = re.compile(r'\s*' + re.escape(k) + r'\s*=')
        idx = next((i for i, ln in enumerate(body) if pat.match(ln)), None)
        if v is None:
            if idx is not None:
                del body[idx]
        elif idx is not None:
            body[idx] = f'{k} = {_fmt(v)}\n'
        else:
            last = max((i for i, ln in enumerate(body) if ln.strip()), default=-1)
            body.insert(last + 1, f'{k} = {_fmt(v)}\n')
    return ''.join(lines[:head + 1] + body + lines[end:])


def write_station_keys(path: Path = COORDINATION_PATH, *,
                       designator: Optional[str] = None,
                       participate: Optional[bool] = None) -> bool:
    """Set ``[station] designator`` (``''`` removes it) and/or ``[fleet]
    participate`` in coordination.toml; every other line stays.  True when
    the file changed."""
    existing = path.read_text() if path.exists() else ''
    text = existing
    if designator is not None:
        text = _set_table_keys(text, 'station',
                               {'designator': designator or None})
    if participate is not None:
        text = _set_table_keys(text, 'fleet', {'participate': bool(participate)})
    if text == existing:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return True


# ---------------------------------------------------------------------------
# Rendering — coordination.toml → coordination.env
# ---------------------------------------------------------------------------

def _env_key(*parts) -> str:
    """Build an ENV_KEY from pieces, uppercasing and sanitizing."""
    raw = '_'.join(str(p) for p in parts if p)
    out = []
    for ch in raw:
        if ch.isalnum():
            out.append(ch.upper())
        else:
            out.append('_')
    # Collapse runs of underscores.
    collapsed = []
    prev_underscore = False
    for ch in out:
        if ch == '_':
            if not prev_underscore:
                collapsed.append(ch)
            prev_underscore = True
        else:
            collapsed.append(ch)
            prev_underscore = False
    return ''.join(collapsed).strip('_')


def _passthrough_extras_for(client_type: str) -> list:
    """Read ``[client.coordination] passthrough_extras`` from a client's
    ``/opt/git/sigmond/<client>/deploy.toml``.  Returns ``[]`` when the file is
    absent, unreadable, or the key is unset — clients opt in by shipping
    the block in their deploy.toml.  Wave 2 will move the canonical
    deploy.toml lookup into ``discover.py``; this minimal reader keeps
    Wave 1 free of cross-module surgery.
    """
    import tomllib
    path = Path(f"/opt/git/sigmond/{client_type}/deploy.toml")
    try:
        if not path.exists():
            return []
        with open(path, 'rb') as f:
            data = tomllib.load(f)
    except (OSError, PermissionError, tomllib.TOMLDecodeError):
        return []
    coord_block = (data.get('client', {}) or {}).get('coordination', {}) or {}
    keys = coord_block.get('passthrough_extras', []) or []
    return [str(k) for k in keys if isinstance(k, str)]


def write_host_identity(call: str = '', grid: str = '', *,
                        lat: float = 0.0, lon: float = 0.0,
                        location_source: str = '',
                        path: Path = COORDINATION_PATH,
                        gpsdo_dir=None) -> bool:
    """Merge a ``[host]`` identity section into coordination.toml.

    This is the source of station identity for the whole suite: client config
    builds STATION_CALL / STATION_GRID (and LAT/LON) from ``coord.host`` (see
    client_config._build_env_bag), so seeding ``[host]`` here propagates the
    callsign/grid to every client configurator — radiod, hf-timestd, wspr, psk.
    Without it, a greenfield host has no ``[host]`` section and every client
    falls back to its placeholder identity.

    Merges field-by-field (only non-empty arguments override existing values,
    so a later richer config isn't clobbered with blanks) and text-merges the
    section so existing ``[radiod.*]`` / ``[cpu]`` / ``[[clients]]`` blocks are
    preserved verbatim.  Idempotent: returns True only when the file changed.

    The location follows client_identity.resolve_location, the one rule
    station_identity uses too: a live GPSDO fix (``gpsdo_dir``, default
    /run/gpsdo) or a GPSDO-tagged position wins over a typed grid, and the
    grid then comes from it, with a warning on stderr; without a GPSDO,
    coordinates outside a newly typed grid were left from an earlier site and
    drop (N0AX-S kept Scranton's after the move to EM47jw, 2026-12-14).
    """
    from .client_identity import live_gpsdo_fix, resolve_location
    cur = load_coordination(path).host
    call = call or cur.call
    if gpsdo_dir is None:
        gpsdo_dir = Path('/run/gpsdo')
    live = live_gpsdo_fix(gpsdo_dir)
    if lat or lon:
        rec = (lat, lon, location_source)
    else:
        rec = (cur.lat, cur.lon, location_source or cur.location_source)
    if grid or live is not None or (rec[0] or rec[1]):
        loc = resolve_location(grid or cur.grid, rec[0], rec[1], rec[2], live=live)
        if loc.warning:
            print(f'sigmond: coordination.toml [host]: {loc.warning}',
                  file=sys.stderr)
        if loc.grid:
            grid = loc.grid
            lat, lon = (loc.lat or 0.0), (loc.lon or 0.0)
            if loc.lat is None:
                location_source = (location_source
                                   if location_source != 'gpsdo' else '')
            else:
                location_source = loc.source or (
                    cur.location_source if (lat, lon) == (cur.lat, cur.lon)
                    else '')
        else:
            grid = grid or cur.grid
            lat, lon = lat or cur.lat, lon or cur.lon
            location_source = location_source or cur.location_source
    else:
        grid = cur.grid
        lat, lon = cur.lat, cur.lon
        location_source = location_source or cur.location_source

    fields = []
    if call:
        fields.append(f'call = "{call}"')
    if grid:
        fields.append(f'grid = "{grid}"')
    if lat:
        fields.append(f'lat = {lat}')
    if lon:
        fields.append(f'lon = {lon}')
    if location_source:
        fields.append(f'location_source = "{location_source}"')
    if not fields:
        return False
    block = '[host]\n' + '\n'.join(fields) + '\n'

    existing = path.read_text() if path.exists() else ''
    lines = existing.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines) if ln.strip() == '[host]'), None)
    if start is None:
        # Host identity belongs at the top; keep a blank line before the rest.
        new_text = block + ('\n' + existing if existing.strip() else '')
    else:
        end = next((j for j in range(start + 1, len(lines))
                    if lines[j].lstrip().startswith('[')), len(lines))
        new_text = ''.join(lines[:start]) + block + ''.join(lines[end:])

    if new_text == existing:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_text)
    return True


def write_station_identity(reporter_id: str = '',
                           path: Path = COORDINATION_PATH) -> bool:
    """Merge a ``[station]`` section into coordination.toml.

    Companion to write_host_identity for the station-scope keys rendered
    into coordination.env (STATION_REPORTER_ID etc.).  Without a
    ``[station]`` block STATION_REPORTER_ID never renders, and
    reporter-keyed clients fall back to their systemd instance name —
    the path-safe storage spelling (``AC0G=B4``), not the real reporter
    id (``AC0G/B4``) — misattributing every uploaded spot (sigmond#38).
    ``smd config render`` writes this from site-profile.toml; this writer
    covers the flags-only path (bring-up ``--reporter`` with no profile).

    Merge semantics match write_host_identity: non-empty arguments
    override, existing values are otherwise preserved, and all other
    sections pass through verbatim.  Returns True only when the file
    changed.
    """
    cur = load_coordination(path).station
    reporter_id = (reporter_id or '').strip() or cur.reporter_id

    fields = []
    if reporter_id:
        fields.append(f'reporter_id = "{reporter_id}"')
    for key, val in (('psws_id', cur.psws_id),
                     ('instrument_id', cur.instrument_id),
                     ('wsprnet_call', cur.wsprnet_call),
                     ('pskreporter_call', cur.pskreporter_call),
                     ('uploader_call', cur.uploader_call),
                     ('designator', cur.designator)):
        if val:
            fields.append(f'{key} = "{val}"')
    if not fields:
        return False
    block = '[station]\n' + '\n'.join(fields) + '\n'

    existing = path.read_text() if path.exists() else ''
    lines = existing.splitlines(keepends=True)
    start = next((i for i, ln in enumerate(lines)
                  if ln.strip() == '[station]'), None)
    if start is None:
        new_text = block + ('\n' + existing if existing.strip() else '')
    else:
        end = next((j for j in range(start + 1, len(lines))
                    if lines[j].lstrip().startswith('[')), len(lines))
        new_text = ''.join(lines[:start]) + block + ''.join(lines[end:])

    if new_text == existing:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_text)
    return True


# ---------------------------------------------------------------------------
# Binding writers — a radiod and the client instances that read it (spec 4.4)
# ---------------------------------------------------------------------------
#
# AC0G-B2, 2026-11-04: `smd bringup client --remote-radiod <dns>` recorded
# the radiod nowhere.  coordination.toml had no [radiod."…"] block and no
# [[clients.X]] entry, so `config init` resolved no radiod status, hf-timestd
# kept `<YOUR_RADIOD_STATUS>`, and every client failed at its first start.
# These two writers give `smd admin sources bind` somewhere to put it.

_CLIENTS_HEADER = re.compile(
    r'^\s*\[\[\s*clients\.(?:"([^"]+)"|([A-Za-z0-9_-]+))\s*\]\]\s*(?:#.*)?$')


def toml_str(value: str) -> str:
    """``value`` as a TOML basic string.  Refuses (ValueError) C0 and C1
    control characters, which no value sigmond writes may carry, and escapes ``\\`` and ``"`` even
    after the callers' validation (defence in depth)."""
    if any(ord(ch) < 0x20 or 0x7f <= ord(ch) <= 0x9f for ch in value):
        raise ValueError(f'refusing to write {value!r}: control character')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _require_hostname(what: str, value: str) -> None:
    from .sources import valid_mdns_hostname
    if not valid_mdns_hostname(value):
        raise ValueError(f'{what} {value!r} is not a valid host name')


_BARE_NAME = re.compile(r'[A-Za-z0-9_-]+')
_RADIOD_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,252}')
_INSTANCE_NAME = re.compile(r'[A-Za-z0-9=-]*')


def _kv_line(key: str) -> 're.Pattern':
    return re.compile(rf'^\s*{key}\s*=\s*(["\'])(.*?)\1')


def _write_coordination(path: Path, text: str) -> None:
    """Replace ``path`` atomically, keeping its owner and mode.

    The same steps as log_cmd._atomic_write, kept here: importing log_cmd
    would pull the catalog into every command that loads coordination, and
    smd's preload lists (test_preload_modules) would have to follow."""
    import os
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.',
                               suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        try:
            st = os.stat(path)
        except FileNotFoundError:
            os.chmod(tmp, 0o644)
        else:
            os.chmod(tmp, st.st_mode & 0o7777)
            try:
                os.chown(tmp, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def radiod_id_for_status(coord: 'Coordination', status_dns: str) -> Optional[str]:
    """The id of the declared radiod whose status name is ``status_dns``.

    `configure radiod` keys a block by instance id with a ``status_dns``
    field; bind keys it by the status name.  Either form counts."""
    want = (status_dns or '').lower()
    for rid, r in coord.radiods.items():
        if rid.lower() == want or (r.effective_status_dns or '').lower() == want:
            return rid
    return None


def ensure_radiod_block(path: Path, status_dns: str, host: str) -> bool:
    """Declare ``[radiod."<status_dns>"]`` in coordination.toml.

    Returns True when it wrote.  A radiod already declared under that status
    name, in either keying, leaves the file alone.  ``host`` names the
    machine the radiod runs on; a blank one takes the status name, never
    "localhost", which would mark a remote radiod local."""
    path = Path(path)
    # The status name and host come from mDNS: whatever a LAN device
    # advertises.  Refuse anything that is not a host name before it can
    # reach this file or, through render_env, coordination.env.
    _require_hostname('radiod status name', status_dns)
    _require_hostname('radiod host', host or status_dns)
    if radiod_id_for_status(load_coordination(path), status_dns):
        return False
    existing = path.read_text() if path.exists() else ''
    block = (f'[radiod.{toml_str(status_dns)}]\n'
             f'host       = {toml_str(host or status_dns)}\n'
             f'status_dns = {toml_str(status_dns)}\n')
    if existing and not existing.endswith('\n'):
        existing += '\n'
    text = existing + ('\n' if existing.strip() else '') + block
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_coordination(path, text)
    return True


def ensure_client_binding(path: Path, client: str, instance: str,
                          radiod_id: str) -> bool:
    """Bind ``client`` instance ``instance`` to ``radiod_id``.

    Writes one ``[[clients.<client>]]`` entry per (client, instance).
    ``instance`` takes the reporter ID's storage form (``AC0G=B1A``), or
    ``""`` for a client with no per-radiod instances (hf-timestd).  An
    entry that already names this radiod leaves the file alone; one that
    names another radiod moves.  Returns True when it wrote."""
    path = Path(path)
    # A radiod id is a status name (bind) or the instance id `configure
    # radiod` chose, which may carry an underscore.  Either way: no quote,
    # backslash, space or control character.
    if not _RADIOD_ID.fullmatch(radiod_id or ''):
        raise ValueError(f'radiod id {radiod_id!r} is not a valid name')
    if not _BARE_NAME.fullmatch(client or ''):
        raise ValueError(f'client name {client!r} is not a bare name')
    if not _INSTANCE_NAME.fullmatch(instance):
        raise ValueError(f'instance {instance!r} is not a reporter ID '
                         f'in storage form')
    existing = path.read_text() if path.exists() else ''
    lines = existing.splitlines(keepends=True)
    inst_re, rad_re = _kv_line('instance'), _kv_line('radiod_id')
    for i, ln in enumerate(lines):
        m = _CLIENTS_HEADER.match(ln.rstrip('\r\n'))
        if not m or (m.group(1) or m.group(2)) != client:
            continue
        end = next((j for j in range(i + 1, len(lines))
                    if lines[j].lstrip().startswith('[')), len(lines))
        inst, rad_at = 'default', None
        for j in range(i + 1, end):
            mi = inst_re.match(lines[j])
            if mi:
                inst = mi.group(2)
            if rad_re.match(lines[j]):
                rad_at = j
        if inst != instance:
            continue
        new_line = f'radiod_id = {toml_str(radiod_id)}\n'
        if rad_at is not None:
            if rad_re.match(lines[rad_at]).group(2) == radiod_id:
                return False
            lines[rad_at] = new_line
        else:
            lines.insert(i + 1, new_line)
        _write_coordination(path, ''.join(lines))
        return True

    block = (f'[[clients.{client}]]\n'
             f'instance  = {toml_str(instance)}\n'
             f'radiod_id = {toml_str(radiod_id)}\n')
    if existing and not existing.endswith('\n'):
        existing += '\n'
    text = existing + ('\n' if existing.strip() else '') + block
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_coordination(path, text)
    return True


def station_identity_env(coord: 'Coordination') -> dict:
    """The STATION_* identity bag (CLIENT-CONTRACT §14.2/§14.3), defined once.

    Returns name -> value for every identity field this host actually declares.
    A field the host has not set is OMITTED rather than emitted empty: an empty
    value would overwrite a value already sitting in a client's config.

    ⛔ Two places used to build this bag independently, and they drifted.
    `render_env()` (which writes coordination.env) emitted the full set;
    `commands.client_config._build_env_bag()` (which feeds `smd config
    init|edit`) read only ``coord.host`` and emitted CALL/GRID/LAT/LON.  So the
    identity a client's own wizard saw depended on which path reached it.

    AC0G-ND, 2026-09-04: enrolled with PSWS as S000111 / instrument 115, with
    both ids sitting in coordination.env, and `smd config init hamsci-physics`
    still wrote empty ids and reported "no PSWS station id — science runs
    locally, GRAPE upload is skipped."  A funded station computing GRAPE it
    could never upload, with nothing reporting a fault.

    Both consumers now read this function, so a field added here reaches both.
    """
    env: dict = {}
    if coord.host.call:
        env['STATION_CALL'] = coord.host.call
        # Compat alias: mag-recorder and hamsci-physics read STATION_CALLSIGN.
        # Emit both so every client auto-seeds the callsign regardless of which
        # name it expects.  STATION_CALL is canonical.
        env['STATION_CALLSIGN'] = coord.host.call
    if coord.host.grid:
        env['STATION_GRID'] = coord.host.grid
    if coord.host.lat:
        env['STATION_LAT'] = str(coord.host.lat)
    if coord.host.lon:
        env['STATION_LON'] = str(coord.host.lon)

    st = coord.station
    # Names match what clients already read (mag-recorder and hamsci-physics
    # both read STATION_PSWS_STATION_ID); the reporter-call keys are an
    # override hook for clients whose reporter call differs from STATION_CALL.
    for key, val in (('STATION_REPORTER_ID', st.reporter_id),
                     ('STATION_PSWS_STATION_ID', st.psws_id),
                     ('STATION_PSWS_INSTRUMENT_ID', st.instrument_id),
                     ('STATION_WSPRNET_CALL', st.wsprnet_call),
                     ('STATION_PSKREPORTER_CALL', st.pskreporter_call)):
        if val:
            env[key] = str(val)
    return env


def _unsafe_env_line(ln: str) -> bool:
    """True for a coordination.env line systemd's EnvironmentFile could
    misread: a control character anywhere, or a quote or backslash in the
    value."""
    value = ln.split('=', 1)[1] if ('=' in ln and not ln.startswith('#')) else ''
    return (any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in ln)
            or any(ch in value for ch in '\\"\''))


def render_env(coord: Coordination,
               passthrough_lookup: Optional[Callable[[str], list]] = None,
               receivers: Optional[list] = None) -> str:
    """Render the coordination as KEY=VALUE lines suitable for systemd
    EnvironmentFile=.

    ``passthrough_lookup`` is the function that, given a client_type,
    returns the list of ``extras`` keys that client wants piped into
    coordination.env.  Defaults to reading the client's deploy.toml.
    Tests inject a fake lookup to avoid touching ``/opt/git/sigmond``.

    ``receivers`` is the site profile's [[receiver]] list.  ``None`` loads it
    from site-profile.toml, so every writer of coordination.env carries it.
    An unreadable or invalid profile warns once and adds no RECEIVER_* lines.
    """
    if receivers is None:
        try:
            from . import site_profile as _sp
            from .receivers import ReceiverError, load_receivers
            receivers = load_receivers(_sp.SITE_PROFILE_PATH)
        except (ReceiverError, OSError, UnicodeError) as e:
            print(f'sigmond: coordination.env: no RECEIVER_* lines: '
                  f'site-profile.toml receiver list unreadable ({e})',
                  file=sys.stderr)
            receivers = []
    if passthrough_lookup is None:
        passthrough_lookup = _passthrough_extras_for

    lines = [
        '# Generated by sigmond — do not edit.',
        '# Source: /etc/sigmond/coordination.toml',
        '',
    ]
    # Host identity + the station block beyond call/grid, published from
    # site-profile.toml by `smd config render` (CLIENT-CONTRACT §14.2
    # extension).  Both groups come from station_identity_env() so this file
    # and `smd config init` cannot disagree about what a client is told.
    ident = station_identity_env(coord)
    host_keys = ('STATION_CALL', 'STATION_CALLSIGN', 'STATION_GRID',
                 'STATION_LAT', 'STATION_LON')
    host_lines = [f'{k}={ident[k]}' for k in host_keys if k in ident]
    if host_lines:
        lines.extend(host_lines)
        lines.append('')
    st_lines = [f'{k}={v}' for k, v in ident.items() if k not in host_keys]
    if st_lines:
        lines.extend(st_lines)
        lines.append('')

    for rid, r in sorted(coord.radiods.items()):
        prefix = _env_key('RADIOD', rid)
        lines.append(f'{prefix}_HOST={r.host}')
        if r.effective_status_dns:
            lines.append(f'{prefix}_STATUS={r.effective_status_dns}')
        if r.samprate_hz:
            lines.append(f'{prefix}_SAMPRATE={r.samprate_hz}')
        # CLIENT-CONTRACT §18.3 per-radiod scope.  Per-radiod overrides
        # are independent of the station-wide pointer below; if an
        # operator declares both, a radiod-substrate client takes the
        # per-radiod variant.  Emitted alongside RADIOD_<id>_STATUS /
        # RADIOD_<id>_SAMPRATE so all per-radiod facts cluster together
        # in the rendered env file.
        ta = coord.per_radiod_timing_authority.get(rid)
        if ta and ta.is_declared:
            lines.append(f'{prefix}_TIMING_AUTHORITY={ta.source}')
            lines.append(f'{prefix}_TIMING_AUTHORITY_ENDPOINT={ta.endpoint}')
            if ta.tier_min:
                lines.append(f'{prefix}_TIMING_AUTHORITY_TIER_MIN={ta.tier_min}')
        lines.append('')

    # CLIENT-CONTRACT §18.3 station-wide scope.  Non-radiod clients
    # (mag-recorder, KiwiSDR-based recorders) consume these.  Radiod
    # clients fall back here when no per-radiod entry is declared.
    if coord.timing_authority.is_declared:
        lines.append(f'TIMING_AUTHORITY={coord.timing_authority.source}')
        lines.append(f'TIMING_AUTHORITY_ENDPOINT={coord.timing_authority.endpoint}')
        if coord.timing_authority.tier_min:
            lines.append(f'TIMING_AUTHORITY_TIER_MIN={coord.timing_authority.tier_min}')
        lines.append('')

    # Cross-radiod summary for clients (CLIENT-CONTRACT v0.5 §14.2):
    # SIGMOND_RADIOD_COUNT is always set when any radiod is declared, so a
    # client knows whether it needs to disambiguate by instance.
    # SIGMOND_RADIOD_STATUS is set ONLY when exactly one radiod is
    # declared — that's the §14.2 resolution rule (2): "if exactly one
    # [radiod.<id>] is declared, use its status_dns".  With >1 radiod, we
    # leave it unset so clients have to consult RADIOD_<ID>_STATUS by
    # instance.  Rule (1) (per-instance lookup via [[clients.X]]) is a
    # config-init-time concern that the wizard handles separately —
    # there's no static answer that fits a host-wide env file.
    if coord.radiods:
        lines.append(f'SIGMOND_RADIOD_COUNT={len(coord.radiods)}')
        if len(coord.radiods) == 1:
            only = next(iter(coord.radiods.values()))
            if only.effective_status_dns:
                lines.append(f'SIGMOND_RADIOD_STATUS={only.effective_status_dns}')
        lines.append('')

    for c in coord.clients:
        if not c.radiod_id:
            continue
        prefix = _env_key(c.client_type, c.instance)
        lines.append(f'{prefix}_RADIOD={c.radiod_id}')
    if any(c.radiod_id for c in coord.clients):
        lines.append('')

    # Generic extras passthrough — clients opt in via deploy.toml
    # [client.coordination] passthrough_extras = [...].  Cache the lookup
    # per client_type so we don't re-read deploy.toml for every instance.
    keys_by_type: dict = {}
    emitted: set = set()                    # (client_type, instance, key)
    for c in coord.clients:
        if c.client_type not in keys_by_type:
            keys_by_type[c.client_type] = passthrough_lookup(c.client_type)
        wanted = keys_by_type[c.client_type]
        if not wanted:
            continue
        for key in wanted:
            if key not in c.extras:
                continue
            line = f'{_env_key(c.client_type, c.instance, key)}={c.extras[key]}'
            lines.append(line)
            emitted.add((c.client_type, c.instance, key))

    # Legacy ka9q-web port hardcode — kept as fallback for instances whose
    # deploy.toml hasn't yet declared passthrough_extras.  Removed in
    # Wave 2 once all clients ship the [client.coordination] block.
    for c in coord.clients:
        if c.client_type == 'ka9q-web' and 'port' in c.extras:
            if (c.client_type, c.instance, 'port') in emitted:
                continue
            prefix = _env_key('KA9Q_WEB', c.instance)
            lines.append(f'{prefix}_PORT={c.extras["port"]}')

    # The [[receiver]] list: which radiod each reporter ID listens to.  A
    # receiver whose value the guard below would drop goes as a whole, before
    # numbering, so RECEIVER_COUNT counts the pairs the file holds.
    kept = []
    for r in receivers or ():
        if _unsafe_env_line(f'R={r.reporter_id}') or _unsafe_env_line(
                f'R={r.radiod}'):
            print(f'sigmond: coordination.env: skipping receiver '
                  f'{r.reporter_id!r} -> {r.radiod!r}: a value holds a '
                  f'control character, quote or backslash', file=sys.stderr)
            continue
        kept.append(r)
    if kept:
        lines.append('')
        lines.append(f'RECEIVER_COUNT={len(kept)}')
        for n, r in enumerate(kept, 1):
            lines.append(f'RECEIVER_{n}_REPORTER={r.reporter_id}')
            lines.append(f'RECEIVER_{n}_RADIOD={r.radiod}')

    # coordination.env feeds the EnvironmentFile of root services, and some
    # values in it began as mDNS data a LAN device chose.  A newline there
    # would start a variable of the sender's choosing.  Skip any line with a
    # control character and warn, rather than raise: a dozen callers write
    # this file, and none of them expects render_env to fail.
    # Quotes and backslashes go too: systemd's EnvironmentFile reads a
    # trailing `\\` as a continuation and an opening quote as the start of a
    # value that may run over several lines.
    safe = []
    for ln in lines:
        if _unsafe_env_line(ln):
            key = ln.split('=', 1)[0]
            print(f'sigmond: coordination.env: skipping {key}: its value '
                  f'holds a control character, quote or backslash ({ln!r})',
                  file=sys.stderr)
            continue
        safe.append(ln)
    return '\n'.join(safe).rstrip() + '\n'
