"""Cap the decoders' memory traffic on a bare-metal station (AMD MBA, resctrl).

When the decoders flood the memory bus, radiod's FFT falls behind and the SDR
overwrites input it has not read: every channel gets garbage (docs/
PACKET-LOSS-DIAGNOSTICS.md, "Garbled input blocks").  AI6VN-1, 5560U,
2026-12-16: 79 garbled blocks in 16 min uncapped, 0 in 93 min at 8 GB/s.

On a Proxmox station the host sets this cap (scripts/proxmox/host-apply.sh):
a guest cannot.  Here the station is its own host, so smd sets it: every CPU
outside radiod's cores goes in one resctrl group, `decoders`, with an `MB` limit.
Only that group is written; the L3 stays shared and radiod's cores are not touched.

`smd apply` and `smd admin diag cpu-affinity --apply` call ensure(), which
applies the cap at once and installs a boot unit; resctrl forgets it at a reboot.
Stdlib-only, like cpu_profiles.

topology.toml [cpu_affinity] decoder_mem_gbps: a number sets the cap, "none"
turns it off, absent means the measured or the 2 GB/s-per-core default.
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, Iterable, Optional, Tuple

from .cpu import _cpus_to_range_str, is_hypervisor_host, parse_cpu_mask
from .cpu_profiles import decoder_mba_gbps
from .wisdom import cpu_model

RESCTRL = Path("/sys/fs/resctrl")
CPUINFO = Path("/proc/cpuinfo")
SYS_CPU = Path("/sys/devices/system/cpu")
UNIT = Path("/etc/systemd/system/smd-decoder-cap.service")
GROUP = "decoders"
#: Both measured CPUs came to 2 GB/s per decoder core (5560U 8, 5825U 12);
#: 4 GB/s doubled a 5560U's decode time.  host-apply.sh has the same rule.
GBPS_PER_CORE, MIN_GBPS = 2, 8


class CannotCap(Exception):
    """Why this machine gets no cap, in words for the operator."""


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _run(argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)


def default_gbps(cpus: Iterable[int], model: str = "", sys_cpu: Path = SYS_CPU) -> float:
    """The measured cap for this CPU model, else the per-core rule."""
    measured = decoder_mba_gbps(model)
    if measured is not None:
        return measured
    cores = {_read(sys_cpu / f"cpu{c}/topology/thread_siblings_list") or str(c) for c in cpus}
    return max(MIN_GBPS, GBPS_PER_CORE * len(cores))


def wanted_gbps(setting) -> Optional[float]:
    """topology's decoder_mem_gbps -> a number, or None for the default."""
    if setting in (None, ""):
        return None
    if str(setting).strip().lower() == "none":
        raise CannotCap("turned off in topology.toml (decoder_mem_gbps = none)")
    try:
        value = float(setting)
    except (TypeError, ValueError):
        value = 0
    if not value > 0:
        raise CannotCap(f"decoder_mem_gbps = {setting!r} is neither a number nor \"none\"")
    return value


def check_machine(run: Callable = _run, cpuinfo: Path = CPUINFO) -> None:
    if is_hypervisor_host():
        raise CannotCap("a Proxmox host: its own setup sets the cap")
    kind = (run(["systemd-detect-virt", "--vm"]).stdout or "").strip()
    if kind and kind != "none":
        raise CannotCap(f"a {kind} guest: only its host can set the cap")
    text = _read(cpuinfo)
    flags = next((l.split() for l in text.splitlines() if l.startswith("flags")), [])
    if "AuthenticAMD" not in text or "mba" not in flags:
        raise CannotCap("this processor has no AMD memory-bandwidth limit")


def _domains(root: Path) -> Dict[int, int]:
    """{L3 domain: its current MB value} from the root group."""
    for line in _read(root / "schemata").splitlines():
        name, _, rest = line.strip().partition(":")
        if name == "MB":
            return {int(d): int(v) for d, v in (p.split("=") for p in rest.split(";"))}
    return {}


