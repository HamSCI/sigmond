"""Client identity: keep each client's copy of the station identity in step.

`smd config init <client>` copies the callsign, grid, position and radiod
name into the client's own config once.  When a station moves, or its
operator runs the wizard again, site-profile.toml and coordination.toml
change and the copies do not.  N0AX-S, 2026-12-14: imaged at Scranton as
W3USR-004 (FN21ej), set up at Steelville as N0AX/S (EM47jw); six client
configs kept the old values, and wd30 took ~1.25M spots under the old grid.

Three parts:

- **Declarations.**  A client names the files and TOML key paths that hold
  identity in its deploy.toml (``[[contract.identity]]``).  ``FALLBACK`` holds
  the same declarations for clients whose checkout predates the block, so a
  station on older client pins is covered too.  A deploy.toml declaration
  wins.
- **The station's identity** (`station_identity`): site-profile.toml first
  (the wizard and sigmond-location-check write it), coordination.toml where
  the profile has no [station].  Location authority: the GPSDO position when
  one stands recorded (``location_source = "gpsdo"``), else the typed grid.
  A precise position (lat/lon) is never replaced by a grid centre: when the
  station knows only its grid, a client position inside that grid stays.
- **The plan** (`plan`, `apply`, `drift`): which declared keys differ, the
  text edits that bring them in step (comments and layout kept), a backup,
  and a ``systemctl try-restart`` of the units whose files changed.

Per-instance files carry the instance's own reporter id, never the
station's (no merging across receivers).  A radiod name the station
declares is never rewritten, only a placeholder or a name the station no
longer declares.  Keys are rewritten, never added.

Standard library only.  Nothing here runs as root by itself; the command
layer elevates.
"""
from __future__ import annotations

import copy
import difflib
import glob
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

ROLES = ('call', 'reporter_id', 'grid', 'lat', 'lon', 'radiod_status')
SCOPES = ('station', 'instance')
FORMATS = ('toml', 'env')

#: Two positions closer than this (degrees, about 50 m) agree.  The same
#: hysteresis sigmond-location-check uses: GPSDO jitter is metres, a move is
#: kilometres.
POSITION_TOLERANCE_DEG = 0.0005

BACKUP_DIR = 'var/lib/sigmond/reconcile-backup'

#: Template values that mean "nobody filled this in".  Any `<...>` counts too.
_PLACEHOLDERS = frozenset({'', 'YOURCALL', 'N0CALL', 'AA00AA', 'CALL',
                           'CALL/ID', 'YOURCALL-1'})


class DeclarationError(ValueError):
    """A [[contract.identity]] block sigmond cannot use."""


class EditError(ValueError):
    """A key that cannot be rewritten by line in this file's shape."""


# ---------------------------------------------------------------- declarations

@dataclass(frozen=True)
class KeySpec:
    path: str
    role: str
    placeholder_only: bool = False


@dataclass(frozen=True)
class FileDecl:
    component: str
    path: str                 # absolute; may hold {instance}
    scope: str = 'station'
    fmt: str = 'toml'
    keys: tuple = ()
    restart: tuple = ()       # unit patterns; may hold {instance}


def _decl(component, path, keys, *, scope='station', fmt='toml', restart=()):
    return FileDecl(component, path, scope, fmt,
                    tuple(KeySpec(*k) for k in keys), tuple(restart))


def _station_and_instance(component, shared, keys, units):
    """A client with a shared config and per-instance copies of it."""
    return [
        _decl(component, shared, keys,
              restart=tuple(f'{u}@*.service' for u in units)),
        _decl(component, f'/etc/{component}/{{instance}}.toml', keys,
              scope='instance',
              restart=tuple(f'{u}@{{instance}}.service' for u in units)),
    ]


_REPORTER_KEYS = (('station.callsign', 'reporter_id'),
                  ('station.grid_square', 'grid'),
                  ('radiod[*].status', 'radiod_status'))
_CODAR_KEYS = (('station.callsign', 'call'),
               ('station.grid_square', 'grid'),
               ('station.receiver_lat', 'lat'),
               ('station.receiver_lon', 'lon'),
               ('radiod[*].status', 'radiod_status'))
_HF_TEC_KEYS = (('station.operator_callsign', 'call'),
                ('station.latitude_deg', 'lat'),
                ('station.longitude_deg', 'lon'),
                ('ka9q.status_address', 'radiod_status'))
_STATION_KEYS = (('station.callsign', 'call'),
                 ('station.grid_square', 'grid'),
                 ('station.latitude', 'lat'),
                 ('station.longitude', 'lon'))

