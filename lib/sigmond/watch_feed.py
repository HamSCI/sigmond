"""Run a watch while somebody looks at its page, and keep its latest rows.

station-web runs no subprocess, so this small service does it.  A reader's
page touches ``<request dir>/<name>``.  While that file is fresh, the service
runs ``smd watch <name> -v --json`` once, however many readers there are (once
for each receiver, for chirp and hfdl), and keeps the last blocks in
``<out dir>/<name>.json``.  A minute after the last touch it stops the watch
and removes both files.  With nothing asked for,
the service ends, or waits when told to ``stay``.

The request's name only picks from WATCHES.  Nothing a request holds or is
called ever reaches a command line.
"""
from __future__ import annotations

import json
import os
import re
import selectors
import signal
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path
from typing import Callable, Dict, List

#: The watches with --json, by the name `smd watch` takes.
WATCHES = ("wspr", "psk", "meteor", "chirp", "hfdl", "mag")
#: These two show one receiver at a time, so each receiver gets its own.
PER_RECEIVER = {"chirp": "chirp-recorder", "hfdl": "hfdl-recorder"}
IDLE_S = 60.0           # stop this long after the last reader's touch
BLOCKS = 20             # blocks kept: 5 min of FT8, 40 min of WSPR
ROWS = 1500             # rows kept over all blocks; the oldest lose theirs
ALIVE_S = 5.0           # the file's time moves this often, rows or none
RETRY_S = 20.0          # a watch that ended waits this long
MAX_LINE = 4 * 1024 * 1024

# bin/smd carries no .py name, so Python compiles all of it at every start, and
# each watch then holds about 90 MB.  Compiled once and loaded ready, 27 MB
# (AC0G-ND, 2026-12-28: six watches ran past a 300 MB limit).  It has to start
# in smd's own venv: started elsewhere, smd restarts itself there from the
# script, and the compiled copy is lost (AC0G-B4, 2026-12-31: 550 MB).
_COMPILE = "import py_compile, sys; py_compile.compile(sys.argv[1], cfile=sys.argv[2], doraise=True)"
_RUN = ("import marshal, sys; __file__ = sys.argv[1]; _f = sys.argv[2]; "
        "sys.argv = [__file__, *sys.argv[3:]]; "
        "exec(marshal.loads(open(_f, 'rb').read()[16:]))")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


class Smd:
    """The command that starts bin/smd, compiled again only when it changes."""

    def __init__(self, script: Path, cache: Path):
        self.script, self.pyc, self.stamp = Path(script), cache / "smd.pyc", None

    def python(self) -> str:
        """The interpreter bin/smd would restart itself in."""
        own = self.script.resolve().parent.parent / "venv" / "bin" / "python"
        return str(own) if own.is_file() else sys.executable

    def argv(self, *args: str) -> List[str]:
        python = self.python()
        try:
            st = self.script.resolve().stat()
            stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
            if stamp != self.stamp:
                # In a child: the memory compiling takes goes back with it.
                subprocess.run([python, "-c", _COMPILE, str(self.script), str(self.pyc)],
                               check=True, capture_output=True, timeout=60)
                self.stamp = stamp
            return [python, "-c", _RUN, str(self.script), str(self.pyc), *args]
        except (OSError, subprocess.SubprocessError):
            return [python, str(self.script), *args]


def trim(blocks: List[dict], rows: int = ROWS) -> List[dict]:
    """Newest first.  Past ``rows`` rows in all, older blocks keep their
    counts and say how many rows they lost."""
    out, left = [], rows
    for b in reversed(blocks):
        got = b.get("rows") or []
        keep = got[:max(0, left)]
        left -= len(got)
        out.append(b if len(keep) == len(got) else
                   {**b, "rows": keep, "more": b.get("more", 0) + len(got) - len(keep)})
    return out


