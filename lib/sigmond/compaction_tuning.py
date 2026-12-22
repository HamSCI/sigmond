"""Keep the kernel from migrating radiod's memory (v3.99.1).

Memory compaction (kcompactd, and the passes kswapd starts after a high-order
allocation fails) migrates anonymous pages to build huge pages for the
THP-hungry Python clients.  When it migrates the buffer usbfs is copying a
finished RX888 transfer into, radiod's reader thread waits in
migration_entry_wait and the FFT input stalls 20-125 ms (KJ6MKI about hourly,
AI6VN-1 too; Rob's radiod session, 2026-12-18).

radiod now mlocks itself (ka9q-radio radiod-mlock; radiod@.service and
sigmond's 55-sigmond-memlock drop-in raise LimitMEMLOCK).  Locking alone is
not enough: the kernel still migrates locked pages unless
vm.compact_unevictable_allowed=0.  So every radiod host gets:

- /etc/sysctl.d/99-sigmond-compaction.conf: compact_unevictable_allowed=0
  (the lock holds) and compaction_proactiveness=0 (no background compaction);
- /etc/tmpfiles.d/sigmond-thp.conf: transparent_hugepage/defrag=never at boot
  (no stall-and-compact on a huge-page fault);
both applied live too.

v3.101 (Rob, 2026-12-22: every station carries the full memory tuning the four
test systems proved, not single levers): the same files also set
transparent_hugepage/enabled=madvise (only programs that ask get huge pages,
so the clients stop driving compaction at all) and vm.swappiness=10.  Proxmox hosts are skipped: guest RAM there is locked
by the hypervisor and nothing migrates it.  12 h on four stations with the
equivalent settings and a locked radiod: zero stalls, zero sample loss.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

SYSCTL_CONF_NAME = "99-sigmond-compaction.conf"
TMPFILES_CONF_NAME = "sigmond-thp.conf"

# key -> value sigmond wants (proc/sys/vm/<name>)
VM_VALUES = (("compact_unevictable_allowed", 0), ("compaction_proactiveness", 0),
             ("swappiness", 10))
DEFRAG_WANTED = "never"
ENABLED_WANTED = "madvise"
# (Paths attribute, label, wanted) for each THP sysfs file sigmond sets
THP_VALUES = (("thp_defrag", "defrag", DEFRAG_WANTED), ("thp_enabled", "enabled", ENABLED_WANTED))
_VM_KINDS = {"compact_unevictable_allowed": "compaction-unevictable",
             "compaction_proactiveness": "compaction-proactive", "swappiness": "swappiness"}


@dataclass(frozen=True)
class Paths:
    sysctl_conf: Path = Path("/etc/sysctl.d") / SYSCTL_CONF_NAME
    tmpfiles_conf: Path = Path("/etc/tmpfiles.d") / TMPFILES_CONF_NAME
    thp_defrag: Path = Path("/sys/kernel/mm/transparent_hugepage/defrag")
    thp_enabled: Path = Path("/sys/kernel/mm/transparent_hugepage/enabled")
    proc_vm: Path = Path("/proc/sys/vm")
    pve_marker: Path = Path("/etc/pve")
    proc: Path = Path("/proc")


DEFAULT_PATHS = Paths()


def sysctl_text() -> str:
    lines = [
        "# Managed by sigmond (smd apply / smd align).  radiod mlocks its memory so",
        "# compaction can't migrate the buffers usbfs copies RX888 data into (a",
        "# migration stalls the FFT input).  The kernel still migrates locked pages",
        "# unless compact_unevictable_allowed=0; proactiveness 0 stops background",
        "# compaction; swappiness 10 keeps the stations' working memory in RAM.",
        "# sigmond.compaction_tuning.",
    ]
    lines += [f"vm.{k} = {v}" for k, v in VM_VALUES]
    return "\n".join(lines) + "\n"


def tmpfiles_text(paths: Optional[Paths] = None) -> str:
    paths = paths or DEFAULT_PATHS
    return (
        "# Managed by sigmond (smd apply / smd align): huge pages only for programs\n"
        "# that ask (madvise), and no stall-and-compact on a huge-page fault, so the\n"
        "# clients' THP demand doesn't move radiod's pages.\n"
        + "".join(f"w {getattr(paths, attr)} - - - - {want}\n" for attr, _, want in THP_VALUES)
    )


def defrag_mode(text: str) -> Optional[str]:
    """The selected word of a THP sysfs file: 'always [madvise] never' -> 'madvise'.
    A lone word with no brackets reads as itself."""
    words = text.split()
    for word in words:
        if word.startswith("[") and word.endswith("]"):
            return word[1:-1]
    return words[0] if len(words) == 1 else None


def _read(p: Path) -> Optional[str]:
    try:
        return p.read_text().strip()
    except OSError:
        return None


@dataclass
class Result:
    pending: List[str] = field(default_factory=list)
    changed: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    skipped: Optional[str] = None

    def line(self) -> str:
        if self.skipped:
            return f"memory compaction: skipped ({self.skipped})"
        what = self.changed or self.pending
        verb = "set" if self.changed else "would set"
        return f"memory compaction: {verb} {', '.join(what)}" if what else "memory compaction: ok"


def _vm_live(paths: Paths) -> List[Tuple[str, int, Optional[str]]]:
    """(name, wanted, live) for each knob this kernel has."""
    out = []
    for name, want in VM_VALUES:
        live = _read(paths.proc_vm / name)
        if live is not None:
            out.append((name, want, live))
    return out


def _thp_live(paths: Paths) -> List[Tuple[str, str, str, Optional[str]]]:
    """(attr, label, wanted, live mode) for each THP file this kernel has."""
    out = []
    for attr, label, want in THP_VALUES:
        live = _read(getattr(paths, attr))
        if live is not None:
            out.append((attr, label, want, defrag_mode(live)))
    return out


def repair(apply: bool, *, run: Callable, paths: Optional[Paths] = None) -> Result:
    """Bring the host to sigmond's compaction settings.  With ``apply`` False,
    report what is due and change nothing.  Idempotent; restarts nothing.
    ``run(argv, sudo=...)`` runs sysctl."""
    paths = paths or DEFAULT_PATHS
    r = Result()
    if paths.pve_marker.exists():
        r.skipped = "Proxmox host: guest RAM is locked by the hypervisor"
        return r

    want_conf = sysctl_text()
    conf_ok = _read(paths.sysctl_conf) == want_conf.strip()
    vm_bad = [(n, w, l) for n, w, l in _vm_live(paths) if l != str(w)]
    if not conf_ok:
        r.pending.append(paths.sysctl_conf.name)
    r.pending += [f"vm.{n}={w} (live {l})" for n, w, l in vm_bad]

    thp_live = _thp_live(paths)
    tmp_ok = (not thp_live) or _read(paths.tmpfiles_conf) == tmpfiles_text(paths).strip()
    thp_bad = [(attr, label, want, mode) for attr, label, want, mode in thp_live if mode != want]
    if not tmp_ok:
        r.pending.append(paths.tmpfiles_conf.name)
    r.pending += [f"THP {label}={want} (live {mode})" for _, label, want, mode in thp_bad]

    if not apply or not r.pending:
        return r

    if not conf_ok:
        try:
            paths.sysctl_conf.parent.mkdir(parents=True, exist_ok=True)
            paths.sysctl_conf.write_text(want_conf)
            r.changed.append(paths.sysctl_conf.name)
        except OSError as exc:
            r.errors.append(f"could not write {paths.sysctl_conf}: {exc}")
    if (not conf_ok or vm_bad) and paths.sysctl_conf.exists():
        res = run(["sysctl", "--quiet", f"--load={paths.sysctl_conf}"], sudo=True)
        if getattr(res, "returncode", 0) == 0:
            r.changed += [f"vm.{n}={w}" for n, w, _ in vm_bad]
        else:
            r.errors.append(f"sysctl load failed: {(getattr(res, 'stderr', '') or '').strip()}")
    if not tmp_ok:
        try:
            paths.tmpfiles_conf.parent.mkdir(parents=True, exist_ok=True)
            paths.tmpfiles_conf.write_text(tmpfiles_text(paths))
            r.changed.append(paths.tmpfiles_conf.name)
        except OSError as exc:
            r.errors.append(f"could not write {paths.tmpfiles_conf}: {exc}")
    for attr, label, want, _ in thp_bad:
        target = getattr(paths, attr)
        try:
            target.write_text(want + "\n")
            r.changed.append(f"THP {label}={want}")
        except OSError as exc:
            r.errors.append(f"could not set {target}: {exc}")
    r.pending = []
    return r


def _radiod_unlocked(paths: Paths) -> List[str]:
    """pids of running radiods with nothing locked (VmLck 0)."""
    out = []
    try:
        entries = list(paths.proc.iterdir())
    except OSError:
        return out
    for d in entries:
        if not d.name.isdigit() or _read(d / "comm") != "radiod":
            continue
        status = _read(d / "status") or ""
        for line in status.splitlines():
            if line.startswith("VmLck:") and line.split()[1] == "0":
                out.append(d.name)
    return out


def findings(paths: Optional[Paths] = None) -> List[Tuple[str, str]]:
    """(kind, text) for smd doctor: each setting not in force, and any running
    radiod that locked nothing.  Empty on a Proxmox host."""
    paths = paths or DEFAULT_PATHS
    if paths.pve_marker.exists():
        return []
    fix = "smd align --apply (or smd apply) sets it"
    out = []
    for name, want, live in _vm_live(paths):
        if live != str(want):
            why = ("the recorders and decoders swap sooner under memory pressure"
                   if name == "swappiness" else
                   "the kernel may migrate radiod's USB buffers and stall its FFT input")
            out.append((_VM_KINDS[name], f"vm.{name} is {live}, sigmond wants {want}: {why}; {fix}"))
    for _, label, want, mode in _thp_live(paths):
        if mode != want:
            out.append((f"thp-{label}", f"transparent_hugepage/{label} is {mode}, "
                                        f"sigmond wants {want}; {fix}"))
    pids = _radiod_unlocked(paths)
    if pids:
        out.append(("radiod-unlocked",
                    f"radiod (pid {', '.join(pids)}) has no memory locked: it needs a ka9q-radio "
                    f"with the radiod-mlock change and LimitMEMLOCK=infinity "
                    f"(55-sigmond-memlock.conf), then a radiod restart"))
    return out
