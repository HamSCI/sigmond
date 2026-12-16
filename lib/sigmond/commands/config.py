"""`smd config show`, `smd config migrate`, and `smd config identity`."""

from __future__ import annotations

import configparser
import json
import os
import re
import sys
from pathlib import Path
from typing import Optional

from ..coordination import (
    Heartbeat, Host, Station, Uploads, load_coordination, render_env,
    write_host_identity,
)
from ..paths import COORDINATION_ENV, COORDINATION_PATH
from ..site_profile import (
    SITE_PROFILE_PATH, TEMPLATE as SITE_PROFILE_TEMPLATE, load_site_profile,
)
from .. import sink_mirror, sink_state
from .. import uploader_manifest as um
from ..sysview import build_system_view
from ..ui import err, heading, info, ok, warn


# ---------------------------------------------------------------------------
# smd config show
# ---------------------------------------------------------------------------

def cmd_config_show(args) -> int:
    view = build_system_view()
    coord = view.coordination
    as_json = getattr(args, 'json', False)

    if as_json:
        payload = {
            "coordination": _coord_to_dict(coord),
            "clients": {
                name: _clientview_to_dict(cv)
                for name, cv in view.client_views.items()
            },
        }
        json.dump(payload, sys.stdout, indent=2, default=str)
        sys.stdout.write("\n")
        return 0

    # All rows go to stderr to match heading()/info() — otherwise stdout
    # (block-buffered when piped) reorders relative to the headings.
    def _row(s=''):
        print(s, file=sys.stderr)

    # ── coordination — the shared map every client reads ─────────────────────
    heading('coordination')
    info(str(coord.source_path) if coord.source_path
         else '(defaults — no coordination.toml)')
    info('cross-client settings every client reads: station identity + the '
         'radiod instance(s) clients bind to.')
    _call, _grid = coord.host.call or '', coord.host.grid or ''
    _row(f'    station   {(_call + " / " + _grid) if (_call or _grid) else "(not set)"}')
    if coord.radiods:
        for rid, r in sorted(coord.radiods.items()):
            loc = 'local' if r.is_local else f'remote {r.host}'
            sr = f'{r.samprate_hz} Hz' if r.samprate_hz else 'samprate ?'
            _row(f'    radiod    {rid}  [{loc}]  {sr}  →  {r.status_dns or "?"}')
    else:
        _row('    radiod    (none declared)')

    # ── clients — ordered foundation → no-config → needs-config ──────────────
    if not view.client_views:
        return 0
    try:
        from .. import psws
        _ps = {r: psws.read_state(r) for r in ('hf-timestd', 'mag-recorder')}
    except Exception:
        _ps = {}
    # ka9q-radio is fundamental (runs the radiod); wspr/psk auto-configure;
    # hf-timestd + mag-recorder need operator-supplied PSWS info → listed last.
    _ORDER = {'ka9q-radio': 0, 'wspr-recorder': 1, 'psk-recorder': 2,
              'hf-timestd': 3, 'mag-recorder': 4}
    names = sorted(view.client_views, key=lambda n: (_ORDER.get(n, 9), n))
    heading('clients')
    info('each binds to the radiod above; foundation first, the two that need '
         'PSWS info (same format) last.')
    W = max(len(n) for n in names)
    for name in names:
        cv = view.client_views[name]
        state = 'installed' if cv.installed else 'not installed'
        summary = _client_summary(name, cv)
        _row(f'    {name.ljust(W)}  [{state}]'
             + (f'   {summary}' if summary else ''))
        pad = ' ' * (W + 6)
        st = _ps.get(name)
        if st is not None and st.config_exists:
            # PSWS recorders: ONE consistent format for hf-timestd AND
            # mag-recorder (what the upload needs, or "ready").
            if st.configured:
                _row(f'    {pad}\033[32m✓\033[0m PSWS upload configured')
            else:
                _row(f'    {pad}\033[33m⚠\033[0m PSWS upload needs: '
                     f'{", ".join(st.issues)}')
                _row(f'    {pad}  → smd config {name} edit')
        else:
            for iss in cv.issues:
                txt = iss.split('] ', 1)[-1] if '] ' in iss[:8] else iss
                _row(f'    {pad}\033[33m⚠\033[0m {txt}')
    return 0


def _client_summary(name: str, cv) -> str:
    """One compact phrase per client for `smd config show`."""
    if not cv.installed:
        return ''
    if name == 'ka9q-radio':
        rids = sorted({iv.radiod_id for iv in cv.instances if iv.radiod_id})
        return f'runs radiod {", ".join(rids)}' if rids else 'runs the local radiod'
    if name == 'mag-recorder':
        return 'RM3100 magnetometer (no radiod)'
    ch = sum((iv.ka9q_channels or 0) for iv in cv.instances)
    return f'{ch} channels' if ch else ''


# ---------------------------------------------------------------------------
# smd config migrate
# ---------------------------------------------------------------------------

def cmd_config_migrate(args) -> int:
    heading('config migrate')
    source = getattr(args, 'from_', None)
    if not source:
        info('config migrate requires --from <path> to a legacy source config')
        return 2
    source_path = Path(source)
    dest_path   = Path(getattr(args, 'to',    None) or COORDINATION_PATH)
    write       = bool(getattr(args, 'write', False))

    info(f'source: {source_path}')
    info(f'target: {dest_path}')

    if dest_path.exists() and not getattr(args, 'force', False):
        ok(f'{dest_path} already exists — no changes')
        info('use --force to overwrite or --write to a different --to path')
        return 0

    if not source_path.exists():
        err(f'{source_path} does not exist; nothing to migrate from')
        return 1

    toml_text = build_migrated_toml(source_path)

    if not write:
        print()
        sys.stdout.write(toml_text)
        sys.stdout.write('\n')
        info('(dry run — pass --write to save)')
        return 0

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_text(toml_text)
    ok(f'wrote {dest_path}')
    return 0


def build_migrated_toml(source_path: Path) -> str:
    """Extract cross-client settings from wsprdaemon.conf and return a
    coordination.toml document.  Pure: no filesystem writes."""
    cfg = configparser.ConfigParser(
        comment_prefixes=(';', '#'),
        inline_comment_prefixes=(';', '#'),
        strict=False,
        interpolation=None,
    )
    cfg.read(source_path)

    g = cfg['general'] if cfg.has_section('general') else {}

    call = _strip(g.get('reporter_call', '')) if g else ''
    grid = _strip(g.get('reporter_grid', '')) if g else ''

    ka9q_conf_name = _strip(g.get('ka9q_conf_name', '')) if g else ''
    ka9q_web_dns   = _strip(g.get('ka9q_web_dns', '')) if g else ''

    hf = cfg['hf-timestd'] if cfg.has_section('hf-timestd') else {}
    kw = cfg['ka9q-web']   if cfg.has_section('ka9q-web')   else {}

    lines = [
        '# /etc/sigmond/coordination.toml',
        f'# Migrated from {source_path}',
        '',
        '[host]',
    ]
    lines.append(f'call = "{call}"')
    lines.append(f'grid = "{grid}"')
    lines.append('')

    if ka9q_conf_name:
        lines.append(f'[radiod."{ka9q_conf_name}"]')
        lines.append('host        = "localhost"')
        if ka9q_web_dns:
            lines.append(f'status_dns  = "{ka9q_web_dns}"')
        else:
            lines.append(f'status_dns  = "{ka9q_conf_name}-status.local"')
        lines.append('samprate_hz = 0          # fill in from radiod.conf')
        lines.append('cores       = ""         # set once radiod is built')
        lines.append('')
    else:
        lines.append('# [radiod."<name>"] entries: none detected in source.')
        lines.append('# Add one per radiod instance this host should manage.')
        lines.append('')

    lines.append('[cpu]')
    lines.append(f'reserved_cpus         = "{_strip(g.get("reserved_cpus", "")) if g else ""}"')
    lines.append('suite_cores           = ""')
    lines.append('worker_cores          = ""')
    lines.append('owns_timestd_affinity = true')
    lines.append('')

    # [[clients.wspr]]
    if ka9q_conf_name:
        lines.append('[[clients.wspr]]')
        lines.append('instance  = "default"')
        lines.append(f'radiod_id = "{ka9q_conf_name}"')
        lines.append('')

    # [[clients.hf-timestd]] — only if source had [hf-timestd] enabled
    if hf and _strip(hf.get('enabled', 'false')).lower() in ('true', 'yes', '1'):
        lines.append('[[clients.hf-timestd]]')
        lines.append('instance         = "default"')
        if ka9q_conf_name:
            lines.append(f'radiod_id        = "{ka9q_conf_name}"')
        else:
            lines.append('# radiod_id        = "..."    # fill in')
        authority = _strip(hf.get('timing_authority', 'rtp'))
        lines.append(f'timing_authority = "{authority}"')
        physics = _strip(hf.get('physics_enabled', 'false')).lower() in ('true', 'yes', '1')
        lines.append(f'physics_enabled  = {"true" if physics else "false"}')
        lines.append('')

    # [[clients.ka9q-web]]
    if kw and _strip(kw.get('enabled', 'false')).lower() in ('true', 'yes', '1'):
        base_port = _strip(kw.get('base_port', '8081')) or '8081'
        if ka9q_conf_name:
            lines.append('[[clients.ka9q-web]]')
            lines.append(f'instance  = "{ka9q_conf_name}"')
            lines.append(f'radiod_id = "{ka9q_conf_name}"')
            lines.append(f'port      = {base_port}')
            lines.append('')

    # [[clients.rac]]
    rac_channel = _strip(g.get('rac', '')) if g else ''
    if rac_channel:
        rac_server = _strip(g.get('rac_server', 'remote.wsprdaemon.org')) or 'remote.wsprdaemon.org'
        lines.append('[[clients.rac]]')
        lines.append('instance = "default"')
        lines.append('enabled  = true')
        lines.append(f'channel  = {rac_channel}')
        lines.append(f'server   = "{rac_server}"')
        lines.append('# token via /etc/sigmond/secrets.env')
        lines.append('')

    lines.append('[disk_budget]')
    lines.append('root_path    = "/var"')
    lines.append('warn_percent = 80')
    lines.append('')

    return '\n'.join(lines)


def _strip(v) -> str:
    return str(v or '').strip()


# ---------------------------------------------------------------------------
# Serialization helpers (for --json output)
# ---------------------------------------------------------------------------

def _coord_to_dict(coord) -> dict:
    return {
        "host": coord.host.__dict__,
        "radiods": {rid: r.__dict__ for rid, r in coord.radiods.items()},
        "cpu": coord.cpu.__dict__,
        "clients": [
            {"client_type": c.client_type, "instance": c.instance,
             "radiod_id": c.radiod_id, "extras": c.extras}
            for c in coord.clients
        ],
        "disk_budget": coord.disk_budget.__dict__,
        "source_path": str(coord.source_path) if coord.source_path else None,
    }


def _clientview_to_dict(cv) -> dict:
    return {
        "client_type": cv.client_type,
        "installed":   cv.installed,
        "config_path": str(cv.config_path) if cv.config_path else None,
        "instances": [
            {
                "instance":      iv.instance,
                "radiod_id":     iv.radiod_id,
                "required_cores": iv.required_cores,
                "preferred_cores": iv.preferred_cores,
                "frequencies_hz": iv.frequencies_hz,
                "ka9q_channels":  iv.ka9q_channels,
                "disk_writes":    [dw.__dict__ for dw in iv.disk_writes],
                "uses_timing_calibration":     iv.uses_timing_calibration,
                "provides_timing_calibration": iv.provides_timing_calibration,
                "radiod_samprate_hz": iv.radiod_samprate_hz,
                "radiod_status_dns":  iv.radiod_status_dns,
                "radiod_max_channels": iv.radiod_max_channels,
            }
            for iv in cv.instances
        ],
        "issues": cv.issues,
    }


# ---------------------------------------------------------------------------
# smd config identity
# ---------------------------------------------------------------------------