#: Declarations for clients whose deploy.toml carries no [[contract.identity]]
#: yet.  Each client's own declaration, once its checkout carries one, must
#: say the same (tests/test_client_identity.py compares them).
FALLBACK: dict = {
    'psk-recorder': _station_and_instance(
        'psk-recorder', '/etc/psk-recorder/psk-recorder-config.toml',
        _REPORTER_KEYS, ['psk-recorder']),
    'meteor-scatter': _station_and_instance(
        'meteor-scatter', '/etc/meteor-scatter/meteor-scatter-config.toml',
        _REPORTER_KEYS, ['meteor-scatter']),
    # station_id names the station to dumphfdl and airframes; the operator
    # may choose it, so only a placeholder gets filled.
    'hfdl-recorder': _station_and_instance(
        'hfdl-recorder', '/etc/hfdl-recorder/hfdl-recorder-config.toml',
        (('station.station_id', 'reporter_id', True),
         ('station.grid_square', 'grid'),
         ('radiod[*].status', 'radiod_status')), ['hfdl-recorder']),
    'codar-sounder': _station_and_instance(
        'codar-sounder', '/etc/codar-sounder/codar-sounder-config.toml',
        _CODAR_KEYS, ['codar-sounder']),
    'hf-tec': _station_and_instance(
        'hf-tec', '/etc/hf-tec/hf-tec-config.toml', _HF_TEC_KEYS, ['hf-tec']),
    'chirp-recorder': [
        _decl('chirp-recorder', '/etc/chirp-recorder/{instance}.toml',
              (('station.callsign', 'call'),
               ('station.grid_square', 'grid'),
               ('station.receiver_lat', 'lat'),
               ('station.receiver_lon', 'lon'),
               ('channel[*].status', 'radiod_status')),
              scope='instance',
              restart=('chirp-recorder@{instance}.service',
                       'chirp-scout@{instance}.service')),
    ],
    'superdarn-sounder': [
        _decl('superdarn-sounder',
              '/etc/superdarn-sounder/superdarn-sounder-config.toml',
              (('station.callsign', 'call'),
               ('station.grid_square', 'grid'),
               ('radiod[*].status', 'radiod_status')),
              restart=('superdarn-sounder@*.service',)),
    ],
    # The receiver call reaches wsprdaemon.org from the instance env; the
    # grid comes from STATION_GRID in coordination.env, unless the instance
    # env sets WD_RECEIVER_GRID (the shim and the sink read it first).
    # Reconcile never adds that key, so a station without it keeps none (the
    # appliance's nested test requires none on a fresh install).
    'wspr-recorder': [
        _decl('wspr-recorder', '/etc/wspr-recorder/config.toml',
              (('radiod.status', 'radiod_status'),),
              restart=('wspr-recorder@*.service',)),
        _decl('wspr-recorder', '/etc/wspr-recorder/{instance}.toml',
              (('radiod.status', 'radiod_status'),), scope='instance',
              restart=('wspr-recorder@{instance}.service',)),
        _decl('wspr-recorder', '/etc/wspr-recorder/env/{instance}.env',
              (('WD_RECEIVER_CALL', 'reporter_id'),
               ('WD_RECEIVER_GRID', 'grid')), scope='instance',
              fmt='env', restart=('wspr-recorder@{instance}.service',)),
    ],
    # Never restarts the timing units from here: the recorder's restarts
    # belong to its watchdog (CLAUDE.md, "Who restarts the recorder").
    # sigmond-site-timing regenerates the metrology channels after a move.
    'hf-timestd': [
        _decl('hf-timestd', '/etc/hf-timestd/timestd-config.toml',
              _STATION_KEYS + (('ka9q.status', 'radiod_status'),)),
    ],
    'hamsci-physics': [
        _decl('hamsci-physics', '/etc/hamsci-physics/config.toml',
              (('station.callsign', 'call'),
               ('station.grid_square', 'grid')),
              restart=('hamsci-physics-fusion.service',)),
    ],
    'station-web': [
        _decl('station-web', '/etc/station-web/config.toml', _STATION_KEYS,
              restart=('station-web.service',)),
    ],
    'mag-recorder': [
        _decl('mag-recorder', '/etc/mag-recorder/mag-recorder-config.toml',
              _STATION_KEYS, restart=('mag-recorder.service',)),
    ],
}

DEFAULT_BASE = Path('/opt/git/sigmond')


def _derive_restart(data: dict, scope: str) -> tuple:
    """Service units from deploy.toml [systemd]: templated ones per instance
    (`x@{instance}.service`) or all instances (`x@*.service`)."""
    sd = data.get('systemd') or {}
    out = []
    if scope == 'station':
        out += [u for u in sd.get('units') or [] if str(u).endswith('.service')]
    for u in sd.get('templated_units') or []:
        u = str(u)
        if u.endswith('@.service'):
            stem = u[:-len('@.service')]
            out.append(f'{stem}@*.service' if scope == 'station'
                       else f'{stem}@{{instance}}.service')
    return tuple(out)


def parse_declarations(component: str, data: dict) -> list:
    """The [[contract.identity]] blocks of a parsed deploy.toml."""
    blocks = (data.get('contract') or {}).get('identity')
    if blocks is None:
        return []
    if not isinstance(blocks, list):
        raise DeclarationError(f'{component}: contract.identity must be '
                               f'an array of tables: [[contract.identity]]')
    out = []
    for n, b in enumerate(blocks, 1):
        where = f'{component}: [[contract.identity]] #{n}'
        if not isinstance(b, dict):
            raise DeclarationError(f'{where}: not a table')
        path = b.get('file')
        if not isinstance(path, str) or not path.startswith('/'):
            raise DeclarationError(f'{where}: file must be an absolute path')
        scope = b.get('scope', 'station')
        fmt = b.get('format', 'toml')
        if scope not in SCOPES:
            raise DeclarationError(f'{where}: scope {scope!r} is not one of {SCOPES}')
        if fmt not in FORMATS:
            raise DeclarationError(f'{where}: format {fmt!r} is not one of {FORMATS}')
        if (scope == 'instance') != ('{instance}' in path):
            raise DeclarationError(f'{where}: an instance file names '
                                   f'{{instance}} in its path, a station file does not')
        keys = []
        for kpath, spec in (b.get('keys') or {}).items():
            only = False
            if isinstance(spec, dict):
                role = spec.get('role')
                fill = spec.get('fill', 'always')
                if fill not in ('always', 'placeholder'):
                    raise DeclarationError(f'{where}: {kpath}: fill must be '
                                           f'"always" or "placeholder"')
                only = fill == 'placeholder'
            else:
                role = spec
            if role not in ROLES:
                raise DeclarationError(f'{where}: {kpath}: role {role!r} is '
                                       f'not one of {ROLES}')
            keys.append(KeySpec(str(kpath), role, only))
        if not keys:
            raise DeclarationError(f'{where}: no keys')
        restart = b.get('restart')
        if restart is None:
            restart = _derive_restart(data, scope)
        elif not (isinstance(restart, list)
                  and all(isinstance(u, str) for u in restart)):
            raise DeclarationError(f'{where}: restart must be a list of units')
        out.append(FileDecl(component, path, scope, fmt, tuple(keys),
                            tuple(restart)))
    return out


def load_declarations(component: str, base: Path = DEFAULT_BASE):
    """(declarations, source): the client's own deploy.toml declaration
    ('deploy.toml'), else sigmond's table ('fallback'), else ([], None)."""
    deploy = Path(base) / component / 'deploy.toml'
    try:
        with open(deploy, 'rb') as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        data = None
    if data is not None:
        decls = parse_declarations(component, data)
        if decls:
            return decls, 'deploy.toml'
    if component in FALLBACK:
        return list(FALLBACK[component]), 'fallback'
    return [], None


def declared_components(base: Path = DEFAULT_BASE) -> list:
    """FALLBACK's clients plus any checkout under ``base`` that declares."""
    names = set(FALLBACK)
    try:
        for d in Path(base).iterdir():
            p = d / 'deploy.toml'
            try:
                if 'contract.identity' in p.read_text() or \
                        '[[contract.identity]]' in p.read_text():
                    names.add(d.name)
            except OSError:
                continue
    except OSError:
        pass
    return sorted(names)


# ---------------------------------------------------------------- grids

