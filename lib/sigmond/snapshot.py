"""Snapshots of smd's read-only JSON, for station-web to read.

station-web runs unprivileged and runs no subprocess, so it cannot ask smd
anything itself.  Instead `smd admin snapshot write`, run as root, runs
commands from SNAPSHOT_COMMANDS and writes each output, wrapped in an
envelope, to /run/sigmond/snapshot/<name>.json.  The envelope records the
command, when it ran, its exit code, and either the parsed JSON or why
there is none, so a reader can tell a failed or missing snapshot from a
passing one.

The work happens when someone looks, and not otherwise:

* STATIC_NAMES change only when the install does.  sigmond-snapshot.timer
  writes them 2 minutes after it starts (at boot) and every 6 hours after
  that, and install.sh writes them at the end of every install or update.
  Those runs write the viewer list too (TIMER_NAMES): station-web's viewer
  proxy needs ka9q-web's port before anyone opens a status page.
* DEMAND_NAMES describe the station as it runs.  station-web drops a
  `page` request while someone views a page and its snapshots are over
  90 s old; sigmond-snapshot-request.path then runs
  `smd admin snapshot write --request`, which writes them all, check
  first.  "Check now" drops `check-now`, which writes the check alone; the
  Setup and Data path pages drop `setup` and `path`, which write those alone.
  Requests are answered at most once per 30 s.

Until 2026-12-18 a timer wrote all eleven every 5 minutes whether anyone
looked or not: about 37 s of CPU a run on AC0G-SIGMA, most of it each
client's `inventory` and `validate` run by `smd admin validate`.  Those
runs now carry SIGMOND_CLIENT_CACHE=1 (see sigmond.clients.cli), and each
command runs in a fork of the smd that writes the snapshots
(forked_run), which skips smd's start-up of about 0.7 s of CPU each.

The files are 0640 root:sigmond-status; station-web's user joins that
group.  SNAPSHOT_COMMANDS names every command station-web relies on.
tests/test_snapshot.py checks each one against the live smd parser, so a
renamed verb fails CI here instead of going quietly empty on the web page.
"""
import datetime
import grp
import json
import os
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

SNAPSHOT_COMMANDS: Dict[str, List[str]] = {
    "check": ["check", "--json"],
    "components": ["component", "list", "--json", "--no-fetch"],
    "catalog": ["component", "list", "--catalog", "--json"],
    "instances": ["admin", "instance", "list", "--json"],
    "validate": ["admin", "validate", "--json"],
    "viewers": ["admin", "viewers", "--json"],
    "manifest": ["admin", "manifest", "status", "--json"],
    # Exits 1 when the spool holds no tick; that envelope then carries
    # data null and the error.  hs-uploader deletes each tick once it
    # ships, so the page reads that as "no tick waiting", not as a
    # heartbeat that is not running.
    "heartbeat": ["admin", "heartbeat", "show", "--json"],
    # Runs git for each docs/ tree, so it takes the longest here; root keeps
    # a cache that skips repos whose HEAD has not moved.
    "docs": ["admin", "docs", "index", "--json"],
    # Reads the files `smd admin cli-reference build` wrote; runs no walk.
    "cli-reference": ["admin", "cli-reference", "show", "--json"],
    # The storage ledger's last tick (sigmond-storage.timer, every 2 min): stores, clients,
    # alarms.  Reads the status file the tick wrote; runs no measurement.
    "storage": ["storage", "status", "--json"],
    # The four steps of a first install (sigmond.setup_status).
    "setup": ["setup", "status", "--json"],
    # Each client's data, step by step (sigmond.data_path).
    "path": ["path", "--json"],
}

#: Written at boot, after install or update, and every 6 h.
STATIC_NAMES = ("catalog", "docs", "cli-reference")
#: Written when station-web's page asks; check first, so "Check now" and
#: the verdict land soonest.
DEMAND_NAMES = tuple(n for n in SNAPSHOT_COMMANDS if n not in STATIC_NAMES)
#: What a `page` request writes.  `path` costs 3 s of CPU on AC0G-B4 and only
#: its own page and each client's page show it, so those ask for it by name.
PAGE_NAMES = tuple(n for n in DEMAND_NAMES if n != "path")
#: What `--static` (the timer and install.sh) writes: the static items, and
#: the viewer list, which station-web's viewer proxy reads for ka9q-web's
#: port whether or not anyone has opened a status page.
TIMER_NAMES = STATIC_NAMES + ("viewers",)
#: Request file names station-web drops.  Any other entry counts as a
#: check-now request.
PAGE_REQUEST = "page"
CHECK_REQUEST = "check-now"
#: Dropped by the open Setup page: the setup snapshot alone, so an operator
#: who moves an antenna sees the line change without the full refresh.
SETUP_REQUEST = "setup"
#: Dropped by the open Data path page: that snapshot alone.
PATH_REQUEST = "path"
#: Requests that name one snapshot.
ONE_REQUESTS = (SETUP_REQUEST, PATH_REQUEST)