def cmd_config_identity(args) -> int:
    """Capture or display sigmond's operator identity (callsign + grid).

    These values live in the [host] block of coordination.toml and are
    rendered to coordination.env as STATION_CALL / STATION_GRID /
    STATION_LAT / STATION_LON (CLIENT-CONTRACT v0.5 §14.2).  Sigmond
    publishes them so client config wizards (hf-timestd,
    psk-recorder, …) can use them as defaults instead of
    re-prompting for the same fields per-client.
    """
    coord = load_coordination(COORDINATION_PATH)

    if getattr(args, 'json', False):
        json.dump({"call": coord.host.call,
                   "grid": coord.host.grid,
                   "lat":  coord.host.lat,
                   "lon":  coord.host.lon},
                  sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0

    arg_call = (getattr(args, 'call', None) or '').strip().upper() or None
    arg_grid = (getattr(args, 'grid', None) or '').strip()         or None
    arg_lat  = getattr(args, 'lat', None)
    arg_lon  = getattr(args, 'lon', None)

    interactive = (arg_call is None and arg_grid is None
                   and arg_lat is None and arg_lon is None
                   and sys.stdin.isatty())

    if interactive:
        heading('operator identity')
        info('callsign + grid live in /etc/sigmond/coordination.toml [host];')
        info('client wizards read STATION_CALL/STATION_GRID from coordination.env')
        info('and use them as defaults instead of re-prompting per-client.')
        print()
        new_call = _prompt_default('callsign',                        coord.host.call).upper()
        new_grid = _prompt_default('grid (Maidenhead 4/6 char)',      coord.host.grid)
        lat_s    = _prompt_default('latitude  (decimal, optional)',   _fmt_float(coord.host.lat))
        lon_s    = _prompt_default('longitude (decimal, optional)',   _fmt_float(coord.host.lon))
        new_lat  = float(lat_s) if lat_s.strip() else 0.0
        new_lon  = float(lon_s) if lon_s.strip() else 0.0
    else:
        new_call = arg_call if arg_call is not None else coord.host.call
        new_grid = arg_grid if arg_grid is not None else coord.host.grid
        new_lat  = float(arg_lat) if arg_lat is not None else coord.host.lat
        new_lon  = float(arg_lon) if arg_lon is not None else coord.host.lon
        if (arg_grid and arg_lat is None and arg_lon is None
                and (new_lat or new_lon)):
            # Coordinates from an earlier site would contradict the new grid.
            from ..client_identity import grid_bounds, in_grid
            try:
                grid_bounds(new_grid)
                if not in_grid(new_lat, new_lon, new_grid):
                    new_lat = new_lon = 0.0
            except ValueError:
                pass

    if not new_call:
        err('callsign cannot be empty (pass --call CALL or fill in the prompt)')
        return 1
    if new_grid and not _looks_like_grid(new_grid):
        warn(f'grid "{new_grid}" does not look like a Maidenhead locator (proceeding anyway)')

    # An operator-typed position says so; a call-only change keeps the record.
    typed_pos = (new_lat != coord.host.lat or new_lon != coord.host.lon
                 or arg_lat is not None or arg_lon is not None)
    new_source = 'operator' if typed_pos and (new_lat or new_lon) \
        else coord.host.location_source
    # The one location rule (client_identity.resolve_location): the GPSDO
    # first, else the typed grid.  A grid that contradicts the GPSDO gets a
    # warning and the GPSDO's grid.
    from ..client_identity import live_gpsdo_fix, resolve_location
    loc = resolve_location(new_grid, new_lat, new_lon, new_source,
                           live=live_gpsdo_fix(GPSDO_DIR))
    if loc.warning:
        warn(loc.warning)
    if loc.grid:
        new_grid = loc.grid
        new_lat, new_lon = (loc.lat or 0.0), (loc.lon or 0.0)
        if loc.lat is None and new_source == 'gpsdo':
            new_source = ''
        elif loc.source:
            new_source = loc.source
    coord.host = Host(call=new_call, grid=new_grid, lat=new_lat, lon=new_lon,
                      location_source=new_source)

    # coordination.toml and site-profile.toml change together, under the
    # lifecycle lock: reconcile and `smd config render` read the profile
    # first, so a profile left behind would push the OLD identity back.
    try:
        with _identity_lock():
            _patch_host_block(COORDINATION_PATH, coord.host)
            ok(f'updated {COORDINATION_PATH}')
            if SITE_PROFILE_PATH.exists():
                from ..site_profile import DROP, set_station_keys
                text = SITE_PROFILE_PATH.read_text()
                new_text = set_station_keys(
                    text, callsign=new_call, grid_square=new_grid or DROP,
                    latitude=new_lat if (new_lat or new_lon) else DROP,
                    longitude=new_lon if (new_lat or new_lon) else DROP,
                    location_source=new_source or DROP)
                if new_text != text:
                    _write_site_profile(new_text)
                    ok(f'updated {SITE_PROFILE_PATH} [station]')
    except PermissionError as e:
        err(f'permission denied writing ({e}); re-run smd as root')
        return 1

    try:
        env_text = render_env(coord)
        COORDINATION_ENV.parent.mkdir(parents=True, exist_ok=True)
        COORDINATION_ENV.write_text(env_text)
    except PermissionError:
        warn(f'wrote coordination.toml but could not refresh {COORDINATION_ENV} '
             '(permission denied) — re-run as root to publish env vars')
        return 0
    ok(f'rendered {COORDINATION_ENV}')

    print()
    info(f'operator: {coord.host.call} / {coord.host.grid}')
    # Each client's own copy of the call, grid and position follows.
    from . import reconcile
    reconcile.reconcile_after_change(restart=False, why='config identity')
    info('clients pick up the new values on next service start or reload.')
    return 0


#: gpsdo-monitor's live state; re-rooted by tests.
GPSDO_DIR = Path('/run/gpsdo')


def _identity_lock():
    """The lifecycle lock around the identity writes.  The writes need root;
    a run without it (tests, or a refusal to come) takes no lock."""
    import contextlib
    if os.geteuid() != 0:
        return contextlib.nullcontext()
    from ..lifecycle import lifecycle_lock
    return lifecycle_lock('config identity')


def _prompt_default(label: str, default: str) -> str:
    s = input(f'  {label} [{default}]: ').strip()
    return s if s else default


def _fmt_float(v: float) -> str:
    return '' if not v else f'{v:g}'


def _looks_like_grid(s: str) -> bool:
    """Crude Maidenhead 4/6/8-char locator check."""
    s = s.upper().strip()
    if len(s) not in (4, 6, 8):
        return False
    return (s[0:2].isalpha() and s[2:4].isdigit()
            and (len(s) == 4 or s[4:6].isalpha())
            and (len(s) <= 6 or s[6:8].isdigit()))


# ---------------------------------------------------------------------------
# smd config location --from-gps
# ---------------------------------------------------------------------------

def _gpsdo_location() -> Optional[dict]:
    """The GPSDO's published health from /run/gpsdo as
    {fix, grid, lat, lon, altitude_m}, or None when no device state exists
    (gpsdo-monitor not running / no GPSDO)."""
    import glob
    for f in sorted(glob.glob('/run/gpsdo/*.json')):
        if f.endswith('index.json'):
            continue
        try:
            with open(f) as fh:
                h = json.load(fh).get('health', {})
        except (OSError, ValueError):
            continue
        return {'fix': h.get('gps_fix'), 'grid': h.get('grid'),
                'lat': h.get('latitude'), 'lon': h.get('longitude'),
                'altitude_m': h.get('altitude_m')}
    return None


def _restart_location_consumers() -> int:
    """Restart the services that consume the station location so a freshly
    seeded GPS grid takes effect immediately: the reporting recorders
    (wspr/psk/meteor → wsprnet/PSKReporter), hf-timestd, and mag-recorder.
    Only currently-active units are touched."""
    import subprocess
    patterns = ['wspr-recorder@*', 'psk-recorder@*', 'meteor-scatter@*',
                'hf-timestd.service', 'mag-recorder.service']
    units: list[str] = []
    for pat in patterns:
        try:
            out = subprocess.run(
                ['systemctl', 'list-units', '--state=active', '--plain',
                 '--no-legend', pat],
                capture_output=True, text=True, check=False).stdout
        except OSError:
            out = ''
        units += [ln.split()[0] for ln in out.splitlines() if ln.strip()]
    if not units:
        warn('no active location-consuming units found to restart.')
        return 0
    from ..instance import display_unit_name
    info('restarting: ' + ' '.join(display_unit_name(u) for u in units))
    rc = subprocess.run(['systemctl', 'restart', *units], check=False).returncode
    if rc == 0:
        ok('restarted; clients now report the GPS-derived grid.')
    else:
        err('some units failed to restart — check `smd status`.')
    return rc


def cmd_config_location(args) -> int:
    """Derive the station location from the GPSDO's live GPS fix and seed it
    into coordination [host].

    The GPS is the station location, so this replaces hand-entered grid/lat/lon
    with the receiver's own disciplining fix.  grid flows to STATION_GRID and
    thence every reporting client (wspr/psk → wsprnet/PSKReporter, hf-timestd);
    lat/lon go to any client that reads them.  mag-recorder additionally reads
    lat/lon/elevation from /run/gpsdo directly, so its position tracks the same
    source without needing coordination.
    """
    loc = _gpsdo_location()
    if loc is None:
        err('no GPSDO position in /run/gpsdo — is gpsdo-monitor running with a '
            'GPSDO attached?')
        return 1
    fix, grid = loc['fix'], loc['grid']
    lat, lon, alt = loc['lat'], loc['lon'], loc['altitude_m']
    if fix not in ('2D', '3D') or lat is None or lon is None or not grid:
        err(f'GPSDO has no usable fix (gps_fix={fix or "none"}) — connect the '
            'GPS antenna and wait for lock, then re-run.')
        return 1

    old = load_coordination(COORDINATION_PATH).host
    heading('station location from GPS')
    info(f'GPSDO fix: {fix}   grid {grid}   lat {lat:.6f}   lon {lon:.6f}'
         + (f'   alt {alt:.1f} m' if alt is not None else ''))
    info(f'current [host]:   grid {old.grid or "—"}   '
         f'lat {old.lat or 0.0:.6f}   lon {old.lon or 0.0:.6f}')
    if getattr(args, 'dry_run', False):
        info('--dry-run: nothing written.')
        return 0

    try:
        changed = write_host_identity(grid=grid, lat=lat, lon=lon,
                                      location_source='gpsdo',
                                      path=COORDINATION_PATH)
    except PermissionError:
        err(f'permission denied writing {COORDINATION_PATH}; re-run smd as root')
        return 1
    if changed:
        ok(f'seeded coordination [host]: grid={grid} lat={lat:.6f} lon={lon:.6f}')
    else:
        info('coordination [host] already matched the GPS — no change.')

    # GPSDO location where one exists: the profile's [station] follows the
    # fix too, or the next `smd config render` writes its typed grid back
    # over the GPS location in coordination.toml.
    if SITE_PROFILE_PATH.exists():
        from ..site_profile import set_station_location
        try:
            new_text = set_station_location(SITE_PROFILE_PATH.read_text(),
                                            lat=lat, lon=lon, elevation_m=alt,
                                            location_source='gpsdo')
            if new_text is not None and new_text != SITE_PROFILE_PATH.read_text():
                _write_site_profile(new_text)
                ok(f'{SITE_PROFILE_PATH.name} [station]: latitude={lat:.6f} '
                   f'longitude={lon:.6f} (grid_square dropped; the GPS fix '
                   f'is the location)')
        except PermissionError:
            err(f'permission denied writing {SITE_PROFILE_PATH}; re-run smd '
                'as root, or the next render restores the old location')
            return 1

    try:
        COORDINATION_ENV.parent.mkdir(parents=True, exist_ok=True)
        COORDINATION_ENV.write_text(render_env(load_coordination(COORDINATION_PATH)))
        ok(f'rendered {COORDINATION_ENV}')
    except PermissionError:
        warn(f'wrote coordination.toml but could not refresh {COORDINATION_ENV} '
             '(permission denied) — re-run as root')
        return 0

    print()
    # Each client's own copy of the grid and position follows the fix; with
    # --restart the clients whose files changed restart too.
    from . import reconcile
    reconcile.reconcile_after_change(restart=bool(getattr(args, 'restart', False)),
                                     why='config location')
    if getattr(args, 'restart', False):
        return _restart_location_consumers()
    info('clients pick up the GPS grid on next service restart. To apply now:')
    info('  smd config location --from-gps --restart')
    info('mag-recorder already tracks lat/lon/elevation from /run/gpsdo live.')
    return 0


# ---------------------------------------------------------------------------
# smd config refresh
# ---------------------------------------------------------------------------

def cmd_config_refresh(args) -> int:
    """Re-render /etc/sigmond/coordination.env from coordination.toml.

    `smd config identity` and `smd config init radiod` both keep the env
    file in sync as they write coordination.toml.  This verb is for the
    other case: the operator hand-edited coordination.toml and wants the
    env file to reflect it without re-running a wizard.

    With --dry-run, prints the rendered content to stdout instead of
    writing — useful for diff-ing against the live file.
    """
    coord = load_coordination(COORDINATION_PATH)
    if coord.source_path is None:
        warn(f'{COORDINATION_PATH} does not exist — nothing to render')
        info('  start with: smd config identity   (and: smd config init radiod)')
        return 1

    env_text = render_env(coord)

    if getattr(args, 'dry_run', False):
        print(env_text, end='' if env_text.endswith('\n') else '\n')
        return 0

    try:
        COORDINATION_ENV.parent.mkdir(parents=True, exist_ok=True)
        COORDINATION_ENV.write_text(env_text)
    except PermissionError:
        err(f'permission denied writing {COORDINATION_ENV}; re-run smd as root')
        return 1
    except OSError as exc:
        err(f'failed to write {COORDINATION_ENV}: {exc}')
        return 1

    ok(f'rendered {COORDINATION_ENV}')
    n_lines = sum(1 for line in env_text.splitlines()
                  if line and not line.startswith('#'))
    info(f'  {n_lines} env var(s) emitted from {COORDINATION_PATH}')
    return 0


def _patch_host_block(path: Path, host: Host) -> None:
    """Rewrite the [host] block of coordination.toml in place.

    Other sections are preserved verbatim; only the [host] body is
    replaced (or a [host] block prepended if absent).  Comments inside
    the [host] block are not preserved — the body is rebuilt from the
    Host dataclass fields.
    """
    new_block = ['[host]', f'call = "{host.call}"', f'grid = "{host.grid}"']
    if host.lat:
        new_block.append(f'lat  = {host.lat}')
    if host.lon:
        new_block.append(f'lon  = {host.lon}')
    if host.location_source:
        new_block.append(f'location_source = "{host.location_source}"')
    new_block.append('')

    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        header = ['# /etc/sigmond/coordination.toml',
                  '# Authored by `smd config identity`.', '']
        path.write_text('\n'.join(header + new_block) + '\n')
        return

    lines = path.read_text().splitlines()
    out: list[str] = []
    in_host = False
    found = False
    for line in lines:
        stripped = line.strip()
        if stripped == '[host]':
            in_host = True
            found = True
            out.extend(new_block)
            continue
        if in_host:
            if stripped.startswith('['):
                in_host = False
                out.append(line)
            # else: drop — the old [host] body is replaced above
            continue
        out.append(line)

    if not found:
        # Insert [host] after any leading comments / blank lines.
        i = 0
        while i < len(lines) and (not lines[i].strip() or lines[i].lstrip().startswith('#')):
            i += 1
        out = lines[:i] + new_block + lines[i:]

    path.write_text('\n'.join(out).rstrip() + '\n')


# ---------------------------------------------------------------------------
# smd config render  (site-profile.toml -> coordination.toml/.env)
# ---------------------------------------------------------------------------

CLIENTS_ROOT = Path('/etc/sigmond/clients')


def _adopt_instances(root: Path):
    """Map existing instances to receivers.

    Returns ``(receivers, left_out)``.  One receiver per reporter ID; its
    clients are those with an instance for that reporter whose sources file
    holds exactly one ``radiod:`` key.  A reporter whose instances name two
    radiods or one of whose sources files is unreadable, an instance whose
    file is empty or holds another kind of key, and an instance of a client
    that is not reporter-keyed go to ``left_out`` as ``(label, reason)``;
    nothing is guessed.
    """
    from ..bringup import _REPORTER_KEYED
    from ..instance import display_reporter_id
    from ..receivers import Receiver
    from ..sources import ClientSources

    by_rid: dict = {}        # display id -> {client: radiod}
    left_out: list = []
    bad: set = set()         # reporters with an unreadable sources file
    for f in sorted(Path(root).glob('*@*.sources.toml')):
        client, _, rest = f.name[:-len('.sources.toml')].partition('@')
        # The file carries the instance key (AC0G-B4); the id is in the
        # instance's config ([instance] reporter_id = "AC0G/B4").
        from ..instance import identity_for_key
        rid = display_reporter_id(identity_for_key(client, rest))
        label = f'{client}@{rid}'
        if client not in _REPORTER_KEYED:
            left_out.append((label, f'{client} takes no per-reporter '
                             f'receiver'))
            continue
        try:
            keys = ClientSources.load(f'{client}@{rest}', Path(root)).selected
        except (OSError, ValueError) as e:
            left_out.append((label, f'sources file unreadable ({e})'))
            bad.add(rid)
            continue
        if not keys:
            left_out.append((label, 'its sources file selects nothing'))
            continue
        if len(keys) != 1 or keys[0].type != 'radiod':
            left_out.append((label, 'its sources file holds '
                             + ', '.join(str(k) for k in keys)
                             + ', not one radiod'))
            continue
        by_rid.setdefault(rid, {})[client] = keys[0].identifier

    receivers = []
    for rid in sorted(bad):
        left_out.append((rid, 'one of its sources files is unreadable; '
                         'nothing adopted for it'))
    for rid in sorted(by_rid):
        if rid in bad:
            continue
        names = by_rid[rid]
        radiods = {v.lower(): v for v in names.values()}
        if len(radiods) > 1:
            left_out.append((rid, 'its instances name two radiods: '
                             + ', '.join(sorted(radiods.values()))))
            continue
        receivers.append(Receiver(reporter_id=rid,
                                  radiod=next(iter(names.values())),
                                  clients=tuple(sorted(names))))
    return receivers, left_out


def _render_init(args) -> int:
    from ..bringup import _REPORTER_KEYED
    from ..receivers import (ReceiverError, load_receivers,
                             validate_receivers, write_receivers)
    dry = getattr(args, 'dry_run', False)
    exists = SITE_PROFILE_PATH.exists()
    if exists:
        try:
            declared = load_receivers(SITE_PROFILE_PATH)
        except ReceiverError as e:
            err(f'{SITE_PROFILE_PATH}: {e}')
            return 1
        if declared:
            n = len(declared)
            info(f'{SITE_PROFILE_PATH} already declares {n} '
                 f'receiver{"" if n == 1 else "s"} — left unchanged')
            return 0

    receivers, left_out = _adopt_instances(CLIENTS_ROOT)
    for label, why in left_out:
        warn(f'left out: {label} — {why}')
    if receivers:
        problems = validate_receivers(receivers,
                                      profile_clients=_REPORTER_KEYED)
        if problems:
            for p in problems:
                err(p)
            err('nothing written. Write the [[receiver]] blocks by hand in '
                f'{SITE_PROFILE_PATH} (a second receiver on one radiod '
                'names same_antenna_as), then run: smd admin receiver apply')
            return 1
        for r in receivers:
            info(f'receiver {r.reporter_id} on {r.radiod}: '
                 + ', '.join(r.clients))

    if dry:
        if not exists:
            info(f'--dry-run: would write {SITE_PROFILE_PATH} from the template')
        if receivers:
            info(f'--dry-run: would write {len(receivers)} receiver(s) to '
                 f'{SITE_PROFILE_PATH}')
        info('--dry-run: nothing written.')
        return 0

    if exists and not receivers:
        info(f'{SITE_PROFILE_PATH} already exists — left unchanged')
        return 0
    try:
        if not exists:
            SITE_PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
            SITE_PROFILE_PATH.write_text(SITE_PROFILE_TEMPLATE)
        if receivers:
            write_receivers(SITE_PROFILE_PATH, receivers)
    except PermissionError:
        err(f'permission denied writing {SITE_PROFILE_PATH}; re-run smd as root')
        return 1
    if receivers:
        ok(f'wrote {len(receivers)} receiver(s) to {SITE_PROFILE_PATH} — '
           f'next: smd admin receiver list')
    else:
        ok(f'wrote {SITE_PROFILE_PATH} — edit it, then run: smd config render')
    return 0


def _merge_checks(receivers: list, profile_grid: str) -> list:
    """The receivers' merge_into problems (render errors), after warning
    about each merged instance whose env does not deliver via the server.

    ⛔ Errors: two merge targets on one host, merged beside unmerged, and
    merge_into beside a station-side WD_MERGE_REPORTERS (spec §7c: a
    station merges in one place, never both).  The site grid is the
    profile's, else coordination.toml's (a receiver-only profile)."""
    if not any(r.merge_into.strip() or r.merge_grid.strip()
               for r in receivers):
        return []
    from ..topology import load_topology
    grid = profile_grid or load_coordination(COORDINATION_PATH).host.grid
    problems = um.merge_problems(receivers, grid)
    if problems:
        return problems
    topology = load_topology()
    problems = um.two_merges_problems(receivers, topology)
    for m in um.delivery_mismatches(receivers, topology):
        warn(m)
    target = None if problems else um.merge_target(receivers, grid)
    if target is not None:
        call, mgrid = target
        info(f'merge: receivers report as {call}/{mgrid}, merged on the WD '
             f'servers; the uploader manifest carries it from its next '
             f'render (smd apply, or smd admin uploader manifest --write)')
    return problems


def profile_problems(profile, has_station: bool) -> list:
    """The identity problems that make `smd config render` refuse a profile.
    `smd config psws` runs the same check on a profile before creating it."""
    def _get(name, default=''):
        # bring-up hands in whatever profile object it holds; read leniently.
        return getattr(profile, name, default)
    problems = []
    if has_station and not _get('call'):
        problems.append('station.callsign is empty')
    if has_station and not _get('grid') and not (_get('lat', 0.0)
                                                 or _get('lon', 0.0)):
        problems.append('need station.grid_square or latitude/longitude')
    if _get('psws_enabled', False) and not _get('psws_station_id'):
        problems.append('psws.enabled but station_id missing')
    return problems


def cmd_config_render(args) -> int:
    """Render coordination.toml/.env from /etc/sigmond/site-profile.toml.

    site-profile.toml is the single non-secret per-site source of truth. This
    maps [station] -> coordination [host] (call/grid/lat/lon) and PSWS/reporter
    identity -> a coordination [station] block, then re-renders coordination.env
    that all clients consume. Secrets are out of scope (see `smd admin secrets`).
    """
    if getattr(args, 'init', False):
        return _render_init(args)

    profile = load_site_profile(SITE_PROFILE_PATH)
    if profile is None:
        if getattr(args, 'if_present', False):
            # Bring-up plans include an unconditional render step; a host
            # without a site profile (legacy prompt-driven identity) is a
            # quiet no-op, not an error.
            info(f'{SITE_PROFILE_PATH} not present — skipping render')
            return 0
        err(f'{SITE_PROFILE_PATH} not found')
        info('  scaffold one with:  smd config render --init')
        return 1

    # A profile that holds only [[receiver]] entries (written by `receiver
    # apply` or `sources bind` on a host with no site profile yet) has no
    # identity to publish.  Leave coordination.toml's identity as it is.
    import tomllib
    try:
        with open(SITE_PROFILE_PATH, 'rb') as fh:
            has_station = 'station' in tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError):
        has_station = True
    if not has_station:
        info(f'{SITE_PROFILE_PATH.name} has no [station] table; identity '
             f'left as coordination.toml has it')

    from ..bringup import _REPORTER_KEYED
    from ..receivers import ReceiverError, load_receivers, validate_receivers
    receivers: list = []
    try:
        receivers = load_receivers(SITE_PROFILE_PATH)
        rx_problems = validate_receivers(receivers,
                                         profile_clients=_REPORTER_KEYED)
    except ReceiverError as e:
        rx_problems = [str(e)]
    if not rx_problems:
        rx_problems = _merge_checks(receivers, profile.grid)
    if rx_problems:
        for p in rx_problems:
            err(p)
        return 1

    problems = profile_problems(profile, has_station)
    if problems:
        for p in problems:
            err(p)
        return 1

    station = Station(
        psws_id=profile.psws_station_id if profile.psws_enabled else '',
        instrument_id=(profile.instrument_for('hf-timestd')
                       if profile.psws_enabled else ''),
        reporter_id=profile.effective_reporter_id,
        wsprnet_call=profile.effective_wsprnet_call,
        pskreporter_call=profile.effective_pskreporter_call,
        wsprnet_proxy=False,
        uploader_call=profile.uploader_call,
        designator=profile.designator,
    )
    if profile.wsprnet_proxy:
        warn('site-profile.toml [reporters] wsprnet_proxy is retired and '
             'ignored: every station\'s WSPR spots reach wsprnet.org through '
             'wsprdaemon.org.  Delete the key.')

    # [heartbeat] (sigmond#task-8) — copied through field-for-field ONLY
    # when site-profile.toml actually declares the block (heartbeat_declared);
    # an untouched profile must never seed coordination.toml with a block
    # nobody asked for. Keys are FIXED (shared with the manifest-rendering
    # consumer of host/port/sftp_user/remote_path); station defaults to the
    # same reporter identity coordination [station] already uses.
    heartbeat = None
    if profile.heartbeat_declared:
        heartbeat = Heartbeat(
            enabled=profile.heartbeat_enabled,
            station=profile.effective_heartbeat_station,
            host=profile.heartbeat_host,
            port=profile.heartbeat_port,
            sftp_user=profile.heartbeat_sftp_user,
            remote_path=profile.heartbeat_remote_path,
            interval_sec=profile.heartbeat_interval_sec,
        )

    # [uploads] (sigmond#53) — same discipline as [heartbeat]: copied
    # through only when site-profile.toml declares the block.
    uploads = None
    if profile.uploads_declared:
        uploads = Uploads(enabled=profile.uploads_enabled,
                          reason=profile.uploads_reason,
                          mode=profile.uploads_mode)

    if getattr(args, 'dry_run', False):
        coord = load_coordination(COORDINATION_PATH)
        if has_station:
            coord.host = Host(call=profile.call, grid=profile.grid,
                              lat=profile.lat, lon=profile.lon)
            coord.station = station
        if heartbeat is not None:
            coord.heartbeat = heartbeat
        if uploads is not None:
            coord.uploads = uploads
        heading('config render (dry-run)')
        info(f'source: {SITE_PROFILE_PATH}')
        print(render_env(coord), end='')
        if heartbeat is not None:
            info(f'[heartbeat] would be written: enabled={heartbeat.enabled} '
                 f'station={heartbeat.station!r}')
        if uploads is not None:
            info(f'[uploads] would be written: enabled={uploads.enabled} '
                 f'reason={uploads.reason!r}')
        return 0

    try:
        if has_station:
            write_host_identity(call=profile.call, grid=profile.grid,
                                lat=profile.lat, lon=profile.lon,
                                location_source=profile.location_source,
                                path=COORDINATION_PATH)
            _patch_station_block(COORDINATION_PATH, station)
        if heartbeat is not None:
            _patch_heartbeat_block(COORDINATION_PATH, heartbeat)
        if uploads is not None:
            _patch_uploads_block(COORDINATION_PATH, uploads)
    except PermissionError:
        err(f'permission denied writing {COORDINATION_PATH}; re-run smd as root')
        return 1
    blocks = (('[host] + [station]' if has_station else 'no identity')
              + (' + [heartbeat]' if heartbeat is not None else '')
              + (' + [uploads]' if uploads is not None else ''))
    ok(f'updated {COORDINATION_PATH} ({blocks}) from {SITE_PROFILE_PATH.name}')

    coord = load_coordination(COORDINATION_PATH)
    try:
        COORDINATION_ENV.parent.mkdir(parents=True, exist_ok=True)
        COORDINATION_ENV.write_text(render_env(coord))
    except PermissionError:
        warn(f'wrote coordination.toml but could not refresh {COORDINATION_ENV} '
             '(permission denied) — re-run as root')
        return 0
    ok(f'rendered {COORDINATION_ENV}')

    if profile.psws_enabled:
        _push_psws_identity(profile)
        _report_station_key(profile)

    print()
    loc = profile.grid or f'{profile.lat},{profile.lon}'
    info(f'operator: {profile.call} / {loc}')
    if profile.psws_enabled:
        info(f'PSWS: station {profile.psws_station_id}'
             + ''.join(f' / {rec}={profile.instrument_for(rec)}'
                       for rec in ('hf-timestd', 'mag-recorder')
                       if profile.instrument_for(rec)))
    info('clients pick up the new values on next service start or reload.')
    return 0


