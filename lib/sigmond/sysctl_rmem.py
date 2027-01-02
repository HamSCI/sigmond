"""The kernel's multicast receive settings, and the sysctl.d files that set them:
the socket-buffer ceiling, and UDP early demux off.

sysctl.d applies its files in name order, and the last value wins.  sigmond's
99-sigmond-multicast.conf sets net.core.rmem_max to 64 MiB.  Older hf-timestd
installs wrote 99-timestd.conf at 16 MiB, which sorts after sigmond's file and
so capped every socket on the station at 16 MiB.  hf-timestd f6872a80
(2026-11-28) renamed its file 60-timestd.conf, but only in its install.sh, and
updates never rerun install.sh.  `smd align --apply` and `smd apply` make the
installer's move themselves (`repair`), and `smd doctor` names the file that
wins (`winner`).

UDP early demux must be off (net.ipv4.udp_early_demux = 0).  ka9q-python sets
SO_REUSEPORT on every recorder's socket, and the recorders of several radiods
share port 5004, each joined to its own group.  With early demux on and at
most 10 sockets on the port, the kernel finds the one socket that joined the
group, then hands the packet to whichever socket of the SO_REUSEPORT set its
hash picks: whole streams arrive at the wrong recorder, and the right one sees
a gap.  No kernel counter moves.  Measured on 6.12.122 (KFS-MAIN and a devbox,
2027-01-02); it stopped KFS-MAIN's FT8 and WSPR for 82 minutes on 2026-12-26.
Off costs one route lookup per packet.

Stdlib only.  The paths sit at module level so tests point them at a tmp tree.
"""
from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Callable, Optional

SYSCTL_D = Path("/etc/sysctl.d")
# Every directory sysctl.d reads, highest precedence first: a name in /etc
# hides the same name further down.  /etc/sysctl.conf comes last of all.
SYSCTL_DIRS = (Path("/etc/sysctl.d"), Path("/run/sysctl.d"),
               Path("/usr/local/lib/sysctl.d"), Path("/usr/lib/sysctl.d"),
               Path("/lib/sysctl.d"))
SYSCTL_CONF = Path("/etc/sysctl.conf")
RMEM_PROC = Path("/proc/sys/net/core/rmem_max")
RMEM_DEFAULT_PROC = Path("/proc/sys/net/core/rmem_default")
DEMUX_PROC = Path("/proc/sys/net/ipv4/udp_early_demux")

RMEM_MAX = "net.core.rmem_max"
CEILING = 64 * 1024 * 1024
# rmem_default: what a socket gets when it asks for nothing.  8 MiB is what
# stations ran with while hf-timestd's 99-timestd.conf won.  sigmond must set
# it itself: ka9q-radio's `make install` writes 98-sockbuf.conf (5 MiB), and
# once 99-timestd.conf moved to 60- that file won rmem_default (AC0G-B4,
# 2026-12-15).
RMEM_DEFAULT = "net.core.rmem_default"
DEFAULT = 8 * 1024 * 1024
EARLY_DEMUX = "net.ipv4.udp_early_demux"
DEMUX_WANTED = 0
# What sigmond's file sets; a later file must not set less.
SIGMOND_VALUES = {RMEM_MAX: CEILING, RMEM_DEFAULT: DEFAULT}

SIGMOND_CONF_NAME = "99-sigmond-multicast.conf"
SIGMOND_CONF_TEXT = (
    "# Managed by sigmond (smd apply).  Raises the kernel socket-buffer\n"
    "# ceiling so ka9q-python's 8 MiB SO_RCVBUF multicast request is not\n"
    "# clamped — stock Debian's ~208 KiB drops every multicast subscriber.\n"
    f"{RMEM_MAX} = {CEILING}\n"
    "# What a socket gets when it asks for nothing; ka9q-radio's\n"
    "# 98-sockbuf.conf sets 5 MiB, and this file sorts after it.\n"
    f"{RMEM_DEFAULT} = {DEFAULT}\n"
    "# With early demux on, the kernel can hand one recorder's multicast\n"
    "# stream to another recorder on the same port (sigmond.sysctl_rmem).\n"
    f"{EARLY_DEMUX} = {DEMUX_WANTED}\n"
)

