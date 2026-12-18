"""How sigmond runs a client's contract subcommands.

Two costs drove this module (measured on AC0G-SIGMA, 2026-12-18):

* A client that imports numpy starts one math-library thread per core, and
  those threads spin while the client starts up.  Across sigmond's 14
  clients one round of ``inventory``, ``validate`` and ``quality`` cost
  30 s of CPU in 7 s of wall time.  With one thread each it cost 10 s.  A
  contract subcommand does no heavy maths, so client_env() asks for one
  thread unless the operator set a value.

* ``inventory --json`` and ``validate --json`` describe a client's
  installed code and its config.  The answer changes when one of those
  changes, not every few minutes.  run_client() can keep the last good
  answer and hand it back while nothing it depends on has changed: the
  client's executable, its git checkout, the config files its inventory
  names, and sigmond's own config files.  An answer older than
  CACHE_TTL_S runs again regardless, because some validate checks (disk
  use, hardware present) look at the station as it runs.

The cache runs only when SIGMOND_CLIENT_CACHE=1 and only as root; the
snapshot units set it.  An operator who types ``smd admin validate``
always gets a fresh run.  ``quality --json`` reports the running daemon
and never comes from the cache.
"""
from __future__ import annotations

import glob
import hashlib
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence

#: Math libraries that start a thread pool on import.
ONE_THREAD = ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS",
              "NUMEXPR_NUM_THREADS")

CACHE_DIR = Path("/run/sigmond/client-cache")
CACHE_TTL_S = 600.0
#: The subcommands whose answer may come from the cache.
CACHEABLE = ("inventory", "validate")
#: sigmond-wide config that a client's validate may read.
WATCH_GLOBS = ("/etc/sigmond/*.toml", "/etc/radio/*.conf")


def client_env(base: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """A copy of `base` (default os.environ) with one math thread each,
    where `base` does not already say."""
    env = dict(os.environ if base is None else base)
    for var in ONE_THREAD:
        env.setdefault(var, "1")
    return env


def default_cache_dir(environ: Optional[Mapping[str, str]] = None,
                      euid: Optional[int] = None) -> Optional[Path]:
    environ = os.environ if environ is None else environ
    euid = os.geteuid() if euid is None else euid
    if environ.get("SIGMOND_CLIENT_CACHE") == "1" and euid == 0:
        return CACHE_DIR
    return None


def _stamp(path: str) -> Optional[List[int]]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return [st.st_mtime_ns, st.st_size]


def _git_dir(binary: str) -> Optional[str]:
    """The .git directory above the executable's real path, if any."""
    p = Path(os.path.realpath(binary)).parent
    for d in (p, *p.parents):
        g = d / ".git"
        if g.is_dir():
            return str(g)
    return None


def _key(binary: str, sub: str) -> str:
    h = hashlib.sha256(os.path.realpath(binary).encode()).hexdigest()[:16]
    return f"{Path(binary).name}-{h}-{sub}.json"


def _read(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _config_paths(inventory_stdout: Optional[str]) -> List[str]:
    """Config files an inventory answer names."""
    try:
        data = json.loads(inventory_stdout or "{}")
    except ValueError:
        return []
    if not isinstance(data, dict):
        return []
    return [str(data[k]) for k in ("config_path", "deploy_toml_path")
            if isinstance(data.get(k), str) and data[k]]


def _cached_inventory(cache_dir: Path, binary: str) -> Optional[str]:
    return (_read(cache_dir / _key(binary, "inventory")) or {}).get("stdout")


def _fingerprint(binary: str, config_paths: List[str],
                 watch_globs: Iterable[str]) -> dict:
    real = os.path.realpath(binary)
    git = _git_dir(binary)
    watched = sorted(f for g in watch_globs for f in glob.glob(g))
    return {
        "binary": [real, _stamp(real)],
        "git": [git, *(_stamp(os.path.join(git, n)) for n in ("HEAD", "index"))]
        if git else None,
        "config": {p: _stamp(p) for p in config_paths},
        "watched": {p: _stamp(p) for p in watched},
    }


def _store(cache_dir: Path, name: str, entry: dict) -> None:
    os.makedirs(cache_dir, mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(cache_dir), prefix=f".{name}.")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(entry, fh)
        os.replace(tmp, cache_dir / name)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def run_client(binary: str, args: Sequence[str], timeout: float,
               run: Optional[Callable] = None,
               now: Optional[Callable[[], float]] = None,
               cache_dir: Optional[Path] = ...,  # type: ignore[assignment]
               watch_globs: Iterable[str] = WATCH_GLOBS,
               ) -> subprocess.CompletedProcess:
    """``subprocess.run([binary, *args])`` with text output, captured, under
    client_env().  Raises what subprocess.run raises.

    `cache_dir` defaults to default_cache_dir(); None turns the cache off.
    Only ``inventory --json`` and ``validate --json`` with no other
    argument use it, and only an exit-0 answer that parses as JSON goes
    into it.  A cache that cannot be read or written costs a fresh run,
    never an error.
    """
    run = run or subprocess.run
    now = now or time.time
    if cache_dir is ...:
        cache_dir = default_cache_dir()
    args = list(args)
    cacheable = (cache_dir is not None and len(args) == 2
                 and args[0] in CACHEABLE and args[1] == "--json")
    if cacheable:
        cache_dir = Path(cache_dir)
        name = _key(binary, args[0])
        known = _config_paths(_cached_inventory(cache_dir, binary))
        fp = _fingerprint(binary, known, watch_globs)
        hit = _read(cache_dir / name)
        if (hit and hit.get("fingerprint") == fp
                and isinstance(hit.get("at"), (int, float))
                and 0 <= now() - hit["at"] <= CACHE_TTL_S
                and isinstance(hit.get("stdout"), str)):
            return subprocess.CompletedProcess([binary, *args], 0,
                                               stdout=hit["stdout"],
                                               stderr=hit.get("stderr") or "")
    proc = run([binary, *args], capture_output=True, text=True,
               timeout=timeout, env=client_env())
    if cacheable and proc.returncode == 0:
        try:
            json.loads(proc.stdout or "")
        except ValueError:
            return proc
        if args[0] == "inventory":
            # Kept under the config files this answer names, which the
            # next lookup reads back from it.
            fp = _fingerprint(binary, _config_paths(proc.stdout), watch_globs)
        try:
            _store(cache_dir, name, {"at": now(), "fingerprint": fp,
                                     "stdout": proc.stdout,
                                     "stderr": proc.stderr or ""})
        except OSError:
            pass
    return proc