def _write_site_profile(text: str, chown=os.chown) -> None:
    """Replace site-profile.toml with ``text`` atomically.  A new file gets
    0644; an existing one keeps its mode, owner and group (as
    profile-install does).  The temp file has a unique name beside the
    profile, so two writers never share one, and goes away on any failure."""
    import tempfile
    live = SITE_PROFILE_PATH.exists()
    old_st = SITE_PROFILE_PATH.stat() if live else None
    SITE_PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=SITE_PROFILE_PATH.name + '.',
                                suffix='.tmp', dir=SITE_PROFILE_PATH.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, 'w') as fh:
            fh.write(text)
        if old_st is not None:
            os.chmod(tmp, old_st.st_mode & 0o7777)
            if (old_st.st_uid, old_st.st_gid) != (os.geteuid(), os.getegid()):
                chown(tmp, old_st.st_uid, old_st.st_gid)
        else:
            os.chmod(tmp, 0o644)
        os.replace(tmp, SITE_PROFILE_PATH)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def cmd_config_psws(args) -> int:
    """`smd config psws`: set the site's PSWS identity, then render it.

    The primary case (Michael, 2026-11-09): ONE portal station id carrying
    one instrument per product --

        smd config psws --station S000418 \\
            --instrument hf-timestd=367 --instrument mag-recorder=401

    writes [psws] in site-profile.toml (creating the profile, seeded from
    coordination.toml, when the host has none -- a bare-metal bring-up never
    wrote one) and runs `smd config render`, which carries the ids into each
    recorder's own config.  ``--instrument-station mag-recorder=S000082``
    keeps an instrument enrolled under a station of its own.  `smd bringup
    --psws-station-id/--psws-instrument` runs this same verb."""
    import tomllib
    from ..site_profile import (normalize_psws_station_id,
                                parse_psws_assignments, set_psws_identity)
    try:
        station = (normalize_psws_station_id(args.station)
                   if getattr(args, 'station', None) else '')
        instruments = parse_psws_assignments(
            getattr(args, 'instrument', None) or [], kind='instrument')
        stations = parse_psws_assignments(
            getattr(args, 'instrument_station', None) or [], kind='station')
    except ValueError as exc:
        err(f'config psws: {exc}; nothing written')
        return 1
    if not (station or instruments or stations):
        err('config psws: name --station and/or --instrument RECORDER=ID')
        return 1

    exists = SITE_PROFILE_PATH.exists()
    try:
        old_text = SITE_PROFILE_PATH.read_text() if exists else None
    except OSError as exc:
        err(f'cannot read {SITE_PROFILE_PATH}: {exc}')
        return 1
    seed = None
    if old_text is None:
        coord = load_coordination(COORDINATION_PATH)
        seed = {'call': coord.host.call, 'grid': coord.host.grid,
                'lat': coord.host.lat, 'lon': coord.host.lon,
                'reporter_id': getattr(coord.station, 'reporter_id', '')}
    try:
        text = set_psws_identity(old_text, station_id=station,
                                 instruments=instruments, stations=stations,
                                 seed=seed)
        data = tomllib.loads(text)
    except (ValueError, tomllib.TOMLDecodeError) as exc:
        err(f'config psws: {exc}; {SITE_PROFILE_PATH} unchanged')
        return 1
    if old_text is None:
        # A new profile must be one render accepts, or the host ends up
        # with a file that blocks every later render.  Check it before it
        # exists; leave nothing behind when it fails.
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            probe = Path(td) / 'site-profile.toml'
            probe.write_text(text)
            problems = profile_problems(load_site_profile(probe),
                                        'station' in data)
        if problems:
            for p in problems:
                err(f'config psws: a new {SITE_PROFILE_PATH.name} seeded from '
                    f'{COORDINATION_PATH} would fail render: {p}')
            info('  set the station location first, e.g.  smd config identity '
                 '--grid EM38ww  (or smd config location --from-gps); '
                 'nothing written')
            return 1

    if getattr(args, 'dry_run', False):
        heading('config psws (dry-run)')
        info(f'would {"update" if exists else "create"} {SITE_PROFILE_PATH}:')
        print(text, end='')
        return 0

    try:
        _write_site_profile(text)
    except PermissionError:
        err(f'permission denied writing {SITE_PROFILE_PATH}; re-run smd as root')
        return 1
    prof = load_site_profile(SITE_PROFILE_PATH)
    ok(f'{"updated" if exists else "created"} {SITE_PROFILE_PATH}: PSWS '
       f'station {prof.psws_station_id}'
       + ''.join(f' / {rec}={prof.instrument_for(rec)}'
                 + (f' (station {prof.station_for(rec)})'
                    if prof.station_for(rec) != prof.psws_station_id else '')
                 for rec in ('hf-timestd', 'mag-recorder')
                 if prof.instrument_for(rec)))
    if getattr(args, 'no_render', False):
        info('not rendered (--no-render); run: smd config render')
        return 0
    import types
    return cmd_config_render(types.SimpleNamespace(
        init=False, if_present=False, dry_run=False))


