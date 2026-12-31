"""`smd path` -- where did my data stop?

One row for each client, one cell for each step its data takes: received,
decoded, stored, sent, arrived.  Read a row from the left; the first `no` shows
where the data stopped.  `smd path` prints it and station-web draws the same
document (snapshot `path`).  Design: hamsci-ops
docs/2026-12-31-data-path-design.md.

Rules it keeps:

* What nobody counts reads `unknown`, never `yes`.
* The decoders' cells carry `smd check`'s own lines, so the two never disagree.
* A lost sample is reported, not judged: the cell gives the number.
* `arrived` means the file stands in the PSWS upload directory at its full
  size, or the wsprdaemon.org gateway logged the same checksum.  Nobody tells
  us what the archives' databases hold.
* sink.db holds a million rows: a grouped count took 80 s on AC0G-B4.  Every
  read here goes through an index and stops early.
"""
from __future__ import annotations

import dataclasses
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from . import setup_status as ss
from .commands import check
from .commands.check import ABSENT, FAIL, OK, Line

SCHEMA = 1
STEPS = ('received', 'decoded', 'stored', 'sent', 'arrived')
YES, NO, WAITING, UNKNOWN, UNUSED, BLOCKED = 'yes', 'no', 'wait', 'unknown', 'unused', 'blocked'

HOUR, DAY = 3600.0, 86400.0
QUALITY_FRESH_S = 180
DAILY_GRACE_S = 12 * HOUR           # a finished day goes the night after
FAILING_S = 30 * 60                 # a try that failed gets this long to come good
CHECKED_FRESH_S = 2 * DAY           # hs-uploader checks arrival once a day
UPLOADS_DB = Path('/var/lib/hs-uploader/watermarks.db')
INTEGRITY_DIR = Path('/var/lib/sigmond/integrity')
VTEC_DB = Path('/var/lib/timestd/phase2/timestd.db')
NOT_COUNTED = 'nobody counts its samples yet'
LOGS_TAIL = 4 * 1024 * 1024

# The service that takes in each client's data.
UNITS = {'psk-recorder': 'psk-recorder@*.service', 'wspr-recorder': 'wspr-recorder@*.service',
         'meteor-scatter': 'meteor-scatter@*.service',
         'hf-timestd': 'timestd-core-recorder.service',
         'chirp-recorder': 'chirp-recorder@*.service', 'hfdl-recorder': 'hfdl-recorder@*.service',
         'mag-recorder': 'mag-recorder.service', 'hamsci-physics': 'hamsci-physics-vtec.service'}
RUNS = ('active', 'activating')

# What each client's tally counts: (database, table, producer) in the store.
TALLY_KEYS = {
    'psk-recorder': ('psk', 'spots', 'psk-recorder'),
    'wspr-recorder': ('wspr', 'spots', 'wspr-recorder'),
    'meteor-scatter': ('psk', 'spots', 'meteor-scatter'),
    'hfdl-recorder': ('hfdl', 'squitter_timing', 'hfdl-recorder'),
}
# Outside /var/lib/sigmond, which every recorder's account may write to: the
# root job must not follow a link one of them left.
TALLY_FILE = Path('/var/lib/sigmond-tally/hourly.jsonl')
TALLY_KEEP_S = 30 * DAY
TALLY_DAYS = 7


# ------------------------------------------------------------------ cells

def cell(state: str, text: str, at: Optional[float] = None, fix: Optional[str] = None,
         **more) -> dict:
    return {'state': state, 'text': text, 'at': iso(at), 'fix': fix, **more}


def iso(t: Optional[float]) -> Optional[str]:
    return None if t is None else datetime.fromtimestamp(t, timezone.utc).strftime(
        '%Y-%m-%dT%H:%M:%SZ')


def clock(t: float, now: float) -> str:
    """'02:01Z' today, '12-30 02:14Z' on another day."""
    d = datetime.fromtimestamp(t, timezone.utc)
    same = int(t // DAY) == int(now // DAY)
    return d.strftime('%H:%MZ' if same else '%m-%d %H:%MZ')


def from_line(line: Line) -> dict:
    """A `smd check` line as a cell."""
    text, _sep, fix = line.text.partition(check.FIX_SEP)
    state = {OK: YES, FAIL: NO, ABSENT: UNUSED}.get(line.mark, WAITING)
    return cell(state, text, fix=fix or None)


# ------------------------------------------------------------------ probes

@dataclass
class PathEnv:
    """What the steps may look at; the tests fill it with fakes."""
    check: Any
    switch: Callable[[str], Optional[str]]              # client -> upload | fill | off
    sends: Callable[[], Optional[Dict[str, dict]]]      # read_sends()
    newest: Callable[[str, str, str], Optional[float]]  # newest stored row, epoch
    quality: Callable[[str], Optional[dict]]            # the client's quality.json
    vtec: Callable[[], Optional[float]]
    machine: Callable[[], Optional[dict]]
    tally: Callable[[], List[dict]]
    chirp: Callable[[], Optional[dict]]                 # {'at', 'arrivals'}
    hfdl: Callable[[], Optional[dict]]                  # {'at', 'messages'}
    # the end of the newest finished UTC day a daily uploader has data for
    finished: Callable[[str], Optional[float]] = lambda client: None
    # False when `smd disable` took the client out of topology; None unread
    enabled: Callable[[str], Optional[bool]] = lambda client: None


def _ro(path) -> sqlite3.Connection:
    return sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)