def receivers(name: str, run: Callable = subprocess.run) -> List[str]:
    """The receivers a watch needs one process each for, by unit instance.
    The other watches cover every receiver by themselves: []."""
    client = PER_RECEIVER.get(name)
    if client is None:
        return []
    try:
        r = run(["systemctl", "list-units", "--no-legend", "--plain", "--no-pager",
                 "--type=service", "--state=active", f"{client}@*.service"],
                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return []
    got = sorted(ln.split()[0].split("@", 1)[1].rsplit(".", 1)[0]
                 for ln in r.stdout.splitlines() if "@" in ln)
    return got if len(got) > 1 else []


class Run:
    """One running watch process."""

    def __init__(self, feed: "Feed", args: tuple):
        self.feed, self.args = feed, args
        self.proc, self.buf, self.error, self.retry_at = None, b"", None, 0.0
        self.said: deque = deque(maxlen=5)      # what it printed that was no JSON
        self.start()

    def start(self) -> None:
        self.buf, self.error = b"", None
        self.said.clear()
        # Errors share the pipe: a second one, unread, could fill and block
        # the watch.  Its own session, so stop() also ends its journalctl.
        self.proc = self.feed.popen(
            self.feed.smd.argv("watch", self.feed.name, "-v", "--json", *self.args),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, start_new_session=True)
        os.set_blocking(self.proc.stdout.fileno(), False)
        self.feed.sel.register(self.proc.stdout, selectors.EVENT_READ, self)

    def read(self, now: float) -> None:
        data = os.read(self.proc.stdout.fileno(), 262144)
        if not data:
            self.ended(now)
            return
        self.buf += data
        *lines, self.buf = self.buf.split(b"\n")
        if len(self.buf) > MAX_LINE:
            self.buf = b""
        fresh = False
        for ln in lines:
            try:
                doc = json.loads(ln)
            except ValueError:
                text = _ANSI.sub("", ln.decode("utf-8", "replace")).strip()
                if text:
                    self.said.append(text[:300])
                continue
            if isinstance(doc, dict):
                self.feed.blocks.append(doc)
                fresh = True
        if fresh:
            self.feed.write()

    def ended(self, now: float) -> None:
        self.feed.sel.unregister(self.proc.stdout)
        self.proc.stdout.close()
        code = self.proc.wait()
        self.error = self.said[0] if self.said else f"the watch ended with code {code}"
        self.proc, self.retry_at = None, now + RETRY_S
        self.feed.write()

    def stop(self) -> None:
        if self.proc is None:
            return
        self.feed.sel.unregister(self.proc.stdout)
        for sig, wait in ((signal.SIGTERM, 5), (signal.SIGKILL, 5)):
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=wait)
                break
            except subprocess.TimeoutExpired:
                continue
        self.proc.stdout.close()
        self.proc = None


class Feed:
    """One watch on the page: a process, or one for each receiver, and the
    file their blocks share."""

    def __init__(self, name: str, smd: Smd, out: Path, sel, now: float,
                 popen: Callable = subprocess.Popen, each: Callable = receivers):
        self.name, self.out, self.sel = name, out / f"{name}.json", sel
        self.smd, self.popen = smd, popen
        self.started = self.alive_at = now
        which = [("--instance", r) for r in each(name)] or [()]
        self.blocks: deque = deque(maxlen=BLOCKS * len(which))
        self.runs: List[Run] = []
        for args in which:
            self.runs.append(Run(self, args))
        self.write()

    def revive(self, now: float) -> None:
        for r in self.runs:
            if r.proc is None and now >= r.retry_at:
                r.start()
                self.write()

    def write(self) -> None:
        errors = [": ".join(filter(None, [r.args[1] if r.args else "", r.error]))
                  for r in self.runs if r.error]
        doc = {"v": 1, "watch": self.name, "started_at": self.started,
               "written_at": time.time(), "error": "; ".join(errors) or None,
               "blocks": trim(list(self.blocks))}
        tmp = self.out.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, separators=(",", ":")),
                       encoding="utf-8")
        os.chmod(tmp, 0o640)
        os.replace(tmp, self.out)

    def alive(self, now: float) -> None:
        """Touch the file, so a reader can tell a quiet watch from a dead feed."""
        if now - self.alive_at >= ALIVE_S:
            self.alive_at = now
            os.utime(self.out)

    def stop(self) -> None:
        for r in self.runs:
            r.stop()
        self.out.unlink(missing_ok=True)


def wanted(requests: Path, now: float) -> List[str]:
    """The watches some reader asked for within IDLE_S; old requests go."""
    names = []
    for name in WATCHES:
        p = requests / name
        try:
            age = now - p.lstat().st_mtime
        except OSError:
            continue
        if age <= IDLE_S:
            names.append(name)
        else:
            try:
                p.unlink()
            except OSError:
                pass
    return names


def serve(requests: Path, out: Path, smd: Path, *, stay: bool = False,
          clock: Callable = time.time, tick: float = 1.0,
          popen: Callable = subprocess.Popen, rounds: int = -1) -> int:
    sel = selectors.DefaultSelector()
    feeds: Dict[str, Feed] = {}
    cache = tempfile.TemporaryDirectory(prefix="watch-feed-")
    command = Smd(smd, Path(cache.name))
    try:
        while rounds != 0:
            rounds -= 1
            now = clock()
            names = wanted(requests, now)
            for gone in [n for n in feeds if n not in names]:
                feeds.pop(gone).stop()
            for name in names:
                feed = feeds.get(name)
                if feed is None:
                    feeds[name] = Feed(name, command, out, sel, now, popen)
                else:
                    feed.revive(now)
            for feed in feeds.values():
                feed.alive(now)
            if not feeds and not stay:
                return 0
            for key, _ in sel.select(tick) if sel.get_map() else []:
                key.data.read(clock())
            if not sel.get_map():
                time.sleep(tick)
        return 0
    finally:
        for feed in feeds.values():
            feed.stop()
        sel.close()
        cache.cleanup()


def _leave(signum, frame):
    raise SystemExit(0)


def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="sigmond.watch_feed", description=__doc__.split("\n")[0])
    ap.add_argument("--requests", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--smd", type=Path, default=Path("/usr/local/bin/smd"))
    ap.add_argument("--stay", action="store_true")
    a = ap.parse_args(argv)
    signal.signal(signal.SIGTERM, _leave)       # so serve() stops its watches
    return serve(a.requests, a.out, a.smd, stay=a.stay)


if __name__ == "__main__":
    raise SystemExit(main())