def cmd_config_reporters(args) -> int:
    """`smd config reporters --uploader-call NAME`.

    Sets the machine's upload name ([reporters] uploader_call: the operator's
    choice, e.g. KFS-MAIN for a host decoding four radiods) in
    site-profile.toml, then renders.  `--uploader-call ""` clears the name
    so it is derived again.  `--wsprnet-proxy` retired on 2026-11-13: it
    writes nothing and says so."""
    import tomllib
    from ..site_profile import set_reporters_keys
    keys = {}
    if getattr(args, 'uploader_call', None) is not None:
        name = args.uploader_call.strip().upper()
        if name and not re.fullmatch(r'[A-Z0-9][A-Z0-9/=_-]{0,31}', name):
            err(f'config reporters: {name!r} is not a usable upload name '
                f'(letters, digits, / = _ -); nothing written')
            return 1
        keys['uploader_call'] = name or None
    if getattr(args, 'wsprnet_proxy', None) is not None:
        warn("--wsprnet-proxy is retired and writes nothing: every station's "
             "WSPR spots reach wsprnet.org through wsprdaemon.org")
        if not keys:
            return 0
    if not keys:
        err('config reporters: name --uploader-call')
        return 1
    if not SITE_PROFILE_PATH.exists():
        err(f'config reporters: no {SITE_PROFILE_PATH}; create one first '
            f'(smd config identity, or bring-up)')
        return 1
    old_text = SITE_PROFILE_PATH.read_text()
    text = set_reporters_keys(old_text, **keys)
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        err(f'config reporters: {exc}; {SITE_PROFILE_PATH} unchanged')
        return 1
    if getattr(args, 'dry_run', False):
        heading('config reporters (dry-run)')
        print(text, end='')
        return 0
    if text == old_text:
        ok(f'{SITE_PROFILE_PATH}: already set')
    else:
        try:
            _write_site_profile(text)
        except PermissionError:
            err(f'permission denied writing {SITE_PROFILE_PATH}; re-run smd as root')
            return 1
        prof = load_site_profile(SITE_PROFILE_PATH)
        ok(f'updated {SITE_PROFILE_PATH}: uploader_call='
           f'{prof.uploader_call or "(derived)"}')
    if getattr(args, 'no_render', False):
        info('not rendered (--no-render); run: smd config render')
        return 0
    import types
    return cmd_config_render(types.SimpleNamespace(
        init=False, if_present=False, dry_run=False))