def newest_row(db_path: Optional[str], db: str, table: str, producer: str) -> Optional[float]:
    """When the newest row of one producer was stored, through the store's
    (db, table, producer, id) index.  None when it holds none.  The install
    makes an empty file, and the first row stored makes the table."""
    if not db_path or not os.path.exists(db_path):
        return None
    conn = _ro(db_path)
    try:
        got = conn.execute(
            'SELECT queued_at FROM pending_uploads WHERE target_db = ? AND target_table = ? '
            'AND producer = ? ORDER BY id DESC LIMIT 1', (db, table, producer)).fetchone()
    except sqlite3.OperationalError as exc:
        if 'no such table' not in str(exc):
            raise
        got = None
    finally:
        conn.close()
    return check._parse_ts(got[0]) if got else None


def read_sends(path: Path, now: float) -> Optional[Dict[str, dict]]:
    """{pipeline: {'acked': epoch, 'day': sends in 24 h, 'error': text of a
    failure newer than the last success, 'failing': the first such failure,
    'confirmed': when the newest upload seen to arrive was sent, 'checked': when anyone last looked, 'unchecked':
    sent since and not looked at}}.  None when the store cannot be read."""
    out: Dict[str, dict] = {}

    def at(pipeline):
        return out.setdefault(pipeline, {'acked': None, 'day': 0, 'error': None, 'failing': None,
                                         'confirmed': None, 'checked': None, 'unchecked': 0})
    try:
        conn = _ro(path)
    except sqlite3.Error:
        return None
    try:
        # attempts keeps the last 10,000 sends; last_send outlives it.
        for pipe, ts in conn.execute("SELECT pipeline, ts FROM last_send "
                                     "WHERE outcome = 'acked'"):
            at(pipe)['acked'] = check._parse_ts(ts)
        for pipe, ts, n in conn.execute(
                "SELECT pipeline, MAX(ts), SUM(ts >= ?) FROM attempts WHERE outcome = 'acked' "
                "GROUP BY pipeline", (datetime.fromtimestamp(now - DAY, timezone.utc).isoformat(),)):
            got, t = at(pipe), check._parse_ts(ts)
            got['day'] = n or 0
            got['acked'] = max(x for x in (got['acked'], t, 0.0) if x is not None) or None
        # A partial_ack sent something: it is no failure.
        failed = "outcome NOT IN ('acked', 'partial_ack')"
        for pipe, ts, error in conn.execute(
                f"SELECT pipeline, MAX(ts), error FROM attempts WHERE {failed} "
                "GROUP BY pipeline").fetchall():
            got, t = at(pipe), check._parse_ts(ts)
            if t is not None and (got['acked'] is None or t > got['acked']):
                got['error'] = (error or 'no reason given').splitlines()[0][:160]
                after = datetime.fromtimestamp(got['acked'] or 0, timezone.utc).isoformat()
                got['failing'] = check._parse_ts(conn.execute(
                    f"SELECT MIN(ts) FROM attempts WHERE {failed} AND pipeline = ? AND ts > ?",
                    (pipe, after)).fetchone()[0])
        try:
            for pipe, confirmed, checked, waiting in conn.execute(
                    "SELECT pipeline, MAX(CASE WHEN checked_at <> '' AND check_verdict = 'arrived' "
                    "THEN sent_at END), MAX(checked_at), SUM(checked_at = '') "
                    "FROM deliveries GROUP BY pipeline"):
                at(pipe).update(confirmed=check._parse_ts(confirmed),
                                checked=check._parse_ts(checked), unchecked=waiting or 0)
        except sqlite3.OperationalError as exc:
            if 'no such' not in str(exc):       # an hs-uploader older than the check
                raise
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    return out


def read_quality(client: str, root: Path = Path('/run')) -> Optional[dict]:
    """The stream-quality file a client writes once a minute (hf-timestd
    today; tasks/plan-stream-quality-surface.md)."""
    try:
        doc = json.loads((root / client / 'quality.json').read_text())
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) and isinstance(doc.get('recorders'), list) else None


