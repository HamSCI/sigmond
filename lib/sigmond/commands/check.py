"""`smd check` -- one command that says whether this station works (v3.72 #14).

tasks/spec-smd-check-v372.md.  Each check reads data that already exists and
returns one Line: a mark, a label and a sentence.  The verdict takes the worst
mark.  Nothing here changes the station, and nothing here calls the timing
judge, `smd doctor` or a watcher.

Every probe of the outside world (files, systemd, the journal, HTTP, the
clock) comes in through an Env, so the tests build a station in a temporary
directory and inject the clock.
"""
from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence, Tuple

# ASCII on purpose: the Proxmox host's console font (Lat15, Fixed 8x16) has
# no glyph for a check mark or a dotted circle, and the installer reads this
# on exactly that console (Michael, 2026-10-14).  Everything smd check prints
# stays ASCII; render_line enforces it on the text.
OK, WAIT, FAIL, ABSENT = 'ok', 'wait', 'FAIL', '--'
MARKS = (OK, WAIT, FAIL, ABSENT)
EXIT_CODES = {'PASS': 0, 'WAIT': 2, 'FAIL': 1}
MARK_WIDTH = 4
LABEL_WIDTH = 15
TEXT_COLUMN = 1 + MARK_WIDTH + 2 + LABEL_WIDTH     # where a line's text starts
# Every command a line asks someone to type follows one of these two words.
# `sigmond-check` on the host writes `sigmond-vm ` after them, so the command
# reaches the VM from the host's console.
FIX = 'Fix: '
RUN = 'run: '


@dataclass(frozen=True)
class Line:
    mark: str
    label: str
    text: str


# The web groups checks by stage and links each to its client.  The ids stay
# stable when a label's wording changes.  label -> (id, stage, client).
STAGES = ('platform', 'sensor', 'decode', 'sink', 'upload')
CHECK_META = {
    'bring-up':          ('platform.bringup', 'platform', None),
    'storage':           ('platform.storage', 'platform', None),
    'archive':           ('platform.archive', 'platform', None),
    'services':          ('platform.services', 'platform', None),
    'log rotation':      ('platform.log-rotation', 'platform', None),
    'magnetometer':      ('sensor.magnetometer', 'sensor', 'mag-recorder'),
    'PSK':               ('decode.psk', 'decode', 'psk-recorder'),
    'WSPR':              ('decode.wspr', 'decode', 'wspr-recorder'),
    'meteor scatter':    ('decode.meteor', 'decode', 'meteor-scatter'),
    'GRAPE':             ('sink.grape', 'sink', 'hamsci-physics'),
    'uploads':           ('upload.uploads', 'upload', 'hs-uploader'),
    'wsprnet':           ('upload.wsprnet', 'upload', 'wspr-recorder'),
    'receiver page':     ('platform.receiver-page', 'platform', 'ka9q-web'),
    'station pages':     ('platform.station-pages', 'platform', 'station-web'),
    'magnetometer page': ('platform.magnetometer-page', 'platform', 'gmag-webui'),
    'receivers':         ('receivers.instances', 'decode', None),
    'topology':          ('platform.topology', 'platform', None),
    'drift':             ('platform.drift', 'platform', None),
}
FIX_SEP = '  ' + FIX


def json_line(ln: Line) -> dict:
    """A line as the --json document carries it: the text unchanged, plus
    id, stage, client and the fix hint split from the text."""
    meta = CHECK_META.get(ln.label)
    if meta is None:
        slug = re.sub(r'[^a-z0-9]+', '-', ln.label.lower()).strip('-')
        meta = ('other.' + slug, 'platform', None)
    _head, sep, fix = ln.text.partition(FIX_SEP)
    return {**asdict(ln), 'id': meta[0], 'stage': meta[1], 'client': meta[2],
            'fix': fix if sep else None}


def verdict(lines: Sequence[Line]) -> str:
    marks = {ln.mark for ln in lines}
    if FAIL in marks:
        return 'FAIL'
    if WAIT in marks:
        return 'WAIT'
    return 'PASS'


def summary(lines: Sequence[Line]) -> str:
    failing = sum(1 for ln in lines if ln.mark == FAIL)
    waiting = sum(1 for ln in lines if ln.mark == WAIT)
    parts = []
    if failing:
        parts.append(f'{failing} failing')
    if waiting:
        parts.append(f'{waiting} waiting')
    word = verdict(lines)
    return f'{word}  ({", ".join(parts)})' if parts else word


def _ascii(text: str) -> str:
    """Text as the console can show it: any other character becomes '?'
    (an exception's message can carry anything)."""
    return text.encode('ascii', 'replace').decode('ascii')


def render_line(line: Line) -> str:
    """' ok    PSK            214 FT8 ...'.  A fix moves to a line of its
    own, under the text, so the command stands alone where a person reads it."""
    label = (line.label.ljust(LABEL_WIDTH) if len(line.label) < LABEL_WIDTH
             else line.label + '  ')
    head, sep, fix = _ascii(line.text).partition('  ' + FIX)
    out = f' {line.mark.ljust(MARK_WIDTH)}  {label}{head}'.rstrip()
    if sep:
        out += '\n' + ' ' * TEXT_COLUMN + FIX + fix
    return out


def _user() -> str:
    try:
        return pwd.getpwuid(os.geteuid()).pw_name
    except KeyError:
        return str(os.geteuid())


class Unreadable(Exception):
    """A file or the journal refused us, and `sudo -n` did too."""

    def __init__(self, what):
        super().__init__(f'cannot read {what} as {_user()}')


@dataclass
class Env:
    """What the checks may look at.  default_env() fills it with the real
    probes; the tests fill it with fakes.  The comment names the task of
    tasks/plan-smd-check-v372.md that first fills each field."""
    now: float = field(default_factory=time.time)                      # Task 1
    installed: Callable[[str], bool] = None                            # Task 1
    service: Callable[[str], Any] = None                               # Task 2
    reader: Any = None                                                 # Task 2
    journal: Callable[[Sequence[str], int], List[str]] = None          # Task 2
    exists: Callable[[str], bool] = os.path.exists                     # Task 4
    disk: Callable[[str], Tuple[int, int]] = None                      # Task 5
    timestd_config: Callable[[], Optional[dict]] = None                # Task 5
    coordination: Callable[[], Any] = None                             # Task 6
    # how long the site sink switch has stood: site.toml's set_at once the
    # carry-over marker stands, coordination.toml's mtime before (§7.5)
    coordination_age_s: Callable[[], Optional[float]] = None           # Task 6
    backlog: Callable[[], dict] = None                                 # Task 6
    http: Callable[[str], Tuple[Optional[int], str]] = None            # Task 7
    bringup: Callable[[], Any] = None                                  # final review I3
    bringup_marker: Path = Path('/var/lib/sigmond/.firstrun-bringup-done')  # residual R3
    mag_psws_id: Callable[[], str] = None                              # residual R2
    # True/False when the topology switches mag-recorder on or not; None unread
    mag_switched_on: Callable[[], Optional[bool]] = None
    # sigmond's sighting record and past output: outlives the 7-day spool
    mag_seen_before: Callable[[], bool] = None
    drift: Callable[[], Any] = None                                    # topology drift
    # the decoder build the operator holds (decoder_choice.override_note)
    decoder_note: Callable[[], Optional[str]] = None                   # WWV-2 override
    # radiod-only host (Task 6): {radiod id: reason it is not published, ''
    # when it is}, {radiod id: card serial}, the serials on the USB bus, and
    # {radiod id: status name}
    radiod_diagnose: Callable[[], dict] = None
    radiod_serials: Callable[[], dict] = None
    present_serials: Callable[[], set] = None
    radiod_status: Callable[[], dict] = None
    # True/False when the USB bus shows an SDR or not; None when unknown
    sdr_present: Callable[[], Optional[bool]] = None
    # this station's WSPR reporter ids, as wsprnet spells them (AC0G/B4)
    wspr_reporters: Callable[[], List[str]] = None
    # {reporter: (newest spot on wsprdaemon.org, newest on wsprnet)}, epoch
    # seconds or None; raises WsprnetUnanswered when no server answers
    wsprnet: Callable[[Sequence[str]], Tuple[str, dict]] = None
    # names in /etc/logrotate.d that no package ships any more
    obsolete_logrotate: Callable[[], List[str]] = lambda: []


def _installed(name: str) -> bool:
    from ..component_state import compute_state
    return compute_state(name).installed


def _sdr_present() -> Optional[bool]:
    """Tri-state: None when lsusb gave nothing (missing, timed out, raised, or
    an empty bus), so an SDR we could not look for never reads as absent."""
    from .. import hardware
    try:
        out = hardware._lsusb()
    except Exception:                                  # noqa: BLE001
        return None
    if not (out or '').strip():
        return None
    return bool(hardware.SDR_RE.search(out))


def default_env() -> Env:
    reader = Reader()
    bringup = []        # asked once: every service line consults it

    def bringup_state():
        if not bringup:
            bringup.append(service_state(BRINGUP_UNIT))
        return bringup[0]
    return Env(installed=_installed, service=service_state, reader=reader,
               sdr_present=_sdr_present,
               journal=read_journal, disk=_disk,
               timestd_config=lambda: read_timestd_config(reader),
               coordination=_coordination, coordination_age_s=_switch_age_s,
               backlog=read_backlog, http=http_status, bringup=bringup_state,
               mag_psws_id=lambda: read_mag_psws_id(reader),
               mag_switched_on=_mag_switched_on, mag_seen_before=_mag_seen_before,
               drift=_drift,
               decoder_note=_decoder_note,
               radiod_diagnose=_radiod_diagnose, radiod_serials=_radiod_serials,
               present_serials=_present_serials, radiod_status=_radiod_status,
               wspr_reporters=_wspr_reporters, wsprnet=ask_wsprnet,
               obsolete_logrotate=obsolete_logrotate_files)


def _decoder_note() -> Optional[str]:
    from ..decoder_choice import override_note
    return override_note()


def _radiod_diagnose() -> dict:
    from .. import radiod_publish
    return radiod_publish.diagnose()


def _radiod_serials() -> dict:
    from .. import sdr_map
    return sdr_map.instance_serials()


def _present_serials() -> set:
    from .. import sdr_map
    return {c.serial for c in sdr_map.present_cards() if c.serial}