def cmd_config_station(args) -> int:
    """`smd config station [--designator NAME] [--participate on|off]`.

    The designator names this sigmond install (AC0G-B1): the station's own
    report travels under it.  It goes to site-profile.toml [station] (when
    the profile has that table, so a render keeps it) and straight to
    coordination.toml [station].  `--designator ""` clears it, so it is
    derived again.  --participate sets coordination [fleet] participate:
    off keeps the station's report on the station."""
    import tomllib
    from ..coordination import (DESIGNATOR_RE, _set_table_keys,
                                write_station_keys)
    designator = getattr(args, 'designator', None)
    participate = getattr(args, 'participate', None)
    if designator is None and participate is None:
        err('config station: name --designator and/or --participate')
        return 1
    if designator is not None:
        designator = designator.strip().upper()
        if designator and not DESIGNATOR_RE.fullmatch(designator):
            err(f'config station: {designator!r} is not a usable designator '
                f'(letters, digits and -, at most 32; no _, / or =); '
                f'nothing written')
            return 1
    part = None if participate is None else (participate == 'on')

    prof_old = prof_new = None
    if designator is not None and SITE_PROFILE_PATH.exists():
        prof_old = SITE_PROFILE_PATH.read_text()
        try:
            has_station = 'station' in tomllib.loads(prof_old)
        except tomllib.TOMLDecodeError as exc:
            err(f'config station: {SITE_PROFILE_PATH}: {exc}; nothing written')
            return 1
        if has_station:
            prof_new = _set_table_keys(prof_old, 'station',
                                       {'designator': designator or None})
    if getattr(args, 'dry_run', False):
        heading('config station (dry-run)')
        if designator is not None:
            info(f'[station] designator = {designator or "(derived)"}')
        if part is not None:
            info(f'[fleet] participate = {str(part).lower()}')
        return 0
    try:
        if prof_new is not None and prof_new != prof_old:
            _write_site_profile(prof_new)
        changed = write_station_keys(COORDINATION_PATH, designator=designator,
                                     participate=part)
    except PermissionError:
        err('permission denied writing the station config; re-run smd as root')
        return 1
    coord = load_coordination(COORDINATION_PATH)
    from ..coordination import station_designator
    if changed:
        ok(f'updated {COORDINATION_PATH}: designator={station_designator(coord)}'
           f'{"" if coord.station.designator else " (derived)"}, '
           f'participate={str(coord.fleet.participate).lower()}')
    else:
        ok(f'{COORDINATION_PATH}: already set')
    return 0


def plan_psws_updates(profile, recorder: str, state) -> list:
    """(section, key, value) writes that bring one PSWS recorder's own
    config file in line with the site profile.

    The uploader manifest resolves ``{station_id}``/``{instrument_id}``
    from each recorder's config (psws.read_state), so the profile must
    be pushed THROUGH to those files — coordination [station] alone
    only feeds wizard defaults. Empty desired values never clobber a
    configured one (a hand-configured host keeps its ids when the
    profile leaves them blank)."""
    from .. import psws
    spec = psws.RECORDERS[recorder]
    updates = []
    want_station = profile.station_for(recorder)
    want_instrument = profile.instrument_for(recorder)
    if want_station and state.station != want_station:
        updates.append(('.'.join(spec['station'][:-1]),
                        spec['station'][-1], want_station))
    if want_instrument and state.instrument != want_instrument:
        updates.append(('.'.join(spec['instrument'][:-1]),
                        spec['instrument'][-1], want_instrument))
    return updates


def _push_psws_identity(profile) -> None:
    """Push PSWS station/instrument ids into each installed recorder."""
    from .. import psws
    for recorder in psws.RECORDERS:
        try:
            state = psws.read_state(recorder)
        except Exception as exc:                          # noqa: BLE001
            warn(f'psws: could not read {recorder} state: {exc}')
            continue
        if not state.config_exists:
            info(f'psws: {recorder} config not present yet — skipped '
                 '(re-run `smd config render` after its config init)')
            continue
        updates = plan_psws_updates(profile, recorder, state)
        if not updates:
            info(f'psws: {recorder} already current')
            continue
        try:
            psws._set_fields(recorder, updates)
        except Exception as exc:                          # noqa: BLE001
            warn(f'psws: could not write {recorder} config: {exc}')
            continue
        ok('psws: ' + recorder + ' ← '
           + ', '.join(f'{key}={val}' for _, key, val in updates))


def _report_station_key(profile) -> None:
    """Ensure the station SSH key exists and remind the operator to
    register its pubkey on the PSWS portal.

    One host key serves every SFTP destination (single-host uploader
    model); hs-uploader also self-generates it on first ship, but
    generating it HERE gives the operator the pubkey to register
    BEFORE the first upload attempt.  Also arms the login-banner hook
    so an SSH session keeps nagging until `smd psws verify` passes."""
    from .. import psws
    key_path, pubkey = psws.ensure_station_key()
    if not pubkey:
        warn(f'could not generate station key {key_path} — '
             'hs-uploader will self-generate on first upload')
        return
    if not psws.install_motd_hook():
        warn(f'could not install {psws.MOTD_HOOK} (login reminder) — '
             'enrollment still works via `smd psws enroll/verify`')
    if psws.is_verified(profile.psws_station_id):
        return
    print()
    info(f'REGISTER this public key for station {profile.psws_station_id} '
         f'at {psws.PSWS_PORTAL}:')
    print(f'    {pubkey}')
    info('then confirm the handshake with:  smd psws verify')


def _patch_station_block(path: Path, station: Station) -> None:
    """Rewrite the [station] block of coordination.toml in place; other blocks
    (including [host]) are preserved verbatim. Mirrors _patch_host_block."""
    body = ['[station]']
    if station.psws_id:
        body.append(f'psws_id = "{station.psws_id}"')
    if station.instrument_id:
        body.append(f'instrument_id = "{station.instrument_id}"')
    if station.reporter_id:
        body.append(f'reporter_id = "{station.reporter_id}"')
    if station.wsprnet_call:
        body.append(f'wsprnet_call = "{station.wsprnet_call}"')
    if station.pskreporter_call:
        body.append(f'pskreporter_call = "{station.pskreporter_call}"')
    if station.uploader_call:
        body.append(f'uploader_call = "{station.uploader_call}"')
    # The designator is the operator's (smd config station); a profile that
    # names none keeps the one coordination already holds.
    designator = station.designator
    if not designator and path.exists():
        try:
            designator = load_coordination(path).station.designator
        except Exception:                                 # noqa: BLE001
            designator = ''
    if designator:
        body.append(f'designator = "{designator}"')
    body.append('')

    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(body) + '\n')
        return

    lines = path.read_text().splitlines()
    out: list = []
    in_block = False
    found = False
    for line in lines:
        s = line.strip()
        if s == '[station]':
            in_block = True
            found = True
            out.extend(body)
            continue
        if in_block:
            if s.startswith('['):
                in_block = False
                out.append(line)
            continue
        out.append(line)
    if not found:
        if out and out[-1].strip():
            out.append('')
        out.extend(body)
    path.write_text('\n'.join(out).rstrip() + '\n')


def _patch_heartbeat_block(path: Path, hb: Heartbeat) -> None:
    """Rewrite the [heartbeat] block of coordination.toml in place; other
    blocks (including [host]/[station]) are preserved verbatim. Mirrors
    _patch_station_block. Only called when site-profile.toml declares a
    [heartbeat] block at all -- see cmd_config_render's heartbeat_declared
    gate -- so every FIXED key (sigmond#task-8-brief.md) is always written
    together rather than merged field-by-field."""
    body = ['[heartbeat]', f'enabled = {"true" if hb.enabled else "false"}']
    if hb.station:
        body.append(f'station = "{hb.station}"')
    if hb.host:
        body.append(f'host = "{hb.host}"')
    body.append(f'port = {hb.port}')
    if hb.sftp_user:
        body.append(f'sftp_user = "{hb.sftp_user}"')
    if hb.remote_path:
        body.append(f'remote_path = "{hb.remote_path}"')
    body.append(f'interval_sec = {hb.interval_sec}')
    body.append('')

    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(body) + '\n')
        return

    lines = path.read_text().splitlines()
    out: list = []
    in_block = False
    found = False
    for line in lines:
        s = line.strip()
        if s == '[heartbeat]':
            in_block = True
            found = True
            out.extend(body)
            continue
        if in_block:
            if s.startswith('['):
                in_block = False
                out.append(line)
            continue
        out.append(line)
    if not found:
        if out and out[-1].strip():
            out.append('')
        out.extend(body)
    path.write_text('\n'.join(out).rstrip() + '\n')


def _toml_str(v: str) -> str:
    return '"' + str(v).replace('\\', '\\\\').replace('"', '\\"') + '"'


def _patch_uploads_block(path: Path, up: Uploads) -> None:
    """Rewrite the ``[uploads]`` block (sigmond#53) in place — in
    coordination.toml OR site-profile.toml, which share the block's two
    keys — preserving every other block verbatim. Mirrors
    _patch_heartbeat_block: the block is always written whole."""
    body = ['[uploads]', f'enabled = {"true" if up.enabled else "false"}']
    # mode is written only for discard: hold and upload say all they need
    # through `enabled`, and an older sigmond that ignores `mode` reads a
    # discard file as enabled = false, i.e. hold — safe in both directions.
    if up.mode == 'discard':
        body.append('mode = "discard"')
    if up.reason:
        body.append(f'reason = {_toml_str(up.reason)}')
    body.append('')

    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(body) + '\n')
        return

    lines = path.read_text().splitlines()
    out: list = []
    in_block = False
    found = False
    for line in lines:
        s = line.strip()
        # A header may carry a trailing comment ("[uploads]   # policy ...").
        # Only the [uploads] table itself starts the block; a [uploads.x]
        # subtable (none exists today) ends it and stays, as before.
        if re.match(r'\[\s*uploads\s*\]', s):
            in_block = True
            found = True
            out.extend(body)
            continue
        if in_block:
            if s.startswith('['):
                in_block = False
                out.append(line)
            continue
        out.append(line)
    if not found:
        if out and out[-1].strip():
            out.append('')
        out.extend(body)
    path.write_text('\n'.join(out).rstrip() + '\n')


# ---------------------------------------------------------------------------
# smd config uploads — site-level outbound-uploads policy (sigmond#53)
# ---------------------------------------------------------------------------

def _regenerate_uploader_manifest() -> int:
    """Re-render /etc/hs-uploader/pipelines.toml from the new policy and
    restart hs-uploader if it changed. Isolated so tests can stub it."""
    import types
    from .uploader import cmd_uploader_manifest
    return cmd_uploader_manifest(types.SimpleNamespace(write=True, enable=True))


def _say_set_aside(moved) -> None:
    """One line per (source, destination) pair moved, on success and on a
    DoorError alike, so the two paths cannot word it differently."""
    for src, dst in moved:
        info(f'set aside {src} -> {dst}')