def newest_vtec(path: Path = VTEC_DB) -> Optional[float]:
    if not path.exists():
        return None
    try:
        conn = _ro(path)
    except sqlite3.Error:
        return None
    try:
        got = conn.execute('SELECT unix_timestamp FROM L3_gnss_vtec '
                           'ORDER BY rowid DESC LIMIT 1').fetchone()
    except sqlite3.OperationalError as exc:
        if 'no such table' in str(exc):
            return None
        raise
    finally:
        conn.close()
    return float(got[0]) if got and got[0] is not None else None


def _json_lines(text: Optional[str]) -> List[dict]:
    out = []
    for ln in (text or '').splitlines():
        try:
            d = json.loads(ln)
        except ValueError:                      # a half line at either end
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


# What the machine lost before any client saw the samples, by stage of the
# integrity record.  Samples, blocks and packets never add up to one number.
MACHINE_LOSS = (('usb', 'failed_samples', 'samples lost on USB'),
                ('fft', 'garbled_blocks', 'damaged blocks'),
                ('sending', 'sndbuf_errors', 'packets not sent'),
                ('wire', 'udp_in_errors', 'packets lost on the network'),
                ('receive_queue', 'rcvbuf_errors', 'packets dropped at a full queue'))


def machine_loss(reader, now: float, root: Path = INTEGRITY_DIR) -> Optional[dict]:
    """The last hour of the machine's own loss record, or None without one."""
    minutes, lost = 0, {}
    for back in (1, 0):
        day = datetime.fromtimestamp(now - back * HOUR, timezone.utc).strftime('%Y%m%d')
        if back and day == datetime.fromtimestamp(now, timezone.utc).strftime('%Y%m%d'):
            continue
        for row in _json_lines(reader.tail(root / f'{day}.jsonl', LOGS_TAIL)):
            t = check._parse_ts(row.get('utc'))
            if row.get('kind') != 'machine' or t is None or not now - HOUR <= t <= now + 60:
                continue
            minutes += 1
            for stage, key, words in MACHINE_LOSS:
                n = ((row.get('stages') or {}).get(stage) or {}).get(key)
                if isinstance(n, (int, float)) and n:
                    lost[words] = lost.get(words, 0) + int(n)
    return {'minutes': minutes, 'lost': [{'what': w, 'count': n} for w, n in lost.items()]} \
        if minutes else None