def _radiod_status() -> dict:
    from ..radiod_rename import status_of
    out = {}
    from ..radiod_confs import radiod_conf_instances, read_radiod_conf
    for inst, conf in sorted(radiod_conf_instances(Path('/etc/radio')).items()):
        try:
            out[inst] = status_of(read_radiod_conf(conf))
        except (OSError, UnicodeDecodeError):
            pass
    return out


def guarded(label: str, fn: Callable[[Env], Optional[Line]], env: Env) -> Optional[Line]:
    """Run one check.  An exception becomes a FAIL line with its text: never a
    crash, never a pass."""
    try:
        return fn(env)
    except Unreadable as exc:
        return Line(FAIL, label, str(exc))
    except Exception as exc:  # noqa: BLE001 -- the whole point
        return Line(FAIL, label, f'the check itself failed: {type(exc).__name__}: {exc}')


def run_checks(env: Env, checks=None) -> List[Line]:
    out = []
    if checks is None:
        from .. import station_role
        if station_role.role(station_role.ROLE_PATH) == station_role.RADIOD_ONLY:
            return radiod_only_lines(env)
        checks = CHECKS
    for label, fn in checks:
        line = guarded(label, fn, env)
        if line is not None:
            out.append(line)
    return out


_LOSS = ('SAMPLE LOSS', 'No rx888 data')
from ..radiod_publish import IFACE_LO as _IFACE_LO, TTL_ZERO as _TTL_ZERO  # noqa: E402
_MDNS_HINT = ('install avahi-daemon and libnss-mdns so the status name resolves '
              'on this host')


def radiod_line(env: Env, rid: str, why: str) -> Line:
    """One radiod's health: the first failing part, else the OK sentence."""
    label = f'radiod {rid}'
    serial = (env.radiod_serials() or {}).get(rid, '')
    if serial and serial.upper() not in {s.upper() for s in env.present_serials()}:
        return Line(FAIL, label, f'card {serial} is not on the USB bus')
    if why == 'unit not active':
        return Line(FAIL, label, f'unit radiod@{rid} is not active')
    if why == 'status name does not resolve':
        return Line(WAIT, label, f'status name does not resolve; {_MDNS_HINT}')
    if why in (_TTL_ZERO, _IFACE_LO):
        return Line(FAIL, label, f'{why}: not published on the LAN; run '
                                 f'`smd admin radiod publish` (sets ttl = 1 and '
                                 f'the LAN iface in /etc/radio/radiod@{rid}.conf)')
    if why:
        return Line(FAIL, label, why)
    if any(m in ln for ln in env.journal([f'radiod@{rid}.service'], 5) for m in _LOSS):
        return Line(WAIT, label, 'not streaming: radiod reports sample loss / no rx888 data')
    status = (env.radiod_status() or {}).get(rid, '')
    card = f'card {serial} present' if serial else 'card present'
    return Line(OK, label, f'{card}, unit active, streaming, {status} published')


def radiod_only_lines(env: Env) -> List[Line]:
    out = []
    try:
        diag = env.radiod_diagnose() or {}
    except Exception as exc:  # noqa: BLE001 -- a FAIL line, never a crash
        return [Line(FAIL, 'radiod', f'the check itself failed: '
                                     f'{type(exc).__name__}: {exc}')]
    if not diag:
        return [Line(FAIL, 'radiod', 'no radiod configured (/etc/radio)')]
    for rid, why in sorted(diag.items()):
        line = guarded(f'radiod {rid}', lambda e, r=rid, w=why: radiod_line(e, r, w), env)
        if line is not None:
            out.append(line)
    return out


def cmd_check(args, env: Optional[Env] = None, checks=None) -> int:
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except (AttributeError, ValueError):
        pass
    lines = run_checks(env or default_env(), checks)
    word = verdict(lines)
    if getattr(args, 'json', False):
        print(json.dumps({'lines': [json_line(ln) for ln in lines], 'verdict': word,
                          'exit': EXIT_CODES[word]}))
    else:
        for ln in lines:
            print(render_line(ln))
        if not getattr(args, 'no_verdict', False):
            print(summary(lines))
    return EXIT_CODES[word]


# ---------------------------------------------------------------------------
# Probes: files with a sudo fallback, systemd, the journal
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Service:
    state: str                  # active | activating | failed | inactive | absent
    age_s: Optional[float]      # since the youngest active unit started; None if unknown
    enabled: bool = False
    restarting: bool = False    # state is failed because systemd keeps restarting it


def service_state(pattern: str, run=subprocess.run, monotonic=time.monotonic) -> Service:
    """The state of the units matching `pattern` (a glob such as
    `psk-recorder@*.service`, or one unit name).  The age comes from
    ActiveEnterTimestampMonotonic, so a host clock step cannot fake it."""
    r = run(['systemctl', 'list-units', '--all', '--plain', '--no-legend', '--no-pager',
             '--type=service', pattern],
            capture_output=True, text=True, errors='replace', timeout=15, check=False)
    units = {}
    for ln in (r.stdout or '').splitlines():
        parts = ln.split()
        if len(parts) >= 3 and parts[0].endswith('.service'):
            units[parts[0]] = parts[2]
    if not units and '*' not in pattern:
        units = {pattern: None}
    if not units:
        return Service('absent', None, False)
    show = run(['systemctl', 'show', '-p', 'Id', '-p', 'ActiveState', '-p', 'LoadState',
                '-p', 'UnitFileState', '-p', 'SubState', '-p', 'ActiveEnterTimestampMonotonic',
                '-p', 'InactiveExitTimestampMonotonic', *sorted(units)],
               capture_output=True, text=True, errors='replace', timeout=15, check=False)
    blocks, cur = [], {}
    for ln in (show.stdout or '').splitlines() + ['']:
        if not ln.strip():
            if cur:
                blocks.append(cur)
            cur = {}
            continue
        key, _, val = ln.partition('=')
        cur[key] = val.strip()
    blocks = [b for b in blocks if b.get('LoadState') not in ('not-found', None)]
    if not blocks:
        return Service('absent', None, False)
    enabled = any(b.get('UnitFileState') in ('enabled', 'enabled-runtime', 'static', 'indirect')
                  for b in blocks)

    def stamp(b, key):
        try:
            us = int(b.get(key) or 0)
        except ValueError:
            us = 0
        return us / 1e6 if us > 0 else None

    restarting = [b for b in blocks if b.get('SubState') == 'auto-restart']
    if restarting or any(b.get('ActiveState') == 'failed' for b in blocks):
        return Service('failed', None, enabled, bool(restarting))
    # The youngest instance sets the age, so a fresh restart still reads young.
    for state, key in (('active', 'ActiveEnterTimestampMonotonic'),
                       ('activating', 'InactiveExitTimestampMonotonic')):
        mine = [b for b in blocks if b.get('ActiveState') == state]
        if mine:
            starts = [t for t in (stamp(b, key) for b in mine) if t is not None]
            return Service(state, (monotonic() - max(starts)) if starts else None, enabled)
    return Service('inactive', None, enabled)