def _close_doors() -> int:
    """Before the written mode leaves discard (the site sink switch's `off`),
    whatever the new setting: refuse while GRAPE or the magnetometer packages
    a day; otherwise set aside every GRAPE package and magnetometer zip older
    than yesterday (UTC) still in the spools, unsent ones built before off
    included, and mark GRAPE days from two days back packaged.  Today's
    packages, and yesterday's if not yet packed, stay and ship
    (tasks/plan-sink-control.md §10.3 item 3).  Isolated so tests can stub
    it.  Returns 0 on success, 1 on refusal; on 1 the caller writes nothing."""
    from datetime import datetime, timezone
    from .. import sink_doors
    busy = sink_doors.packaging_running()
    if busy:
        err(f'refusing while packaging runs ({", ".join(busy)}): setting its '
            'spool aside now could split a package.  Run the command again '
            'when it finishes; GRAPE packs from about 01:00 UTC for up to '
            'four hours, the magnetometer at about 03:00 UTC.  The site sink '
            'switch stays off.')
        return 1
    try:
        report = sink_doors.close_doors(datetime.now(timezone.utc))
    except sink_doors.DoorError as exc:
        # The message names one held directory; the pairs name every move.
        _say_set_aside(exc.moved)
        err('could not set aside data stored while the site sink switch read off: '
            f'{exc}')
        return 1
    _say_set_aside(report.moved)
    if report.marked:
        info(f'marked {len(report.marked)} earlier GRAPE days packaged, so the '
             'catch-up sweep never rebuilds them')
    return 0


# The two vocabularies one handler speaks: the legacy `smd upload` words, and
# the sink words of tasks/plan-sink-control.md §2.1 for `smd sink`.  Every
# message cmd_config_uploads itself prints for `smd sink` comes from the 'sink'
# half.  Lines printed elsewhere (_close_doors, the manifest regeneration in
# commands/uploader.py) keep their own words.
_SINK_SETTING = {'upload': 'upload', 'discard': 'off', 'hold': 'hold (legacy)'}

_WORDS = {
    'legacy': {
        'need_reason': 'discard needs --reason, e.g. --reason "bench provisioning '
                       'for DASI-021"; the fleetboard shows it',
        'need_yes': 'discard needs --yes when not run at a terminal',
        'cannot_discard': '{python} cannot import hs_uploader.transports.discard: '
                          'this hs-uploader would ignore discard and SHIP.  Update '
                          'hs-uploader first; policy unchanged.',
        'confirm': 'Discard: the station stops sending data until `smd upload on`.  '
                   'Type "discard" to confirm: ',
        'confirm_word': 'discard',
        'unconfirmed': 'discard not confirmed; policy unchanged',
        'written': '{path}: [uploads] mode = {mode}',
        'denied': 'permission denied writing the policy; re-run smd as root',
        'on': 'uploads on — outbound data pipelines restored in the manifest',
        'regen_failed': '[uploads] mode = {mode} written, but the uploader manifest '
                        'step failed (see above), so the uploader may still follow '
                        'the old mode.  Fix that, then run `smd admin uploader '
                        'manifest --write --enable` as root',
        'nothing_ships': 'the GRAPE and magnetometer packages for today and '
                         'yesterday (UTC) go out, even if built while the site '
                         'sink switch read off.  Older packages stay on the '
                         'station, and nothing else recorded while it read off '
                         'ships',
        'rendered_hold': 'this host rendered hold, not discard: the backlog stored '
                         'since then ships now, oldest first',
        'hold_backlog': 'the backlog stored during hold ships now, oldest first',
        'off': 'discard mode — data pipelines ack without shipping',
        'hold': 'uploads held — manifest is heartbeat-only',
    },
    'sink': {
        'need_reason': 'smd sink off needs --reason, e.g. --reason "bench checkout"; '
                       'the fleetboard shows it',
        'need_yes': 'smd sink off needs --yes when not run at a terminal',
        'cannot_discard': "this host's hs-uploader ({python}) cannot discard and "
                          'would send everything; update hs-uploader first.  The '
                          'site sink switch is unchanged.',
        'confirm': 'Site sink switch to off: the station stops sending data until '
                   'someone runs `smd sink upload`.  Type "off" to confirm: ',
        'confirm_word': 'off',
        'unconfirmed': 'not confirmed; the site sink switch is unchanged',
        'written': '{path}: site sink switch set to {setting}',
        'denied': 'permission denied writing the site sink switch; re-run smd as root',
        'on': 'site sink: upload — every data pipeline is back in the manifest',
        'regen_failed': 'site sink switch set to {setting}, but the uploader manifest '
                        'step failed (see above), so the uploader may still follow '
                        'the old setting.  Fix that, then run `smd admin uploader '
                        'manifest --write --enable` as root',
        'nothing_ships': 'the GRAPE and magnetometer packages for today and '
                         'yesterday (UTC) go out, even if built while the site '
                         'sink switch read off.  Older packages stay on the '
                         'station, and nothing else recorded while it read off '
                         'ships',
        'rendered_hold': 'this host could not discard, so it stored data while the '
                         'site sink switch read off; that backlog ships now, oldest '
                         'first',
        'hold_backlog': 'the backlog stored under the legacy hold ships now, oldest first',
        'off': 'site sink: off — no data ships and no backlog builds',
        'hold': 'site sink: hold (legacy) — the manifest is heartbeat-only',
    },
}


# Operator verbs → modes.  `off` means hold, because losing data should take
# a deliberate word; `enable`/`disable` keep `smd config uploads` working.
UPLOAD_VERBS = {
    'on': 'upload', 'enable': 'upload',
    'hold': 'hold', 'off': 'hold', 'disable': 'hold',
    'discard': 'discard',
}


def _confirm_discard(args, words=None) -> bool:
    """Discard throws data away, so a person at a terminal confirms it.
    Scripts pass --yes; a non-interactive caller without it is refused."""
    import sys
    words = words or _WORDS['legacy']
    if getattr(args, 'yes', False):
        return True
    if not sys.stdin.isatty():
        err(words['need_yes'])
        return False
    try:
        answer = input(words['confirm'])
    except EOFError:
        return False
    return answer.strip().lower() == words['confirm_word']


def cmd_config_uploads(args) -> int:
    """``smd upload status | on | hold | off | discard`` (and the older
    ``smd config uploads status | enable | disable``).

    With an hs-uploader that offers ``gate`` (spec §7.2, D19), each verb
    sets the site sink switch: ``hs-uploader sink set site`` writes
    ``site.toml``, and ``[uploads]`` in both files mirrors it, in ruling
    C20-1's order (:func:`_site_change`).  Without ``gate``, as part 1:
    the policy goes into BOTH site-profile.toml (the one-file identity
    source `smd config render` copies from — so a re-render keeps it) and
    coordination.toml (what the renderer and the heartbeat read).  Then the
    uploader manifest regenerates: every pipeline for ``upload``, the
    heartbeat alone for ``hold``, every pipeline marked ``discard = true``
    for ``discard``.
    """
    from .. import uploader_manifest as um

    verb = getattr(args, 'uploads_command', None) or 'status'
    coord = load_coordination(COORDINATION_PATH)
    words = _WORDS['sink' if getattr(args, 'sink_words', False) else 'legacy']

    if verb == 'status':
        # Spec §7.5: the switch files once the marker stands; [uploads]
        # before, or when hs-uploader cannot say what they read.
        from . import sink as sink_cmd
        rc = sink_cmd.switch_status()
        if rc is not None and rc != sink_cmd.FELL_BACK:
            return rc
        fell_back = rc == sink_cmd.FELL_BACK
        up = coord.uploads
        why = f' — {up.reason}' if up.reason else ''
        if up.mode == 'upload':
            ok('uploads: on (store and ship)')
        elif up.mode == 'discard':
            warn(f'uploads: DISCARD — data pipelines ack without shipping{why}')
            if um.effective_mode(coord) != 'discard':
                err('hs-uploader on this host predates discard, so the manifest '
                    'renders HOLD instead; update hs-uploader')
        else:
            warn('uploads: HOLD — sends no data; FT8 spots kept about 1 h, '
                 f'WSPR about 24 h{why}')
        if up.mode != 'upload':
            try:
                sup = um.suppressed_pipelines(coord=coord)
            except Exception as exc:  # pragma: no cover - defensive
                sup = []
                warn(f'could not enumerate affected pipelines: {exc}')
            if sup:
                info(('discarding: ' if up.mode == 'discard' else 'not sending: ')
                     + ', '.join(sup))
            info('heartbeat is never subject to this policy')
        prof = load_site_profile(SITE_PROFILE_PATH) if SITE_PROFILE_PATH.exists() else None
        if prof is not None and not prof.uploads_declared:
            info(f'{SITE_PROFILE_PATH.name} declares no [uploads] block '
                 '(coordination.toml is authoritative until it does)')
        return 1 if fell_back else 0

    mode = UPLOAD_VERBS.get(verb)
    if mode is None:
        err(f'upload: unknown verb {verb!r} (status|on|hold|off|discard)')
        return 2

    reason = (getattr(args, 'reason', None) or '').strip()
    if mode == 'discard' and not reason:
        err(words['need_reason'])
        return 2
    # Spec §7.2: the feature word `gate` decides the write.  One probe, from
    # the interpreter the service runs (the manifest step asks again under
    # its own lock).
    from . import uploader as up_cmd
    roots = up_cmd._step_roots()
    features = um.hs_uploader_features(python=roots.python)
    gate = features is not None and um.GATE_FEATURE in features
    moved = None
    if gate or features is None:
        # Task 27 M-3': a moved HS_UPLOADER_STATE_DIR reads as no `gate`:
        # part 1's write, with one loud line naming the override.
        moved = up_cmd._state_dir_override()
        if moved:
            err(moved)
            gate = False
            if features is not None:
                features = features - {um.GATE_FEATURE}
    if (not moved and features is None
            and sink_state.marker_stands(roots.marker)):
        # Task 27 I-1: the carry-over marker stands, so hs-uploader's gate
        # reads site.toml.  Part 1's path would write [uploads] alone and
        # exit 0, and the next mirror repair would copy site.toml back over
        # the order.  `sink set` either lands the order or fails loudly.
        warn('the features probe failed, but the carry-over marker '
             f'{roots.marker} stands: setting the site sink switch through '
             'hs-uploader all the same')
        gate = True
    if mode == 'discard':
        # With the gate, `off` lives in site.toml and the daemon's gate
        # enforces it; the render carries no `discard` key, so the old
        # question about discard no longer arises (spec §7.3).
        if not gate and not um.hs_uploader_supports_discard():
            err(words['cannot_discard'].format(python=um.HS_UPLOADER_PYTHON))
            return 1
        if not _confirm_discard(args, words):
            info(words['unconfirmed'])
            return 1
    elif mode == 'hold' and not reason:
        warn('no --reason given; the board will say "held by policy" '
             'with no why — consider re-running with --reason')

    if gate:
        return _site_change(mode, reason, coord, words, roots)

    # Leaving the written discard -- the site sink switch's `off` -- for ANY
    # setting closes the doors first, so discard -> hold -> on cannot slip
    # past them (tasks/plan-sink-control.md §10.3 item 3).  _close_doors
    # prints its own refusal, which says the switch stays off.
    if mode != 'discard' and coord.uploads.mode == 'discard':
        if _close_doors():
            return 1

    up = Uploads(mode=mode, reason='' if mode == 'upload' else reason)

    try:
        for path in (SITE_PROFILE_PATH, COORDINATION_PATH):
            if path is COORDINATION_PATH or path.exists():
                _patch_uploads_block(path, up)
                ok(words['written'].format(path=path, mode=mode,
                                           setting=_SINK_SETTING[mode]))
    except PermissionError:
        err(words['denied'])
        return 1
    _say_site_waits(roots.sinks / 'site.toml', features)

    # Uniform routing: before the manifest step, so the render finds every
    # psk-recorder and meteor-scatter instance on the wsprdaemon.org route.
    route_rc = 0
    if mode == 'upload':
        try:
            route = up_cmd.routing_lowered(
                roots, load_coordination(COORDINATION_PATH))
        except Exception as exc:
            route = (None, f'{type(exc).__name__}: {exc}')
        route_rc = _route_via_wsprdaemon(*route)

    rc = _regenerate_uploader_manifest()
    if rc:
        # The old manifest may still rule: no success line, no "ships now".
        warn(words['regen_failed'].format(mode=mode, setting=_SINK_SETTING[mode]))
        if (mode == 'upload' and coord.uploads.mode == 'discard'
                and um.effective_mode(coord) == 'discard'):
            info(words['nothing_ships'])
    elif mode == 'upload':
        ok(words['on'])
        if coord.uploads.mode == 'discard':
            # The mode the manifest rendered decides what truly ships.
            if um.effective_mode(coord) == 'discard':
                info(words['nothing_ships'])
            else:
                warn(words['rendered_hold'])
        elif coord.uploads.mode == 'hold':
            info(words['hold_backlog'])
    elif mode == 'discard':
        ok(words['off'] + (f' ({reason})' if reason else ''))
    else:
        ok(words['hold'] + (f' ({reason})' if reason else ''))
    return 1 if (rc or route_rc) else 0