def apply(cpus: set, gbps: Optional[float], *, root: Path = RESCTRL, run: Callable = _run,
          cpuinfo: Path = CPUINFO, sys_cpu: Path = SYS_CPU) -> str:
    """Put ``cpus`` in the `decoders` group and cap it.  Returns what it did."""
    if not (root / "schemata").exists():
        r = run(["mount", "-t", "resctrl", "resctrl", str(root)])
        if not (root / "schemata").exists():
            raise CannotCap(f"the kernel offers no resctrl ({(r.stderr or '').strip() or 'mount failed'})")
    if (root / "radiod").is_dir():
        raise CannotCap("another tool already divides this CPU (/sys/fs/resctrl/radiod)")
    domains = _domains(root)
    if not domains:
        raise CannotCap("resctrl shows no memory-bandwidth limit here")
    if _read(root / "info/MB/bandwidth_gran") != "1" or max(domains.values()) <= 100:
        raise CannotCap("the limit here is a percentage, not GB/s")
    model = cpu_model(cpuinfo)
    caps = {}
    for d in domains:
        mine = cpus if len(domains) == 1 else {
            c for c in cpus if _read(sys_cpu / f"cpu{c}/cache/index3/id") == str(d)}
        # A measured cap is for a CPU with one L3; split ones go by their cores.
        caps[d] = gbps or default_gbps(mine, model if len(domains) == 1 else "", sys_cpu)
    group = root / GROUP
    group.mkdir(exist_ok=True)
    # The limit before the CPUs, so they never run there unlimited by mistake.
    # AMD counts in 1/8 GB/s.
    (group / "schemata").write_text(
        "MB:" + ";".join(f"{d}={max(1, round(v * 8))}" for d, v in sorted(caps.items())) + "\n")
    (group / "cpus_list").write_text(_cpus_to_range_str(sorted(cpus)) + "\n")
    return (f"memory cap on CPUs {_cpus_to_range_str(sorted(cpus))}: "
            + ", ".join(f"{v:g} GB/s" for _, v in sorted(caps.items())))


def unit_text(cpus: set, gbps: Optional[float]) -> str:
    lib = Path(__file__).resolve().parent.parent
    return f"""\
# Managed by `smd admin diag cpu-affinity --apply`.  Caps the decoders' memory
# traffic so radiod's FFT keeps up (sigmond.decoder_cap); lost at every reboot.

[Unit]
Description=smd decoder memory-traffic cap (boot-time)
After=sysinit.target

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=PYTHONPATH={lib} PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -m sigmond.decoder_cap {_cpus_to_range_str(sorted(cpus))}{f' {gbps:g}' if gbps else ''}

[Install]
WantedBy=multi-user.target
"""


def _remove(root: Path, unit: Path, run: Callable) -> None:
    """Take an earlier cap off: smd's unit marks the group as smd's own."""
    if not unit.exists():
        return
    run(["systemctl", "disable", unit.name])
    unit.unlink()
    run(["systemctl", "daemon-reload"])
    try:
        (root / GROUP).rmdir()          # its CPUs go back to the root group
    except OSError:
        pass


def ensure(cpus: set, radiod_cpus: set, setting=None, *, root: Path = RESCTRL,
           unit: Path = UNIT, run: Callable = _run, cpuinfo: Path = CPUINFO,
           sys_cpu: Path = SYS_CPU) -> Tuple[str, str]:
    """Apply the cap now and at every boot.  (level, text): level 'ok' or 'info'."""
    try:
        gbps = wanted_gbps(setting)
        if not radiod_cpus:
            raise CannotCap("no radiod here to protect")
        cpus = set(cpus) - set(radiod_cpus)
        if not cpus:
            raise CannotCap("no CPU outside radiod's cores")
        check_machine(run, cpuinfo)
        done = apply(cpus, gbps, root=root, run=run, cpuinfo=cpuinfo, sys_cpu=sys_cpu)
    except CannotCap as exc:
        _remove(root, unit, run)
        return "info", f"no memory cap on the decoders: {exc}"
    text = unit_text(cpus, gbps)
    if _read(unit) != text.strip():
        unit.write_text(text)
        run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", unit.name])
    return "ok", done + " (set again at every boot)"


def main(argv=None) -> int:
    """``python3 -m sigmond.decoder_cap <cpus> [GB/s]``: the boot unit's call."""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) not in (1, 2):
        print("usage: python3 -m sigmond.decoder_cap <cpu-list> [GB/s]", file=sys.stderr)
        return 2
    try:
        check_machine()
        print(apply(parse_cpu_mask(argv[0]), float(argv[1]) if len(argv) == 2 else None))
    except CannotCap as exc:
        print(f"no memory cap: {exc}")
    except OSError as exc:
        print(f"no memory cap: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