OUT_DIR = Path("/run/sigmond/snapshot")
REQUEST_DIR = Path("/run/sigmond/snapshot-request")
READ_GROUP = "sigmond-status"
SMD = "/usr/local/bin/smd"
TIMEOUT_S = 60
MIN_REQUEST_INTERVAL_S = 30.0
LAST_REQUEST = ".last-request"
_ERROR_MAX = 2000
# smd's _err always colours its mark: "  \x1b[31m✗\x1b[0m  message".
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _read_gid() -> Optional[int]:
    """sigmond-status's gid when running as root and the group exists, else
    None (a non-root writer could not chown anyway; tests run that way)."""
    if os.geteuid() != 0:
        return None
    try:
        return grp.getgrnam(READ_GROUP).gr_gid
    except KeyError:
        return None


def _write_atomic(path: Path, text: str) -> None:
    """Write `text` to `path` as 0640 (root:sigmond-status where it can),
    through a temp file in the same directory and os.replace, so a reader
    sees the old file or the new one, never half of either."""
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.",
                               suffix=".tmp")
    try:
        os.fchmod(fd, 0o640)
        gid = _read_gid()
        if gid is not None:
            os.fchown(fd, 0, gid)
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def _plain(stderr: str) -> str:
    """stderr as plain text: no colour codes, no leading ✗ marks."""
    lines = (_ANSI.sub("", line).strip().lstrip("\u2717").strip()
             for line in stderr.splitlines())
    return "\n".join(line for line in lines if line)


def _iso_utc(t: float) -> str:
    return datetime.datetime.fromtimestamp(
        t, datetime.timezone.utc).isoformat(timespec="seconds")


def _snapshot_env() -> Dict[str, str]:
    """The environment for each smd run: client answers may come from the
    cache, and clients start one math thread each."""
    from sigmond.clients.cli import client_env
    env = client_env()
    env["SIGMOND_CLIENT_CACHE"] = "1"
    return env


def _run_one(name: str, args: List[str], run: Callable, now: Callable,
             smd: str) -> dict:
    envelope = {"name": name, "command": "smd " + " ".join(args),
                "ran_at": _iso_utc(now()), "exit": -1, "data": None,
                "error": None}
    try:
        # errors="replace": a stray non-UTF-8 byte must not cost the
        # snapshot; json.loads below judges what it got.
        proc = run([smd, *args], stdin=subprocess.DEVNULL,
                   capture_output=True, text=True, errors="replace",
                   timeout=TIMEOUT_S, env=_snapshot_env())
    except subprocess.TimeoutExpired:
        envelope["error"] = "timed out"
        return envelope
    except (OSError, subprocess.SubprocessError) as exc:
        envelope["error"] = f"could not run: {exc}"
        return envelope
    except Exception as exc:
        # Anything else still becomes an envelope, never a missing file.
        envelope["error"] = f"{type(exc).__name__}: {exc}"
        return envelope
    envelope["exit"] = proc.returncode
    try:
        # A nonzero exit with valid JSON keeps its data: `smd check`
        # exits 1 or 2 by design and still reports every line.
        envelope["data"] = json.loads(proc.stdout or "")
    except ValueError:
        stderr = _plain(proc.stderr or "")
        if proc.returncode != 0 and stderr:
            envelope["error"] = stderr[-_ERROR_MAX:]
        else:
            envelope["error"] = "output was not JSON"
    return envelope