def _route_via_wsprdaemon(lowered: Optional[frozenset], why: str = '') -> int:
    """Move every enabled psk-recorder and meteor-scatter instance onto the
    wsprdaemon.org route (uniform_routing), leaving each client in
    ``lowered`` as it stands; None changes nothing and says ``why``.
    Prints each line; 0 when the migration came out clean, else 1.  It
    never raises, so the manifest step after it always runs."""
    from . import uploader as up_cmd
    try:
        result = up_cmd._migrate(lowered, why, apply=True)
    except Exception as exc:
        err(f'routing: FAILED ({type(exc).__name__}: {exc}); no instance '
            'is known to have moved')
        return 1
    for line in result.lines():
        if 'ERROR' in line or 'FAILED' in line or 'cannot read' in line:
            err(line)
        else:
            info(line)
    return 0 if result.ok else 1


# ---------------------------------------------------------------------------
# The site form of `smd sink` with the gate (spec §7.1-§7.3; D19; C20-1)
# ---------------------------------------------------------------------------

# The site switch each [uploads] mode means (spec §7.1): the legacy hold is
# `fill`, discard is `off`.  sink_carryover.SITE_FROM_MODE reads the same
# table the other way, so a carry-over that runs after this write (no marker
# yet) finds site.toml already matching [uploads] and leaves it alone.
GATE_STATE = {'upload': 'upload', 'hold': 'fill', 'discard': 'off'}
_SITE_STATES = ('off', 'fill', 'upload')          # strictest first

GATE_OFF = ('site sink: off — nothing ships and nothing new is stored for '
            'upload; data stored earlier waits and ships when the switch rises')
GATE_FILL = ('site sink: fill — stores and sends no data; `smd sink upload` '
             'ships what it stored, oldest first')
GATE_FILL_LIMIT = ("until hs-uploader cleans the sink itself, sigmond's trim "
                   'keeps FT8 spots for one hour and WSPR spots for 24 hours, '
                   'sent or not')
GATE_UPLOAD = 'site sink: upload — store and send'
GATE_FILL_BACKLOG = 'the data stored under fill ships now, oldest first'
NOTHING_REFUSED = ("the identity check that can refuse this arrives with each "
                   "client's `sink check` (step 4); nothing refused")


def _say_site_waits(site_path: Path, features) -> None:
    """Part 1's write, without the gate: one line says site.toml waits."""
    why = ('the features probe failed' if features is None
           else 'this one offers no `gate`')
    info(f'{site_path} not written: the site sink switch file waits for an '
         f'hs-uploader that offers the gate ({why})')


def _operator() -> str:
    """Who gave the order, for site.toml's ``set_by``: the sudo caller,
    else this process's user."""
    user = os.environ.get('SUDO_USER') or ''
    if not user:
        import getpass
        try:
            user = getpass.getuser()
        except Exception:                       # no passwd entry, no LOGNAME
            user = f'uid {os.geteuid()}'
    return user


def _stricter(a: str, b: str) -> str:
    return _SITE_STATES[min(_SITE_STATES.index(a), _SITE_STATES.index(b))]


class _Change:
    """What a site change does to each client hs-uploader names, from the
    INTENDED site state (ruling C20-1): ``below`` reads below upload after
    the change; ``lifted`` reads upload after it and below before;
    ``stays`` lists ``(client, state, why)`` held below by its own file
    while the site rises.  Used only with the marker standing (before it,
    the carry-over decides; ruling C20-2)."""

    def __init__(self, state, new: str):
        self.below, self.lifted, self.stays = [], [], []
        for name in sorted(state.clients):
            if name == 'site':
                continue
            c = state.clients[name]
            if c.file_state in _SITE_STATES:
                own, why = c.file_state, f'its own switch reads {c.file_state}'
            else:
                # a missing or unreadable file fails closed (reads off)
                own = 'off'
                why = (f'its switch file reads {c.file_state}'
                       + (f' ({c.error})' if c.error else '')
                       + ', which holds it at off')
            want = _stricter(new, own)
            if want != 'upload':
                self.below.append(name)
                if new == 'upload':
                    self.stays.append((name, want, why))
            elif c.effective != 'upload':
                self.lifted.append(name)


def _say_lines(lines, prefix: str = '') -> None:
    for line in lines:
        if 'FAILED' in line or 'still armed' in line:
            err(prefix + line)
        else:
            info(prefix + line)


def _site_status(roots, up_cmd):
    """hs-uploader's own reading of the switches, or None with one line
    naming the cause (ruling C19-1: the order still lands)."""
    relayed: list = []
    with up_cmd._relayed_stderr(relayed):
        state = sink_state.read_state(
            python=roots.python, manifest=str(roots.manifest),
            sinks=str(roots.sinks), marker=str(roots.marker),
            store=None if roots.store is None else str(roots.store))
    if state is None:
        err('lever step: cannot read hs-uploader sink status ('
            f'{up_cmd._cause(relayed) or "no reason given"}), so no '
            'in-process sender was checked; the site sink switch is set all '
            'the same, and this command exits 1')
        return None
    for ln in relayed:
        warn(f'lever step: {ln}')
    return state


def _site_levers(below, roots, up_cmd):
    """Step 1: the lever step for ``below``.  Returns ``(rc, restarted,
    radiod moved)``; a failure is printed and never stops the site write."""
    from .. import sink_levers
    from ..topology import load_topology
    sc = up_cmd._lever_systemctl
    try:
        lp = sink_levers.plan_levers(
            below, load_topology(roots.topology),
            roots=sink_levers.Roots(etc=roots.etc, writer_py=roots.writer_py),
            systemctl=sc)
        if not (lp.env_levers or lp.restart_only or lp.mag is not None
                or lp.wspr_uploader or lp.problems):
            return 0, [], False
        try:
            res = sink_levers.apply_levers(lp, systemctl=sc)
        except sink_levers.RadiodMoved as exc:
            done = exc.result.restarted if exc.result is not None else []
            if exc.result is not None:
                _say_lines(exc.result.lines())
            err(f'lever step: FAILED: {exc}; this command skips its '
                'stale-writer restarts (the manifest step below still runs '
                'its own lever step)')
            return 1, done, True
        _say_lines(res.lines())
        verify = sink_levers.verify_levers(lp, systemctl=sc)
    except Exception as exc:
        err(f'lever step: FAILED ({type(exc).__name__}: {exc})')
        return 1, [], False
    for v in verify:
        err(f'lever: still armed: {v}')
    return (1 if (res.failures or verify) else 0), list(res.restarted), False


def _site_stale(roots, restarted, up_cmd) -> int:
    """Step 2, before a change to off: restart each stale writer once,
    skipping what the lever step restarted (ruling C17-5)."""
    from .. import sink_levers
    from ..topology import load_topology
    try:
        res = sink_levers.restart_stale_writers(
            load_topology(roots.topology), to_off=True,
            writer_py=roots.writer_py, systemctl=up_cmd._lever_systemctl,
            skip=restarted)
    except (sink_levers.RadiodMoved, sink_levers.RestartFailed) as exc:
        if exc.result is not None:
            _say_lines(exc.result.lines())
        err(f'stale-writer restarts: FAILED: {exc}')
        return 1
    except Exception as exc:
        err(f'stale-writer restarts: FAILED ({type(exc).__name__}: {exc})')
        return 1
    _say_lines(res.lines())
    return 0


def _set_site(new: str, reason: str, roots) -> Optional[str]:
    """Step 3: ``hs-uploader sink set site``.  None on success, else why."""
    import subprocess
    args = ['sink', 'set', 'site', new, '--reason', reason,
            '--by', f'smd sink ({_operator()})', '--sinks', str(roots.sinks)]
    try:
        r = um.run_hs_uploader(args, python=roots.python)
    except (OSError, subprocess.SubprocessError) as exc:
        return f'{type(exc).__name__}: {exc}'
    if r.returncode != 0:
        lines = [ln for ln in (r.stderr or '').splitlines() if ln.strip()]
        return (f'hs-uploader sink set exited {r.returncode}: '
                f'{lines[-1].strip() if lines else "no message"}')
    return None


def _raise_report(change: _Change, roots) -> None:
    """Spec §7.3, raising: each lifted client's identity, then the clients
    that stay below and the switch that keeps them there."""
    from .. import sink_carryover as co
    coord = load_coordination(COORDINATION_PATH)
    for client in change.lifted:
        try:
            tables = co.identity_tables(client, roots, coord)
        except Exception as exc:
            warn(f'raised to upload: {client}; its identity cannot be read '
                 f'({type(exc).__name__}: {exc})')
            continue
        info(f'raised to upload: {client}')
        for inst, t in sorted(tables.items()):
            psws = t.get('psws') or {}
            ids = ', '.join(f'{k} {v}' for k, v in sorted(psws.items())) or 'none'
            info(f'  {client} {inst}: callsign {t.get("callsign") or "-"}, '
                 f'reporter id {t.get("reporter_id") or "-"}, grid '
                 f'{t.get("grid") or "-"}, PSWS ids {ids}')
    if change.lifted:
        info(NOTHING_REFUSED)
    for name, want, why in change.stays:
        warn(f'{name} stays at {want}: {why}')


def _euid() -> int:
    """This process's effective uid; tests put a fake here."""
    return os.geteuid()


