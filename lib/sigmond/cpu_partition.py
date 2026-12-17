"""What CPU pinning does not protect radiod from, on a bare-metal station.

On a Proxmox station the host does all this (scripts/proxmox: host-apply.sh,
sigmond-host-resctrl.sh, radiod-vm-fence.sh); a guest cannot.  A bare-metal
station is its own host, and gets the same (rob, 2026-12-16: every CPU feature
of the VM version applies to bare metal too):

  cache   radiod's cores get 62 % of the L3 to themselves (resctrl CAT), so the
          decoders do not evict the FFT's working set.
  memory  the other cores' memory traffic is capped (AMD MBA).  Uncapped, the
          FFT falls behind and the SDR overwrites input it has not read (docs/
          PACKET-LOSS-DIAGNOSTICS.md, "Garbled input blocks").  AI6VN-1,
          2026-12-16: 79 garbled blocks in 16 min uncapped, 0 in 93 min capped.
  sleep   AMD cores stay out of sleep deeper than C1, as processor.max_cstate=1
          does on the Proxmox host; set through sysfs, so GRUB is not touched.
  KSM     held off: its TLB shootdowns hit radiod's cores.
  pages   64 huge pages exist for radiod's input ring, as ka9q-radio's
          77-hugepages.conf asks.  That file only counts at a boot; without the
          pages the ring lands in small ones, which the kernel moves about.

`smd apply` and `smd admin diag cpu-affinity --apply` call ensure(), which
applies it at once and installs a boot unit; a reboot forgets it.
A machine that lacks one of them gets the others, and is told which and why.

topology.toml [cpu_affinity]: partition = false turns all of it off;
decoder_mem_gbps and radiod_l3_fraction set a number, or "none" for that part.
"""
from __future__ import annotations

import argparse
import subprocess
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .cpu import _cpus_to_range_str, is_hypervisor_host, parse_cpu_mask
from .cpu_profiles import decoder_mba_gbps
from .wisdom import cpu_model

UNIT = Path("/etc/systemd/system/smd-cpu-partition.service")
#: Both measured CPUs came to 2 GB/s per decoder core (5560U 8, 5825U 12);
#: 4 GB/s doubled a 5560U's decode time.  host-apply.sh has the same rule.
GBPS_PER_CORE, MIN_GBPS = 2, 8
#: host-apply.sh's RADIOD_L3_FRACTION.
L3_FRACTION = 0.62
#: ka9q-radio's share/77-hugepages.conf; one RX888 at 129.6 Msps uses 25.
HUGE_PAGES = 64
Line = Tuple[str, str]                      # (level, text): ok, info or warn


class NotHere(Exception):
    """Why this machine does not get (a part of) this, for the operator."""


class Machine:
    """The paths and the command runner; tests pass their own."""

    def __init__(self, resctrl="/sys/fs/resctrl", cpuinfo="/proc/cpuinfo",
                 sys_cpu="/sys/devices/system/cpu", ksm="/sys/kernel/mm/ksm/run",
                 hugepages="/proc/sys/vm/nr_hugepages", run=None):
        self.resctrl, self.cpuinfo = Path(resctrl), Path(cpuinfo)
        self.sys_cpu, self.ksm, self.hugepages = Path(sys_cpu), Path(ksm), Path(hugepages)
        self.run: Callable = run or (lambda argv: subprocess.run(
            argv, capture_output=True, text=True, timeout=30, check=False))


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _put(path: Path, text: str) -> None:
    """Write only a change: a rerun on a running station touches nothing."""
    if "".join(_read(path).split()) != "".join(text.split()):
        path.write_text(text + "\n")


def default_gbps(cpus: Iterable[int], model: str, sys_cpu: Path) -> float:
    """The measured cap for this CPU model, else the per-core rule."""
    measured = decoder_mba_gbps(model)
    if measured is not None:
        return measured
    cores = {_read(sys_cpu / f"cpu{c}/topology/thread_siblings_list") or str(c) for c in cpus}
    return max(MIN_GBPS, GBPS_PER_CORE * len(cores))


