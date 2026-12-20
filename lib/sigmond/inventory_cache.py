"""Keep each client's last `<client> inventory --json` answer until it can
have changed.

Each inventory call starts a fresh Python process that imports the client's
package to print one page of JSON: a second or two of CPU per client.
sigmond asked every client this on every storage pass (each 2 minutes) and on
every `smd status`, although the answer changes only when the client's
config or code does.  On W2NAF, 2026-12-20, those calls helped crowd the
first seconds of the minute, where radiod's FFT was already short of CPU.

An answer stays in use while all of these hold:

- the client's binary resolves to the same file, with the same mtime;
- no file under /etc/<client>/ was added, removed or modified;
- its checkout at /opt/git/sigmond/<client> sits on the same commit;
- the answer is less than MAX_AGE_S old.  The backstop covers what the
  fingerprint cannot see: an inventory that reports live state, or a
  sibling library updated beneath the client.

Only a clean answer (exit 0, valid JSON) is kept, so a failure is always
asked again.  SIGMOND_INVENTORY_FRESH=1 skips the cache for one command.  A
cache directory that cannot be written costs nothing but the saving.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional

CACHE_DIR = Path(os.environ.get("SIGMOND_INVENTORY_CACHE_DIR")
                 or "/run/sigmond/inventory")
ETC_ROOT = Path("/etc")
GIT_BASE = Path("/opt/git/sigmond")
MAX_AGE_S = 3600
FRESH_ENV = "SIGMOND_INVENTORY_FRESH"
# A config tree larger than this is not walked; its fingerprint then reads
# "too big" and every call asks again, the behaviour before the cache.
_MAX_CONFIG_FILES = 2000


def _config_state(etc_dir: Path) -> Optional[str]:
    if not etc_dir.is_dir():
        return "absent"
    h = hashlib.sha256()
    n = 0
    try:
        for root, dirs, files in os.walk(etc_dir):
            dirs.sort()
            for name in sorted(files):
                p = os.path.join(root, name)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                h.update(f"{p}\0{st.st_mtime_ns}\0{st.st_size}\n".encode())
                n += 1
                if n > _MAX_CONFIG_FILES:
                    return None
    except OSError:
        return None
    return h.hexdigest()


def _git_head(repo: Path) -> str:
    git = repo / ".git"
    try:
        head = (git / "HEAD").read_text().strip()
    except OSError:
        return "no-checkout"
    if not head.startswith("ref: "):
        return head
    ref = head[5:].strip()
    try:
        return (git / ref).read_text().strip()
    except OSError:
        pass
    try:
        for line in (git / "packed-refs").read_text().splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref:
                return parts[0]
    except OSError:
        pass
    return f"unresolved:{ref}"


def fingerprint(binary: str, name: str, *, etc_root: Path = ETC_ROOT,
                git_base: Path = GIT_BASE) -> Optional[str]:
    """A string that changes when the client's answer could; None when it
    cannot be taken (then the caller asks every time)."""
    try:
        real = os.path.realpath(binary)
        bst = os.stat(real)
    except OSError:
        return None
    cfg = _config_state(etc_root / name)
    if cfg is None:
        return None
    return json.dumps([real, bst.st_mtime_ns, cfg,
                       _git_head(git_base / name)])


def _cache_file(cache_dir: Path, name: str, binary: str) -> Path:
    tag = hashlib.sha256(binary.encode()).hexdigest()[:12]
    return cache_dir / f"{name}-{tag}.json"


def _completed(binary: str, rc: int, out: str, err: str = ""):
    return subprocess.CompletedProcess([binary, "inventory", "--json"], rc, out, err)


def run_inventory(binary: str, name: str, timeout: float, *,
                  run: Optional[Callable] = None, now: Callable = time.time,
                  cache_dir: Optional[Path] = None,
                  etc_root: Path = ETC_ROOT, git_base: Path = GIT_BASE):
    """`<binary> inventory --json`, answered from the cache when it can be.

    Returns a CompletedProcess.  Raises what subprocess.run raises
    (TimeoutExpired, OSError) when it has to ask and the asking fails.
    """
    run = run or subprocess.run
    cache_dir = cache_dir or CACHE_DIR
    fresh = os.environ.get(FRESH_ENV, "") not in ("", "0")
    fp = None if fresh else fingerprint(binary, name, etc_root=etc_root,
                                        git_base=git_base)
    path = _cache_file(cache_dir, name, binary)
    if fp is not None:
        try:
            rec = json.loads(path.read_text())
            age = now() - float(rec["stamp"])
            if rec["fingerprint"] == fp and 0 <= age < MAX_AGE_S:
                return _completed(binary, 0, rec["stdout"])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    proc = run([binary, "inventory", "--json"], capture_output=True,
               text=True, timeout=timeout)
    if fp is not None and proc.returncode == 0:
        try:
            json.loads(proc.stdout)
        except (ValueError, TypeError):
            return proc
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".tmp{os.getpid()}")
            tmp.write_text(json.dumps({"fingerprint": fp, "stamp": now(),
                                       "stdout": proc.stdout}))
            os.replace(tmp, path)
        except OSError:
            pass
    return proc