def _site_change(mode: str, reason: str, coord, words, roots) -> int:
    """With the gate: one site change, in ruling C20-1's order.

    1. the lever step, for every client below upload after the change;
    2. before a change to off, the stale-writer restarts;
       (before the carry-over marker stands, steps 1 and 2 wait: the
       carry-over inside step 5 levers and restarts once, with its own
       skip; ruling C20-2);
    3. ``hs-uploader sink set site <state>``;
    4. ``[uploads]`` in site-profile.toml and coordination.toml (D19);
    4a. on a raise to upload, route via wsprdaemon.org: every enabled
        psk-recorder and meteor-scatter instance moves onto the server
        route, except a client step 1 leaves below upload
        (uniform_routing);
    5. the manifest step, which alone takes the install lock (its own
       lever step then finds nothing to do).

    A failure in any of steps 1-4a is named and the later steps still run,
    so an off order always lands; the command then exits 1.  One exception:
    with no carry-over marker yet, a coordination.toml that kept its old
    mode would have the carry-over (step 5) copy that mode back into
    site.toml, so step 5 waits."""
    from . import uploader as up_cmd
    new = GATE_STATE[mode]
    site_path = roots.sinks / 'site.toml'
    if _euid() != 0:
        err('setting the site sink switch writes root-owned files and '
            'restarts recorders; run it as root (smd elevates through sudo). '
            'Nothing changed.')
        return 1
    current = sink_mirror.read_site(site_path).state
    # Leaving off, by either record, closes the doors first (spec §7.3);
    # _close_doors prints its own refusal, which says the switch stays off.
    if new != 'off' and (current == 'off' or coord.uploads.mode == 'discard'):
        if _close_doors():
            return 1
    marker = sink_state.marker_stands(roots.marker)
    rc = 0

    # 1. the lever step, from the intended states
    change = None
    restarted: list = []
    radiod_moved = False
    state = _site_status(roots, up_cmd) if marker else None
    if not marker:
        # Ruling C20-2: the carry-over in step 5 levers every client below
        # upload and restarts stale writers, skipping what it restarted;
        # doing it here too would restart each instance twice.  Nothing
        # enforces site.toml before the marker (gate rule 3).
        info('no carry-over marker yet: the carry-over in the manifest step '
             'below lowers the senders and restarts stale writers, once')
    elif state is None:
        rc = 1
    else:
        change = _Change(state, new)
        if change.below:
            lrc, restarted, radiod_moved = _site_levers(change.below, roots,
                                                        up_cmd)
            rc = rc or lrc

    # 2. stale writers, before a change to off only
    if new == 'off' and marker:
        if radiod_moved:
            err('stale-writer restarts: skipped, since radiod moved')
        else:
            rc = _site_stale(roots, restarted, up_cmd) or rc

    # 3. site.toml
    why = _set_site(new, reason, roots)
    site_written = why is None
    if why is None:
        ok(f'{site_path}: site sink switch set to {new}')
    else:
        err(f'{site_path}: the site sink switch was not written ({why}); it '
            f'still reads {current}, and [uploads] now disagrees with it')
        rc = 1

    # 4. the [uploads] mirror, in both files
    up = Uploads(mode=mode, reason='' if mode == 'upload' else reason)
    coord_failed = False
    for path in (SITE_PROFILE_PATH, COORDINATION_PATH):
        if not (path is COORDINATION_PATH or path.exists()):
            continue
        try:
            _patch_uploads_block(path, up)
        except Exception as exc:
            why = (exc.strerror if isinstance(exc, OSError) and exc.strerror
                   else f'{type(exc).__name__}: {exc}')
            err(f'{path}: [uploads] not written ({why}); it now disagrees '
                f'with the site sink switch, which reads {new}')
            rc = 1
            coord_failed = coord_failed or path is COORDINATION_PATH
            continue
        ok(f'{path}: [uploads] now mirrors the site sink switch ({new})')

    if new == 'upload' and change is not None:
        try:
            _raise_report(change, roots)
        except Exception as exc:
            # The switch and [uploads] stand written; the manifest step
            # must still run, so a failed report only costs exit 1.
            err(f'cannot list the clients this raise lifts '
                f'({type(exc).__name__}: {exc}); the switch is set')
            rc = 1

    # 4a. route via wsprdaemon.org, before the render
    # (a site switch that did not land, or a coordination.toml the
    # carry-over would copy back, leaves the station where it stood: no
    # instance moves; ruling R8)
    if new == 'upload':
        if not site_written or (coord_failed and not marker):
            route = (None, 'the site sink switch was not written')
        elif change is not None:
            route = (frozenset(change.below), '')
        elif marker:
            route = (None, 'the sink status could not be read')
        else:
            route = (frozenset(), '')
        rc = _route_via_wsprdaemon(*route) or rc

    # 5. the manifest step
    if coord_failed and not marker:
        err(f'the manifest step did not run: no carry-over has run yet, and '
            f'it would carry {COORDINATION_PATH}\'s old mode back into '
            f'{site_path}.  Fix {COORDINATION_PATH}, then run the command '
            'again')
        return 1
    mrc = _regenerate_uploader_manifest()
    if mrc:
        warn(words['regen_failed'].format(mode=mode, setting=new))
    if new == 'off':
        ok(GATE_OFF + (f' ({reason})' if reason else ''))
    elif new == 'fill':
        ok(GATE_FILL + (f' ({reason})' if reason else ''))
        info(GATE_FILL_LIMIT)
    else:
        ok(GATE_UPLOAD)
        if current == 'off' or coord.uploads.mode == 'discard':
            info(words['nothing_ships'])
        elif current == 'fill' or coord.uploads.mode == 'hold':
            info(GATE_FILL_BACKLOG)
    return 1 if (rc or mrc) else 0


def cmd_config_profile_install(args, chown=os.chown) -> int:
    """`smd config profile-install <path>`: install a new site-profile.toml
    (the wizard writes it beside the old one) and keep any [uploads] or
    [components] block the old profile declared (tasks/plan-sink-control.md
    §10.3 item 2; [components] holds the locally managed list).  The
    installed file keeps the old profile's mode, owner and group; a first
    install keeps the new file's mode.  ``chown`` is injectable so tests need
    no root."""
    import shutil
    import tomllib
    from ..site_profile import carry_operator_blocks
    new_path = Path(args.path)
    live = SITE_PROFILE_PATH.exists()
    # The command deletes `new_path` after the install.  Given the live profile
    # (by its path, a relative path, a symlink or a hardlink), it would delete
    # what it just installed.  Refuse before reading anything.
    if live:
        try:
            same = os.path.samefile(new_path, SITE_PROFILE_PATH)
        except OSError:
            same = False        # a missing new_path takes the read refusal below
        if same:
            err(f'{new_path} is the live site profile itself; give the wizard\'s '
                'new file (site-profile.toml.new).  Nothing changed.')
            return 1
    try:
        new_text = new_path.read_text()
    except OSError as exc:
        err(f'cannot read {new_path}: {exc}')
        return 1
    try:
        tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as exc:
        err(f'{new_path} is not valid TOML: {exc}; site-profile.toml unchanged')
        return 1
    old_text = SITE_PROFILE_PATH.read_text() if live else None
    text = carry_operator_blocks(new_text, old_text)
    try:
        tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        err(f'the [uploads] block in the live {SITE_PROFILE_PATH} does not parse '
            f'({exc}); {SITE_PROFILE_PATH.name} and {new_path.name} unchanged')
        return 1
    old_st = SITE_PROFILE_PATH.stat() if live else None
    tmp = SITE_PROFILE_PATH.with_name(SITE_PROFILE_PATH.name + '.tmp')
    try:
        tmp.write_text(text)
        shutil.copymode(SITE_PROFILE_PATH if live else new_path, tmp)
        if old_st is not None:
            chown(tmp, old_st.st_uid, old_st.st_gid)
        os.replace(tmp, SITE_PROFILE_PATH)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    new_path.unlink(missing_ok=True)
    if text != new_text:
        info('kept the site sink switch already set in site-profile.toml')
    ok(f'installed {SITE_PROFILE_PATH}')
    return 0


# ---------------------------------------------------------------------------
# smd config upload — flip a recorder instance's per-instance upload enable flag
# ---------------------------------------------------------------------------

def _upload_on_lowered(coord_path=None) -> "tuple[Optional[frozenset], str]":
    """``routing_lowered`` for `smd config upload --on` and `receiver apply`:
    the clients whose sink reads below upload, or ``(None, cause)`` when
    nobody can say."""
    from . import uploader as up_cmd
    try:
        return up_cmd.routing_lowered(up_cmd._step_roots(),
                                      load_coordination(coord_path or COORDINATION_PATH))
    except Exception as exc:
        return None, f'{type(exc).__name__}: {exc}'


def cmd_config_upload(args) -> int:
    """Enable/disable a recorder instance's upstream upload.

    This flips ONLY the per-instance enable flag (e.g. WSPR_USE_HS_UPLOADER)
    in /etc/<client>/env/<instance>.env.  Identity is owned by
    `smd config render` (site-profile) and credentials by `smd admin secrets`
    — they are not touched here.  Pairs with harmonize's rule_upload_enabled.
    """
    from .. import upload
    from ..instance import display_reporter_id, systemd_escape
    client = args.client
    if client not in upload.UPLOAD_ENABLE:
        err(f"{client} has no upstream upload path.")
        info("upload-capable clients: "
             + ", ".join(sorted(upload.UPLOAD_ENABLE)))
        return 1
    flag, dests = upload.UPLOAD_ENABLE[client]
    delivery_knob = upload.DELIVERY_ON_ENABLE.get(client)  # (key, default, choices) or None
    instance = getattr(args, "instance", None)
    on = getattr(args, "on", False)
    off = getattr(args, "off", False)
    via = getattr(args, "via", None)

    # No --on/--off -> read-only status view across the per-instance envs.
    if not (on or off):
        env_dir = Path("/etc") / client / "env"
        envs = sorted(env_dir.glob("*.env")) if env_dir.is_dir() else []
        heading(f"{client} upload ({' / '.join(dests)})  —  flag {flag}")
        if not envs:
            info("no per-instance env files yet "
                 "(run `smd admin instance add` first).")
            return 0
        for e in envs:
            val = upload.read_flag(e, flag)
            state = "ON " if upload.is_truthy(val) else "off"
            extra = ""
            if delivery_knob:
                dkey = delivery_knob[0]
                dval = upload.read_flag(e, dkey)
                if dval is None:
                    dval = ("unset (reads deposit: wsprdaemon.org forwards it)"
                            if client == "meteor-scatter"
                            else "unset (default server-merge)")
                extra = f"  [{dkey}={dval}]"
            from ..instance import identity_for_key
            print(f"    {state}  {display_reporter_id(identity_for_key(client, e.stem))}    "
                  f"({flag}={val if val is not None else 'unset'}){extra}")
        info(f"enable:  smd config upload {client} <instance> --on")
        return 0

    if not instance:
        err("an instance is required to change the flag, e.g. "
            f"`smd config upload {client} AC0G/S --on`")
        return 1
    # A station still filling is never moved onto the upload route.  The
    # same reading the routing step uses decides (routing_lowered); when
    # nobody can read the switches, --on writes nothing at all.
    hold = None
    if on and delivery_knob:
        try:
            upload.refuse_direct(client, via)
        except upload.DirectRouteRefused as e:
            err(str(e))
            return 1
        lowered, why = _upload_on_lowered()
        if lowered is None:
            err(f"cannot tell whether {client}'s sink reads below upload "
                f"({why}); nothing written")
            return 1
        if client in lowered:
            hold = "below upload"
    # The hs-uploader gate follows the client's sink switch, not the env
    # flag: --off holds (fill), --on releases (upload).  Set it first, so a
    # failure leaves the flag as it stood.
    try:
        action, detail = upload.sync_client_sink(client, instance, on)
    except upload.SinkSyncError as e:
        err(str(e))
        return 1
    if action == "set":
        info(f"sink switch {client}: {detail}")
        if on and hold:
            # The switch moved; ask again whether anything still holds it
            # (the site switch may).
            lowered, _why = _upload_on_lowered()
            if lowered is not None and client not in lowered:
                hold = None
    elif action == "kept":
        info(f"sink switch {client} stays fill: {detail}")
    try:
        kw = {"hold_level": hold} if hold else {}
        path, flag, dests, delivery_set = upload.apply_enable(
            client, instance, on, delivery=via, **kw)
    except upload.DirectRouteRefused as e:
        err(str(e))
        return 1
    except ValueError as e:
        err(str(e))
        if delivery_knob:
            info(f"valid --via choices: {', '.join(delivery_knob[2])}")
        return 1
    # What apply_enable resolved: the instance key (AC0G-S) or a legacy name.
    # The person reads the id as typed (AC0G/S) whenever it is one.
    try:
        from ..instance import parse_user_reporter_id
        rid = parse_user_reporter_id(instance)
    except ValueError:
        rid = path.stem
    ok(f"{'enabled' if on else 'disabled'} upload for {client}@{display_reporter_id(rid)}  "
       f"({flag}={'1' if on else '0'})  ->  {', '.join(dests)}")
    if delivery_set:
        dkey, dval = delivery_set
        info(f"delivery: {dkey}={dval}"
             + "  (wsprdaemon.org forwards it)")
    info(f"wrote {path}")
    if hold and client in upload.STANDARD_ROUTE:
        cur = upload.read_flag(path, upload.STANDARD_ROUTE[client][0])
        info(f"{client}: delivery stays {cur if cur is not None else 'unset'} "
             f"while its sink reads {hold}; `smd sink upload` moves it to "
             f"the wsprdaemon.org route")
    carrier = None
    if on and client in upload.STANDARD_ROUTE:
        try:
            from ..topology import load_topology
            carrier = "wspr-recorder" in load_topology().enabled_components()
        except Exception as e:
            warn(f"cannot read the topology to check for wspr-recorder: {e}")
        if carrier is False:
            err(f"no wspr-recorder is enabled on this host, so nothing "
                f"carries {client}'s spots to wsprdaemon.org; "
                f"run: smd enable wspr-recorder")
    if on:
        info("identity: `smd config render` (site-profile)  ·  "
             "credentials: `smd admin secrets`")
    # A printed command in the form systemctl accepts: the instance key.
    from ..instance import unit_instance
    info(f"restart to apply:  sudo systemctl restart "
         f"'{client}@{unit_instance(rid)}.service'")
    return 0