def _exit_code(code) -> int:
    """SystemExit's code as a process exit status."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code & 0xFF
    print(code, file=sys.stderr)
    return 1


def forked_run(entry: Callable[[], int]) -> Callable:
    """A stand-in for subprocess.run that runs `smd <args>` in a fork of the
    smd already running, through `entry` (bin/smd's main), instead of
    starting smd again.

    A fresh smd costs about 0.7 s of CPU on SIGMA before it does anything:
    two interpreter starts (the venv re-exec) and compiling bin/smd.  A fork
    skips both.  Each command still gets its own process, so one that hangs,
    exits or crashes leaves the others alone, the timeout still kills it,
    and anything it starts writes to the captured pipes.  Takes and returns
    what _run_one passes to and expects from subprocess.run.
    """
    def run(cmd, stdin=None, capture_output=True, text=True, errors="strict",
            timeout=None, env=None):
        cmd = list(cmd)
        # Buffered output would otherwise reach the fork and print twice.
        sys.stdout.flush()
        sys.stderr.flush()
        out_r, out_w = os.pipe()
        err_r, err_w = os.pipe()
        pid = os.fork()
        if pid == 0:                                   # the command
            code = 1
            try:
                os.close(out_r)
                os.close(err_r)
                null = os.open(os.devnull, os.O_RDONLY)
                os.dup2(null, 0)
                os.dup2(out_w, 1)
                os.dup2(err_w, 2)
                sys.stdin = open(0, "r", closefd=False)
                sys.stdout = open(1, "w", closefd=False)
                sys.stderr = open(2, "w", closefd=False)
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                if env is not None:
                    os.environ.clear()
                    os.environ.update(env)
                sys.argv = cmd
                try:
                    code = _exit_code(entry())
                except SystemExit as exc:
                    code = _exit_code(exc.code)
                except BaseException:
                    traceback.print_exc()
                    code = 1
            finally:
                try:
                    sys.stdout.flush()
                    sys.stderr.flush()
                finally:
                    os._exit(code)
        os.close(out_w)
        os.close(err_w)
        chunks = {out_r: [], err_r: []}
        deadline = None if timeout is None else time.monotonic() + timeout
        sel = selectors.DefaultSelector()
        for fd in chunks:
            sel.register(fd, selectors.EVENT_READ)
        try:
            while sel.get_map():
                left = None if deadline is None else deadline - time.monotonic()
                if left is not None and left <= 0:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    raise subprocess.TimeoutExpired(cmd, timeout)
                for key, _ in sel.select(left):
                    data = os.read(key.fd, 65536)
                    if data:
                        chunks[key.fd].append(data)
                    else:
                        sel.unregister(key.fd)
        finally:
            sel.close()
            os.close(out_r)
            os.close(err_r)
        _, status = os.waitpid(pid, 0)
        out, err = b"".join(chunks[out_r]), b"".join(chunks[err_r])
        if text:
            out, err = out.decode(errors=errors), err.decode(errors=errors)
        return subprocess.CompletedProcess(cmd, os.waitstatus_to_exitcode(status),
                                           stdout=out, stderr=err)
    return run


def write_snapshots(names: Iterable[str], out_dir: Path,
                    run: Optional[Callable] = None,
                    now: Optional[Callable] = None,
                    smd: str = SMD) -> Dict[str, dict]:
    """Run each named command and write `<out_dir>/<name>.json`.

    Each name runs on its own: one that fails, times out or prints
    something other than JSON gets an envelope saying so, and one whose
    file cannot be written is reported on stderr and left out of the
    result; the rest are still written.  An unknown name raises KeyError
    before anything runs.  Returns the envelopes written, by name.
    """
    # Resolved at call time, so a test's patch of subprocess.run applies.
    run = run or subprocess.run
    now = now or time.time
    jobs = [(name, SNAPSHOT_COMMANDS[name]) for name in names]
    out_dir = Path(out_dir)
    written: Dict[str, dict] = {}
    for name, args in jobs:
        envelope = _run_one(name, args, run, now, smd)
        try:
            _write_atomic(out_dir / f"{name}.json",
                          json.dumps(envelope) + "\n")
        except Exception as exc:
            print(f"{name}: could not write the snapshot: {exc}",
                  file=sys.stderr)
            continue
        written[name] = envelope
    return written


def _consume_requests(req_dir: Path) -> List[str]:
    """Remove every entry in `req_dir` and return their names.

    Every entry counts as a request and every entry goes, whatever its
    kind: sigmond-snapshot-request.path's PathExistsGlob matches
    directories and symlinks too, so one left behind would set the path
    unit off again the moment its service finished, until systemd failed
    it.  Symlinks are unlinked, never followed.
    """
    try:
        entries = list(Path(req_dir).iterdir())
    except FileNotFoundError:
        return []
    for entry in entries:
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry, ignore_errors=True)
            continue
        try:
            entry.unlink()
        except FileNotFoundError:
            pass
    return [e.name for e in entries]


def take_requests(req_dir: Path, last_run: float, now: float,
                  min_interval_s: float = MIN_REQUEST_INTERVAL_S) -> bool:
    """Remove every request in `req_dir`; return whether a refresh may run
    now: at least one request waited, and the last requested refresh ran
    `min_interval_s` or more ago."""
    asked = len(_consume_requests(req_dir)) > 0
    return asked and now - last_run >= min_interval_s


def _last_request(out_dir: Path) -> float:
    try:
        return float((out_dir / LAST_REQUEST).read_text().strip())
    except (OSError, ValueError):
        return 0.0


def write_requested(req_dir: Path, out_dir: Path,
                    run: Optional[Callable] = None,
                    now: Optional[Callable] = None,
                    sleep: Optional[Callable] = None,
                    smd: str = SMD,
                    min_interval_s: float = MIN_REQUEST_INTERVAL_S,
                    names_out: Optional[List[str]] = None,
                    ) -> Optional[Dict[str, dict]]:
    """Answer station-web's refresh requests: the PAGE_NAMES when a
    `page` request waited, else what the other requests name.

    It consumes every waiting request first, so a burst collapses into one
    refresh.  No request is ever dropped: when the last requested refresh
    ran under `min_interval_s` ago, it sleeps out the remainder and then
    refreshes.  A request that arrives during the sleep stays in place and
    sets the path unit off again afterwards.  The time of the last answered
    request lives in `<out_dir>/.last-request`.

    Returns None when no request waited, else write_snapshots' result
    (missing any snapshot that could not be written).  The names it set
    out to write go into `names_out` when given.
    """
    now = now or time.time
    sleep = sleep or time.sleep
    out_dir = Path(out_dir)
    asked = _consume_requests(req_dir)
    if not asked:
        return None
    if PAGE_REQUEST in asked:
        names = list(PAGE_NAMES) + (["path"] if PATH_REQUEST in asked else [])
    else:
        names = [n for n in ONE_REQUESTS if n in asked]
        if set(asked) - set(ONE_REQUESTS):
            names.insert(0, "check")
    if names_out is not None:
        names_out.extend(names)
    last = _last_request(out_dir)
    # Clamped: a stamp from the future (the clock stepped back) must not
    # make this oneshot sleep for hours while "Check now" waits.
    wait = min(max(min_interval_s - (now() - last), 0.0), min_interval_s)
    if wait > 0:
        sleep(wait)
    try:
        return write_snapshots(names, out_dir, run=run, now=now, smd=smd)
    finally:
        # Recorded after the run, at the clock's time, so a future stamp
        # heals itself; in `finally`, so a run that fails still holds the
        # limit.
        _write_atomic(out_dir / LAST_REQUEST, f"{now()}\n")


def _print_written(names: List[str], written: Dict[str, dict]) -> int:
    for name in names:
        env = written.get(name)
        if env is None:
            print(f"{name}: NOT WRITTEN")
            continue
        line = f"{name}: exit {env['exit']}"
        if env["error"]:
            line += f" ({env['error'].splitlines()[-1]})"
        print(line)
    return 0 if all(n in written for n in names) else 1


def cmd_write(only: Optional[str] = None, request: bool = False,
              static: bool = False,
              entry: Optional[Callable[[], int]] = None) -> int:
    """`smd admin snapshot write [--only NAME | --request | --static]`.

    Exits 0 once every envelope is written, whatever the commands
    returned (each envelope records its own command's failure), and 1
    when any snapshot file could not be written.

    `entry`, bin/smd's main, runs each command in a fork of this smd
    (forked_run); without it each command starts smd afresh.
    """
    run = forked_run(entry) if entry is not None else None
    if request:
        names: List[str] = []
        written = write_requested(REQUEST_DIR, OUT_DIR, run=run, names_out=names)
        if written is None:
            print("no refresh: no request waiting")
            return 0
        return _print_written(names, written)
    if static:
        names = list(TIMER_NAMES)
    else:
        names = [only] if only else list(SNAPSHOT_COMMANDS)
    return _print_written(names, write_snapshots(names, OUT_DIR, run=run))