# hf-timestd's file, before and after f6872a80.
TIMESTD_OLD = "99-timestd.conf"
TIMESTD_NEW = "60-timestd.conf"


def parse(text: str) -> dict:
    """sysctl.d syntax: `key = value`, `#` or `;` comments, a leading `-`
    (ignore errors), `/` as a key separator.  Later lines win."""
    out = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] in "#;" or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip().lstrip("-").strip().replace("/", ".")
        out[key] = value.strip()
    return out


def _int(value) -> Optional[int]:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def ordered_files(dirs=None, sysctl_conf=None) -> list:
    """The files sysctl.d applies, in the order it applies them."""
    dirs = SYSCTL_DIRS if dirs is None else dirs
    sysctl_conf = SYSCTL_CONF if sysctl_conf is None else sysctl_conf
    by_name = {}
    for d in dirs:
        try:
            entries = list(Path(d).iterdir())
        except OSError:
            continue
        for p in entries:
            if p.name.endswith(".conf") and p.name not in by_name:
                by_name[p.name] = p
    files = [by_name[n] for n in sorted(by_name)]
    conf = Path(sysctl_conf)
    try:
        resolved = {p.resolve() for p in files}
        if conf.is_file() and conf.resolve() not in resolved:
            files.append(conf)
    except OSError:
        pass
    return files


def _read(p: Path) -> dict:
    try:
        return parse(p.read_text())
    except (OSError, UnicodeDecodeError):
        return {}


def winner(key: str = RMEM_MAX, dirs=None, sysctl_conf=None):
    """(path, value) of the last file that sets ``key``, or None."""
    found = None
    for p in ordered_files(dirs, sysctl_conf):
        v = _read(p).get(key)
        if v is not None:
            found = (p, v)
    return found


def overriding(dirs=None, sysctl_conf=None) -> list:
    """(path, key, value) for each file applied after sigmond's that sets
    rmem_max or rmem_default below sigmond's value, or turns early demux on."""
    out = []
    for p in ordered_files(dirs, sysctl_conf):
        if p.parent.name.endswith("sysctl.d") and p.name <= SIGMOND_CONF_NAME:
            continue
        values = _read(p)
        for key, ours in SIGMOND_VALUES.items():
            v = _int(values.get(key))
            if v is not None and v < ours:
                out.append((p, key, v))
        v = _int(values.get(EARLY_DEMUX))
        if v is not None and v != DEMUX_WANTED:
            out.append((p, EARLY_DEMUX, v))
    return out


def live(proc_path=None) -> Optional[int]:
    try:
        return int(Path(proc_path or RMEM_PROC).read_text().strip())
    except (OSError, ValueError):
        return None


_PAST = {"move": "moved", "remove": "removed", "write": "wrote", "reload": "reloaded"}


@dataclasses.dataclass
class Result:
    actions: list           # what to do, as "move ...", "write ..."
    warnings: list          # files left as they stand
    before: Optional[int]
    after: Optional[int]
    applied: bool
    errors: list = dataclasses.field(default_factory=list)
    demux_before: Optional[int] = None
    demux_after: Optional[int] = None

    @property
    def changed(self) -> bool:
        return self.applied and bool(self.actions)

    @property
    def pending(self) -> bool:
        return not self.applied and bool(self.actions)

    def line(self) -> str:
        """The one log line: what changed, and the live values before and after."""
        if not self.actions:
            return f"rmem_max {self.before} unchanged"
        if not self.applied:
            return f"would {'; '.join(self.actions)} (rmem_max now {self.before}{self._demux()})"
        done = "; ".join(_PAST.get(a.split(" ", 1)[0], a.split(" ", 1)[0]) + " " + a.split(" ", 1)[1]
                         for a in self.actions)
        return f"{done}; rmem_max {self.before} -> {self.after}{self._demux()}"

    def _demux(self) -> str:
        """udp_early_demux, when it was or still is on."""
        if self.demux_before in (None, DEMUX_WANTED) and self.demux_after in (None, DEMUX_WANTED):
            return ""
        if not self.applied:
            return f", udp_early_demux now {self.demux_before}"
        return f", udp_early_demux {self.demux_before} -> {self.demux_after}"