def grid_bounds(grid: str):
    """(lat_min, lat_max, lon_min, lon_max) of a 4- or 6-character grid."""
    g = (grid or '').strip()
    if len(g) < 4 or not (g[0:2].isalpha() and g[2:4].isdigit()):
        raise ValueError(f'{grid!r} is not a Maidenhead grid')
    g = g.upper()
    lon = (ord(g[0]) - 65) * 20 - 180 + int(g[2]) * 2
    lat = (ord(g[1]) - 65) * 10 - 90 + int(g[3])
    dlon, dlat = 2.0, 1.0
    if len(g) >= 6 and g[4:6].isalpha():
        lon += (ord(g[4]) - 65) * (2 / 24)
        lat += (ord(g[5]) - 65) * (1 / 24)
        dlon, dlat = 2 / 24, 1 / 24
    return lat, lat + dlat, lon, lon + dlon


def grid_centre(grid: str):
    la0, la1, lo0, lo1 = grid_bounds(grid)
    return (la0 + la1) / 2, (lo0 + lo1) / 2


def grid6(lat: float, lon: float) -> str:
    lon = min(max(lon + 180.0, 0.0), 359.999999)
    lat = min(max(lat + 90.0, 0.0), 179.999999)
    return (chr(65 + int(lon // 20)) + chr(65 + int(lat // 10))
            + str(int((lon % 20) // 2)) + str(int(lat % 10))
            + chr(97 + int((lon % 2) * 12)) + chr(97 + int((lat % 1) * 24)))


def is_grid_centre(lat, lon) -> bool:
    """True when a position is the centre of a 4- or 6-character grid square,
    to the six decimals we write: a grid put it there, no GPS or survey did."""
    try:
        g = grid6(lat, lon)
        centres = [grid_centre(g), grid_centre(g[:4])]
    except (TypeError, ValueError):
        return False
    return any(abs(lat - la) <= 1.1e-6 and abs(lon - lo) <= 1.1e-6 for la, lo in centres)


def normalize_grid(grid: str) -> str:
    """``em47JW`` -> ``EM47jw``; at most six characters, the map's grid."""
    g = (grid or '').strip()[:6]
    return g[:4].upper() + g[4:6].lower()


def in_grid(lat, lon, grid: str) -> bool:
    try:
        la0, la1, lo0, lo1 = grid_bounds(grid)
        return la0 <= float(lat) < la1 and lo0 <= float(lon) < lo1
    except (TypeError, ValueError):
        return False


@dataclass
class Location:
    grid: str = ''
    lat: Optional[float] = None
    lon: Optional[float] = None
    precise: bool = False
    source: str = ''          # 'gpsdo' | 'operator' | ''
    warning: str = ''


def resolve_location(typed_grid: str, lat=None, lon=None, source: str = '',
                     live=None) -> Location:
    """The one location rule (Michael, 2026-12-15): the GPSDO first, else the
    typed grid.

    ``live`` is a current GPSDO fix (lat, lon) or None; ``lat``/``lon`` with
    ``source`` are a recorded position.  A live fix, or a recorded position
    the GPSDO set, wins over a typed grid; the grid then comes from it (grid6)
    unless the typed grid contains it, and ``warning`` says the two disagree.
    Without a GPSDO, a recorded position counts only inside the typed grid
    (or with no grid typed); outside it was left from an earlier site and
    drops.  coordination.write_host_identity and station_identity both use
    this function, so the two files cannot disagree by order of writing."""
    typed = (typed_grid or '').strip()
    try:
        if typed:
            grid_bounds(typed)
    except ValueError:
        return Location(warning=f'grid {typed!r} is not a Maidenhead grid')

    def gps(la, lo, what):
        la, lo = float(la), float(lo)
        if typed and in_grid(la, lo, typed):
            return Location(normalize_grid(typed), la, lo, True, 'gpsdo')
        return Location(grid6(la, lo), la, lo, True, 'gpsdo',
                        f'the typed grid {typed} disagrees with {what} '
                        f'({la:.6f}, {lo:.6f}, grid {grid6(la, lo)}); the GPSDO '
                        f'sets the location' if typed else '')
    if live is not None:
        return gps(live[0], live[1], 'the live GPSDO fix')
    has = bool(lat or lon)
    if has and source == 'gpsdo':
        return gps(lat, lon, 'the GPSDO position on record')
    if has and (not typed or in_grid(lat, lon, typed)):
        return Location(normalize_grid(typed) if typed else grid6(lat, lon),
                        float(lat), float(lon), True, source)
    if typed:
        return Location(normalize_grid(typed), None, None, False, source,
                        f'position ({lat}, {lon}) lies outside grid {typed}, '
                        f'left from an earlier site; dropped' if has else '')
    return Location()


#: A fix older than this, or from fewer satellites, does not count (the
#: same gate as sigmond-location-check).
GPSDO_MAX_FIX_AGE_S = 120
GPSDO_MIN_SATS = 4


def live_gpsdo_fix(gpsdo_dir) -> Optional[tuple]:
    """(lat, lon) of a current 2D/3D GPSDO fix from gpsdo-monitor's
    /run/gpsdo/*.json, or None."""
    import json
    for p in sorted(glob.glob(str(Path(gpsdo_dir) / '*.json'))):
        if p.endswith('index.json'):
            continue
        try:
            with open(p) as fh:
                h = json.load(fh).get('health', {})
        except (OSError, ValueError, AttributeError):
            continue
        la, lo = h.get('latitude'), h.get('longitude')
        age = h.get('fix_age_sec')
        if (isinstance(la, (int, float)) and isinstance(lo, (int, float))
                and h.get('gps_fix') in ('2D', '3D')
                and (h.get('sats_used') or 0) >= GPSDO_MIN_SATS
                and age is not None and age <= GPSDO_MAX_FIX_AGE_S):
            return float(la), float(lo)
    return None


def is_placeholder(value) -> bool:
    if not isinstance(value, str):
        return False
    v = value.strip()
    return (v.startswith('<') and v.endswith('>')) or v.upper() in _PLACEHOLDERS


# ---------------------------------------------------------------- the station

def _display_id(rid: str) -> str:
    from .instance import (InvalidReporterId, display_reporter_id,
                           parse_user_reporter_id)
    try:
        return display_reporter_id(parse_user_reporter_id(rid))
    except InvalidReporterId:
        return (rid or '').strip().upper()


@dataclass
class StationIdentity:
    call: str = ''
    reporter_id: str = ''
    grid: str = ''
    lat: Optional[float] = None
    lon: Optional[float] = None
    precise: bool = False
    location_source: str = ''
    position_from: str = ''
    reporters: set = field(default_factory=set)
    receiver_radiods: dict = field(default_factory=dict)   # reporter -> status
    client_radiods: dict = field(default_factory=dict)     # (client, reporter) -> status
    known_radiods: set = field(default_factory=set)        # lower-case statuses
    station_radiod: Optional[str] = None
    # Radiod names a rename just retired (follow-host's --from): only these,
    # and placeholders, get rewritten to the radiod the station names now.
    retired_radiods: set = field(default_factory=set)
    notes: list = field(default_factory=list)

    def radiod_for(self, reporter: str, client: Optional[str] = None):
        r = (reporter or '').upper()
        if r in self.receiver_radiods:
            return self.receiver_radiods[r]
        if client and (client, r) in self.client_radiods:
            return self.client_radiods[(client, r)]
        for (_c, rid), status in sorted(self.client_radiods.items()):
            if rid == r:
                return status
        return self.station_radiod

    def describe_position(self) -> str:
        if self.lat is None:
            return 'no position'
        if self.precise:
            return (f'{self.lat:.6f}, {self.lon:.6f} '
                    f'(precise, from {self.position_from})')
        return (f'centre of {self.grid} ({self.lat:.4f}, {self.lon:.4f}); '
                f'a client position inside {self.grid} stays')


def station_identity(root: Path = Path('/')) -> StationIdentity:
    """The identity every client should carry, read from site-profile.toml
    and coordination.toml under ``root``."""
    from .coordination import load_coordination
    from .site_profile import load_site_profile

    root = Path(root)
    sp_path = root / 'etc/sigmond/site-profile.toml'
    coord = load_coordination(root / 'etc/sigmond/coordination.toml')
    st = StationIdentity()

    prof = None
    try:
        with open(sp_path, 'rb') as f:
            has_station = 'station' in tomllib.load(f)
        if has_station:
            prof = load_site_profile(sp_path)
    except FileNotFoundError:
        pass
    except (OSError, tomllib.TOMLDecodeError) as e:
        st.notes.append(f'site-profile.toml unreadable ({e}); identity from '
                        f'coordination.toml')

    st.call = ((prof.call if prof else '') or coord.host.call or '').strip().upper()
    rid = ((prof.effective_reporter_id if prof else '')
           or coord.station.reporter_id or st.call)
    st.reporter_id = _display_id(rid) if rid else ''

    # Position: the one rule (resolve_location).  The profile's record
    # first, then coordination's, each against the typed grid.
    grid0 = ((prof.grid if prof else '') or coord.host.grid or '').strip()
    live = live_gpsdo_fix(root / 'run/gpsdo')
    recs = []
    if prof and (prof.lat or prof.lon):
        recs.append(('site-profile.toml', prof.lat, prof.lon, prof.location_source))
    if coord.host.lat or coord.host.lon:
        recs.append(('coordination.toml', coord.host.lat, coord.host.lon,
                     coord.host.location_source))
    recs.append(('grid', None, None,
                 (prof.location_source if prof else coord.host.location_source) or ''))
    loc, name = Location(), ''
    for name, la, lo, src in recs:
        loc = resolve_location(grid0, la, lo, src, live=live)
        if loc.precise or name == 'grid':
            break
    if live is not None:
        name = 'the live GPSDO fix'
    if loc.warning and loc.precise:
        st.notes.append(loc.warning)
    st.grid, st.location_source = loc.grid, loc.source
    if loc.precise:
        st.lat, st.lon, st.precise, st.position_from = loc.lat, loc.lon, True, name
    elif st.grid:
        st.lat, st.lon = grid_centre(st.grid)
        st.position_from = 'grid'
    elif grid0:
        st.notes.append(f'station grid {grid0!r} is not a Maidenhead grid')
    if (coord.host.lat or coord.host.lon) and st.grid and \
            coord.host.location_source != 'gpsdo' and \
            not in_grid(coord.host.lat, coord.host.lon, st.grid):
        st.notes.append(
            f'coordination.toml [host] lat/lon ({coord.host.lat}, '
            f'{coord.host.lon}) lie outside grid {st.grid}, left from an '
            f'earlier site; `smd config render` clears them')

    # Receivers and radiods.
    if st.reporter_id:
        st.reporters.add(st.reporter_id.upper())
    try:
        from .receivers import load_receivers
        for r in load_receivers(sp_path):
            key = r.reporter_id.upper()
            st.reporters.add(key)
            if r.radiod:
                st.receiver_radiods[key] = r.radiod
    except Exception as e:      # ReceiverError, OSError: report, carry on
        st.notes.append(f'site-profile.toml [[receiver]] list unreadable ({e})')
    statuses = {}
    for rid_, r in coord.radiods.items():
        s = r.effective_status_dns or f'{rid_}-status.local'
        statuses[rid_] = s
        st.known_radiods.add(s.lower())
    st.known_radiods |= {s.lower() for s in st.receiver_radiods.values()}
    for c in coord.clients:
        if not c.instance or c.instance == 'default':
            continue
        disp = _display_id(c.instance).upper()
        st.reporters.add(disp)
        if c.radiod_id and c.radiod_id in statuses:
            st.client_radiods[(c.client_type, disp)] = statuses[c.radiod_id]
    if len(statuses) == 1:
        st.station_radiod = next(iter(statuses.values()))
    else:
        local = [statuses[i] for i, r in coord.radiods.items() if r.is_local]
        if len(local) == 1:
            st.station_radiod = local[0]
    return st


# ---------------------------------------------------------------- key paths

_SEG = re.compile(r'^([A-Za-z0-9_-]+)(?:\[(\*|\d+)\])?$')


def _segments(path: str):
    parts = []
    for raw in path.split('.'):
        m = _SEG.match(raw)
        if not m:
            raise EditError(f'{path}: cannot read key path segment {raw!r}')
        idx = m.group(2)
        parts.append((m.group(1), None if idx is None
                      else ('*' if idx == '*' else int(idx))))
    if parts[-1][1] is not None:
        raise EditError(f'{path}: the key itself cannot carry an index')
    if any(i is not None for _n, i in parts[:-2]):
        raise EditError(f'{path}: only the table holding the key may be indexed')
    return parts


def toml_values(doc: dict, path: str) -> list:
    """[(concrete path, value)] for ``path`` in a parsed document; `[*]`
    expands to each element.  An absent key yields nothing."""
    parts = _segments(path)

    def walk(node, i, prefix):
        name, idx = parts[i]
        if i == len(parts) - 1:
            if isinstance(node, dict) and name in node:
                yield prefix + name, node[name]
            return
        if not isinstance(node, dict) or name not in node:
            return
        v = node[name]
        if idx is None:
            yield from walk(v, i + 1, f'{prefix}{name}.')
        elif isinstance(v, list):
            idxs = range(len(v)) if idx == '*' else ([idx] if idx < len(v) else [])
            for n in idxs:
                yield from walk(v[n], i + 1, f'{prefix}{name}[{n}].')
    return list(walk(doc, 0, ''))


def _target(path: str):
    """(table name, element index or None, key) of a concrete path."""
    parts = _segments(path)
    if any(i == '*' for _n, i in parts):
        raise EditError(f'{path}: name the element, not [*]')
    table = '.'.join(n for n, _i in parts[:-1])
    idx = parts[-2][1] if len(parts) > 1 else None
    return table, idx, parts[-1][0]


def _set_in(doc, path, value):
    node = doc
    parts = _segments(path)
    for name, idx in parts[:-1]:
        node = node[name] if idx is None else node[name][idx]
    node[parts[-1][0]] = value


_HEADER = re.compile(r'^\s*(\[\[?)\s*([^\[\]]+?)\s*(\]\]?)\s*(?:#.*)?$')
_KEYLINE = re.compile(r'^(\s*)(["\']?)([A-Za-z0-9_-]+)\2(\s*=\s*)(.*?)(\r?\n)?$')


def _norm_table(name: str) -> str:
    return '.'.join(p.strip().strip('"\'') for p in name.split('.'))


def _split_value(rest: str):
    """`rest` follows `key = `: (value as written, gap, comment)."""
    if rest[:3] in ('"""', "'''"):
        raise EditError('a multi-line string')
    if rest[:1] in ('[', '{'):
        raise EditError('not a plain value')
    if rest[:1] in ('"', "'"):
        q = rest[0]
        i = 1
        while i < len(rest):
            if q == '"' and rest[i] == '\\':
                i += 2
                continue
            if rest[i] == q:
                break
            i += 1
        value, tail = rest[:i + 1], rest[i + 1:]
    else:
        cut = rest.find('#')
        cut = len(rest) if cut < 0 else cut
        value = rest[:cut].rstrip()
        tail = rest[len(value):]
    comment = tail.lstrip()
    return value, tail[:len(tail) - len(comment)], comment


def _norm_value(v):
    if isinstance(v, float):
        return float(f'{v:.6f}')
    return v


def _literal(v) -> str:
    from .coordination import toml_str
    if isinstance(v, bool):
        return 'true' if v else 'false'
    if isinstance(v, float):
        return f'{v:.6f}'
    if isinstance(v, int):
        return str(v)
    return toml_str(str(v))


def set_toml_keys(text: str, changes: dict) -> str:
    """``text`` with each concrete key path set; every other byte stays.

    Rewrites only keys already present (EditError for a missing one, or one
    in a shape a line edit cannot reach: a dotted key, an inline table, a
    multi-line string), then parses the result and requires it to equal the
    original with exactly these keys changed."""
    try:
        before = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise EditError(f'cannot parse the TOML: {e}') from None
    want = {}
    for path, value in changes.items():
        want[_target(path)] = (path, _norm_value(value))
    done = set()
    lines = text.splitlines(keepends=True)
    table, idx, counts = '', None, {}
    for i, ln in enumerate(lines):
        h = _HEADER.match(ln.rstrip('\r\n'))
        if h and ln.lstrip().startswith('['):
            name = _norm_table(h.group(2))
            if h.group(1) == '[[':
                idx = counts.get(name, 0)
                counts[name] = idx + 1
            else:
                idx = None
            table = name
            continue
        m = _KEYLINE.match(ln)
        if not m:
            continue
        k = (table, idx, m.group(3))
        if k not in want:
            continue
        path, value = want[k]
        try:
            _old, gap, comment = _split_value(m.group(5))
        except EditError as e:
            raise EditError(f'{path}: {e}; edit it by hand') from None
        lines[i] = (f'{m.group(1)}{m.group(2)}{m.group(3)}{m.group(2)}'
                    f'{m.group(4)}{_literal(value)}{gap}{comment}{m.group(6) or ""}')
        done.add(k)
    missing = [want[k][0] for k in want if k not in done]
    if missing:
        raise EditError(f'{", ".join(missing)}: not found as a plain line '
                        f'(sigmond rewrites keys, never adds them)')
    out = ''.join(lines)
    try:
        after = tomllib.loads(out)
    except tomllib.TOMLDecodeError as e:
        raise EditError(f'the edit would break the TOML ({e})') from None
    expect = copy.deepcopy(before)
    for path, value in want.values():
        _set_in(expect, path, value)
    if after != expect:
        raise EditError('cannot set these keys in this file\'s shape; '
                        'edit it by hand')
    return out


_ENVLINE = re.compile(r'^(\s*(?:export\s+)?)([A-Za-z_][A-Za-z0-9_]*)=(.*?)[ \t]*(\r?\n)?$')


def env_values(text: str) -> dict:
    out = {}
    for ln in text.splitlines():
        m = _ENVLINE.match(ln)
        if m and not ln.lstrip().startswith('#'):
            v = m.group(3)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in '"\'':
                v = v[1:-1]
            out[m.group(2)] = v
    return out


def set_env_keys(text: str, changes: dict) -> str:
    """``text`` with each existing KEY=value line set; nothing added."""
    for k, v in changes.items():
        v = str(v)
        if any(c in v for c in '"\'\\ \t') or any(ord(c) < 0x20 or ord(c) == 0x7f
                                                  for c in v):
            raise EditError(f'{k}: refusing to write {v!r} into an env file')
    lines = text.splitlines(keepends=True)
    done = set()
    for i, ln in enumerate(lines):
        if ln.lstrip().startswith('#'):
            continue
        m = _ENVLINE.match(ln)
        if m and m.group(2) in changes:
            lines[i] = f'{m.group(1)}{m.group(2)}={changes[m.group(2)]}{m.group(4) or ""}'
            done.add(m.group(2))
    missing = sorted(set(changes) - done)
    if missing:
        raise EditError(f'{", ".join(missing)}: not in the file '
                        f'(sigmond rewrites keys, never adds them)')
    return ''.join(lines)


# ---------------------------------------------------------------- the plan

@dataclass
class Change:
    key: str
    old: object
    new: object
    role: str


@dataclass
class FilePlan:
    component: str
    path: Path               # on disk (under root)
    shown: str               # as the station names it (/etc/...)
    scope: str
    fmt: str
    instance: Optional[str] = None       # display reporter id
    key: Optional[str] = None            # instance key (file stem)
    live: bool = True
    restart: tuple = ()
    changes: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    before: Optional[str] = None
    after: Optional[str] = None
    unreadable: bool = False


@dataclass
class Plan:
    station: StationIdentity
    files: list = field(default_factory=list)
    sources: dict = field(default_factory=dict)    # component -> 'deploy.toml' | 'fallback'
    notes: list = field(default_factory=list)

    def changed_files(self) -> list:
        return [f for f in self.files if f.changes and f.after is not None]

    def restart_units(self) -> list:
        from .instance import systemd_escape
        out = []
        for f in self.changed_files():
            if not f.live:
                continue
            for u in f.restart:
                if '{instance}' in u:
                    if not f.key:
                        continue
                    u = u.replace('{instance}', systemd_escape(f.key))
                if u not in out:
                    out.append(u)
        return out


def _read(path: Path):
    """(text, None) or (None, reason)."""
    try:
        return path.read_text(encoding='utf-8'), None
    except FileNotFoundError:
        return None, 'absent'
    except PermissionError:
        return None, 'unreadable as this user'
    except (OSError, UnicodeDecodeError) as e:
        return None, f'unreadable ({e})'


def _fmt(v) -> str:
    return f'{v!r}' if not isinstance(v, str) else f'"{v}"'


def retired_names(names) -> set:
    """Lower-case radiod status names for ``names`` (ids or status names)."""
    out = set()
    for n in names or ():
        n = (n or '').strip().lower()
        if n:
            out.add(n)
            if not n.endswith('.local'):
                out.add(f'{n}-status.local')
    return out


def _decide(fp: FilePlan, spec: KeySpec, concrete: str, cur, st: StationIdentity):
    """Append a Change or a note for one key (lat/lon go to _decide_position)."""
    role = spec.role
    instance_rid = fp.instance
    ph = is_placeholder(cur)
    if spec.placeholder_only and not ph:
        return
    if role == 'call':
        want = st.call
    elif role == 'reporter_id':
        want = instance_rid or st.reporter_id
    elif role == 'grid':
        want = st.grid
    else:
        want = (st.radiod_for(instance_rid, fp.component) if instance_rid
                else st.station_radiod)
    if role == 'radiod_status':
        c = cur.strip().lower() if isinstance(cur, str) else ''
        if want and c == want.lower():
            return
        if not (ph or c in st.retired_radiods):
            # A radiod name is a binding, not an identity: another radiod
            # (BEE1 recording bee1) is a choice.  Only a placeholder or a
            # name a rename retired gets replaced.
            if c in st.known_radiods:
                if instance_rid and want:
                    fp.notes.append(f'{concrete} names {cur}, a radiod this '
                                    f'station declares, but {instance_rid} is '
                                    f'bound to {want}; left as it is '
                                    f'(smd admin sources bind)')
            elif st.known_radiods:
                fp.notes.append(f'{concrete} names {cur}, a radiod this station '
                                f'does not declare; left as it is.  If a rename '
                                f'retired it: smd config reconcile '
                                f'--retired-radiod {cur}')
            return
        if not want:
            fp.notes.append(f'{concrete} = {_fmt(cur)}: '
                            + ('a placeholder' if ph else 'a retired radiod')
                            + '; no single radiod to name in its place')
            return
        fp.changes.append(Change(concrete, cur, want, role))
        return
    if want in (None, ''):
        if ph:
            fp.notes.append(f'{concrete} = {_fmt(cur)} is a placeholder, and '
                            f'the station has no {role} to fill it')
        return
    if role in ('call', 'reporter_id'):
        if not ph and isinstance(cur, str):
            if cur.strip().upper() == want.upper():
                return
            # A station-wide file may carry one receiver's own id (a legacy
            # single-instance psk on a several-receiver station): that is a
            # choice among this station's ids, not drift.
            if (role == 'reporter_id' and fp.scope == 'station'
                    and _display_id(cur).upper() in st.reporters):
                return
    elif role == 'grid':
        if not ph and isinstance(cur, str) and cur.strip().upper().startswith(want.upper()):
            return
    fp.changes.append(Change(concrete, cur, want, role))


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _decide_position(fp: FilePlan, found: list, st: StationIdentity) -> None:
    """lat and lon as ONE position: both move or neither.  A grid centre
    fills a placeholder or replaces another grid's centre, which an earlier
    grid put there; it never replaces a measured position."""
    if not found:
        return
    cur = {spec.role: (concrete, v) for spec, concrete, v in found}
    nums = {r: _num(v) for r, (_c, v) in cur.items()}
    ph = (any(n is None for n in nums.values())
          or all(n == 0 for n in nums.values()))
    shown = ', '.join(f'{c} = {_fmt(v)}' for c, v in cur.values())
    if st.lat is None:
        if ph:
            fp.notes.append(f'{shown}: a placeholder, and the station has no '
                            f'position to fill it')
        return
    want = {'lat': float(f'{st.lat:.6f}'), 'lon': float(f'{st.lon:.6f}')}
    if not ph:
        if st.precise:
            if all(abs(nums[r] - want[r]) <= POSITION_TOLERANCE_DEG for r in nums):
                return
        else:
            la0, la1, lo0, lo1 = grid_bounds(st.grid)
            inside = all((la0 <= n < la1) if r == 'lat' else (lo0 <= n < lo1)
                         for r, n in nums.items())
            kept = (nums.get('lat'), nums.get('lon'))
            if not inside and not is_grid_centre(*kept):
                if None not in kept:
                    # The file's own grid, where it agrees with the position
                    # it keeps, stays too: no grid/position hybrid.
                    for c in list(fp.changes):
                        if (c.role == 'grid' and isinstance(c.old, str)
                                and in_grid(kept[0], kept[1], c.old)):
                            fp.changes.remove(c)
                            fp.notes.append(f'{c.key} = {_fmt(c.old)} agrees '
                                            f'with the position kept; left as it is')
                fp.notes.append(
                    f'{shown}: lies outside the station grid {st.grid}; left '
                    f'as it is, since the station knows only its grid.  Give '
                    f'it a position: smd config location --from-gps, or smd '
                    f'config identity --lat --lon')
                return
            if inside:
                return
    for r, (concrete, v) in cur.items():
        fp.changes.append(Change(concrete, v, want[r], r))


def _plan_file(fp: FilePlan, decl: FileDecl, st: StationIdentity) -> None:
    text, why = _read(fp.path)
    if text is None:
        fp.unreadable = why != 'absent'
        fp.notes.append(why)
        return
    fp.before = text
    position = []
    if decl.fmt == 'env':
        vals = env_values(text)
        for spec in decl.keys:
            if spec.path in vals:
                if spec.role in ('lat', 'lon'):
                    position.append((spec, spec.path, vals[spec.path]))
                else:
                    _decide(fp, spec, spec.path, vals[spec.path], st)
    else:
        try:
            doc = tomllib.loads(text)
        except tomllib.TOMLDecodeError as e:
            fp.notes.append(f'not valid TOML ({e}); left as it is')
            return
        for spec in decl.keys:
            try:
                found = toml_values(doc, spec.path)
            except EditError as e:
                fp.notes.append(str(e))
                continue
            for concrete, cur in found:
                if spec.role in ('lat', 'lon'):
                    position.append((spec, concrete, cur))
                else:
                    _decide(fp, spec, concrete, cur, st)
    _decide_position(fp, position, st)
    if not fp.changes:
        return
    edits = {c.key: c.new for c in fp.changes}
    try:
        fp.after = (set_env_keys(text, edits) if decl.fmt == 'env'
                    else set_toml_keys(text, edits))
    except EditError as e:
        fp.notes.append(f'cannot rewrite: {e}')
        fp.after = None


def _instance_matches(decl: FileDecl, root: Path, skip: set):
    """[(real path, shown path, key)] for an instance declaration."""
    pattern = str(root / decl.path.lstrip('/'))
    head, _, tail = pattern.partition('{instance}')
    out = []
    for p in sorted(glob.glob(glob.escape(head) + '*' + glob.escape(tail))):
        real = Path(p)
        if real in skip or not real.is_file() or real.is_symlink():
            continue
        key = p[len(head):len(p) - len(tail)]
        if not key or '/' in key or key.startswith('.'):
            continue
        out.append((real, '/' + str(real.relative_to(root)), key))
    return out


def _toml_reporter(path: Path) -> Optional[str]:
    text, _ = _read(path)
    if text is None:
        return None
    try:
        inst = tomllib.loads(text).get('instance')
    except tomllib.TOMLDecodeError:
        return None
    rid = inst.get('reporter_id') if isinstance(inst, dict) else None
    return _display_id(rid) if isinstance(rid, str) and rid.strip() else None


def plan(root: Path = Path('/'), base: Optional[Path] = None,
         components: Optional[list] = None, retired_radiods=()) -> Plan:
    """Every declared key that differs from the station, and the edits.
    ``retired_radiods`` names radiods a rename retired (ids or status
    names); a client still naming one moves to the radiod it should read."""
    root = Path(root)
    base = Path(base) if base is not None else root / DEFAULT_BASE.relative_to('/')
    st = station_identity(root)
    st.retired_radiods = retired_names(retired_radiods)
    pl = Plan(st, notes=list(st.notes))
    names = components or declared_components(base)
    for comp in names:
        try:
            decls, source = load_declarations(comp, base)
        except DeclarationError as e:
            pl.notes.append(f'{e}; using sigmond\'s fallback declaration')
            decls, source = list(FALLBACK.get(comp, [])), 'fallback'
        if not decls:
            continue
        pl.sources[comp] = source
        station_paths = {root / d.path.lstrip('/') for d in decls
                         if d.scope == 'station'}
        comp_files = []
        reporters_by_key = {}
        inst_toml = [d for d in decls if d.scope == 'instance' and d.fmt == 'toml']
        inst_env = [d for d in decls if d.scope == 'instance' and d.fmt == 'env']
        for d in inst_toml + inst_env:
            for real, shown, key in _instance_matches(d, root, station_paths):
                if d.fmt == 'toml':
                    rid = _toml_reporter(real)
                    if rid is None:
                        continue            # not an instance file
                    reporters_by_key[key] = rid
                else:
                    rid = reporters_by_key.get(key)
                fp = FilePlan(comp, real, shown, 'instance', d.fmt,
                              instance=rid, key=key, restart=d.restart)
                if rid is None:
                    fp.notes.append(f'no [instance] reporter_id names instance '
                                    f'{key}; left as it is')
                elif rid.upper() not in st.reporters:
                    fp.notes.append(
                        f'instance {rid} is not one of this station\'s '
                        f'receivers ({", ".join(sorted(st.reporters)) or "none"}); '
                        f'left as it is: rekey it or retire it '
                        f'(smd admin instance)')
                else:
                    _plan_file(fp, d, st)
                comp_files.append(fp)
        has_instances = bool(reporters_by_key)
        for d in decls:
            if d.scope != 'station':
                continue
            real = root / d.path.lstrip('/')
            fp = FilePlan(comp, real, d.path, 'station', d.fmt,
                          restart=d.restart, live=not has_instances)
            _plan_file(fp, d, st)
            if fp.notes == ['absent']:
                continue
            if not fp.live and fp.changes:
                fp.notes.append('per-instance files exist, so no unit reads this '
                                'one now; kept in step as the seed for a new instance')
            comp_files.insert(0, fp)
        pl.files += comp_files
    return pl


# ---------------------------------------------------------------- apply

@dataclass
class ApplyResult:
    written: list = field(default_factory=list)
    backup_dir: Optional[Path] = None
    restarted: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    restart_rc: Optional[int] = None


def _default_run(argv) -> int:
    return subprocess.run(argv, check=False).returncode


def _open_dir(parent_fd: int, name: str, *, private: bool) -> int:
    """Open (creating if missing) directory ``name`` under ``parent_fd``,
    never through a symlink.  ``private``: mode 0700 and owned by us."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        os.mkdir(name, 0o700 if private else 0o755, dir_fd=parent_fd)
    except FileExistsError:
        pass
    try:
        fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as e:
        raise OSError(e.errno, f'backup directory component {name!r} is not '
                      f'a plain directory (a symlink?); refusing') from None
    if private:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            os.close(fd)
            raise OSError(f'backup directory component {name!r} belongs to '
                          f'uid {st.st_uid}, not us; refusing')
        os.fchmod(fd, 0o700)
    return fd


def _write_backup(root: Path, stamp: str, shown: str, text: str) -> None:
    """Copy ``text`` to <root>/var/lib/sigmond/reconcile-backup/<stamp>/<shown>,
    walking each directory by descriptor with O_NOFOLLOW: no component may
    be a symlink, and from reconcile-backup down each is ours, mode 0700."""
    fds = [os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)]
    try:
        parts = BACKUP_DIR.split('/')               # var lib sigmond reconcile-backup
        rel = [p for p in shown.strip('/').split('/') if p]
        if not rel or any(p in ('.', '..') for p in rel):
            raise OSError(f'{shown}: not a plain path')
        dirs = parts + [stamp] + rel[:-1]
        for i, name in enumerate(dirs):
            fds.append(_open_dir(fds[-1], name, private=i >= len(parts) - 1))
        fd = os.open(rel[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                     | os.O_CLOEXEC, 0o600, dir_fd=fds[-1])
        with os.fdopen(fd, 'w', encoding='utf-8') as out:
            out.write(text)
    finally:
        for d in fds:
            os.close(d)


def apply(pl: Plan, root: Path = Path('/'), *, run: Optional[Callable] = None,
          restart: bool = True, stamp: Optional[str] = None) -> ApplyResult:
    """Write each changed file (after a backup), then try-restart the units
    whose files changed.  A file that changed since the plan is skipped."""
    from .safe_write import rewrite_owned
    root = Path(root)
    run = run or _default_run
    res = ApplyResult()
    todo = pl.changed_files()
    if not todo:
        return res
    stamp = stamp or datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    res.backup_dir = root / BACKUP_DIR / stamp
    done = []
    for f in todo:
        try:
            _write_backup(root, stamp, f.shown, f.before)

            def edit(cur, f=f):
                if cur != f.before:
                    raise EditError('the file changed since the plan was made; '
                                    'run reconcile again')
                return f.after
            rewrite_owned(f.path, edit, mode=None, keep_owner=True)
            res.written.append(f.shown)
            done.append(f)
        except (OSError, EditError) as e:
            res.errors.append(f'{f.shown}: {e}')
    if restart:
        sub = Plan(pl.station, files=done)
        units = sub.restart_units()
        if units:
            res.restart_rc = run(['systemctl', 'try-restart', *units])
            res.restarted = units
    return res


# ---------------------------------------------------------------- reports

@dataclass
class Drift:
    files_out_of_step: int = 0
    items: list = field(default_factory=list)          # one line per file
    placeholders: list = field(default_factory=list)
    unreadable: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    station_notes: list = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not (self.files_out_of_step or self.placeholders or self.notes
                    or self.station_notes)


#: A coordinate in a sentence: 38.93, -92.123456.
_COORDINATE = re.compile(r'(?<![\w.])-?\d{1,3}\.\d{2,}(?![\w.])')


def without_position(text: str) -> str:
    return _COORDINATE.sub('(hidden)', text)


def _changed(c) -> str:
    if c.role in ('lat', 'lon'):
        return f'{c.key} is not the station\'s'
    return f'{c.key} {_fmt(c.old)} -> {_fmt(c.new)}'


def drift(root: Path = Path('/'), base: Optional[Path] = None) -> Drift:
    """Read-only: which clients disagree with the station, and placeholders.

    `smd validate` prints these lines and the station's web page shows them to
    anyone, so no position appears here.  `smd config reconcile` prints one."""
    pl = plan(root, base)
    d = Drift(station_notes=[without_position(n) for n in pl.notes])
    for f in pl.files:
        if f.unreadable:
            d.unreadable.append(f.shown)
            continue
        for c in f.changes:
            if is_placeholder(c.old) or (c.role in ('lat', 'lon') and c.old == 0):
                d.placeholders.append(f'{f.component} {f.shown}: {c.key} = {_fmt(c.old)}')
        if f.changes:
            d.files_out_of_step += 1
            d.items.append(f'{f.component} {f.shown}: '
                           + ', '.join(_changed(c) for c in f.changes))
        for n in f.notes:
            if n not in ('absent',) and 'seed for a new instance' not in n:
                d.notes.append(f'{f.component} {f.shown}: {without_position(n)}')
    return d


def render_plan(pl: Plan, root: Path = Path('/'), *, applied: Optional[ApplyResult] = None) -> str:
    st = pl.station
    out = []
    mode = 'applied' if applied else 'dry run: nothing changes'
    out.append(f'smd config reconcile ({mode})')
    out.append(f'  station:  call {st.call or "-"}, reporter {st.reporter_id or "-"}, '
               f'grid {st.grid or "-"}')
    out.append(f'  position: {st.describe_position()}')
    out.append(f'  radiod:   {st.station_radiod or "(several, or none: per instance)"}')
    for n in pl.notes:
        out.append(f'  note: {n}')
    out.append('')
    changed = 0
    for f in pl.files:
        notes = [n for n in f.notes if n != 'absent']
        if not f.changes and not notes:
            continue
        who = f' (instance {f.instance})' if f.instance else ''
        src = pl.sources.get(f.component, '')
        out.append(f'{f.component}  {f.shown}{who}  [{src}]')
        for c in f.changes:
            out.append(f'  {c.key:<24} {_fmt(c.old)} -> {_fmt(c.new)}')
        for n in notes:
            out.append(f'  note: {n}')
        if f.changes and f.after is not None:
            changed += 1
            diff = difflib.unified_diff(
                f.before.splitlines(keepends=True), f.after.splitlines(keepends=True),
                fromfile=f.shown, tofile=f'{f.shown} (reconciled)', n=1)
            out += ['    ' + ln.rstrip('\n') for ln in diff]
        out.append('')
    if not changed:
        out.append('every declared client key agrees with the station.')
        return '\n'.join(out) + '\n'
    units = pl.restart_units()
    if applied is None:
        out.append(f'{changed} file(s) would change; a backup goes to '
                   f'/{BACKUP_DIR}/<UTC>/ first.')
        out.append('would restart (only if running): '
                   + (' '.join(units) if units else 'nothing'))
        quiet = sorted({f.component for f in pl.changed_files()
                        if f.live and not f.restart})
        if quiet:
            out.append(f'not restarted: {", ".join(quiet)} (the change counts '
                       f'from its next restart; reconcile never restarts the '
                       f'timing recorder)')
        out.append('apply with: smd config reconcile --apply')
    else:
        out.append(f'wrote {len(applied.written)} file(s); backup in '
                   f'/{applied.backup_dir.relative_to(root)}' if applied.backup_dir
                   else 'wrote nothing')
        for e in applied.errors:
            out.append(f'ERROR: {e}')
        out.append('restarted (if running): '
                   + (' '.join(applied.restarted) if applied.restarted else 'nothing'))
    return '\n'.join(out) + '\n'