class Reader:
    """Reads files as the user who runs smd, and through `sudo -n` once when
    the file refuses that user (as `_file_size` in bin/smd does)."""

    def __init__(self, run=subprocess.run, euid=os.geteuid):
        self._run = run
        self._euid = euid

    def _sudo(self, argv) -> Optional[str]:
        if self._euid() == 0:
            return None
        try:
            r = self._run(['sudo', '-n', *argv], capture_output=True, text=True,
                          errors='replace', timeout=15, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        return r.stdout if r.returncode == 0 else None

    def tail(self, path, nbytes: int) -> Optional[str]:
        """The last `nbytes` of `path` as text, or None when it does not exist."""
        try:
            with open(path, 'rb') as fh:
                size = os.fstat(fh.fileno()).st_size
                fh.seek(max(0, size - nbytes))
                return fh.read().decode('utf-8', 'replace')
        except FileNotFoundError:
            return None
        except PermissionError:
            out = self._sudo(['tail', '-c', str(nbytes), '--', str(path)])
            if out is None:
                raise Unreadable(path)
            return out

    def listdir(self, path) -> Optional[List[str]]:
        try:
            return sorted(os.listdir(path))
        except FileNotFoundError:
            return None
        except PermissionError:
            out = self._sudo(['find', '--', str(path), '-mindepth', '1', '-maxdepth', '1',
                              '-printf', '%f\\n'])
            if out is None:
                raise Unreadable(path)
            return sorted(x for x in out.splitlines() if x)

    def newest_mtime(self, path, suffix: str = '') -> Optional[float]:
        """The newest modification time of a plain file directly in `path`
        whose name ends in `suffix` (any name when empty), or None when
        `path` is absent or holds no such file."""
        try:
            best = None
            with os.scandir(path) as it:
                for entry in it:
                    # hf-timestd moves files from the hot tier to disk while
                    # we scan; one that vanished must not hide the rest.
                    try:
                        if suffix and not entry.name.endswith(suffix):
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        m = entry.stat(follow_symlinks=False).st_mtime
                    except FileNotFoundError:
                        continue
                    best = m if best is None else max(best, m)
            return best
        except FileNotFoundError:
            return None
        except PermissionError:
            out = self._sudo(['find', '--', str(path), '-maxdepth', '1', '-type', 'f',
                              *(['-name', '*' + suffix] if suffix else []),
                              '-printf', '%T@\\n'])
            if out is None:
                raise Unreadable(path)
            times = [float(x) for x in out.split()]
            return max(times) if times else None


JOURNAL_GROUPS = ('systemd-journal', 'adm', 'wheel')


def _my_groups() -> set:
    import grp
    names = set()
    for gid in {os.getgid(), *os.getgroups()}:
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            pass
    return names


def read_journal(units: Sequence[str], minutes: int, *, run=subprocess.run,
                 euid=os.geteuid, groups=_my_groups) -> List[str]:
    """The last `minutes` of the journal of `units`, message text only.  A
    user outside the journal's groups sees only their own messages and no
    error, so such a user asks `sudo -n` from the start."""
    argv = ['journalctl', '--no-pager', '-q', '-o', 'cat', '--since', f'{minutes} min ago']
    for unit in units:
        argv += ['-u', unit]
    if euid() != 0 and not (set(JOURNAL_GROUPS) & groups()):
        argv = ['sudo', '-n', *argv]
    try:
        r = run(argv, capture_output=True, text=True, errors='replace', timeout=20,
                check=False, env={**os.environ, 'LC_ALL': 'C'})
    except (OSError, subprocess.SubprocessError):
        raise Unreadable('the journal')
    if r.returncode != 0:
        # journalctl refuses a -u glob that matches no unit that ever logged.
        if 'No data available' in (r.stderr or ''):
            return []
        raise Unreadable('the journal')
    return (r.stdout or '').splitlines()


def service_problem(label: str, svc: Service, unit: str,
                    hold: Optional[str] = None) -> Optional[Line]:
    """A FAIL line when the service runs not at all, else None.  `hold` says
    why bring-up has not started it yet (bringup_hold): then it is no fault
    of its own, and the line waits and offers no Fix (final review I3, R3)."""
    if svc.state in ('active', 'activating'):
        return None
    if hold:
        return Line(WAIT, label, f'{unit} is {svc.state}; {hold}')
    if svc.state == 'absent':
        return Line(FAIL, label, f'{unit} is installed but has no service.  Tell the fleet admin.')
    if svc.restarting:
        # systemd already restarts it; `smd start` would do nothing.
        return Line(FAIL, label, f'{unit} keeps restarting.  Tell the fleet admin.')
    return Line(FAIL, label, f'{unit} is {svc.state}.  {FIX}smd start {unit}')


# ---------------------------------------------------------------------------
# The first-run bring-up (bin/sigmond-firstrun-bringup)
# ---------------------------------------------------------------------------

BRINGUP_UNIT = 'sigmond-firstrun-bringup.service'
BRINGUP_MARKER = Path('/var/lib/sigmond/.firstrun-bringup-done')
BRINGUP_LOG = '/var/log/sigmond/firstrun-bringup.log'
BRINGUP_MAX_ATTEMPTS = 3      # MAX_ATTEMPTS in bin/sigmond-firstrun-bringup


NO_SDR = ('ran without the radio: no SDR on the USB bus.  Plug the SDR in; '
          'bring-up finishes by itself.')


def bringup_running(env: Env) -> bool:
    return env.bringup is not None and env.bringup().state in ('active', 'activating')


def _marker_fields(reader, marker: Path) -> dict:
    """The key=value fields of firstrun's marker.  Split on whitespace, not
    lines, so a marker printed on one line parses too; a marker that holds a
    bare timestamp only (the format before result= existed, as on K3LR)
    yields no result and so reads as done, as firstrun reads it."""
    try:
        text = reader.tail(marker, 4096) or ''
    except Unreadable:
        return {}
    out = {}
    for tok in text.split():
        key, sep, val = tok.partition('=')
        if sep and key not in out:
            out[key] = val
    return out


def bringup_awaiting_sdr(env: Env) -> bool:
    """True when the first-run bring-up has ended and its marker says it ran
    without the radio (result=awaiting-sdr): the radiod-bound clients wait,
    disabled and unstarted, for the SDR."""
    if env.bringup is None or env.bringup().state in ('absent', 'active', 'activating'):
        return False
    return _marker_fields(env.reader, env.bringup_marker).get('result') == 'awaiting-sdr'


RADIOD_DORMANT = 'waits on dormant radiod'


def radiod_dormant(env: Env) -> bool:
    """True when radiod is installed, not running, not failed, and no SDR sits
    on the USB bus: the radiod consumers wait, which is no fault (Michael,
    2026-11-20, "Waiting is a pass").  A failed radiod, a present SDR, an
    unknown SDR and a missing probe all read False, so none hides a fault."""
    if env.sdr_present is None or not env.installed('ka9q-radio'):
        return False
    if env.sdr_present() is not False:
        return False        # asked first: an unknown SDR costs no service query
    return env.service(RADIOD_UNITS).state in ('inactive', 'absent')


def bringup_hold(env: Env, radio: bool = True) -> Optional[str]:
    """Why bring-up has not started a client yet, or None.  `radio` names a
    radiod-bound client, which also waits for an SDR that was missing, or for
    a radiod that sits dormant."""
    if bringup_running(env):
        return 'bring-up has not started it yet'
    if radio and bringup_awaiting_sdr(env):
        return 'it starts once the SDR is plugged in'
    if radio and radiod_dormant(env):
        return RADIOD_DORMANT
    return None


def bringup_line(env: Env, marker: Optional[Path] = None) -> Optional[Line]:
    """A first line while bring-up runs or after it failed; None once it
    finished, and None on an older image that has no such unit.  The unit
    exits 0 and counts 1 as success, so after a reboot only its marker
    remembers a failure (result=retry or result=gave-up) or a run without
    the radio (result=awaiting-sdr)."""
    label = 'bring-up'
    if env.bringup is None:
        return None
    marker = env.bringup_marker if marker is None else marker
    unit = env.bringup()
    if unit.state == 'absent':
        return None
    if unit.state in ('active', 'activating'):
        since = '' if unit.age_s is None else f' (started {minutes(unit.age_s)} min ago)'
        return Line(WAIT, label, f'still running{since}')
    tell = f'its log is {BRINGUP_LOG}.  Tell the fleet admin.'
    if unit.state == 'failed':
        return Line(FAIL, label, f'failed; {tell}')
    fields = _marker_fields(env.reader, marker)
    attempts = fields.get('attempts', '?')
    if fields.get('result') == 'retry':
        return Line(FAIL, label, f'failed (attempt {attempts} of {BRINGUP_MAX_ATTEMPTS}; it tries '
                                 f'again at the next boot); {tell}')
    if fields.get('result') == 'gave-up':
        return Line(FAIL, label, f'failed {attempts} times and stopped trying; {tell}')
    if fields.get('result') == 'awaiting-sdr':
        return Line(FAIL, label, NO_SDR)
    return None


def is_young(svc: Service, window_s: float) -> bool:
    """True while a service has run, or has been starting, for less than
    `window_s`.  An unknown age never counts as young, so it can never hide
    a fault."""
    return svc.age_s is not None and svc.age_s < window_s


def minutes(seconds: float) -> int:
    return max(1, int(round(seconds / 60.0)))


# ---------------------------------------------------------------------------
# Science: PSK, WSPR, meteor scatter
# ---------------------------------------------------------------------------


PSK_LOG_DIR = Path('/var/log/psk-recorder')
PSK_WINDOW_S = 15 * 60
PSK_TAIL_BYTES = 8 * 1024 * 1024
# decode_ft8:  "2026/05/07 12:34:56 -15 +0.50 14,074,131.2 ~ K1ABC W1XYZ EM26"
# jt9:         "260507 123456 14074000 ..."  (psk-recorder ch_tailer.py:58-59)
_FT8_SPOT = re.compile(r'^(\d{4})/(\d{2})/(\d{2})\s+(\d{2}):(\d{2}):(\d{2})\s.*~')
_JT9_SPOT = re.compile(r'^(\d{2})(\d{2})(\d{2})\s+(\d{2})(\d{2})(\d{2})\s+\d+\s')

WSPR_UNITS = ('wspr-recorder@*.service',)
WSPR_WINDOW_MIN = 10
WSPR_YOUNG_S = 12 * 60
# spot_sink's cycle line, the one `smd watch wspr` parses (bin/smd cycle_re).
_WSPR_CYCLE = re.compile(
    r'cycle\s+UTC\s+\d{2}:\d{2}\s+(?:rx=\S+\s+)?\S+\s+(\d+)\s+spots\s+in\s+wspr\.spots'
    r'(?:,\s+\d+\s+noise\s+rows\s+in\s+wspr\.noise)?\s+\((\d+)\s+bands?,'
    r'[^)]*\)(?:.*?\bbands=\[([^\]]*)\])?')

METEOR_UNITS = ('meteor-scatter@*.service',)
METEOR_WINDOW_MIN = 5
# meteor-scatter core/recorder.py: "stats MSK144 rx=<id>: spots=N decodes=OK/ALL ..."
_METEOR_STATS = re.compile(r'\bstats MSK144 rx=\S+: spots=(\d+) decodes=(\d+)/(\d+)')


RADIOD_UNITS = 'radiod@*.service'
ANTENNA = 'Check the antenna and its cable first; if they are fine, tell the fleet admin.'
RADIO_DOWN = 'The radio (radiod) is not running; tell the fleet admin.'


def no_signal(env: Env) -> str:
    """What to do about a decoder that runs and hears nothing.  With radiod
    down the decoders stay active and silent, which is no antenna fault.  No
    radiod unit here at all means the radio runs on another host: then the
    antenna stays the first suspect (final review I5)."""
    radio = env.service(RADIOD_UNITS)
    return RADIO_DOWN if radio.state in ('failed', 'inactive') else ANTENNA


def plural(n: int, word: str) -> str:
    return f'{n} {word}' + ('' if n == 1 else 's')


def _spot_time(line: str) -> Optional[float]:
    m = _FT8_SPOT.match(line)
    if m:
        y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
    else:
        m = _JT9_SPOT.match(line)
        if not m:
            return None
        y, mo, d, hh, mm, ss = (int(x) for x in m.groups())
        y += 2000
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def count_psk_spots(reader, log_dir: Path, now: float,
                    window_s: float = PSK_WINDOW_S) -> dict:
    """{'ft8': n, 'ft4': n}: spot lines stamped (UTC) inside the window, summed
    over every receiver's `<radiod_id>-ft8.log` and `-ft4.log`.  psk-recorder
    starts a new file each UTC day, so the newest old one (`.log.1`) counts
    too: just after midnight it holds most of the window."""
    counts = {'ft8': 0, 'ft4': 0}
    names = reader.listdir(log_dir)
    if names is None:
        return counts
    for name in names:
        for mode in counts:
            if not name.endswith((f'-{mode}.log', f'-{mode}.log.1')):
                continue
            text = reader.tail(log_dir / name, PSK_TAIL_BYTES) or ''
            for line in text.splitlines():
                t = _spot_time(line.strip())
                if t is not None and now - window_s <= t <= now + 60:
                    counts[mode] += 1
    return counts


def psk_line(env: Env, log_dir: Path = PSK_LOG_DIR) -> Line:
    label = 'PSK'
    if not env.installed('psk-recorder'):
        return Line(ABSENT, label, 'not on this station')
    svc = env.service('psk-recorder@*.service')
    bad = service_problem(label, svc, 'psk-recorder', bringup_hold(env))
    if bad:
        return bad
    counts = count_psk_spots(env.reader, log_dir, env.now)
    if counts['ft8'] or counts['ft4']:
        return Line(OK, label, f"{counts['ft8']} FT8 and {counts['ft4']} FT4 spots "
                               f"in the last 15 min")
    if is_young(svc, PSK_WINDOW_S):
        return Line(WAIT, label, f'no spots yet; psk-recorder started '
                                 f'{minutes(svc.age_s or 0)} min ago, wait 15 min')
    return Line(FAIL, label, f'no FT8 or FT4 spot in 15 min.  {no_signal(env)}')


def with_decoder_note(env: Env, line: Line) -> Line:
    """Add the operator's decoder hold to a decode line, ahead of any Fix
    (WWV-2, 2026-11-16): a station decoding with a build whose parity check
    failed says so wherever its spots are judged."""
    note = env.decoder_note() if env.decoder_note else None
    if not note:
        return line
    head, sep, fix = line.text.partition(FIX_SEP)
    return Line(line.mark, line.label, f'{head}; {note}{sep}{fix}')


def wspr_line(env: Env) -> Line:
    line = _wspr_line(env)
    if line.mark == ABSENT:
        return line
    return with_decoder_note(env, line)


def _wspr_line(env: Env) -> Line:
    label = 'WSPR'
    if not env.installed('wspr-recorder'):
        return Line(ABSENT, label, 'not on this station')
    svc = env.service('wspr-recorder@*.service')
    bad = service_problem(label, svc, 'wspr-recorder', bringup_hold(env))
    if bad:
        return bad
    spots, bands, band_count = 0, set(), 0
    for line in env.journal(WSPR_UNITS, WSPR_WINDOW_MIN):
        m = _WSPR_CYCLE.search(line)
        if not m:
            continue
        spots += int(m.group(1))
        band_count = max(band_count, int(m.group(2)))
        if m.group(3):
            bands.update(tok.split(':', 1)[0] for tok in m.group(3).split()
                         if tok.split(':', 1)[-1] not in ('0', ''))
    if spots:
        n_bands = len(bands) or band_count
        return Line(OK, label, f'{spots} spots in the last 10 min, on {n_bands} band'
                               f'{"" if n_bands == 1 else "s"}')
    if is_young(svc, WSPR_YOUNG_S):
        return Line(WAIT, label, f'no spots yet; wspr-recorder started '
                                 f'{minutes(svc.age_s or 0)} min ago, wait 12 min')
    return Line(FAIL, label, f'no WSPR spot in 10 min.  {no_signal(env)}')


def meteor_line(env: Env) -> Line:
    label = 'meteor scatter'
    if not env.installed('meteor-scatter'):
        return Line(ABSENT, label, 'not on this station')
    svc = env.service('meteor-scatter@*.service')
    bad = service_problem(label, svc, 'meteor-scatter', bringup_hold(env))
    if bad:
        return bad
    stats = [m for m in (_METEOR_STATS.search(x)
                         for x in env.journal(METEOR_UNITS, METEOR_WINDOW_MIN)) if m]
    if stats:
        spots = sum(int(m.group(1)) for m in stats)
        decodes = sum(int(m.group(2)) for m in stats)
        return Line(OK, label, f'decoding: {plural(decodes, "MSK144 decode")} and '
                               f'{plural(spots, "spot")} in the last 5 min')
    if is_young(svc, METEOR_WINDOW_MIN * 60):
        return Line(WAIT, label, f'meteor-scatter started {minutes(svc.age_s or 0)} min ago; '
                                 f'its first report comes within 5 min')
    radio = no_signal(env)
    return Line(FAIL, label, 'meteor-scatter has reported nothing in 5 min.  '
                             + (radio if radio == RADIO_DOWN else 'Tell the fleet admin.'))


# ---------------------------------------------------------------------------
# Magnetometer
# ---------------------------------------------------------------------------

MAG_DIR = Path('/var/lib/mag-recorder')
MAG_DEVICE = '/dev/ttyMAG0'
MAG_SAMPLES = 60
MAG_FRESH_S = 10
MAG_YOUNG_S = 60
MAG_TAIL_BYTES = 64 * 1024
MAG_FIX = f'{FIX}sudo systemctl restart mag-recorder'


def _utc_day(t: float, days_back: int = 0) -> str:
    return datetime.fromtimestamp(t - days_back * 86400, tz=timezone.utc).strftime('%Y-%m-%d')


def _sample_time(sample: dict) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(sample['ts']).replace('Z', '+00:00')).timestamp()
    except (KeyError, ValueError):
        return None