def repair(*, apply: bool, run: Callable, sysctl_d=None, dirs=None,
           sysctl_conf=None, proc_path=None, demux_path=None) -> Result:
    """Move 99-timestd.conf to 60-timestd.conf as hf-timestd's install.sh
    does, keep sigmond's file present and current, and reload sysctl.d.

    With ``apply`` False, change nothing and run nothing: the result's
    actions say what an apply would do.  Restarts nothing: a socket picks up
    the new ceiling when its service next starts, and early demux takes effect
    at once for every socket.  A file other than
    hf-timestd's that undercuts sigmond's value draws a warning, never a
    rewrite."""
    d = Path(SYSCTL_D if sysctl_d is None else sysctl_d)
    dirs = SYSCTL_DIRS if dirs is None else dirs
    proc_path = RMEM_PROC if proc_path is None else proc_path
    old, new, ours = d / TIMESTD_OLD, d / TIMESTD_NEW, d / SIGMOND_CONF_NAME
    demux_path = DEMUX_PROC if demux_path is None else demux_path
    before, demux_before = live(proc_path), live(demux_path)

    # hf-timestd install.sh's rule, exactly: move the old name when the new
    # one is absent; when both exist, the new one stands and the old one goes.
    actions, errors = [], []
    timestd = None
    if old.exists() and not new.exists():
        timestd = "move"
        actions.append(f"move {TIMESTD_OLD} to {TIMESTD_NEW}")
    elif old.exists():
        timestd = "remove"
        actions.append(f"remove {TIMESTD_OLD} ({TIMESTD_NEW} stands)")
    try:
        ours_current = ours.read_text() == SIGMOND_CONF_TEXT
    except (OSError, UnicodeDecodeError):
        ours_current = False
    if not ours_current:
        actions.append(f"write {SIGMOND_CONF_NAME}")

    later = [(p, key, v) for p, key, v in overriding(dirs, sysctl_conf)
             if p.resolve() != old.resolve()]
    warnings = [f"{p} sets {key} = {v} after {SIGMOND_CONF_NAME}; left as it stands"
                for p, key, v in later]
    # A reload cannot help a value that a later file sets again.
    rmem_held = any(key != EARLY_DEMUX for _, key, _ in later)
    demux_held = any(key == EARLY_DEMUX for _, key, _ in later)
    reload_due = (bool(actions)
                  or (before is not None and before < CEILING and not rmem_held)
                  or (demux_before not in (None, DEMUX_WANTED) and not demux_held))
    if reload_due and not actions:
        actions.append("reload sysctl.d")

    if not apply:
        return Result(actions, warnings, before, before, applied=False,
                      demux_before=demux_before, demux_after=demux_before)

    try:
        if timestd == "move":
            old.rename(new)
        elif timestd == "remove":
            old.unlink()
        if not ours_current:
            ours.write_text(SIGMOND_CONF_TEXT)
            ours.chmod(0o644)
    except OSError as exc:
        errors.append(str(exc))
    if reload_due:
        r = run(["sysctl", "--system"], sudo=True)
        if getattr(r, "returncode", 0) != 0:
            errors.append(f"sysctl --system: {(getattr(r, 'stderr', '') or '').strip()}")
    return Result(actions, warnings, before, live(proc_path), applied=True,
                  errors=errors, demux_before=demux_before,
                  demux_after=live(demux_path))
