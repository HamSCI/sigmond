"""`smd setup` -- the four steps that take a new station to its first upload.

Configure, sensors, data in the local store, uploads.  This module answers
"where does each step stand?" as plain data; `smd setup status` prints it and
station-web draws the same document (snapshot `setup`), so the browser and the
keyboard never disagree.

Rules it keeps:

* Step 3 reads what the recorders STORED, never whether a program runs
  (fault class 7: healthy programs with empty output).
* The page is open to anyone on the network, so nothing here carries an exact
  position.  The grid square alone appears.
* sink.db holds millions of rows: a grouped count took 80 s on AC0G-B4.  Only
  the newest TAIL_ROWS of a table are read, through its (db, table, id) index.
* An empty band and a disconnected antenna look alike from here.  The antenna
  line says what was heard and claims no more.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence

from .commands import check
from .commands.check import ABSENT, FAIL, OK, WAIT, Line

SCHEMA = 1
SETUP_FILE = Path('/var/lib/sigmond/setup.json')
# Starts with check.NEW_STATION, so every reader that knows a new station by
# its reason still knows this one.
CONFIRMED_REASON = ('new station: name and place confirmed; storing and sending '
                    'nothing until someone runs smd sink upload')

TAIL_ROWS = 500
WINDOW_S = 15 * 60
USB = Path('/sys/bus/usb/devices')
RX888 = ('04b4', {'00f1', '00f0', '00bc'})
RX888_BOOT = '00f3'
USB3_MBPS = 5000
GPSDO_FRESH_S = 60
AUTHORITY = Path('/run/hf-timestd/authority.json')
AUTHORITY_FRESH_S = 120
CHIRP_DIR = Path('/var/lib/chirp-recorder')
HFDL_DIR = Path('/var/lib/hfdl-recorder')
QUIET_S = 60 * 60
# The Earth's field runs from about 22,000 to 67,000 nT.  Iron nearby bends
# it, so the bounds stand wider: they catch a broken reading, not a poor site.
FIELD_NT = (15_000, 80_000)

TIERS = {
    'T6': 'a GPS pulse injected at the receiver input',
    'T5': 'a GPS receiver on USB',
    'T4': 'a GPS time server on the network',
    'T3': 'the time stations received by radio',
    'T2': 'time servers on the internet',
    'T1': 'a steady oscillator, coasting from its last good time',
}


@dataclass
class SetupEnv:
    """What the steps may look at; the tests fill it with fakes."""
    check: Any
    profile: Callable[[], Any]                      # SiteProfile or None
    identity: Callable[[], Any]                     # client_identity.StationIdentity
    misfits: Callable[[], List[str]]                # settings that name another station
    psws: Callable[[], dict]                        # {'key': bool, 'verified': bool}
    confirmed: Callable[[], Optional[dict]]
    usb: Callable[[], List[dict]]                   # [{'vid','pid','speed'}]
    gpsdo: Callable[[], List[dict]]
    authority: Callable[[], Optional[dict]]
    rows: Callable[[str, str], Optional[List[tuple]]]   # newest first: (epoch, payload)
    local_radiod: Callable[[], bool]
    newest: Callable[[Path, str], Optional[float]]
    mag_samples: Callable[[], List[dict]]
    grape_gaps: Callable[[], Optional[dict]]
    appliance: Callable[[], bool] = lambda: False   # installed from our image


# ------------------------------------------------------------------ probes

def usb_devices(root: Path = USB) -> List[dict]:
    out = []
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return out
    for name in names:
        d = {}
        try:
            for key, f in (('vid', 'idVendor'), ('pid', 'idProduct'), ('speed', 'speed')):
                d[key] = (root / name / f).read_text().strip().lower()
        except OSError:
            continue
        out.append(d)
    return out


def _epoch(text) -> Optional[float]:
    return check._parse_ts(text)


def tail_rows(db_path: Optional[str], target_db: str, table: str,
              limit: int = TAIL_ROWS) -> Optional[List[tuple]]:
    """The newest rows of one sink table, newest first, as (epoch, payload).
    None when there is no store to read; [] when the table holds nothing."""
    if not db_path or not os.path.exists(db_path):
        return None
    conn = sqlite3.connect(f'file:{db_path}?mode=ro', uri=True, timeout=5)
    try:
        got = conn.execute(
            'SELECT queued_at, payload_json FROM pending_uploads WHERE target_db = ? '
            'AND target_table = ? ORDER BY id DESC LIMIT ?', (target_db, table, limit)).fetchall()
    finally:
        conn.close()
    out = []
    for at, payload in got:
        try:
            p = json.loads(payload)
        except ValueError:
            continue
        t = _epoch(at)
        if isinstance(p, dict) and t is not None:
            out.append((t, p))
    return out


def newest_under(root: Path, pattern: str) -> Optional[float]:
    best = None
    try:
        for p in root.glob(pattern):
            try:
                m = p.stat().st_mtime
            except OSError:
                continue
            best = m if best is None else max(best, m)
    except OSError:
        return None
    return best


def read_confirmed(path: Path = SETUP_FILE) -> Optional[dict]:
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    got = doc.get('confirmed') if isinstance(doc, dict) else None
    return got if isinstance(got, dict) else None


def _authority(path: Path = AUTHORITY) -> Optional[dict]:
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


# Programs whose records leave the station.  A wrong name in any other
# program's settings, or in one that is switched off, reaches nobody
# (AC0G-B4 keeps unused hf-tec and superdarn-sounder templates).
SENDERS = ('chirp-recorder', 'codar-sounder', 'hamsci-physics', 'hf-tec', 'hf-timestd',
           'hfdl-recorder', 'mag-recorder', 'meteor-scatter', 'psk-recorder',
           'superdarn-sounder', 'wspr-recorder')
IDENTITY_ROLES = ('call', 'grid', 'lat', 'lon', 'reporter')


def misfits(plan, enabled: Sequence[str]) -> List[str]:
    """What the running senders' settings get wrong about who and where this
    station is, one sentence a program.  No position appears."""
    out = {}
    for f in plan.files:
        if f.component not in SENDERS or f.component not in enabled or not f.live:
            continue
        for c in f.changes:
            if c.role in IDENTITY_ROLES:
                what = 'position' if c.role in ('lat', 'lon') else \
                    f'{c.key} = {str(c.old) or "nothing"}'
                out.setdefault(f.component, {})[what] = None
    return [f'{comp} has the wrong {", ".join(whats)}.  See: smd config reconcile'
            for comp, whats in sorted(out.items())]


def grape_gaps(env: check.Env) -> Optional[dict]:
    """Missing samples in each channel's newest finished file, from the note
    hf-timestd writes beside it: {'channels', 'missing', 'expected'}."""
    cfg = env.timestd_config()
    if not cfg:
        return None
    channels, missing, expected = 0, 0, 0
    for ch in check.grape_channels(cfg):
        for root in check.grape_roots(cfg):
            days = [root / ch / datetime.fromtimestamp(env.now - b * 86400, tz=timezone.utc)
                    .strftime('%Y%m%d') for b in (0, 1)]
            notes = next((n for n in ([d / x for x in env.reader.listdir(d) or []
                                       if x.endswith('.json')] for d in days) if n), None)
            if not notes:
                continue
            try:
                doc = json.loads(env.reader.tail(notes[-1], 1024 * 1024) or '')
                want, have = int(doc['samples_expected']), int(doc['samples_written'])
                gone = int(doc.get('gap_samples') or 0) + max(0, want - have)
            except (ValueError, KeyError, TypeError):
                continue
            channels, missing, expected = channels + 1, missing + gone, expected + want
    return {'channels': channels, 'missing': missing, 'expected': expected} if channels else None


def default_env() -> SetupEnv:
    from . import client_identity, hardware, psws
    from .hamsci_sink import writer as sink_writer
    from .provenance import is_appliance_install
    from .site_profile import SITE_PROFILE_PATH, load_site_profile
    env = check.default_env()

    def profile():
        return load_site_profile(SITE_PROFILE_PATH) if SITE_PROFILE_PATH.exists() else None

    def psws_state():
        station = getattr(profile(), 'psws_station_id', '') or ''
        return {'key': psws._exists(Path(psws.host_key() + '.pub')),
                'verified': bool(station) and psws.is_verified(station)}

    def wrong():
        from .paths import TOPOLOGY_PATH
        from .topology import load_topology
        return misfits(client_identity.plan(), load_topology(TOPOLOGY_PATH).enabled_components())

    def rows(db, table):
        return tail_rows(sink_writer.sink_path(), db, table)

    return SetupEnv(
        check=env, profile=profile, identity=client_identity.station_identity,
        misfits=wrong, psws=psws_state, confirmed=read_confirmed,
        usb=usb_devices, gpsdo=hardware._gpsdo_reports, authority=_authority, rows=rows,
        local_radiod=lambda: env.installed('ka9q-radio'), newest=newest_under,
        mag_samples=lambda: check.last_mag_samples(env.reader, check.MAG_DIR, env.now),
        grape_gaps=lambda: grape_gaps(env), appliance=is_appliance_install)


# ------------------------------------------------------------------ step 1

FROM = {'gpsdo': 'the GPS clock', '': 'typed at the install', 'operator': 'typed at the install',
        'grid': 'typed at the install'}


def configure(env: SetupEnv) -> dict:
    prof, st = env.profile(), env.identity()
    problems = []
    if not st.call:
        problems.append('This station has no callsign.')
    if not st.reporter_id:
        problems.append('This station has no name to report under.')
    if not st.grid:
        problems.append('This station has no grid square.')
    problems += env.misfits()
    psws = env.psws()
    sid = getattr(prof, 'psws_station_id', '') or ''
    inst = {k: v for k, v in (getattr(prof, 'psws_instruments', {}) or {}).items() if v}
    if not sid:
        psws_text, psws_cmd = 'none yet (optional)', 'smd config psws --station ID'
    elif psws['verified']:
        psws_text, psws_cmd = f'{sid}; its key works', None
    elif psws['key']:
        psws_text, psws_cmd = f'{sid}; its key has not been tried', 'smd psws verify'
    else:
        psws_text, psws_cmd = f'{sid}; no key yet', 'smd psws enroll'
    # The wizard on the Proxmox host is the one documented way to correct these
    # (docs/operator/day-2.md).  Bare metal has none yet, so none is offered.
    redo = 'sigmond-setup --reconfigure' if env.appliance() else None
    facts = [
        {'name': 'Callsign', 'value': st.call or None, 'from': FROM[''],
         'command': redo},
        {'name': 'Reports as', 'value': st.reporter_id or None, 'from': FROM[''],
         'command': redo},
        {'name': 'Grid square', 'value': st.grid[:6] or None,
         'from': FROM.get(st.location_source, st.location_source or FROM['']),
         'command': None if st.location_source == 'gpsdo' else redo},
        {'name': 'Antenna', 'value': getattr(prof, 'description', '') or None, 'from': FROM[''],
         'command': redo},
        {'name': 'PSWS station', 'value': psws_text, 'from': 'the PSWS web site',
         'command': psws_cmd},
        {'name': 'PSWS instruments',
         'value': ', '.join(f'{k} {v}' for k, v in sorted(inst.items())) or 'none yet (optional)',
         'from': 'the PSWS web site',
         'command': None if inst else 'smd config psws --instrument RECORDER=ID'},
    ]
    was = env.confirmed()
    now = {'reports_as': st.reporter_id, 'grid': st.grid[:6]}
    current = bool(was) and all(was.get(k) == v for k, v in now.items())
    if was and not current:
        problems.append(f'The name or grid square changed since someone confirmed '
                        f'{was.get("reports_as")} in {was.get("grid")}.  Confirm again.')
    return {'facts': facts, 'redo_on_host': bool(redo), 'problems': problems, 'identity': now,
            'confirmed': was if current else None}


# ------------------------------------------------------------------ step 2

def receiver_line(env: SetupEnv) -> Line:
    label = 'Receiver'
    if not env.local_radiod():
        return Line(ABSENT, label, 'the radio runs on another computer')
    rx = [d for d in env.usb() if d['vid'] == RX888[0]
          and (d['pid'] in RX888[1] or d['pid'] == RX888_BOOT)]
    ce = env.check
    if not rx and ce.sdr_present() is not True:
        return Line(FAIL, label, 'not found.  Plug it into a blue USB 3 port, straight into the '
                                 'computer, with no hub')
    svc = ce.service(check.RADIOD_UNITS)
    if svc.state != 'active':
        why = check.bringup_hold(ce)
        if why or check.is_young(svc, 300):
            return Line(WAIT, label, 'found; the radio program has not started yet')
        return Line(FAIL, label, 'found, but the radio program (radiod) is not running')
    slow = [d for d in rx if _number(d['speed']) is not None and _number(d['speed']) < USB3_MBPS]
    if slow:
        return Line(FAIL, label, f'found, on a slow USB connection ({slow[0]["speed"]} Mb/s).  '
                                 f'Move it to a blue USB 3 port and check the cable')
    lost = [ln for ln in ce.journal([check.RADIOD_UNITS], 5) if any(m in ln for m in check._LOSS)]
    if lost:
        return Line(FAIL, label, 'found, but samples went missing in the last 5 minutes')
    return Line(OK, label, 'found' + (', on a fast USB port' if rx else '')
                + '; no loss reported in the last 5 minutes')


def _number(v) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def antenna_line(env: SetupEnv) -> Line:
    label = 'Antenna'
    n = sum(len(_recent(env, rows)) for rows in
            (env.rows('psk', 'spots'), env.rows('wspr', 'spots')) if rows)
    logged = check.count_psk_spots(env.check.reader, check.PSK_LOG_DIR, env.check.now)
    n = max(n, sum(logged.values()))
    if n:
        return Line(OK, label, f'signals heard: at least {n} decoded in the last 15 minutes')
    return Line(WAIT, label, 'nothing decoded in the last 15 minutes.  A quiet band and a loose '
                             'cable look the same from here, so check the cable')


def _atleast(n: int) -> str:
    return f'{n} or more' if n >= TAIL_ROWS else str(n)


def gps_lines(env: SetupEnv) -> List[Line]:
    label = 'GPS clock'
    reports = env.gpsdo()
    if not reports:
        return [Line(ABSENT, label, 'none found.  The station works without one, with less '
                                    'exact frequencies and times')]
    out = []
    for r in reports:
        h = r.get('health') or {}
        name = label if len(reports) == 1 else \
            f'{label} {(r.get("device") or {}).get("model") or len(out) + 1}'
        at = _epoch(r.get('written_utc'))
        fix, sats = h.get('gps_fix'), h.get('sats_used')
        fixed = fix in ('2D', '3D') if fix else bool(h.get('gps_locked'))
        if at is None or env.check.now - at > GPSDO_FRESH_S:
            out.append(Line(FAIL, name, 'found earlier, but it stopped answering.  Check its '
                                        'USB cable'))
        elif h.get('antenna_ok') is False:
            out.append(Line(FAIL, name, 'its antenna or antenna cable has a fault'))
        elif not fixed:
            out.append(Line(WAIT, name, 'found; it sees too few satellites.  Move its antenna '
                                        'where it sees the sky, and allow some minutes'))
        elif h.get('pll_locked') is False:
            out.append(Line(WAIT, name, 'sees satellites; its frequency has not settled yet'))
        elif h.get('outputs_enabled') is False:
            out.append(Line(FAIL, name, 'sees satellites, but its output is switched off'))
        else:
            seen = f'sees {sats} satellites' if isinstance(sats, int) else 'sees satellites'
            out.append(Line(OK, name, f'{seen}; its frequency is locked'))
    return out


def timing_line(env: SetupEnv) -> Line:
    label = 'Timing'
    if not env.check.installed('hf-timestd'):
        return Line(ABSENT, label, 'no timing program on this station')
    doc = env.authority()
    if doc is None:
        return Line(WAIT, label, 'the timing program has not reported yet')
    at = _epoch(doc.get('utc_published'))
    if at is None or env.check.now - at > AUTHORITY_FRESH_S:
        return Line(FAIL, label, 'the timing program stopped reporting')
    tier = doc.get('t_level_active')
    if not tier:
        return Line(WAIT, label, 'no time source trusted yet')
    text = f'set by {TIERS.get(tier, tier)}'
    ns = doc.get('sigma_ns')
    if isinstance(ns, (int, float)) and ns > 0:
        size, unit = next(((s, u) for s, u in ((1e6, 'ms'), (1e3, 'microseconds'))
                           if ns >= s), (1, 'ns'))
        text += f', good to about {ns / size:.3g} {unit}'
    return Line(OK, label, text)


def magnetometer_line(env: SetupEnv) -> Line:
    got = check.mag_line(env.check)
    if got.mark == OK and got.text.startswith('no magnetometer'):
        return Line(ABSENT, 'Magnetometer', 'none on this station')
    if got.mark == OK:
        nt = field_nt(env.mag_samples())
        if nt is not None and not FIELD_NT[0] <= nt <= FIELD_NT[1]:
            return Line(FAIL, 'Magnetometer', f'readings arrive, but {nt:,.0f} nT lies outside '
                                              f'what the Earth\'s field gives')
        if nt is not None:
            return Line(OK, 'Magnetometer', f'readings arrive and change; field {nt:,.0f} nT')
    return Line(got.mark, 'Magnetometer', got.text)


def field_nt(samples: Sequence[dict]) -> Optional[float]:
    try:
        s = samples[-1]
        return math.sqrt(sum(float(s[k]) ** 2 for k in 'xyz'))
    except (IndexError, KeyError, TypeError, ValueError):
        return None


# ------------------------------------------------------------------ step 3

def _recent(env: SetupEnv, rows: Sequence[tuple]) -> list:
    return [p for t, p in rows if env.check.now - WINDOW_S <= t <= env.check.now + 60]


def _known_names(env: SetupEnv) -> set:
    st = env.identity()
    return {r.upper() for r in st.reporters} | ({st.reporter_id.upper()} if st.reporter_id
                                                else set())


def misnamed(env: SetupEnv, rows: Sequence[tuple]) -> list:
    """Names and grid squares on stored spots that this station does not carry."""
    names, grid = _known_names(env), (env.identity().grid or '').upper()[:6]
    bad = set()
    for _t, p in rows:
        who = str(p.get('reporter_id') or p.get('host_call') or '').upper()
        where = str(p.get('host_grid') or p.get('rx_grid') or '').upper()[:6]
        if who and who not in names:
            bad.add(who)
        if where and grid and not (grid.startswith(where) or where.startswith(grid)):
            bad.add(where)
    return sorted(bad)


def spots_line(env: SetupEnv, label: str, client: str, table_db: str, storing: bool) -> Line:
    if not env.check.installed(client):
        return Line(ABSENT, label, 'not on this station')
    rows = env.rows(table_db, 'spots')
    if rows is None:
        return Line(WAIT, label, 'the store does not exist yet')
    if table_db == 'psk':
        rows = [r for r in rows if str(r[1].get('mode', '')).lower() in ('ft8', 'ft4')]
    bad = misnamed(env, rows)
    if bad:
        return Line(FAIL, label, f'stored spots carry {", ".join(bad)}, which is not this '
                                 f'station\'s name and grid square')
    if not storing:
        return Line(WAIT, label, 'not stored yet; confirm step 1 and it starts')
    recent = _recent(env, rows)
    if recent:
        age = max(0.0, env.check.now - rows[0][0])
        when = 'less than a minute' if age < 60 else check.plural(check.minutes(age), 'minute')
        return Line(OK, label, f'{_atleast(len(recent))} stored in the last 15 minutes; the '
                               f'newest {when} ago, under this station\'s name')
    return Line(WAIT, label, 'none stored in the last 15 minutes.  A quiet band can do that')


def grape_line(env: SetupEnv) -> Line:
    got = check.grape_line(env.check)
    text = got.text
    if got.mark == OK:
        gaps = env.grape_gaps()
        text = text.replace('11 min', '11 minutes')
        if gaps is None:
            text += '; missing samples not counted'
        elif gaps['missing']:
            text += f'; {gaps["missing"]:,} of {gaps["expected"]:,} samples missing in the newest'
        else:
            text += '; no samples missing in the newest'
    return Line(got.mark, 'Time stations (GRAPE)', text)


def magnetometer_data_line(env: SetupEnv, sensor: Line) -> Line:
    label = 'Magnetometer'
    if sensor.mark == OK:
        return Line(OK, label, 'readings reach today\'s file')
    if sensor.mark == ABSENT:
        return Line(ABSENT, label, sensor.text)
    return Line(sensor.mark, label, 'see the sensor line above')


def heard_line(env: SetupEnv, label: str, client: str, root: Path, pattern: str) -> Line:
    if not env.check.installed(client):
        return Line(ABSENT, label, 'not on this station')
    m = env.newest(root, pattern)
    if m is None:
        return Line(WAIT, label, 'nothing heard yet; it depends on who transmits')
    age = env.check.now - m
    if age > QUIET_S:
        return Line(WAIT, label, f'nothing new for {age / 3600:.0f} h; it depends on who transmits')
    return Line(OK, label, f'stored something {check.plural(check.minutes(age), "minute")} ago')


# ------------------------------------------------------------------ step 4

DESTINATIONS = (
    ('wspr-recorder', 'WSPR spots', 'wsprdaemon.org, which passes them to wsprnet.org',
     ('wspr.cycle',)),
    ('psk-recorder', 'FT8 and FT4 spots', 'wsprdaemon.org, which passes them to pskreporter.info',
     ('wspr.cycle',)),
    ('hf-timestd', 'Time station recordings (GRAPE)', 'PSWS, once a day', ('grape.dataset',)),
    ('mag-recorder', 'Magnetometer readings', 'PSWS, once a day', ('mag.daily_zip',)),
    ('chirp-recorder', 'CODAR arrivals', 'wsprdaemon.org', ('sigmondb.arrival@chirp-recorder',)),
    ('hfdl-recorder', 'Aircraft ground stations (HFDL)', 'wsprdaemon.org',
     ('sigmondb.arrival@hfdl-recorder',)),
)


def destinations(env: SetupEnv, state: str, absent: set) -> list:
    """Each kind of data, where it goes, and when that place last took some.
    An acknowledgement older than the switch's last change proves nothing."""
    out, acks = [], []
    prof = env.profile()
    psws_ok = bool(getattr(prof, 'psws_station_id', ''))
    if state == 'upload':
        age = env.check.coordination_age_s()
        since = None if age is None else env.check.now - age
        backlog = env.check.backlog()
        if backlog.get('readable'):
            acks = [(f'{c.get("table_name")}@{str(c.get("source_id", "")).rpartition("@")[2]}',
                     str(c.get('dest_id', '')), _epoch(c.get('last_ack')))
                    for c in backlog.get('cursors', [])]
            acks = [a for a in acks if a[2] is not None and (since is None or a[2] > since)]
    for client, what, where, keys in DESTINATIONS:
        if client in absent or not env.check.installed(client):
            continue
        item = {'what': what, 'where': where, 'arrived': None}
        if where.startswith('PSWS') and not psws_ok:
            item['where'] = 'nowhere: this station has no PSWS number'
        else:
            times = [t for table, _d, t in acks if any(table.startswith(k) for k in keys)]
            if times:
                item['arrived'] = datetime.fromtimestamp(
                    max(times), tz=timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        out.append(item)
    return out


# ------------------------------------------------------------------ the whole

def _guard(label: str, fn: Callable[[], Any]) -> List[Line]:
    """One check as lines.  A crash becomes a FAIL line, never a pass."""
    try:
        got = fn()
    except check.Unreadable as exc:
        return [Line(FAIL, label, str(exc))]
    except Exception as exc:  # noqa: BLE001
        return [Line(FAIL, label, f'the check itself failed: {type(exc).__name__}')]
    return got if isinstance(got, list) else [got]


def _worst(lines: Sequence[Line]) -> str:
    marks = {ln.mark for ln in lines}
    return FAIL if FAIL in marks else WAIT if WAIT in marks else OK


def _docs(lines: Sequence[Line]) -> list:
    out = []
    for ln in lines:
        text, _sep, fix = ln.text.partition(check.FIX_SEP)
        out.append({'label': ln.label, 'mark': ln.mark, 'text': text, 'fix': fix or None})
    return out


def build(env: SetupEnv) -> dict:
    up = env.check.coordination().uploads
    state = {'discard': 'off', 'hold': 'fill'}.get(up.mode, 'upload')
    reason = (up.reason or '').strip()
    new = state != 'upload' and (reason.startswith(check.NEW_STATION)
                                 or reason.startswith(check.FIRST_INSTALL_HOLD))
    one = configure(env)
    sensors = (_guard('Receiver', lambda: receiver_line(env))
               + _guard('Antenna', lambda: antenna_line(env))
               + _guard('GPS clock', lambda: gps_lines(env))
               + _guard('Timing', lambda: timing_line(env)))
    mag = _guard('Magnetometer', lambda: magnetometer_line(env))[0]
    sensors.append(mag)
    storing = state != 'off'
    data = (_guard('FT8 and FT4', lambda: spots_line(env, 'FT8 and FT4', 'psk-recorder', 'psk',
                                                     storing))
            + _guard('WSPR', lambda: spots_line(env, 'WSPR', 'wspr-recorder', 'wspr', storing))
            + _guard('Time stations (GRAPE)', lambda: grape_line(env))
            + _guard('Magnetometer', lambda: magnetometer_data_line(env, mag))
            + _guard('CODAR', lambda: heard_line(env, 'CODAR', 'chirp-recorder', CHIRP_DIR,
                                                 '*/rows/*.jsonl'))
            + _guard('HFDL', lambda: heard_line(env, 'HFDL', 'hfdl-recorder', HFDL_DIR,
                                                '*/HFDL*.json')))
    blocked = list(one['problems'])
    if new and not one['confirmed'] and not blocked:
        blocked.append('Nobody has confirmed the name and grid square yet (step 1).')
    blocked += [f'{ln.label}: {ln.text}.' for ln in data
                if ln.mark == FAIL and ln.text.startswith('stored spots carry')]
    doubts = [ln.label for ln in sensors + data if ln.mark in (FAIL, WAIT)]
    absent = {'mag-recorder'} if mag.mark == ABSENT else set()
    return {
        'schema': SCHEMA, 'new_station': new,
        'switch': {'state': state, 'reason': reason or None},
        'configure': {**one, 'state': FAIL if one['problems'] else
                      OK if one['confirmed'] or not new else WAIT,
                      'command': 'smd setup confirm'},
        'sensors': {'state': _worst(sensors), 'lines': _docs(sensors)},
        'data': {'state': _worst(data), 'lines': _docs(data)},
        'uploads': {'state': OK if state == 'upload' else WAIT, 'blocked': blocked,
                    'doubts': list(dict.fromkeys(doubts)),
                    'destinations': destinations(env, state, absent),
                    'command': None if state == 'upload' else 'smd sink upload'},
    }


def record_confirmation(identity: dict, who: str, path: Path = SETUP_FILE,
                        now: Optional[float] = None) -> dict:
    from .safe_write import write_owned
    at = datetime.fromtimestamp(time.time() if now is None else now, tz=timezone.utc)
    got = {**identity, 'at': at.strftime('%Y-%m-%dT%H:%M:%SZ'), 'by': who}
    write_owned(path, json.dumps({'schema': SCHEMA, 'confirmed': got}, indent=1) + '\n')
    return got