def last_mag_samples(reader, mag_dir: Path, now: float, n: int = MAG_SAMPLES) -> List[dict]:
    """The newest `n` samples, oldest first.  Reads yesterday's file too when
    today's holds fewer (just after 00:00 UTC).  A line that does not parse
    (the half-written last line) is skipped."""
    samples: List[dict] = []
    for back in (0, 1):
        text = reader.tail(mag_dir / f'samples-{_utc_day(now, back)}.jsonl', MAG_TAIL_BYTES)
        got = []
        for line in (text or '').splitlines():
            try:
                s = json.loads(line)
            except ValueError:
                continue
            if isinstance(s, dict) and _sample_time(s) is not None:
                got.append(s)
        samples = got + samples
        if len(samples) >= n:
            break
    return samples[-n:]


def mag_frozen(samples: Sequence[dict]) -> Optional[str]:
    """Why the last 60 samples look frozen (spec §4.1), or None."""
    if len(samples) < MAG_SAMPLES:
        return None
    try:
        rts = [float(s['rt']) for s in samples]
        axes = {k: {float(s[k]) for s in samples} for k in ('x', 'y', 'z')}
    except (KeyError, TypeError, ValueError):
        return None
    if all(rt == 0.0 for rt in rts):
        return f'frozen: 0.00 C, no change in {MAG_SAMPLES} s'
    if all(len(v) == 1 for v in axes.values()):
        return f'frozen: x, y and z did not change in {MAG_SAMPLES} s'
    return None


def has_mag_history(reader, mag_dir: Path) -> bool:
    """True when mag-recorder ever wrote a samples-*.jsonl file here."""
    return any(n.startswith('samples-') and n.endswith('.jsonl')
               for n in (reader.listdir(mag_dir) or []))


def read_mag_psws_id(reader=None, path: Optional[Path] = None) -> str:
    """The PSWS magnetometer instrument id the site profile declares, or ''.
    SiteProfile.instrument_for('mag-recorder') reads [psws.instruments] only:
    the legacy single [psws].instrument_id names the GRAPE instrument.  A
    missing, broken or unreadable profile means no id; this never raises."""
    import contextlib
    import io
    import tomllib
    from ..site_profile import SITE_PROFILE_PATH, load_site_profile
    path = SITE_PROFILE_PATH if path is None else path
    try:
        # load_site_profile warns on stderr about a retired section; smd
        # check's output stays its own.
        with contextlib.redirect_stderr(io.StringIO()):
            prof = load_site_profile(path)
        return prof.instrument_for('mag-recorder') if prof else ''
    except PermissionError:
        pass
    except Exception:  # noqa: BLE001 -- a broken profile is no magnetometer id
        return ''
    try:
        text = (reader or Reader()).tail(path, 1024 * 1024)
        inst = ((tomllib.loads(text or '').get('psws') or {}).get('instruments') or {})
        v = str(inst.get('mag-recorder', '') or '').strip()
        return '' if (v.startswith('<') and v.endswith('>')) else v
    except Exception:  # noqa: BLE001 -- Unreadable, bad TOML: no id
        return ''


def no_magnetometer(env: Env, mag_dir: Path = MAG_DIR, device: str = MAG_DEVICE) -> bool:
    """True when this station has no magnetometer: mag-recorder is enabled
    but finds no adapter, never wrote a sample here, and the site profile
    names no PSWS magnetometer instrument.  The magnetometer line then reads
    `--` and the magnetometer page line does not appear (R2, R4).

    Every dasi2 image installs and enables mag-recorder.  Its unit carries
    Restart=always and no start condition, so without the adapter it keeps
    trying and writes nothing.  A station whose adapter once delivered
    samples (the B4 hub swap, v3.72 #17), or whose profile declares one (a
    reflashed station starts with an empty /var/lib/mag-recorder), has a
    magnetometer that is missing: a fault."""
    if not env.service('mag-recorder.service').enabled or env.exists(device):
        return False
    if has_mag_history(env.reader, mag_dir):
        return False
    return not (env.mag_psws_id() if env.mag_psws_id else '')


def mag_line(env: Env, mag_dir: Path = MAG_DIR, device: str = MAG_DEVICE) -> Line:
    label = 'magnetometer'
    if not env.installed('mag-recorder'):
        return Line(ABSENT, label, 'not on this station')
    svc = env.service('mag-recorder.service')
    if not svc.enabled and not env.exists(device):
        # Bring-up installs it DORMANT (not enabled) when no sensor is on the
        # bus; with no unit enabled and no adapter there is nothing to run.
        # One that recorded here before and is still switched on has gone
        # missing: the drift line calls that a fault, and so must this one.
        if (env.mag_switched_on and env.mag_switched_on()
                and (has_mag_history(env.reader, mag_dir)
                     or (env.mag_seen_before and env.mag_seen_before()))):
            return Line(FAIL, label, 'the magnetometer is missing; mag-recorder has recorded from it '
                                     'before.  Check its USB cable.  If it is gone for good:  '
                                     'smd disable mag-recorder')
        return Line(OK, label, 'no magnetometer; dormant')
    if svc.enabled and not env.exists(device):
        if no_magnetometer(env, mag_dir, device):
            return Line(ABSENT, label, 'no magnetometer on this station')
        return Line(FAIL, label, f'no magnetometer adapter at {device}.  Check its USB cable.  '
                                 f'{MAG_FIX}')
    bad = service_problem(label, svc, 'mag-recorder', bringup_hold(env, radio=False))
    if bad:
        return bad
    samples = last_mag_samples(env.reader, mag_dir, env.now)
    newest = _sample_time(samples[-1]) if samples else None
    if newest is None or env.now - newest > MAG_FRESH_S:
        if is_young(svc, MAG_YOUNG_S):
            return Line(WAIT, label, 'mag-recorder just started; its first samples come '
                                     'within a minute')
        age = 'no sample today' if newest is None else f'no sample for {int(env.now - newest)} s'
        return Line(FAIL, label, f'{age}.  {MAG_FIX}')
    why = mag_frozen(samples)
    if why:
        return Line(FAIL, label, f'{why}.  {MAG_FIX}')
    return Line(OK, label, f"samples arriving, {float(samples[-1]['rt']):.1f} C")


