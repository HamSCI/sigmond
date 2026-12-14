"""`smd config live-publisher [FEED] [--on | --off | --default]`.

The operator's switch for each public live feed (docs/public-data-policy.md,
rule 2).  It writes `[feeds.<FEED>] enabled` in
/etc/live-publisher/live-publisher.toml and nothing else:

- `--off` writes `enabled = false`: the feed stays off, magnetometer or not.
- `--on` writes `enabled = true`.
- `--default` removes the line: the client's default applies.  For `mag`
  that means on where a magnetometer is attached, off where none is.

The file survives updates and aligns: live-publisher's deploy.toml renders it
`if_absent`, and its install.sh copies the example only when no file exists.
An operator may therefore opt out before live-publisher is even installed;
the switch waits in the file.

The running service re-reads the file every 30 s; this command also asks
systemd to reload it, so the change counts at once.  Sigmond writes the
switch itself rather than importing the client (stdlib only); with no
argument it shows the client's own `live-publisher status`.
"""
from __future__ import annotations

import os
import tempfile
import shutil
import subprocess
from pathlib import Path

from ..coordination import _set_table_keys

CONFIG_PATH = Path("/etc/live-publisher/live-publisher.toml")
CLI = "/usr/local/bin/live-publisher"
UNIT = "live-publisher.service"
FEEDS = ("mag",)


def set_feed(feed: str, on, path: Path = CONFIG_PATH) -> bool:
    """Write the switch (True, False, or None to remove it).  True when the file changed."""
    if feed not in FEEDS:
        raise ValueError(f"unknown feed {feed!r} (known: {', '.join(FEEDS)})")
    existing = path.read_text() if path.exists() else ""
    text = _set_table_keys(existing, f"feeds.{feed}", {"enabled": on})
    if text == existing:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    # Runs as root: mkstemp gives an unpredictable name, created O_EXCL at 0600, so a
    # symlink planted beside the config cannot redirect the write.  Mode and owner are
    # set on the descriptor before any content goes in.
    st = path.stat() if path.exists() else None
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        os.fchmod(fd, (st.st_mode & 0o777) if st else 0o644)
        if st and hasattr(os, "fchown"):
            try:
                os.fchown(fd, st.st_uid, st.st_gid)
            except PermissionError:
                pass  # not root (tests); the file keeps the writer's owner
        with os.fdopen(fd, "w") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return True


def _reload(run=subprocess.run) -> None:
    if shutil.which("systemctl") is None:
        return
    if run(["systemctl", "is-active", "--quiet", UNIT]).returncode == 0:
        run(["systemctl", "reload", UNIT])


def cmd_config_live_publisher(args, path: Path = CONFIG_PATH, run=subprocess.run) -> int:
    feed = getattr(args, "feed", None)
    state = getattr(args, "state", None)
    if state is None:
        if Path(CLI).exists():
            return run([CLI, "status"]).returncode
        print(f"live-publisher is not installed; {path} "
              + ("holds:\n" + path.read_text() if path.exists() else "does not exist"))
        return 0
    if feed is None:
        print("smd config live-publisher: name the feed, e.g. `smd config live-publisher mag --off`")
        return 2
    on = {"on": True, "off": False, "default": None}[state]
    changed = set_feed(feed, on, path)
    word = {"on": "on", "off": "off", "default": "back to its default "
            "(mag: on where a magnetometer is attached)"}[state]
    print(f"live-publisher {feed}: {word}" + ("" if changed else " (already so)")
          + f"; {path}")
    if changed:
        _reload(run)
    return 0
