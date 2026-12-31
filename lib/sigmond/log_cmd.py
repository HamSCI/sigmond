"""smd admin log — journal tailing, file-log tailing, and runtime log-level control.

Implements the sigmond side of client contract §10 (log_paths) and §11
(runtime log level via coordination.env + SIGHUP).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .catalog import find_client_binary
from .paths import COORDINATION_ENV


def client_env_key(client_name: str) -> str:
    """'psk-recorder' → 'PSK_RECORDER_LOG_LEVEL'."""
    return client_name.upper().replace('-', '_') + '_LOG_LEVEL'


# ── inventory log_paths ──────────────────────────────────────────────

def get_inventory_log_paths(client_name: str, timeout: float = 5.0) -> Optional[dict]:
    """Shell out to `<client> inventory --json` and return the log_paths dict."""
    binary = find_client_binary(client_name)
    if not binary:
        return None
    try:
        proc = subprocess.run(
            [binary, 'inventory', '--json'],
            capture_output=True, text=True, timeout=timeout,
        )
        if proc.returncode != 0:
            return None
        data = json.loads(proc.stdout)
        return data.get('log_paths')
    except (subprocess.SubprocessError, json.JSONDecodeError, OSError):
        return None


def flatten_log_paths(obj: dict | str, _result: list[str] | None = None) -> list[str]:
    """Recursively flatten a nested log_paths dict into a list of file paths.

    String values containing shell-glob metacharacters (``*`` ``?``
    ``[``) are expanded against the filesystem before being added —
    a client that rotates its log file per day (e.g. mag-recorder's
    ``samples-YYYY-MM-DD.jsonl``) can list a single glob in its
    inventory and have callers see every currently-extant file.
    Globs that match nothing pass through verbatim so the missing-
    file warning at the call site still fires.
    """
    if _result is None:
        _result = []
    if isinstance(obj, str):
        if any(c in obj for c in "*?["):
            import glob as _glob
            matches = sorted(_glob.glob(obj))
            if matches:
                _result.extend(matches)
            else:
                _result.append(obj)    # keep so caller can warn
        else:
            _result.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            flatten_log_paths(v, _result)
    return _result


# ── journal follow ───────────────────────────────────────────────────

def follow_journal(units: list[str]) -> int:
    """exec into journalctl --follow for the given systemd units."""
    cmd = ['journalctl', '--follow', '--no-hostname', '-n', '50']
    for u in units:
        cmd.extend(['-u', u])
    os.execvp(cmd[0], cmd)


# ── file follow ──────────────────────────────────────────────────────

def follow_files(paths: list[str]) -> int:
    """exec into tail -F for the given file paths: by name, since a client
    may rotate its own log (psk-recorder does, daily)."""
    existing = [p for p in paths if Path(p).exists()]
    if not existing:
        return 1
    cmd = ['tail', '-F', '-n', '20'] + existing
    os.execvp(cmd[0], cmd)


# ── log level ────────────────────────────────────────────────────────

def set_log_level(
    client_name: Optional[str],
    level: str,
    env_path: Path = COORDINATION_ENV,
    until: Optional[datetime] = None,
) -> str:
    """Write a log-level entry into coordination.env.

    With `until`, also write <KEY>_UNTIL (ISO, Z) and, if none is recorded
    yet, <KEY>_ROUTINE holding the previous value (empty if none), so
    expire_log_levels can restore it.

    If client_name is None, writes CLIENT_LOG_LEVEL (generic fallback).
    Returns the key that was written.
    """
    level = level.upper()
    if level not in ('DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'):
        raise ValueError(f"invalid log level: {level}")

    key = client_env_key(client_name) if client_name else 'CLIENT_LOG_LEVEL'
    if until is None:
        # A newer plain write supersedes any pending expiry.
        _drop_env_keys(env_path, {f'{key}_UNTIL', f'{key}_ROUTINE'})
    else:
        current = _read_env(env_path)
        if f'{key}_ROUTINE' not in current:
            _upsert_env_line(env_path, f'{key}_ROUTINE', current.get(key, ''))
        until = until.astimezone(timezone.utc)
        _upsert_env_line(env_path, f'{key}_UNTIL',
                         until.strftime('%Y-%m-%dT%H:%M:%SZ'))
    _upsert_env_line(env_path, key, level)
    return key


def _read_env(env_path: Path) -> dict:
    out: dict = {}
    try:
        for line in env_path.read_text().splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                k, _, v = line.partition('=')
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def expire_log_levels(env_path: Path, now: datetime) -> list[str]:
    """Restore every raised level whose <KEY>_UNTIL has passed.

    Writes back <KEY>_ROUTINE, or removes KEY when that is empty, and drops
    _UNTIL and _ROUTINE.  Returns the keys restored."""
    env = _read_env(env_path)
    restored: list[str] = []
    drop: set[str] = set()
    sets: dict[str, str] = {}
    for name, value in env.items():
        if not name.endswith('_LOG_LEVEL_UNTIL'):
            continue
        key = name[:-len('_UNTIL')]
        try:
            when = datetime.strptime(value, '%Y-%m-%dT%H:%M:%SZ').replace(
                tzinfo=timezone.utc)
        except ValueError:
            continue
        if when > now:
            continue
        routine = env.get(f'{key}_ROUTINE', '')
        if routine:
            sets[key] = routine
        else:
            drop.add(key)
        drop.update((name, f'{key}_ROUTINE'))
        restored.append(key)
    if not restored:
        return []
    _rewrite_env(env_path, drop, sets)
    return sorted(restored)


def _rewrite_env(env_path: Path, drop: set, sets: dict) -> None:
    out = []
    for line in env_path.read_text().splitlines():
        k = line.partition('=')[0].strip()
        if k in drop:
            continue
        if k in sets:
            line = f'{k}={sets[k]}'
        out.append(line)
    while out and not out[-1].strip():
        out.pop()
    _atomic_write(env_path, '\n'.join(out) + '\n' if out else '')


def _drop_env_keys(env_path: Path, keys: set) -> None:
    if keys & set(_read_env(env_path)):
        _rewrite_env(env_path, keys, {})


def _upsert_env_line(env_path: Path, key: str, value: str) -> None:
    """Insert or update KEY=VALUE in an env file, preserving other lines."""
    lines: list[str] = []
    found = False

    if env_path.exists():
        lines = env_path.read_text().splitlines()
        for i, line in enumerate(lines):
            if line.startswith(f'{key}='):
                lines[i] = f'{key}={value}'
                found = True
                break

    if not found:
        if lines and not lines[-1].startswith('#') and lines[-1].strip():
            lines.append('')
        lines.append(f'{key}={value}')

    _atomic_write(env_path, '\n'.join(lines) + '\n')


def _atomic_write(env_path: Path, text: str) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_path = tempfile.mkstemp(dir=env_path.parent, suffix='.env.tmp')
    try:
        with os.fdopen(tmp_fd, 'w') as f:
            f.write(text)
        # mkstemp makes 0600 files; keep the target's mode and owner so
        # clients running as other service users can still read it.
        try:
            st = os.stat(env_path)
        except FileNotFoundError:
            os.chmod(tmp_path, 0o644)
        else:
            os.chmod(tmp_path, st.st_mode & 0o7777)
            try:
                os.chown(tmp_path, st.st_uid, st.st_gid)
            except PermissionError:
                pass
        os.replace(tmp_path, env_path)
    except BaseException:
        os.unlink(tmp_path)
        raise


def _main_pid(unit: str) -> int:
    """The unit's main process, or 0 when it isn't running."""
    try:
        r = subprocess.run(
            ['systemctl', 'show', '--property=MainPID', '--value', unit],
            capture_output=True, text=True,
        )
        return int(r.stdout.strip() or 0) if r.returncode == 0 else 0
    except (OSError, ValueError):
        return 0


def catches_sighup(pid: int, proc: Path = Path('/proc')) -> bool:
    """True when the process has its own SIGHUP handler.

    The kernel lists the signals a process catches in the SigCgt mask.
    SIGHUP is signal 1, the lowest bit.  A process without a handler is
    killed by it, so anything unreadable counts as "no".
    """
    try:
        text = (proc / str(pid) / 'status').read_text()
        for line in text.splitlines():
            if line.startswith('SigCgt:'):
                return bool(int(line.split()[1], 16) & 1)
    except (OSError, ValueError, IndexError):
        pass
    return False


def send_sighup(units: list[str]) -> list[str]:
    """Send SIGHUP to the main process of each unit that handles it.

    SIGHUP kills a process that has no handler for it (hf-timestd's
    services have none), and `systemctl kill` signals every process of a
    unit by default, decoders included.  So a unit whose main process does
    not catch SIGHUP is left alone, and only the main process is signalled.

    Returns the units whose signal failed; a unit left alone is not a
    failure.
    """
    failed = []
    for unit in units:
        pid = _main_pid(unit)
        if not pid or not catches_sighup(pid):
            continue
        r = subprocess.run(
            # --kill-who: systemd before 252 has no --kill-whom, and later
            # ones still take this spelling.
            ['systemctl', 'kill', '--kill-who=main', '--signal=HUP', unit],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            failed.append(unit)
    return failed