def setting(value, name: str) -> Optional[float]:
    """A topology number, or None for the default.  "none" raises NotHere."""
    if value in (None, ""):
        return None
    if str(value).strip().lower() == "none":
        raise NotHere(f"turned off ({name} = none)")
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = 0
    if not number > 0:
        raise NotHere(f'{name} = {value!r} is neither a number nor "none"')
    return number


def check_machine(m: Machine) -> None:
    if is_hypervisor_host():
        raise NotHere("a Proxmox host: its own setup does this")
    kind = (m.run(["systemd-detect-virt", "--vm"]).stdout or "").strip()
    if kind and kind != "none":
        raise NotHere(f"a {kind} guest: only its host can")


def _flags(m: Machine) -> List[str]:
    return next((l.split() for l in _read(m.cpuinfo).splitlines() if l.startswith("flags")), [])


def _is_amd(m: Machine) -> bool:
    return "AuthenticAMD" in _read(m.cpuinfo)


def _schemata(group: Path) -> Dict[str, Dict[int, str]]:
    """{"L3": {0: "ffff"}, "MB": {0: "2048"}}"""
    out: Dict[str, Dict[int, str]] = {}
    for line in _read(group / "schemata").splitlines():
        name, _, rest = line.strip().partition(":")
        out[name] = {int(d): v.strip() for d, v in (p.split("=") for p in rest.split(";"))}
    return out


def _limit(group: Path, name: str, values: Dict[int, str]) -> None:
    with open(group / "schemata", "a") as f:
        f.write(f"{name}:" + ";".join(f"{d}={v}" for d, v in sorted(values.items())) + "\n")


def _l3_masks(m: Machine, domains: Iterable[int], radiod: set, others: set,
              fraction: float) -> Tuple[Dict[int, str], Dict[int, str], str]:
    """radiod's and everyone else's L3 ways per L3 domain.  Only a domain both
    use is split; elsewhere each keeps all of it."""
    full = int(_read(m.resctrl / "info/L3/cbm_mask") or "0", 16)
    ways = bin(full).count("1")
    if ways < 2:
        raise NotHere("resctrl shows no cache ways to divide")
    domains = list(domains)
    mine = min(ways - 1, max(1, int(ways * fraction + 0.5)))

    def here(cpus, d):
        return len(domains) == 1 or any(
            _read(m.sys_cpu / f"cpu{c}/cache/index3/id") == str(d) for c in cpus)
    r, o = {}, {}
    for d in domains:
        split = here(radiod, d) and here(others, d)
        r[d] = f"{(1 << mine) - 1 if split else full:x}"
        o[d] = f"{full ^ ((1 << mine) - 1) if split else full:x}"
    if r == o:
        raise NotHere("radiod has an L3 of its own already")
    return r, o, f"{mine} of {ways} parts"


def _caps(m: Machine, default: Dict[int, str], others: set, gbps: Optional[float]) -> Dict[int, float]:
    if not _is_amd(m) or "mba" not in _flags(m):
        raise NotHere("this processor has no AMD memory-bandwidth limit")
    if not default:
        raise NotHere("resctrl shows no memory-bandwidth limit")
    if _read(m.resctrl / "info/MB/bandwidth_gran") != "1" or max(map(int, default.values())) <= 100:
        raise NotHere("the limit here is a percentage, not GB/s")
    one = len(default) == 1
    # A measured cap is for a CPU with one L3; split ones go by their cores.
    return {d: gbps or default_gbps(
        others if one else {c for c in others
                            if _read(m.sys_cpu / f"cpu{c}/cache/index3/id") == str(d)},
        cpu_model(m.cpuinfo) if one else "", m.sys_cpu) for d in default}