# ---------------------------------------------------------------------------
# GRAPE and storage
# ---------------------------------------------------------------------------


TIMESTD_CONFIG = Path('/etc/hf-timestd/timestd-config.toml')
GRAPE_FRESH_S = 11 * 60
GRAPE_YOUNG_S = 12 * 60
STORAGE_PATH = '/var/lib'
STORAGE_MIN_FREE_PCT = 10.0
_PHASE_ENGINE_SHARED_HZ = (2500000, 5000000, 10000000, 15000000)


def read_timestd_config(reader=None, path: Path = TIMESTD_CONFIG) -> Optional[dict]:
    """hf-timestd's config, or None when absent.  The file is 0640
    timestd:timestd (clients/hftimestd.py), so this reads it through the
    Reader's sudo fallback."""
    import tomllib
    text = (reader or Reader()).tail(path, 4 * 1024 * 1024)
    return None if text is None else tomllib.loads(text)


def _channel_dir(description: str) -> str:
    """hf_timestd.paths.channel_name_to_dir: canonical SHARED_/WWV_<kHz> names
    pass through; anything else has its spaces turned into underscores."""
    return description.replace(' ', '_')


def grape_channels(cfg: dict) -> List[str]:
    """The raw_buffer directory names hf-timestd archives, from its config:
    every [[recorder.channel_group.*.channels]] entry whose archive flag
    (channel, then group, then [recorder]) is true.  In phase-engine mode a
    SHARED channel on 2.5, 5, 10 or 15 MHz becomes WWV_, WWVH_ and BPM_
    (core_recorder_v2.py _expand_channel_groups and the expansion before it)."""
    rec = cfg.get('recorder', {}) or {}
    engine = (cfg.get('ka9q', {}) or {}).get('source') or rec.get('engine', 'radiod')
    out = []
    for group in (rec.get('channel_group', {}) or {}).values():
        defaults = {k: v for k, v in group.items() if k != 'channels'}
        for ch in group.get('channels', []) or []:
            spec = {**defaults, **ch}
            if not spec.get('archive', rec.get('archive', True)):
                continue
            freq = int(spec.get('frequency_hz') or 0)
            desc = spec.get('description') or f'{freq / 1e6:.3f} MHz'
            if (engine == 'phase-engine' and freq in _PHASE_ENGINE_SHARED_HZ
                    and desc.startswith('SHARED')):
                out += [f'{t}_{freq // 1000}' for t in ('WWV', 'WWVH', 'BPM')]
            else:
                out.append(_channel_dir(desc))
    return out


def grape_roots(cfg: dict) -> List[Path]:
    """Where hf-timestd keeps finished raw IQ chunks: <data_root>/raw_buffer on
    disk.  Since v3.96 the writer puts every finished chunk there at once,
    with or without tiered storage.  The RAM folder holds only the open
    chunk's `.scratch` file, which stays fresh while every flush fails, so the
    check never looks there."""
    rec = cfg.get('recorder', {}) or {}
    data_root = Path(rec.get('production_data_root', '/var/lib/timestd'))
    return [data_root / 'raw_buffer']


GRAPE_CHUNK_SUFFIX = '.bin.zst'


def grape_line(env: Env) -> Line:
    label = 'GRAPE'
    if not env.installed('hf-timestd'):
        return Line(ABSENT, label, 'not on this station')
    cfg = env.timestd_config()
    if cfg is None:
        # A bring-up without the SDR defers hf-timestd's config with the rest
        # of the radio half (bare-metal v3.94 run 2, 2026-11-21).
        if radiod_dormant(env):
            return Line(WAIT, label, f'hf-timestd has no config at {TIMESTD_CONFIG}; '
                                     f'{RADIOD_DORMANT}')
        return Line(FAIL, label, f'hf-timestd has no config at {TIMESTD_CONFIG}.  '
                                 f'Tell the fleet admin.')
    channels = grape_channels(cfg)
    if not channels:
        return Line(ABSENT, label, 'hf-timestd archives no channel on this station')
    svc = env.service('timestd-core-recorder.service')
    bad = service_problem(label, svc, 'hf-timestd', bringup_hold(env))
    if bad:
        return bad
    days = [datetime.fromtimestamp(env.now - back * 86400, tz=timezone.utc).strftime('%Y%m%d')
            for back in (0, 1)]
    stale = []
    for ch in channels:
        newest = None
        for root in grape_roots(cfg):
            for day in days:
                m = env.reader.newest_mtime(root / ch / day, GRAPE_CHUNK_SUFFIX)
                if m is not None:
                    newest = m if newest is None else max(newest, m)
        if newest is None or env.now - newest > GRAPE_FRESH_S:
            stale.append(ch)
    if not stale:
        return Line(OK, label, f'all {len(channels)} channels wrote a file in the last 11 min')
    if is_young(svc, GRAPE_YOUNG_S):
        due = minutes(GRAPE_YOUNG_S - (svc.age_s or 0))
        return Line(WAIT, label, f'first files due in about {due} min (hf-timestd started '
                                 f'{minutes(svc.age_s or 0)} min ago)')
    return Line(FAIL, label, f'no file in 11 min from {", ".join(stale)}.  '
                             f'Tell the fleet admin.')


GUARD_MOUNTINFO = Path('/proc/self/mountinfo')
GUARD_ETC = Path('/etc/systemd/system')


def unguarded_data_mounts(mountinfo: Path = None, etc: Path = None) -> List[str]:
    """Data mounts under /var/lib (not the archive drive) that no unit's
    drop-in names in RequiresMountsFor: its writers would start without it."""
    mountinfo, etc = mountinfo or GUARD_MOUNTINFO, etc or GUARD_ETC
    try:
        mounts = [ln.partition(' - ')[0].split()[4] for ln in mountinfo.read_text().splitlines()
                  if len(ln.partition(' - ')[0].split()) >= 5]
    except OSError:
        return []
    data = [m for m in mounts if m.startswith('/var/lib/') and not m.startswith('/var/lib/sigmond/archive')]
    if not data:
        return []
    required = set()
    for f in etc.glob('*.d/*.conf'):
        try:
            for ln in f.read_text().splitlines():
                if ln.strip().startswith('RequiresMountsFor='):
                    required.update(ln.split('=', 1)[1].split())
        except OSError:
            pass
    return sorted(m for m in data if m not in required)


def storage_line(env: Env, path: str = STORAGE_PATH) -> Line:
    label = 'storage'
    total, free = env.disk(path)
    pct = 100.0 * free / total if total else 0.0
    loose = unguarded_data_mounts()
    if pct >= STORAGE_MIN_FREE_PCT and loose:
        return Line(WAIT, label, f'{path} has {int(pct)} % free; no writer waits for the data '
                                 f'disk at {", ".join(loose)}.  {RUN}smd storage guard')
    if pct >= STORAGE_MIN_FREE_PCT:
        return Line(OK, label, f'{path} has {int(pct)} % free')
    return Line(FAIL, label, f'{path} has only {int(pct)} % free.  Tell the fleet admin.')


def _disk(path: str) -> Tuple[int, int]:
    usage = shutil.disk_usage(path)
    return usage.total, usage.free


# ---------------------------------------------------------------------------
# The archive drive (docs/superpowers/specs/2026-11-12-archive-drive-design.md)
# ---------------------------------------------------------------------------
# The design's WARN is this file's WAIT: the drive needs a look, exit 2.

ARCHIVE_TOML = Path('/etc/sigmond/archive.toml')
ARCHIVE_HEALTH = Path('/var/lib/sigmond/archive-health.json')
ARCHIVER_STATUS = Path('/var/lib/timestd/archive-status.json')
ARCHIVER_STALE_S = 2 * 3600


def PRUNE_UNIT_FILES() -> List[Path]:
    base = Path('/etc/systemd/system')
    return [base / 'timestd-prune.service', *sorted(base.glob('timestd-prune.service.d/*.conf'))]


def _archive_mount_state(uuid: str, mount: Optional[str] = None) -> str:
    from .. import archive as ar
    return ar.mount_state(uuid, mount=Path(mount) if mount else None)