def chirp_rows(reader, now: float, root: Path = ss.CHIRP_DIR) -> Optional[dict]:
    """The newest row chirp-recorder wrote and its arrivals in ten minutes."""
    newest, arrivals = None, 0
    for rx in reader.listdir(root) or []:
        for back in (0, 1):
            name = datetime.fromtimestamp(now - back * DAY, timezone.utc).strftime('%Y-%m-%d.jsonl')
            try:
                text = reader.tail(root / rx / 'rows' / name, LOGS_TAIL // 4)
            except NotADirectoryError:              # a plain file beside the receivers
                break
            for row in _json_lines(text):
                t = check._parse_ts(row.get('time'))
                if t is None:
                    continue
                newest = t if newest is None else max(newest, t)
                arrivals += row.get('table') == 'arrival' and now - 600 <= t <= now + 60
    return None if newest is None else {'at': newest, 'arrivals': arrivals}


def hfdl_rows(reader, now: float, root: Path = ss.HFDL_DIR) -> Optional[dict]:
    """The newest message in hfdl-recorder's live files and the last hour's."""
    newest, messages = None, 0
    for rx in reader.listdir(root) or []:
        try:
            names = reader.listdir(root / rx) or []
        except NotADirectoryError:
            continue
        for name in names:
            if not re.fullmatch(r'HFDL\d+\.json', name):
                continue
            for row in _json_lines(reader.tail(root / rx / name, LOGS_TAIL // 4)):
                t = ((row.get('hfdl') or {}).get('t') or {}).get('sec')
                if not isinstance(t, (int, float)):
                    continue
                newest = t if newest is None else max(newest, t)
                messages += now - HOUR <= t <= now + 60
    return None if newest is None else {'at': newest, 'messages': messages}


def finished_day(env: check.Env, client: str) -> Optional[float]:
    """The end of the newest finished UTC day this station holds data for, of
    the two that upload once a day.  None when the last week holds none."""
    today = env.now // DAY
    if client == 'mag-recorder':
        names = set(env.reader.listdir(check.MAG_DIR) or [])
        held = lambda d: f'samples-{d:%Y-%m-%d}.jsonl' in names
    else:
        cfg = env.timestd_config() or {}
        dirs = [root / ch for root in check.grape_roots(cfg) for ch in check.grape_channels(cfg)]
        held = lambda d: any(env.reader.newest_mtime(x / f'{d:%Y%m%d}', check.GRAPE_CHUNK_SUFFIX)
                             is not None for x in dirs)
    for back in range(1, 8):
        if held(datetime.fromtimestamp((today - back) * DAY, timezone.utc)):
            return (today - back + 1) * DAY
    return None


def _enabled(client: str) -> Optional[bool]:
    from .topology import TOPOLOGY_PATH, load_topology
    try:
        comp = load_topology().components.get(client) if Path(TOPOLOGY_PATH).exists() else None
    except Exception:                               # noqa: BLE001 -- unread is not off
        return None
    return None if comp is None else bool(comp.enabled)


def _switches(env: check.Env) -> Callable[[str], Optional[str]]:
    """What hs-uploader itself says each client's switch reads, asked once."""
    from . import sink_state
    got: list = []

    def switch(client: str) -> Optional[str]:
        if not got:
            got.append(sink_state.read_state())
        st = got[0]
        if st is not None and client in st.clients:
            return st.clients[client].effective
        # No file of its own, or an hs-uploader too old to say: the site's.
        return {'discard': 'off', 'hold': 'fill', 'upload': 'upload'}.get(
            env.coordination().uploads.mode)
    return switch


def default_env() -> PathEnv:
    from .hamsci_sink import writer as sink_writer
    env, seen = check.default_env(), {}
    real_journal, real_backlog = env.journal, env.backlog

    def once(key, fn):                          # two steps ask the same thing
        if key not in seen:
            seen[key] = fn()
        return seen[key]

    env = dataclasses.replace(
        env, journal=lambda units, mins: once((tuple(units), mins),
                                              lambda: real_journal(units, mins)),
        backlog=lambda: once('backlog', real_backlog))
    return PathEnv(
        check=env, switch=_switches(env),
        sends=lambda: once('sends', lambda: read_sends(UPLOADS_DB, env.now)),
        newest=lambda db, table, producer: newest_row(sink_writer.sink_path(), db, table, producer),
        quality=read_quality, vtec=newest_vtec,
        machine=lambda: machine_loss(env.reader, env.now),
        tally=read_tally, chirp=lambda: once('chirp', lambda: chirp_rows(env.reader, env.now)),
        hfdl=lambda: once('hfdl', lambda: hfdl_rows(env.reader, env.now)),
        finished=lambda client: finished_day(env, client), enabled=_enabled)


# ------------------------------------------------------------------ received

def early(env: PathEnv, client: str, window_s: float) -> Optional[str]:
    """Why nothing can be expected of a client yet, or None: bring-up holds
    it, no SDR is plugged in, or it started less than `window_s` ago."""
    ce = env.check
    svc, radio = ce.service(UNITS[client]), client != 'mag-recorder'
    if radio and check.no_signal(ce) == check.RADIO_DOWN or svc.state not in RUNS:
        return check.bringup_hold(ce, radio=radio)
    if check.is_young(svc, window_s):
        return f'it started {check.minutes(svc.age_s or 0)} min ago'
    return None


def no_radio(env: PathEnv, client: str) -> Optional[dict]:
    if check.no_signal(env.check) != check.RADIO_DOWN:
        return None
    hold = early(env, client, 0)
    return cell(WAITING, hold) if hold else cell(NO, check.RADIO_DOWN)


def received(env: PathEnv, client: str) -> dict:
    ce = env.check
    down = no_radio(env, client)
    if down:
        return down
    doc = env.quality(client)
    if doc is None:
        return cell(UNKNOWN, NOT_COUNTED)
    at = doc.get('captured_at')
    if not isinstance(at, (int, float)) or ce.now - at > QUALITY_FRESH_S:
        return cell(UNKNOWN, f'{client} stopped reporting its samples',
                    at if isinstance(at, (int, float)) else None)
    recs = [r for r in doc['recorders'] if isinstance(r, dict)]
    silent = [str(r.get('description')) for r in recs
              if r.get('stream_state') != 'recording' or r.get('no_data')]
    if silent or not recs:
        young = early(env, client, QUALITY_FRESH_S)
        if young:
            return cell(WAITING, f'no samples yet; {young}', at)
        return cell(NO, f'no samples on {", ".join(silent) or "any channel"}', at)
    try:
        lost = sum(int(r['gaps_filled_total']) for r in recs)
        total = sum(int(r['samples_delivered_total']) for r in recs)
        up = min(float(r['uptime_seconds']) for r in recs)
    except (KeyError, TypeError, ValueError):
        return cell(UNKNOWN, NOT_COUNTED)
    n, since = check.plural(len(recs), 'channel'), clock(at - up, ce.now)
    if not lost:
        return cell(YES, f'no samples lost on {n} since {since}', at, lost=0)
    return cell(YES, f'{lost:,} of {total:,} samples lost on {n} since {since}', at, lost=lost)


_WSPR_WAV = re.compile(r'\bWrote \S+ \(\d+ samples, (?:\d+s, )?([\d.]+)% complete\)')


def wspr_received(env: PathEnv) -> dict:
    ce = env.check
    down = no_radio(env, 'wspr-recorder')
    if down:
        return down
    got = [float(m.group(1)) for m in map(
        _WSPR_WAV.search, ce.journal(check.WSPR_UNITS, check.WSPR_WINDOW_MIN)) if m]
    if not got:
        why = early(env, 'wspr-recorder', check.WSPR_YOUNG_S)
        if why:
            return cell(WAITING, f'no recording yet; {why}')
        return cell(NO, 'no recording finished in the last 10 minutes')
    short = [p for p in got if p < 100.0]
    if short:
        return cell(YES, f'{len(short)} of {len(got)} recordings in 10 minutes lack samples; '
                         f'the worst is {min(short):.1f} % complete', lost=len(short))
    # The log rounds to a tenth of a percent, so this is no proof of zero loss.
    return cell(YES, f'{len(got)} recordings in 10 minutes, all 100.0 % complete '
                     f'to the nearest tenth')


# ------------------------------------------------------------------ stored

def stored(env: PathEnv, client: str, at: Optional[float], limit: float, idle: bool = False) -> dict:
    """`idle`: silence is no fault, since the client heard nothing to store."""
    if env.switch(client) == 'off':
        return cell(UNUSED, 'the store is switched off for it')
    now = env.check.now
    if at is not None and now - at <= limit:
        return cell(YES, f'the newest at {clock(at, now)}', at)
    since = f'since {clock(at, now)}' if at is not None else 'yet'
    if idle:
        return cell(WAITING, f'nothing to store {since}; it depends on who transmits', at)
    why = early(env, client, limit)
    if why:
        return cell(WAITING, f'nothing stored {since}; {why}', at)
    return cell(NO, f'nothing stored {since}', at)


# ------------------------------------------------------------------ sent, arrived

CARRIER = 'wspr-recorder'       # FT8, FT4 and meteor spots ride in its upload
RIDERS = ('psk-recorder', 'meteor-scatter')


def _hold(env: PathEnv, client: str) -> Optional[str]:
    state = env.switch(client)
    if state == 'upload':
        return None
    return {'fill': 'uploads are paused; the data waits here',
            'off': 'uploads are switched off'}.get(state or '', 'its upload switch cannot be read')


def sent_and_arrived(env: PathEnv, client: str, stored_at: Optional[float], limit: float,
                     grace: float = 0.0) -> tuple:
    """The last two cells.  `limit`: how long without a send is normal.
    `grace`: how long what was stored may wait for its turn."""
    ce, now = env.check, env.check.now
    hold = _hold(env, client)
    if hold:
        state = UNUSED if env.switch(client) in ('fill', 'off') else UNKNOWN
        return cell(state, hold), cell(state, hold)
    backlog, sends = ce.backlog(), env.sends()
    if not backlog.get('readable') or sends is None:
        text = 'the upload record cannot be read'
        return cell(UNKNOWN, text), cell(UNKNOWN, text)
    pipes = [p for p in backlog.get('pipelines', []) if p.get('client') == client]
    ride = ''
    if not pipes and client in RIDERS:
        pipes = [p for p in backlog.get('pipelines', []) if p.get('client') == CARRIER]
        ride = "travels in WSPR's upload; "
        hold = _hold(env, CARRIER) if pipes else None
        if hold:
            text = f'{ride}for WSPR, {hold}'
            return cell(NO, text), cell(BLOCKED, 'nothing to pass on')
        if pipes and stored_at is None:         # WSPR's sends prove nothing for it
            text = f'{ride}it has stored nothing to send yet'
            return cell(WAITING, text), cell(WAITING, text)
    if not pipes:
        return (cell(NO, "no upload is set up for it" if client not in RIDERS else
                     "it travels in WSPR's upload, and this station has none"),
                cell(BLOCKED, 'nothing to pass on'))
    return (_sent(env, pipes, sends, stored_at, limit, grace, ride),
            _arrived(now, pipes, sends, ride))


def _sent(env: PathEnv, pipes: list, sends: dict, stored_at: Optional[float], limit: float,
          grace: float, ride: str) -> dict:
    now = env.check.now
    refused = next((p for p in pipes if p.get('refused_reason')), None)
    if refused:
        return cell(NO, f'{ride}the uploader refuses {refused["name"]}: '
                        f'{refused["refused_reason"]}')
    mine = [sends[p['name']] for p in pipes if p['name'] in sends]
    switched = env.check.coordination_age_s()
    acks = [s['acked'] for s in mine if s['acked'] is not None
            # A switch that stands off still acknowledges, and ships nothing.
            and (switched is None or s['acked'] > now - switched)]
    last = max(acks, default=None)
    error = next((s['error'] for s in mine if s['error']), None)
    # One part that fails must not hide behind another that goes.
    for p in pipes:
        s = sends.get(p['name']) or {}
        since = s.get('failing')
        if since is not None and switched is not None:
            since = max(since, now - switched)      # tries before the switch do not count
        if since is not None and now - since > FAILING_S:
            part = f'{p["name"]} has failed' if len(pipes) > 1 else 'sending has failed'
            return cell(NO, f'{ride}{part} since {clock(since, now)}: {s["error"]}', s['acked'])
    if last is not None and now - last <= limit:
        day = sum(s['day'] for s in mine)
        text = f'{ride}{check.plural(day, "upload")} in 24 hours, the last at {clock(last, now)}'
        return cell(YES, text, last)
    if switched is not None and switched < limit:
        return cell(WAITING, f'{ride}uploads went on at {clock(now - switched, now)}; '
                             f'the first has not gone yet')
    since = f'since {clock(last, now)}' if last is not None else 'yet'
    if stored_at is not None and now - stored_at >= grace and (last is None or stored_at > last):
        why = f'; the last try failed: {error}' if error else ''
        return cell(NO, f'{ride}nothing sent {since}{why}', last)
    return cell(WAITING, f'{ride}nothing new to send {since}', last)


def _arrived(now: float, pipes: list, sends: dict, ride: str) -> dict:
    kinds = {(p.get('arrival') or {}).get('kind') for p in pipes}
    where = 'in the PSWS upload directory' if 'listing' in kinds else 'at the wsprdaemon.org gateway'
    gone = [d for p in pipes for d in (p.get('arrival') or {}).get('unconfirmed') or []]
    n = sum((p.get('arrival') or {}).get('unconfirmed_count') or 0 for p in pipes)
    if n:
        more = f' and {n - 3} more' if n > 3 else ''
        return cell(NO, f'{ride}{check.plural(n, "upload")} of the last 7 days not whole {where}: '
                        f'{", ".join(gone[-3:])}{more}')
    mine = [sends[p['name']] for p in pipes if p['name'] in sends]
    checked = max((s['checked'] for s in mine if s['checked']), default=None)
    seen = max((s['confirmed'] for s in mine if s['confirmed']), default=None)
    waiting = sum(s['unchecked'] for s in mine)
    if checked is None:
        if waiting and kinds == {'none'}:       # a new station, or no receipts at all
            return cell(UNKNOWN, f'{ride}no check has said yet whether it arrives')
        if waiting:
            return cell(WAITING, f'{ride}the daily check has not looked yet')
        return cell(UNKNOWN, f'{ride}nobody checks whether it arrives')
    if now - checked > CHECKED_FRESH_S or seen is None:
        return cell(UNKNOWN, f'{ride}last checked {clock(checked, now)}', checked)
    text = f'{ride}seen {where}; the newest was sent at {clock(seen, now)}'
    if waiting:
        text += f'; {waiting} not looked at yet'
    return cell(YES, text, seen)


# ------------------------------------------------------------------ the tally

def read_tally(path: Path = TALLY_FILE) -> List[dict]:
    try:
        return _json_lines(path.read_text())
    except OSError:
        return []


def write_tally(db_path: Optional[str], now: Optional[float] = None,
                path: Path = TALLY_FILE) -> Optional[dict]:
    """Add one line: how many rows each client stored since the last line.
    Reads index pages only, and only for the ids that are new."""
    from .safe_write import write_owned
    now = time.time() if now is None else now
    if not db_path or not os.path.exists(db_path):
        return None
    old = [r for r in read_tally(path) if now - TALLY_KEEP_S <= r.get('to', 0) <= now]
    last = old[-1] if old else None
    conn = _ro(db_path)
    try:
        try:
            top = conn.execute('SELECT MAX(id) FROM pending_uploads').fetchone()[0] or 0
        except sqlite3.OperationalError as exc:
            if 'no such table' not in str(exc):
                raise
            top = 0                             # a new station has stored nothing yet
        row = {'from': last['to'] if last else now, 'to': now, 'max_id': top, 'n': {}}
        # A store made anew starts its ids again: count from here on.
        if last and top >= last['max_id']:
            for client, key in TALLY_KEYS.items():
                row['n'][client] = conn.execute(
                    'SELECT COUNT(*) FROM pending_uploads WHERE target_db = ? AND target_table = ? '
                    'AND producer = ? AND id > ? AND id <= ?', (*key, last['max_id'], top)
                ).fetchone()[0]
    finally:
        conn.close()
    write_owned(path, ''.join(json.dumps(r, separators=(',', ':')) + '\n' for r in [*old, row]))
    return row


def _hour(row: dict) -> Optional[int]:
    """The clock hour a line covers, or None when it covers another span."""
    try:
        a, b = float(row['from']), float(row['to'])
    except (KeyError, TypeError, ValueError):
        return None
    if not 0.9 * HOUR <= b - a <= 1.1 * HOUR or b % HOUR > 600 or not row.get('n'):
        return None
    return int(b // HOUR) - 1


def usual(rows: Sequence[dict], client: str, now: float) -> Optional[dict]:
    """The last whole hour beside the same hour on earlier days.  It gives
    the numbers and judges nothing."""
    by = {h: r['n'].get(client) for r in rows for h in [_hour(r)] if h is not None}
    last = int(now // HOUR) - 1
    hour = last if by.get(last) is not None else last - 1       # the tally runs just after
    if by.get(hour) is None:
        return None
    past = [by[hour - 24 * d] for d in range(1, TALLY_DAYS + 1) if by.get(hour - 24 * d) is not None]
    end = clock((hour + 1) * HOUR, now)
    text = f'{by[hour]:,} stored in the hour to {end}; '
    if not past:
        text += 'no earlier day to compare with yet'
    elif len(past) == 1:
        text += f'{past[0]:,} at that hour the one other day on record'
    else:
        text += f'{min(past):,} to {max(past):,} at that hour on {len(past)} earlier days'
    return {'count': by[hour], 'hour_end': iso((hour + 1) * HOUR), 'days': len(past),
            'low': min(past, default=None), 'high': max(past, default=None), 'text': text}


# ------------------------------------------------------------------ rows

def _psk(env: PathEnv) -> list:
    at = env.newest(*TALLY_KEYS['psk-recorder'])
    return [received(env, 'psk-recorder'), from_line(check.psk_line(env.check)),
            stored(env, 'psk-recorder', at, 15 * 60),
            *sent_and_arrived(env, 'psk-recorder', at, 30 * 60)]


def _wspr(env: PathEnv) -> list:
    # A noise row comes with every cycle, so a quiet band still shows storing.
    ats = [t for t in (env.newest('wspr', 'noise', 'wspr-recorder'),
                       env.newest(*TALLY_KEYS['wspr-recorder'])) if t is not None]
    at = max(ats, default=None)
    return [wspr_received(env), from_line(check.wspr_line(env.check)),
            stored(env, 'wspr-recorder', at, 12 * 60),
            *sent_and_arrived(env, 'wspr-recorder', at, 30 * 60)]


def _meteor(env: PathEnv) -> list:
    at = env.newest(*TALLY_KEYS['meteor-scatter'])
    spots = sum(int(m.group(1)) for m in map(
        check._METEOR_STATS.search, env.check.journal(check.METEOR_UNITS, check.METEOR_WINDOW_MIN))
        if m)
    return [received(env, 'meteor-scatter'), from_line(check.meteor_line(env.check)),
            stored(env, 'meteor-scatter', at, 15 * 60, idle=not spots),
            *sent_and_arrived(env, 'meteor-scatter', at, 30 * 60)]


def _grape(env: PathEnv) -> list:
    got = from_line(check.grape_line(env.check))
    return [received(env, 'hf-timestd'), cell(UNUSED, 'the recordings go as they are'), got,
            *sent_and_arrived(env, 'hamsci-physics', env.finished('hf-timestd'), 36 * HOUR,
                              DAILY_GRACE_S)]


def _mag(env: PathEnv) -> Optional[list]:
    line = check.mag_line(env.check)
    if line.mark == OK and line.text.startswith('no magnetometer'):
        return None
    got = from_line(line)
    if got['state'] == YES:
        first = cell(UNKNOWN, f'{got["text"]}; nobody counts missing ones yet')
        kept = cell(YES, "readings reach today's file")
    else:
        first, kept = got, cell(got['state'], 'waits for readings')
    return [first, cell(UNUSED, 'the readings go as they are'), kept,
            *sent_and_arrived(env, 'mag-recorder', env.finished('mag-recorder'), 36 * HOUR,
                              DAILY_GRACE_S)]


def _service(env: PathEnv, client: str) -> Optional[dict]:
    bad = check.service_problem(client, env.check.service(UNITS[client]), client,
                                check.bringup_hold(env.check))
    return from_line(bad) if bad else None


def _chirp(env: PathEnv) -> list:
    got, now = env.chirp() or {}, env.check.now
    at = got.get('at')
    decoded = _service(env, 'chirp-recorder')
    if decoded is None and at is not None and now - at <= 15 * 60:
        decoded = cell(YES, f'{check.plural(got["arrivals"], "arrival")} in the last 10 minutes', at)
    elif decoded is None:
        since = f'since {clock(at, now)}' if at is not None else 'yet'
        why = early(env, 'chirp-recorder', 15 * 60)
        decoded = cell(WAITING, f'no row written {since}; {why}', at) if why else \
            cell(NO, f'no row written {since}', at)
    keep = cell(YES, f'in its own files, the newest at {clock(at, now)}', at) \
        if at is not None and now - at <= 15 * 60 else \
        cell(WAITING if decoded['state'] == WAITING else NO, 'nothing new in its files', at)
    return [received(env, 'chirp-recorder'), decoded, keep,
            *sent_and_arrived(env, 'chirp-recorder', at, 30 * 60)]


def _hfdl(env: PathEnv) -> list:
    got, now = env.hfdl() or {}, env.check.now
    at = got.get('at')
    decoded = _service(env, 'hfdl-recorder')
    if decoded is None and at is not None and now - at <= HOUR:
        decoded = cell(YES, f'{check.plural(got["messages"], "message")} in the last hour', at)
    elif decoded is None:
        since = f'since {clock(at, now)}' if at is not None else 'yet'
        decoded = cell(WAITING, f'nothing heard {since}; it depends on who transmits', at)
    row = env.newest(*TALLY_KEYS['hfdl-recorder'])
    # The store takes ground stations' timing alone; aircraft can fill an hour.
    keep = stored(env, 'hfdl-recorder', row, 2 * HOUR, idle=True)
    return [received(env, 'hfdl-recorder'), decoded, keep,
            *sent_and_arrived(env, 'hfdl-recorder', row, 2 * HOUR)]


VTEC_UNIT = UNITS['hamsci-physics']


def _vtec(env: PathEnv) -> Optional[list]:
    svc = env.check.service(VTEC_UNIT)
    if not svc.enabled:
        return None
    at, now = env.vtec(), env.check.now
    if at is not None and now - at <= 10 * 60:
        made = cell(YES, f'the newest at {clock(at, now)}', at)
    elif check.is_young(svc, 10 * 60):
        made = cell(WAITING, 'its first result comes within 10 minutes')
    else:
        made = cell(NO, f'no result {"since " + clock(at, now) if at is not None else "yet"}', at)
    here = cell(UNUSED, 'it stays on this station')
    return [cell(UNKNOWN, NOT_COUNTED), made, dict(made), here, dict(here)]


ROWS = (
    ('psk-recorder', 'FT8 and FT4', _psk),
    ('wspr-recorder', 'WSPR', _wspr),
    ('meteor-scatter', 'Meteor scatter', _meteor),
    ('hf-timestd', 'Time stations (GRAPE)', _grape),
    ('chirp-recorder', 'CODAR', _chirp),
    ('hfdl-recorder', 'HFDL', _hfdl),
    ('mag-recorder', 'Magnetometer', _mag),
    ('hamsci-physics', 'GPS electron content (VTEC)', _vtec),
)


def chain(cells: Sequence[dict]) -> tuple:
    """(cells, the step where the data stopped).  After the first `no`, the
    later steps have nothing to pass on: one fault looks like one fault."""
    out, stopped = {}, None
    for step, c in zip(STEPS, cells):
        if stopped and c['state'] not in (UNUSED,):
            c = cell(BLOCKED, 'nothing to pass on')
        elif c['state'] == NO and not stopped:
            stopped = step
        out[step] = c
    return out, stopped


def build(env: PathEnv) -> dict:
    rows = []
    try:
        tally = env.tally()
    except Exception:  # noqa: BLE001 -- a comparison missing, never a crash
        tally = []
    for client, label, fn in ROWS:
        try:
            if not env.check.installed(client):
                continue
            if env.enabled(client) is False and env.check.service(UNITS[client]).state not in RUNS:
                # The row keeps its place: an operator switched it off, by smd disable.
                cells = [cell(UNUSED, f'switched off here; smd start {client} brings it back')] \
                    * len(STEPS)
            else:
                cells = fn(env)
        except check.Unreadable as exc:
            cells = [cell(UNKNOWN, str(exc))] * len(STEPS)
        except Exception as exc:  # noqa: BLE001 -- unknown, never a pass
            cells = [cell(UNKNOWN, f'this row could not be read ({type(exc).__name__})')] * len(STEPS)
        if cells is None:
            continue
        got, stopped = chain(cells)
        rows.append({'client': client, 'label': label, 'cells': got, 'stopped': stopped,
                     'usual': usual(tally, client, env.check.now) if client in TALLY_KEYS else None})
    try:
        machine = env.machine()
    except Exception:  # noqa: BLE001
        machine = None
    backlog = env.check.backlog()
    names = {c: label for c, label, _ in ROWS} | {'hamsci-physics': 'Time stations (GRAPE)'}
    given_up = [{'client': p.get('client') or None,
                 'label': names.get(p.get('client') or '', p.get('name')),
                 'uploads': p.get('dead_letter_datasets') or 0, 'newest': p.get('dead_letter_newest')}
                for p in backlog.get('pipelines', []) if p.get('dead_letter_datasets')] \
        if backlog.get('readable') else None
    return {'schema': SCHEMA, 'at': iso(env.check.now), 'steps': list(STEPS), 'rows': rows,
            'sentence': sentence(rows), 'machine': machine, 'given_up': given_up}


def sentence(rows: Sequence[dict]) -> str:
    stopped = [r for r in rows if r['stopped']]
    if not rows:
        return 'No client on this station records anything.'
    if stopped:
        return 'Data stopped: ' + ', '.join(f'{r["label"]} at {r["stopped"].capitalize()}'
                                            for r in stopped) + '.'
    return 'No step has failed.'