def _resctrl(m: Machine, radiod: set, others: set, l3, gbps, ours: bool) -> List[Line]:
    """The cache split and the memory cap: groups `radiod` and `decoders`."""
    root = m.resctrl
    if not (root / "schemata").exists():
        r = m.run(["mount", "-t", "resctrl", "resctrl", str(root)])
        if not (root / "schemata").exists():
            return [("info", "cache and memory are shared: the kernel or processor cannot divide "
                             f"them ({(r.stderr or '').strip() or 'no resctrl'})")]
    r_cpus, o_cpus = _cpus_to_range_str(sorted(radiod)), _cpus_to_range_str(sorted(others))
    theirs = _read(root / "radiod/cpus_list")
    if theirs and theirs != r_cpus and not ours:
        return [("info", "cache and memory left as they are: another tool already divides them "
                         f"(/sys/fs/resctrl/radiod, CPUs {theirs})")]
    now, lines = _schemata(root), []
    r_mask = o_mask = cap = None
    try:
        frac = setting(l3, "radiod_l3_fraction")
        if "L3" not in now:
            raise NotHere("this processor cannot divide its cache")
        r_mask, o_mask, text = _l3_masks(m, now["L3"], radiod, others, min(frac or L3_FRACTION, 0.95))
        lines.append(("ok", f"cache: {text} reserved for radiod's CPUs {r_cpus}"))
    except NotHere as exc:
        lines.append(("info", f"cache not divided: {exc}"))
    try:
        cap = _caps(m, now.get("MB", {}), others, setting(gbps, "decoder_mem_gbps"))
        lines.append(("ok", f"memory traffic of CPUs {o_cpus} capped at "
                      + ", ".join(f"{v:g} GB/s" for _, v in sorted(cap.items()))))
    except NotHere as exc:
        lines.append(("info", f"memory traffic not capped: {exc}"))

    # Limits before CPUs, so no group runs wide open in between; and the old
    # owners' masks shrink before radiod's CPUs move to the part they gave up.
    full = {d: _read(root / "info/L3/cbm_mask") for d in now.get("L3", {})}
    for group, cpus, want in (("decoders", o_cpus, cap or o_mask), ("radiod", r_cpus, r_mask)):
        g = root / group
        if not want:
            if g.is_dir():
                m.run(["rmdir", str(g)])
            continue
        g.mkdir(exist_ok=True)
        have = _schemata(g)
        if full:
            mask = (r_mask if group == "radiod" else o_mask) or full
            if have.get("L3") != {d: v.lstrip("0") for d, v in mask.items()}:
                _limit(g, "L3", mask)
        if now.get("MB"):
            mb = ({d: str(max(1, round(v * 8))) for d, v in cap.items()}      # 1/8 GB/s
                  if cap and group == "decoders" else now["MB"])
            if have.get("MB") != mb:
                _limit(g, "MB", mb)
        if group == "radiod":
            _set_root_l3(root, now, o_mask)
        _put(g / "cpus_list", cpus)
    if not r_mask:
        _set_root_l3(root, now, full)
    return lines


def _set_root_l3(root: Path, now, mask) -> None:
    if mask and now.get("L3") != mask:
        _limit(root, "L3", mask)


def _no_deep_sleep(m: Machine, off: bool = True) -> Line:
    driver = _read(m.sys_cpu / "cpuidle/current_driver")
    if not _is_amd(m) or driver != "acpi_idle":
        return "info", f"deep sleep left alone: only done on AMD (idle driver: {driver or 'none'})"
    n = 0
    for state in m.sys_cpu.glob("cpu[0-9]*/cpuidle/state*"):
        if _read(state / "name") not in ("POLL", "C1"):
            _put(state / "disable", "1" if off else "0")
            n += 1
    return "ok", "cores kept out of deep sleep" if n else "cores have no deep sleep to avoid"


def _huge_pages(m: Machine) -> List[Line]:
    """Enough huge pages for radiod's input ring; it takes them when it starts."""
    had = int(_read(m.hugepages) or HUGE_PAGES)         # no such file: nothing to do
    if had >= HUGE_PAGES:
        return []
    m.hugepages.write_text(f"{HUGE_PAGES}\n")
    got = int(_read(m.hugepages) or 0)
    if got < HUGE_PAGES:
        return [("warn", f"only {got} of {HUGE_PAGES} huge pages could be set aside; a reboot gets the rest")]
    return [("ok", f"{got} huge pages set aside for radiod's input, used from its next start")]