def _json_file(p: Path) -> dict:
    try:
        doc = json.loads(p.read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _archive_label_device() -> Optional[str]:
    """The partition carrying the archive label, from udev's by-label link
    (no root, no drive access), or None."""
    link = Path('/dev/disk/by-label/SIGMOND-ARCHIVE')
    try:
        return os.path.realpath(link) if link.exists() else None
    except OSError:
        return None


def _whole_disk(part: str) -> str:
    name = Path(part).name
    m = re.match(r'^(nvme\d+n\d+|mmcblk\d+)p\d+$', name) or re.match(r'^([a-z]+)\d+$', name)
    return m.group(1) if m else name


def archive_line(env: Env) -> Optional[Line]:
    """Reads files only (the config, sigmond's cached health reading, the
    archiver's status): never the drive, so a check cannot wake it or block
    on its automount."""
    import tomllib
    from .. import archive_health as H
    label = 'archive'
    try:
        cfg = tomllib.loads(ARCHIVE_TOML.read_text())
    except (OSError, ValueError):
        part = _archive_label_device()
        if not part:
            return None
        # A reinstall wipes /etc but not the drive (AI6VN-1, 2026-11-14).
        return Line(WAIT, label,
                    f'an archive drive ({part}) is plugged in but not set up on this machine.  '
                    f'{RUN}smd archive add --device {_whole_disk(part)} re-attaches it and keeps its data')
    fail, warn = [], []
    mount = str(cfg.get('mount', '/var/lib/sigmond/archive'))
    state = _archive_mount_state(str(cfg.get('uuid', '')), mount)
    if state == 'present':
        warn.append(f'the drive is plugged in but not mounted.  {RUN}sudo mount {mount}')
    elif state == 'absent':
        warn.append('the drive is not plugged in (archiving waits for it)')
    health = _json_file(ARCHIVE_HEALTH)
    if health.get('latest'):
        latest = H.reading_from_dict(health['latest'])
        v, reasons = H.verdict(latest)
        if v == 'fail':
            fail.extend(reasons)
        grown = H.grown(H.reading_from_dict(health.get('baseline') or {}), latest)
        warn.extend(f'{g} since it was added' for g in grown)
        if latest.temperature_c is not None and latest.temperature_c > H.WARN_TEMP_C:
            warn.append(f'temperature {latest.temperature_c} C')
    st = _json_file(ARCHIVER_STATUS)
    if state == 'mounted' and st:
        try:
            ran = datetime.strptime(st.get('run_utc', ''), '%Y-%m-%dT%H:%M:%SZ').replace(
                tzinfo=timezone.utc)
            if (datetime.now(timezone.utc) - ran).total_seconds() > ARCHIVER_STALE_S:
                warn.append(f'the archiver last ran {st.get("run_utc")}')
        except ValueError:
            pass
        if st.get('state') == 'full':
            warn.append('the drive is full with nothing left it may delete'
                        + (f' ({st["last_error"]})' if st.get('last_error') else ''))
        elif st.get('state') == 'error':
            warn.append(f'the archiver hit a drive error: {st.get("last_error")}')
        if st.get('failures'):
            warn.append(f'{st["failures"]} file(s) failed verification three times')
    elif state == 'mounted' and not st:
        warn.append(f'the archiver has not run yet; {RUN}smd archive add --upgrade (links and starts timestd-archive.timer)')
    for f in PRUNE_UNIT_FILES():
        try:
            if '--archive-root' in f.read_text():
                warn.append(f'{f} still moves raw days with --archive-root; '
                            f'{RUN}smd admin storage tune-timestd --apply')
                break
        except OSError:
            pass
    text = lambda items: '; '.join(items).encode('ascii', 'replace').decode()
    if fail:
        return Line(FAIL, label, text(fail) + '.  Copy off what you need and replace the drive.')
    if warn:
        return Line(WAIT, label, text(warn))
    held = st.get('channels') or {}
    days = max((v.get('days', 0) for v in held.values()), default=0)
    return Line(OK, label, f'drive mounted and healthy; {days} day(s) archived')


# ---------------------------------------------------------------------------
# Restarts and memory kills (docs/superpowers/plans/2026-11-14-restart-oom-reporting.md)
# ---------------------------------------------------------------------------

SERVICE_EVENTS = Path('/run/sigmond/service-events.json')


def services_line(env: Env) -> Line:
    """Reads the root timer's file, never the journal (hamsci cannot read
    PID 1 or kernel lines)."""
    from .. import service_events as se
    label = 'services'
    ascii_ = lambda s: s.encode('ascii', 'replace').decode()
    doc = se.read_status(SERVICE_EVENTS)
    if doc is None:
        return Line(WAIT, label, 'restarts and memory kills not collected yet '
                                 '(sigmond-service-events.timer runs every 5 min)')
    if doc.get('error'):
        return Line(WAIT, label, ascii_(f'service events could not be read: {doc["error"]}'))
    glob = doc.get('global_oom') or []
    if glob:
        victims = sorted({g.get('unit', '-') for g in glob})
        return Line(FAIL, label, ascii_(
            f'the machine ran out of memory {len(glob)} time(s) in 24 h; killed: '
            f'{", ".join(victims)} (last {glob[-1].get("utc")}).  Tell the fleet admin.'))
    warns, manual = [], 0
    for name, u in sorted((doc.get('units') or {}).items()):
        manual += u.get('manual_restarts', 0)
        if u.get('memcg_oom'):
            warns.append(f'{name}: {u["memcg_oom"]} memory kill(s) at its cap')
        if u.get('auto_restarts', 0) > se.RESTART_STORM:
            warns.append(f'{name}: {u["auto_restarts"]} automatic restarts')
        pct = u.get('peak_pct')
        if pct is not None and pct > se.PEAK_WARN_PCT:
            warns.append(f'{name}: memory peak {round(u["peak_bytes"] / 2**20)} of '
                         f'{round(u["max_bytes"] / 2**20)} MB ({pct:.0f} %) since it last started')
    if warns:
        return Line(WAIT, label, ascii_('; '.join(warns)))
    return Line(OK, label, f'no restarts or memory kills in 24 h'
                           + (f' ({manual} manual restarts)' if manual else ''))


# ---------------------------------------------------------------------------
# Log rotation
# ---------------------------------------------------------------------------
# One bad file in /etc/logrotate.d fails the whole unit every night while the
# other logs still rotate, so nobody notices (K9TRV-2 and K9TRV-3, 2027-01-01:
# an Ubuntu upgrade moved cloud-init's file to cloud-init-base and left the
# old copy).  Hence WAIT, this file's "needs a look".

LOGROTATE_DIR = Path('/etc/logrotate.d')
LOGROTATE_UNIT = 'logrotate.service'
LOGROTATE_TIMER = 'logrotate.timer'
LOGROTATE_WINDOW_MIN = 48 * 60      # the timer runs daily
_LOGROTATE_DUPLICATE = re.compile(r'^error: ([^/\s:]+):\d+ duplicate log entry for ')


def last_logrotate_run(journal: Sequence[str]) -> Tuple[bool, List[str]]:
    """(failed, its error lines) for the newest run in the unit's journal."""
    failed, errors = False, []
    for ln in journal:
        if ln.startswith(f'Starting {LOGROTATE_UNIT}'):
            failed, errors = False, []
        elif ln.startswith('error: '):
            errors.append(ln)
        elif ln.startswith(f'{LOGROTATE_UNIT}: Failed with result'):
            failed = True
    return failed, errors


def obsolete_logrotate_files(run=subprocess.run) -> List[str]:
    """Names in /etc/logrotate.d that dpkg calls obsolete: the package that
    installed them no longer ships them.  Empty where there is no dpkg."""
    try:
        r = run(['dpkg-query', '-W', '-f', '${Conffiles}\n'], capture_output=True,
                text=True, errors='replace', timeout=15, check=False)
    except (OSError, subprocess.SubprocessError):
        return []
    names = []
    for ln in (r.stdout or '').splitlines():
        parts = ln.split()
        if (len(parts) == 3 and parts[2] == 'obsolete'
                and os.path.dirname(parts[0]) == '/etc/logrotate.d'):
            names.append(os.path.basename(parts[0]))
    return names


def leftover_of(name: str, obsolete: Sequence[str], where: Path) -> Optional[str]:
    """The obsolete file that says exactly what `name` says, or None.  Only an
    identical copy is safe to move away."""
    try:
        want = (where / name).read_bytes()
    except OSError:
        return None
    for other in obsolete:
        try:
            if other != name and (where / other).read_bytes() == want:
                return other
        except OSError:
            pass
    return None


def logrotate_line(env: Env) -> Line:
    label = 'log rotation'
    svc = env.service(LOGROTATE_UNIT)
    if svc.state == 'absent':
        return Line(ABSENT, label, 'logrotate is not installed')
    try:
        failed, errors = last_logrotate_run(env.journal([LOGROTATE_UNIT], LOGROTATE_WINDOW_MIN))
    except Unreadable:
        failed, errors = False, []      # the unit's own state still counts
    # A reboot clears systemd's failed state, so the journal counts too.
    if failed or svc.state == 'failed':
        for err in errors:
            m = _LOGROTATE_DUPLICATE.match(err)
            old = m and leftover_of(m.group(1), env.obsolete_logrotate(), LOGROTATE_DIR)
            if old:
                return Line(WAIT, label,
                            f'the last run failed: {LOGROTATE_DIR}/{old} is a leftover copy of '
                            f'{m.group(1)}.  This line clears at the next daily run.  '
                            f'{FIX}sudo mv {LOGROTATE_DIR}/{old} /var/backups/')
        why = errors[0][len('error: '):] if errors else 'no reason in the journal'
        return Line(WAIT, label, f'the last run failed: {why}.  '
                                 f'{RUN}sudo journalctl -u {LOGROTATE_UNIT}')
    timer = env.service(LOGROTATE_TIMER)
    if timer.state != 'active':
        return Line(WAIT, label, f'{LOGROTATE_TIMER} is {timer.state}, so logs do not rotate.  '
                                 f'{FIX}sudo systemctl enable --now {LOGROTATE_TIMER}')
    return Line(OK, label, 'the last run had no errors')


# ---------------------------------------------------------------------------
# Uploads
# ---------------------------------------------------------------------------

UPLOAD_ACK_S = 30 * 60
NEW_STATION = 'new station:'     # the wizard's reason, and setup_status.CONFIRMED_REASON
# The heartbeat ships through hs-uploader too, every five minutes, whatever
# the site sink switch says.  Its cursor proves nothing about spots or data.
HEARTBEAT_TABLE = 'station.heartbeat'


def read_backlog(run=subprocess.run, euid=os.geteuid) -> dict:
    """hs_uploader.backlog's summary of watermarks.db, read out of process by
    heartbeat._read_backlog.  When the store refuses this user, ask once
    more through `sudo -n`."""
    from ..heartbeat import HeartbeatPaths, ReaderUnavailable, _read_backlog
    paths = HeartbeatPaths()
    try:
        out = _read_backlog(paths)
    except ReaderUnavailable as exc:
        return {'readable': False, 'reason': str(exc)}
    db = paths.watermarks_db
    if out.get('readable') or euid() == 0 or not os.path.exists(db) or os.access(db, os.R_OK):
        return out
    try:
        r = run(['sudo', '-n', 'env', f'PYTHONPATH={paths.hs_uploader_src}', sys.executable,
                 '-P', '-m', 'hs_uploader.backlog', db],
                capture_output=True, text=True, errors='replace', timeout=20, check=False,
                cwd='/')   # root must not import from a directory another user can write
        return json.loads(r.stdout) if r.returncode == 0 else out
    except (OSError, subprocess.SubprocessError, ValueError):
        return out


def _parse_ts(ts) -> Optional[float]:
    try:
        t = datetime.fromisoformat(str(ts).replace('Z', '+00:00'))
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp()


# bringup.UPLOAD_HOLD_REASON: the hold a first install from the repos sets.
FIRST_INSTALL_HOLD = 'first install from the repos: held until checks pass'


def is_new_station(reason: str) -> bool:
    """True for the reasons an install writes.  The carry-over appends to
    them, so the start decides."""
    return reason.startswith((NEW_STATION, FIRST_INSTALL_HOLD))


def uploads_line(env: Env) -> Line:
    label = 'uploads'
    up = env.coordination().uploads
    reason = (up.reason or '').strip()
    if up.mode == 'discard':
        if reason.startswith(NEW_STATION):
            return Line(WAIT, label, f'off, new station: it stores no spots until you confirm '
                                     f'its name and place; {RUN}smd setup confirm')
        return Line(FAIL, label, f'off ({reason or "no reason given"}).  '
                                 f'Ask the fleet admin.')
    if up.mode == 'hold':
        # The first install's own hold waits while radiod sits dormant: the
        # checks it waits on cannot pass before the SDR (controller's ruling,
        # bare-metal v3.94 run 2).  Any other hold keeps its FAIL.
        if reason.startswith(FIRST_INSTALL_HOLD) and radiod_dormant(env):
            return Line(WAIT, label, f'hold ({reason}); {RADIOD_DORMANT}')
        # A new station that stores and sends nothing waits for its operator.
        # A broken radio still fails, on its own lines.
        if is_new_station(reason):
            return Line(WAIT, label, f'storing and sending nothing, new station; '
                                     f'for the next step, {RUN}smd setup')
        return Line(FAIL, label, f'hold ({reason or "no reason given"}).  Ask the fleet admin.')
    backlog = env.backlog()
    if not backlog.get('readable'):
        return Line(FAIL, label, f'cannot read the upload backlog: '
                                 f'{backlog.get("reason", "no reason given")}')
    dead = [(p.get('name', '?'), int(p.get('dead_letter_recent_count') or 0))
            for p in backlog.get('pipelines', [])]
    dead = [(n, c) for n, c in dead if c]
    if dead:
        total = sum(c for _, c in dead)
        names = ', '.join(n for n, _ in dead)
        return Line(FAIL, label, f'{total} upload{"s" if total != 1 else ""} failed for good '
                                 f'in the last 24 h ({names}).  Tell the fleet admin.')
    acks = [_parse_ts(c.get('last_ack')) for c in backlog.get('cursors', [])
            if c.get('table_name') != HEARTBEAT_TABLE]
    acks = [a for a in acks if a is not None]
    switched = env.coordination_age_s()
    if switched is not None:
        # While the switch stands off, hs-uploader's DiscardTransport acks every
        # batch against the real destination's cursor and ships nothing.  An ack
        # stamped before the switch last changed proves no delivery.
        acks = [a for a in acks if a > env.now - switched]
    newest = max(acks) if acks else None
    if newest is not None and env.now - newest <= UPLOAD_ACK_S:
        return Line(OK, label, f'on; last delivery {minutes(env.now - newest)} min ago, '
                               f'no failure in 24 h')
    if switched is not None and switched < UPLOAD_ACK_S:
        return Line(WAIT, label, f'on since {minutes(switched)} min ago; the first delivery '
                                 f'comes within 30 min')
    return Line(FAIL, label, 'on, but nothing delivered in 30 min.  Tell the fleet admin.')


def _coordination():
    from ..coordination import load_coordination
    from ..paths import COORDINATION_PATH
    return load_coordination(COORDINATION_PATH)


def _switch_age_s(*, now: Optional[float] = None, marker=None, site=None,
                  coordination=None) -> Optional[float]:
    """Seconds since the site sink switch last changed.

    Once the carry-over marker stands, ``site.toml`` holds the switch and
    its ``set_at`` dates the change (spec §7.5); coordination.toml only
    mirrors it, and a mirror repair or a hand edit moves its mtime.  A
    ``set_at`` that cannot be read dates nothing (None).  Before the
    marker, coordination.toml's mtime dates it, as part 1 did.  Reads
    files only, never through a link."""
    import tomllib
    from .. import sink_state
    from ..paths import COORDINATION_PATH
    from ..safe_write import read_nofollow
    now = time.time() if now is None else now
    marker = sink_state.MARKER_PATH if marker is None else marker
    if not sink_state.marker_stands(marker):
        path = COORDINATION_PATH if coordination is None else coordination
        try:
            return now - os.stat(path).st_mtime
        except OSError:
            return None
    site = sink_state.SINKS_DIR / 'site.toml' if site is None else site
    try:
        text = read_nofollow(site)
        at = tomllib.loads(text).get('set_at') if text is not None else None
    except (OSError, ValueError):            # TOMLDecodeError is a ValueError
        return None
    ts = _parse_ts(at) if isinstance(at, str) and at else None
    return None if ts is None else now - ts


# ---------------------------------------------------------------------------
# The VM's own pages
# ---------------------------------------------------------------------------


HTTP_TIMEOUT_S = 3.0
PAGES = (('receiver page', 8081, None),
         ('station pages', 8000, None),
         ('magnetometer page', 8082, 'mag-recorder'))
MAG_PAGE = 'magnetometer page'
RECEIVER_PAGE = 'receiver page'


def http_status(url: str, timeout: float = HTTP_TIMEOUT_S,
                urlopen=urllib.request.urlopen) -> Tuple[Optional[int], str]:
    """(status, '') when the server answers, (None, why) when it does not."""
    try:
        with urlopen(url, timeout=timeout) as resp:
            return resp.status, ''
    except urllib.error.HTTPError as exc:
        return exc.code, ''
    except Exception as exc:  # noqa: BLE001 -- refused, timed out, reset, ...
        reason = getattr(exc, 'reason', None) or exc
        return None, str(reason)


def page_check(label: str, port: int, needs: Optional[str], radio: bool = False):
    def check(env: Env) -> Optional[Line]:
        if needs and not env.installed(needs):
            return None
        url = f'http://127.0.0.1:{port}'
        status, why = env.http(url + '/')
        if status == 200:
            return Line(OK, label, f'{url} answers')
        if radio and radiod_dormant(env):
            return Line(WAIT, label, f'{url} does not answer; {RADIOD_DORMANT}')
        return Line(FAIL, label, f'{url} does not answer: '
                                 f'{why or f"status {status}"}')
    return check


def mag_page_line(env: Env, mag_dir: Path = MAG_DIR, device: str = MAG_DEVICE) -> Optional[Line]:
    """The magnetometer page line, present exactly when the magnetometer
    line is not `--` (R4): a station with no magnetometer owes no gmag-webui
    answer.  sigmond-check on the host prints its own magnetometer page line
    only when this one appears."""
    if not env.installed('mag-recorder') or no_magnetometer(env, mag_dir, device):
        return None
    if not env.service('mag-recorder.service').enabled and not env.exists(device):
        return None         # dormant: the magnetometer line says so, and no page is owed
    return page_check(MAG_PAGE, 8082, None)(env)


def _status_name(host: str) -> str:
    """`ac0g-b1-a-status.local` -> `ac0g-b1-a` (a short name for the text)."""
    for tail in ('-status.local', '.local'):
        if host.endswith(tail):
            return host[:-len(tail)]
    return host


def receivers_line(env: Env) -> Optional[Line]:
    """One line for the [[receiver]] list: per receiver, how many of its
    instances run.  FAIL when a receiver has none running, WAIT when some are
    down.  An instance with no unit counts as down.  A default client set
    counts only the clients installed here; no list means no line."""
    from .. import instance, receivers
    from ..bringup import _REPORTER_KEYED
    label = 'receivers'
    try:
        recs = receivers.load_receivers()
    except receivers.ReceiverError as exc:
        return Line(FAIL, label, f'the [[receiver]] list does not load: {exc}')
    if not recs:
        return None         # no list: the host looks as it did before
    parts, worst = [], OK
    dormant = radiod_dormant(env)
    for r in recs:
        clients = receivers.effective_clients(r, _REPORTER_KEYED)
        if not r.clients:   # the default set: only what this host installs
            clients = tuple(c for c in clients if env.installed(c))
        if not clients:
            continue
        rid = instance.parse_user_reporter_id(r.reporter_id)
        down = [c for c in clients
                if env.service(instance.unit_name(c, rid)).state != 'active']
        up = len(clients) - len(down)
        part = (f'{receivers._display(r.reporter_id)} <- '
                f'{_status_name(r.radiod or r.kiwisdr)}: {up}/{len(clients)} active')
        if down:
            part += f' ({", ".join(down)} down)'
        parts.append(part)
        if up == 0 and dormant:
            worst = WAIT if worst != FAIL else worst
        elif up == 0:
            worst = FAIL
        elif down and worst != FAIL:
            worst = WAIT
    if not parts:
        return Line(ABSENT, label, 'no recorder installed for the listed receivers')
    text = '; '.join(parts)
    if dormant:
        text += f'; {RADIOD_DORMANT}'
    return Line(worst, label, text)


# ---------------------------------------------------------------------------
# topology.toml against what runs (sigmond.topology_drift)
# ---------------------------------------------------------------------------

def _drift():
    from ..topology import load_topology
    from ..topology_drift import topology_drift
    return topology_drift(load_topology())


def _mag_switched_on() -> Optional[bool]:
    from ..topology import TOPOLOGY_PATH, load_topology
    try:
        if not Path(TOPOLOGY_PATH).exists():
            return None
        comp = load_topology().components.get('mag-recorder')
        return bool(comp and comp.enabled)
    except Exception:                                  # noqa: BLE001 -- unread is not off
        return None


def _mag_seen_before() -> bool:
    from ..drift.devices import seen_before
    return seen_before('mag-recorder')


def topology_line(env: Env) -> Optional[Line]:
    """FAIL when a client runs that topology does not enable (sigmond renders
    its uploads nowhere), or an enabled client stands stopped.  A client that
    another line already watches (CHECK_META's client column) is left to that
    line, so one fault never prints twice."""
    label = 'topology'
    if env.drift is None:
        return None
    d = env.drift()
    watched = {meta[2] for meta in CHECK_META.values() if meta[2]}
    stopped = [n for n in d.enabled_not_running if n not in watched]
    if d.running_not_enabled:
        names = ' '.join(d.running_not_enabled)
        one = len(d.running_not_enabled) == 1
        return Line(FAIL, label, f'{", ".join(d.running_not_enabled)} '
                    f'{"runs" if one else "run"} but topology does not enable '
                    f'{"it" if one else "them"}, so '
                    f'{"its" if one else "their"} uploads do not render.  '
                    f'{FIX}stop {"it" if one else "them"}: smd disable {names}; '
                    f'or, if {"it" if one else "they"} should run: smd enable {names}')
    if stopped:
        names = ' '.join(stopped)
        hold = bringup_hold(env)
        if hold:
            return Line(WAIT, label, f'{", ".join(stopped)} enabled, not running; {hold}')
        return Line(FAIL, label, f'{", ".join(stopped)} enabled in topology but '
                    f'not running.  {FIX}smd start {names}')
    return Line(OK, label, 'every running client is enabled, and every enabled one runs')


# ---------------------------------------------------------------------------
# The drift report (docs/superpowers/specs/2026-11-18-drift-report-design.md)
# ---------------------------------------------------------------------------
# The daily timer writes it; this line only reads it.  The spec's stale "!"
# is this file's WAIT (as the archive line's WARN is).

DRIFT_JSON = Path('/var/lib/sigmond/drift.json')
DRIFT_STALE_S = 36 * 3600


def _drift_age_s(doc: dict, path: Path, now: float) -> Optional[float]:
    try:
        made = datetime.strptime(str(doc.get('generated_at', '')),
                                 '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        return now - made.timestamp()
    except ValueError:
        try:
            return now - path.stat().st_mtime
        except OSError:
            return None


def _plural(n: int, word: str) -> str:
    return f'{n} {word}{"" if n == 1 else "s"}'


def drift_line(env: Env, path: Optional[Path] = None) -> Optional[Line]:
    """FAIL when the latest drift report holds a fault (the first one, with
    its fix); WAIT when the report is older than 36 h; ok with the counts
    otherwise; -- before the timer has written one."""
    label = 'drift'
    path = Path(path or DRIFT_JSON)
    if not path.exists():
        return Line(ABSENT, label, f'no drift report yet.  {RUN}smd align (prints one now)')
    doc = _json_file(path)
    if not doc:
        return Line(WAIT, label, f'{path} does not parse.  {RUN}smd align (prints a current report)')
    items = [i for i in (doc.get('items') or []) if isinstance(i, dict)]
    faults = [i for i in items if i.get('severity') == 'fault']
    n_drift = len(items) - len(faults)
    accepted = [a for a in (doc.get('accepted') or []) if isinstance(a, dict)]
    n_test = sum(1 for a in accepted if a.get('kind') == 'test')
    note = ''
    if accepted:
        note = f'; {len(accepted)} accepted ({_plural(n_test, "test")})'
    reminders = doc.get('reminders') or []
    if reminders:
        note += f'; {_plural(len(reminders), "test")} to restore soon'
    age = _drift_age_s(doc, path, env.now)
    if age is not None and age > DRIFT_STALE_S:
        return Line(WAIT, label, f'drift report stale (written {doc.get("generated_at") or "?"}, '
                                 f'{int(age // 3600)} h ago); the daily timer has not run.  '
                                 f'{RUN}smd align (prints a current report)')
    if faults:
        f = faults[0]
        return Line(FAIL, label, f'{_plural(len(faults), "fault")}, {n_drift} drift{note}; '
                                 f'{f.get("kind")} {f.get("subject")}: {f.get("detail")}.  '
                                 f'{FIX}{f.get("fix")}')
    if n_drift:
        kinds: dict = {}
        for i in items:
            kinds[i.get('kind')] = kinds.get(i.get('kind'), 0) + 1
        by = ', '.join(f'{n} {k}' for k, n in sorted(kinds.items(), key=lambda kv: str(kv[0])))
        return Line(OK, label, f'no faults; {n_drift} drift ({by}){note}.  {RUN}smd align lists them')
    rel = doc.get('release')
    against = f' {doc.get("baseline")} {rel}' if rel else ' its release'
    return Line(OK, label, f'nothing differs from{against}{note}')


# ---------------------------------------------------------------------------
# wsprnet delivery
# ---------------------------------------------------------------------------
#
# The station never posts to wsprnet itself: wd30 stores every spot and its
# forwarder posts them on.  So "uploads ok" proves only that the gateway took
# the tar.  Dec 17-18 2026 wd30's disk filled, it stored nothing for 16 h, and
# every proxied station vanished from wsprnet while each one looked healthy;
# its operators rebooted stations that had nothing wrong.  This line asks the
# public read-only ClickHouse on the WD servers (port 80, no credentials) for
# the reporter's newest spot on wsprdaemon.org and on wsprnet (wspr.rx), so a
# delay shows here and is placed where it is.

WSPRNET_SERVERS = ('wd30.wsprdaemon.org', 'wd20.wsprdaemon.org', 'wd10.wsprdaemon.org')
WSPRNET_TIMEOUT_S = 10.0
# wd30 posts every 5 min after a 2 min settle; an hour is far past normal.
WSPRNET_LAG_S = 3600
WSPRNET_WD_DAYS = 2
WSPRNET_NET_DAYS = 7
_REPORTER_RE = re.compile(r'[A-Z0-9/=-]{2,20}')


class WsprnetUnanswered(Exception):
    """No WD server answered the delivery query."""


def _wspr_reporters() -> List[str]:
    from ..instance import display_reporter_id, list_instances
    return sorted({display_reporter_id(i.reporter_id)
                   for i in list_instances(['wspr-recorder'])})


def wsprnet_query(reporters: Sequence[str]) -> str:
    """One query, both sides: the newest spot per reporter in wsprdaemon.spots
    (what wd30 stored) and in wspr.rx (what wsprnet holds)."""
    names = ', '.join("'%s'" % r for r in reporters if _REPORTER_RE.fullmatch(r))
    if not names:
        raise ValueError('no valid reporter id')
    return ("SELECT r, maxIf(t, s = 'wd'), maxIf(t, s = 'net') FROM ("
            f"SELECT rx_sign AS r, toUnixTimestamp(max(time)) AS t, 'wd' AS s "
            f"FROM wsprdaemon.spots WHERE rx_sign IN ({names}) "
            f"AND time > now() - INTERVAL {WSPRNET_WD_DAYS} DAY GROUP BY r "
            f"UNION ALL SELECT rx_sign, toUnixTimestamp(max(time)), 'net' "
            f"FROM wspr.rx WHERE rx_sign IN ({names}) "
            f"AND time > now() - INTERVAL {WSPRNET_NET_DAYS} DAY GROUP BY rx_sign"
            ") GROUP BY r FORMAT JSONCompact")


def ask_wsprnet(reporters: Sequence[str], servers: Sequence[str] = WSPRNET_SERVERS,
                urlopen=urllib.request.urlopen) -> Tuple[str, dict]:
    """(server that answered, {reporter: (wd_epoch, net_epoch)}), 0 read as None.
    wd30 first: it is the host that forwards, so its own table is the one
    to compare with wsprnet."""
    from urllib.parse import urlencode
    sql = wsprnet_query(reporters)
    why = []
    for host in servers:
        url = f'http://{host}/?' + urlencode({'query': sql})
        try:
            with urlopen(url, timeout=WSPRNET_TIMEOUT_S) as resp:
                doc = json.loads(resp.read().decode('utf-8', 'replace'))
        except Exception as exc:                 # noqa: BLE001 -- try the next server
            why.append(f'{host.split(".")[0]}: {getattr(exc, "reason", None) or exc}')
            continue
        out = {}
        for r, wd, net in doc.get('data', []):
            out[r] = (int(wd) or None, int(net) or None)
        return host, out
    raise WsprnetUnanswered('; '.join(why))


def _hm(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime('%H:%M UTC')


def _hours(seconds: float) -> str:
    h = seconds / 3600
    return f'{h:.0f} h' if h >= 2 else f'{int(seconds // 60)} min'


def wsprnet_line(env: Env) -> Optional[Line]:
    label = 'wsprnet'
    if not env.installed('wspr-recorder'):
        return None
    reporters = env.wspr_reporters()
    if not reporters:
        return None
    try:
        host, got = env.wsprnet(reporters)
    except WsprnetUnanswered as exc:
        return Line(WAIT, label, f'cannot ask wsprdaemon.org whether spots reach wsprnet '
                                 f'({exc}); the internet path may be down')
    unseen, behind, quiet = [], [], []
    for r in reporters:
        wd, net = got.get(r, (None, None))
        if wd is None or env.now - wd > WSPRNET_LAG_S:
            quiet.append((r, wd))
        elif net is None:
            unseen.append(r)
        elif wd - net > WSPRNET_LAG_S:
            behind.append((r, wd - net, net))
    where = 'the delay is at wsprdaemon.org, not on this station; nothing to fix here'
    if behind:
        r, lag, net = max(behind, key=lambda x: x[1])
        more = f' (and {_plural(len(behind) - 1, "other reporter")})' if len(behind) > 1 else ''
        return Line(WAIT, label, f'wsprdaemon.org has the spots, but wsprnet is {_hours(lag)} '
                                 f'behind for {r}{more}: its newest spot there is from '
                                 f'{_hm(net)}; {where}')
    if quiet:
        r, wd = quiet[0]
        seen = f'since {_hm(wd)}' if wd else f'in {WSPRNET_WD_DAYS} days'
        return Line(WAIT, label, f'wsprdaemon.org has stored no spot from {r} {seen}.  '
                                 f'If WSPR and uploads above are ok, {where}')
    if unseen and len(unseen) == len(reporters):
        return Line(ABSENT, label, f'not judged: wsprnet shows no spot under '
                                   f'{", ".join(unseen)} in {WSPRNET_NET_DAYS} days '
                                   f'(a merged site posts under its site name)')
    return Line(OK, label, f'spots reach wsprnet via {host.split(".")[0]}, '
                           f'under {_hours(WSPRNET_LAG_S)} behind')


# ---------------------------------------------------------------------------
# The lines, in the order the installer reads them (spec §2).  Each entry is
# (label, function); a function returns a Line, or None for a line that does
# not apply here at all.  Later tasks add their entries in place.
# ---------------------------------------------------------------------------

CHECKS: List[Tuple[str, Callable[[Env], Optional[Line]]]] = [
    ('bring-up', bringup_line),
    ('PSK', psk_line),
    ('WSPR', wspr_line),
    ('receivers', receivers_line),
    ('magnetometer', mag_line),
    ('GRAPE', grape_line),
    ('storage', storage_line),
    ('archive', archive_line),
    ('services', services_line),
    ('log rotation', logrotate_line),
    ('topology', topology_line),
    ('drift', drift_line),
    ('uploads', uploads_line),
    ('wsprnet', wsprnet_line),
    ('meteor scatter', meteor_line),
    *[(label, mag_page_line if label == MAG_PAGE else page_check(label, port, needs, radio=(label == RECEIVER_PAGE)))
      for label, port, needs in PAGES],
]