def apply(radiod: set, others: set, l3=None, gbps=None, *, m: Optional[Machine] = None,
          ours: bool = False) -> List[Line]:
    """Set all of it now.  One part failing does not stop the next."""
    m = m or Machine()
    lines: List[Line] = []
    try:
        lines += _resctrl(m, radiod, others, l3, gbps, ours)
    except (OSError, ValueError) as exc:
        lines.append(("warn", f"cache and memory not (fully) divided: {exc}"))
    try:
        lines += _huge_pages(m)
    except (OSError, ValueError) as exc:
        lines.append(("warn", f"huge pages not set aside: {exc}"))
    try:
        lines.append(_no_deep_sleep(m))
        if _read(m.ksm) == "1":
            m.ksm.write_text("0\n")
            lines.append(("ok", "KSM switched off"))
    except OSError as exc:
        lines.append(("warn", f"sleep or KSM not set: {exc}"))
    return lines


def unit_text(radiod: set, others: set, l3, gbps) -> str:
    lib = Path(__file__).resolve().parent.parent
    args = f"--radiod {_cpus_to_range_str(sorted(radiod))} --others {_cpus_to_range_str(sorted(others))}"
    args += f" --l3 {l3}" if l3 not in (None, "") else ""
    args += f" --gbps {gbps}" if gbps not in (None, "") else ""
    return f"""\
# Managed by `smd admin diag cpu-affinity --apply`.  Keeps the decoders out of
# radiod's cache and off its memory bus (sigmond.cpu_partition); a reboot forgets it.

[Unit]
Description=smd CPU partition: radiod's cache, decoder memory cap, no deep sleep
After=sysinit.target
Before=multi-user.target

[Service]
Type=oneshot
RemainAfterExit=yes
Environment=PYTHONPATH={lib} PYTHONDONTWRITEBYTECODE=1
ExecStart=/usr/bin/python3 -m sigmond.cpu_partition {args}

[Install]
WantedBy=multi-user.target
"""


def _undo(m: Machine, unit: Path) -> None:
    """Take an earlier apply() off.  smd's unit says the groups are smd's own."""
    if not unit.exists():
        return
    m.run(["systemctl", "disable", unit.name])
    unit.unlink()
    m.run(["systemctl", "daemon-reload"])
    for group in ("radiod", "decoders"):            # their CPUs go back to the root group
        if (m.resctrl / group).is_dir():
            m.run(["rmdir", str(m.resctrl / group)])
    now = _schemata(m.resctrl)
    _set_root_l3(m.resctrl, now, {d: _read(m.resctrl / "info/L3/cbm_mask") for d in now.get("L3", {})})
    _no_deep_sleep(m, off=False)


def ensure(radiod: set, others: set, config: Optional[dict] = None, *,
           m: Optional[Machine] = None, unit: Path = UNIT) -> List[Line]:
    """Apply it now and at every boot, or undo it and say why not."""
    m, config = m or Machine(), config or {}
    l3, gbps = config.get("radiod_l3_fraction"), config.get("decoder_mem_gbps")
    others = set(others) - set(radiod)
    try:
        if config.get("partition", True) is False:
            raise NotHere("turned off ([cpu_affinity] partition = false)")
        if not radiod:
            raise NotHere("no radiod here to protect")
        if not others:
            raise NotHere("no CPU outside radiod's cores")
        check_machine(m)
    except NotHere as exc:
        _undo(m, unit)
        return [("info", f"CPU partition not set: {exc}")]
    lines = apply(set(radiod), others, l3, gbps, m=m, ours=unit.exists())
    text = unit_text(set(radiod), others, l3, gbps)
    if _read(unit) != text.strip():
        unit.write_text(text)
        m.run(["systemctl", "daemon-reload"])
    m.run(["systemctl", "enable", unit.name])
    return lines


def main(argv=None) -> int:
    """The boot unit's call."""
    p = argparse.ArgumentParser(prog="python3 -m sigmond.cpu_partition")
    p.add_argument("--radiod", required=True, type=parse_cpu_mask)
    p.add_argument("--others", required=True, type=parse_cpu_mask)
    p.add_argument("--l3")
    p.add_argument("--gbps")
    a = p.parse_args(argv)
    try:
        check_machine(Machine())
    except NotHere as exc:
        print(f"CPU partition not set: {exc}")
        return 0
    lines = apply(a.radiod, a.others, a.l3, a.gbps)
    for level, text in lines:
        print(text if level != "warn" else f"WARNING: {text}")
    return 1 if any(level == "warn" for level, _ in lines) else 0


if __name__ == "__main__":
    raise SystemExit(main())
