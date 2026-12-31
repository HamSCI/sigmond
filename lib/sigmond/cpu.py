"""CPU affinity and frequency management for the HamSCI suite.

Extracted from bin/smd so that both the CLI and the TUI can reuse the
same logic.  Pure functions (parsing, topology reading, plan computation)
have no side effects.  Functions that interact with systemd or the
filesystem accept a ``run_cmd`` callback for testability.

Architecture:
  - Radiod gets dedicated physical cores (one per instance, both HT siblings).
  - All other managed services share the remaining cores.
  - Enforcement uses CPUAffinity= (initial) + AllowedCPUs= (cgroup ceiling).
"""

from __future__ import annotations

import json
import os
import subprocess
import textwrap
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Drop-in filename written by smd.
SMD_AFFINITY_DROP_IN = 'smd-cpu-affinity.conf'
# Written into a radiod drop-in when radiod's own core is a single CPU (a
# non-SMT host).  Its CPUAffinity is then wider than radiod's core, and this
# names the core: the fft thread's CPU, and what every "radiod's CPUs" reader
# reports.  See radiod_unit_grant().
RADIOD_FFT_ENV = 'SIGMOND_RADIOD_FFT_CPUS'

# Drop-in filenames installed by other tools that smd supersedes.
FOREIGN_AFFINITY_DROP_INS = [
    'cpu-affinity.conf',          # hf-timestd setup-cpu-affinity.sh
    '99-wdctl-cpu-affinity.conf', # wd-ctl apply
]

# hf-timestd units that watch radiod for reinstalls and re-apply its drop-in.
HFTIMESTD_AFFINITY_UNITS = [
    'timestd-radiod-affinity.path',
    'timestd-radiod-affinity.service',
]

# Service template -> cpu group.  radiod instances handled separately.
AFFINITY_UNITS = {
    # decoder clients — previously marked "manages itself" but in
    # practice they were left unconfined and ran on radiod's CPUs,
    # polluting radiod's L3 cache and causing USB packet drops on
    # bee1 2026-05-09.  Adding them here lets `smd admin diag cpu-affinity
    # --apply` write the standard drop-in alongside everything else.
    # wspr-recorder was missing from this list (regression: its decode
    # threads ran on radiod's cores 0-1 — the exact contention this map
    # exists to prevent, observed on B4-100 2026-05-30) — added so the
    # standard non-radiod pin is written for it too.
    'wspr-recorder@.service':            'other',
    'psk-recorder@.service':             'other',
    'hfdl-recorder@.service':            'other',
    # opportunistic-radar sounders — numpy detection/dechirp bursts must stay
    # off radiod's cores for the same reason as the recorders above.
    'codar-sounder@.service':            'other',
    'chirp-recorder@.service':           'other',
    'superdarn-sounder@.service':        'other',
    # sigmond infra group
    'wd-rac.service':       'other',
    'igmp-querier.service': 'other',
    'gpsdo-monitor.service':    'other',
    'ka9q-web.service':         'other',
    'ka9q-web@.service':        'other',
    # public live feeds (live-publisher): one row a second, never on radiod's cores
    'live-publisher.service':   'other',
    # hf-timestd / grape group
    'timestd-core-recorder.service':     'other',
    'timestd-authority-manager.service': 'other',
    'timestd-fusion.service':            'other',
    'timestd-l2-calibration.service':    'other',
    'timestd-metrology@.service':        'other',
    'timestd-physics.service':           'other',
    'timestd-vtec.service':              'other',
    'hamsci-physics-vtec.service':       'other',
    'timestd-ionex-download.service':    'other',
    'timestd-iri-update.service':        'other',
    'timestd-events.service':            'other',
    'timestd-iono-reanalysis.service':   'other',
    'timestd-radiod-monitor.service':    'other',
    'timestd-chrony-monitor.service':    'other',
    'timestd-pipeline-watchdog.service': 'other',
    'timestd-prune.service':             'other',
    'timestd-archive.service':           'other',
    'sigmond-archive-health.service':    'other',
    'timestd-raw-cleanup.service':       'other',
    'grape-daily.service':               'other',
    'timestd-web-api.service':           'other',
    # sibling uploader + decoders + our own watchdogs — found unconfined on
    # B4-100 2026-07-20 (running on radiod's HT pair 0-1, the exact L1/L2
    # cache contention that walks radiod's RTP output; radiod is
    # cache-hit-rate limited, so ALL non-radiod work must stay off its pair).
    'meteor-scatter@.service':           'other',
    'hs-uploader.service':               'other',
    'sigmond-timing-watchdog.service':   'other',
    'sigmond-radiod-watchdog.service':   'other',
    # station-web — the same regression this map exists to prevent, third
    # occurrence (bee1 2026-05-09, B4-100 2026-05-30, W3USR-06 2026-09-28).
    # Found with Cpus_allowed_list 0-13 and threads observed running on
    # pCPU 12, radiod's FFT core.  It serves a browser UI, so its load is
    # bursty and operator-triggered — exactly the kind of spike that reads
    # as cache/DRAM contention on radiod's strip chart when it lands there.
    'station-web@.service':              'other',
    # The FRC dashboard's two services: a browser's request or a spots pass
    # must not land on radiod's cores.
    'frc-spot-store@.service':           'other',
    'frc-dashboard@.service':            'other',
    # station-web's snapshots: oneshot jobs that run every smd read verb
    # every 5 minutes (and on request), plus the daily git fetch.  Short,
    # but bursty python and git work, so they stay off radiod's CPUs too.
    'sigmond-snapshot.service':          'other',
    'sigmond-snapshot-request.service':  'other',
    'sigmond-component-fetch.service':   'other',
    'sigmond-watch-feed.service':        'other',
    'sigmond-path-tally.service':        'other',
}


def affinity_units() -> dict:
    """AFFINITY_UNITS plus this host's per-radiod ka9q-web worker templates.

    ka9q-web 2.91 names a worker template per radiod
    (ka9q-web-<rid>@.service, one per /etc/sigmond/ka9q-web/<rid>.env), so
    the keys cannot be static: they are read from the env files at fence
    time.  Each is fenced as 'other', its drop-in landing in
    /etc/systemd/system/ka9q-web-<rid>@.service.d/.  The static map is not
    changed."""
    from . import ka9q_web_units
    from .lifecycle import env_file_instances
    out = dict(AFFINITY_UNITS)
    for rid in sorted(env_file_instances("", ka9q_web_units.ENV_DIR)):
        out.setdefault(ka9q_web_units.worker_template(rid), 'other')
    return out


# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass
class AffinityPlan:
    """Result of compute_affinity_plan()."""
    radiod: dict = field(default_factory=dict)   # {unit_name: cpu_set}
    other_cpus: set = field(default_factory=set)  # CPUs for non-radiod services
    physical_cores: list = field(default_factory=list)  # list[set], one per core
    # Cache-topology awareness (split-L3 segregation).  On a processor whose
    # L3 is split into multiple islands (e.g. AMD Zen CCXs), radiod owns the
    # whole island its cores live in and ALL other work is pushed to the other
    # island(s) so it can't evict radiod's FFT working set from its L3 slice.
    cache_split: bool = False                        # host has a segregable split L3
    radiod_l3_cpus: set = field(default_factory=set)  # full L3 island(s) radiod owns
    reserved_idle_cpus: set = field(default_factory=set)  # in radiod's L3 but unused


@dataclass
class ThreadGroup:
    """A group of threads sharing the same CPU affinity mask."""
    mask: str
    cpus: set
    threads: list  # list[(tid, thread_name)]


# ---------------------------------------------------------------------------
# Pure functions (no side effects)
# ---------------------------------------------------------------------------

def cpu_list_str(cpus: set) -> str:
    """Return sorted space-separated CPU list, e.g. '2 3 12 13 14 15'."""
    return ' '.join(str(c) for c in sorted(cpus))


def parse_cpu_mask(s: str) -> set:
    """Parse a Cpus_allowed_list or systemd CPUAffinity string into a set.

    Handles space/comma-separated tokens and hyphenated ranges, e.g.
    '0-3 8 12-15'  ->  {0, 1, 2, 3, 8, 12, 13, 14, 15}
    """
    parts: set = set()
    for token in s.replace(',', ' ').split():
        if '-' in token:
            a, b = token.split('-', 1)
            try:
                parts.update(range(int(a), int(b) + 1))
            except ValueError:
                pass
        else:
            try:
                parts.add(int(token))
            except ValueError:
                pass
    return parts


def get_physical_cores() -> list[set]:
    """Return an ordered list of CPU sets, one set per physical core.

    Reads /sys/devices/system/cpu/cpu*/topology/thread_siblings_list so that
    HT sibling pairs are grouped.  Ordered by lowest logical CPU in each group.

    If the OS reports every CPU as its own sole sibling (common under hypervisors
    that don't pass through SMT topology), falls back to assuming consecutive
    pairs: {0,1}, {2,3}, {4,5}, … so that radiod instances are each assigned
    two adjacent CPUs rather than one.
    """
    seen: set = set()
    core_map: dict = {}
    n = os.cpu_count() or 1
    for cpu in range(n):
        p = Path(f'/sys/devices/system/cpu/cpu{cpu}/topology/thread_siblings_list')
        try:
            siblings = parse_cpu_mask(p.read_text().strip())
        except OSError:
            siblings = {cpu}
        key = frozenset(siblings)
        if key not in seen:
            seen.add(key)
            core_map[min(siblings)] = siblings

    cores = [core_map[k] for k in sorted(core_map)]

    # If every entry is a singleton the hypervisor isn't exposing HT topology.
    # Assume consecutive pairs so each radiod instance gets two CPUs.
    if all(len(c) == 1 for c in cores) and len(cores) > 1:
        cpu_list = sorted(cpu for c in cores for cpu in c)
        paired: list[set] = []
        for i in range(0, len(cpu_list), 2):
            if i + 1 < len(cpu_list):
                paired.append({cpu_list[i], cpu_list[i + 1]})
            else:
                paired.append({cpu_list[i]})
        return paired

    return cores


def get_performance_cpus(root: str = '/sys/devices') -> set:
    """The performance cores' CPUs on a hybrid (P-core + E-core) Intel part.

    The kernel exposes one PMU per core type there: ``cpu_core`` for the
    performance cores and ``cpu_atom`` for the efficiency cores, each with a
    ``cpus`` list.  Both exist only on a hybrid part, so their presence is the
    signal.  Returns an empty set everywhere else (AMD, older Intel, most VMs),
    meaning every core counts as a performance core.
    """
    core = Path(root) / 'cpu_core' / 'cpus'
    atom = Path(root) / 'cpu_atom' / 'cpus'
    try:
        if not atom.exists():
            return set()
        return parse_cpu_mask(core.read_text().strip())
    except OSError:
        return set()


def parse_ht_pairs(s: str) -> "list[list[int]]":
    """Parse the HT_PAIRS string emitted by host-discover.sh.

    Format: space-separated sibling pairs, each ``a,b`` (or a single
    ``a`` for a non-SMT core), ordered by physical core — e.g.
    ``"0,1 2,3 4,5"`` (sequential) or ``"0,8 1,9 2,10"`` (split).
    Returns an ordered list of sorted int lists.
    """
    pairs: "list[list[int]]" = []
    for tok in s.split():
        cpus: set = set()
        for part in tok.split(','):
            if not part:
                continue
            if '-' in part:
                lo, hi = part.split('-')
                cpus.update(range(int(lo), int(hi) + 1))
            else:
                cpus.add(int(part))
        if cpus:
            pairs.append(sorted(cpus))
    return pairs


def eligible_radiod_cores(cores: "list[set]",
                          isolated_cpus: Optional[set] = None,
                          need: int = 1,
                          performance_cpus: Optional[set] = None) -> "list[set]":
    """Physical cores radiod may be placed on, lowest-numbered first.

    0. **Performance cores only, on a hybrid part.**  ``performance_cpus``
       (``get_performance_cpus``) names them; a core counts only when all
       its CPUs are in it.  An efficiency core has one thread, a smaller
       shared L2 and a lower clock, and radiod's USB drain and FFT do not
       keep up there.  sigma (i5-1340P, P-cores 0-7, E-cores 8-15,
       2026-11-04): the top-core rule below put radiod on E-core 15 alone,
       and it lost a full second of samples every second, "USB xfer
       failures +0", until it quit.  Empty means no hybrid split: no filter.
       When ``performance_cpus`` is set but no core lies wholly inside it,
       the answer is ``[]``, never the efficiency cores: placement offers
       radiod nothing, ``radiod_core_shortfall`` reports the full unit
       count, and ``smd apply`` refuses.

    Two more filters follow, in order:

    1. **Never the boot CPU's core.**  The kernel refuses to tick-isolate
       CPU 0 — ``nohz_full=0-13`` on the cmdline comes back as ``1-13``
       from ``/sys/devices/system/cpu/nohz_full``.  A radiod pinned to
       CPU 0's pair therefore keeps taking the timer tick on half its
       pair no matter what the operator asked for.  Measured on a
       Ryzen 5825U: moving radiod off core 0 took output block drops
       from thousands/hour to zero.
    2. **Inside the kernel's isolated set, when there is one.**  A core
       counts only if *both* siblings are isolated — a half-isolated
       core would run unisolated work on the sibling and defeat the
       pairing.  Hosts that boot ``isolcpus=`` (the bare-metal bees)
       thus keep radiod inside the isolated range instead of being
       pushed out of it by filter 1.

    Each filter degrades rather than returning nothing: an isolated set
    that admits no whole core falls back to "anything but core 0", and a
    single-core host falls back to that one core.  Callers get a non-empty
    list as long as ``cores`` is non-empty, with one exception: a
    performance set that matches no whole core (filter 0) returns ``[]``.

    ``need`` is how many radiod instances want a core of their own.  When
    the isolated set admits fewer whole cores than that, the list grows
    past it: the isolated cores first (so an instance already placed there
    stays put), then the highest-numbered unisolated off-boot cores until
    ``need`` is met.  On a sigmond guest the isolated set is itself written
    by smd from this placement (``render_guest_isolation``), so confining
    the placement to it could never admit a second card: AI6VN-PM
    (2026-10-31) booted ``isolcpus=8-9`` for one radiod and `smd apply`
    refused the second with "only 1 eligible core".  Growing the list
    lets apply stage the wider isolcpus and ask for a reboot instead.
    """
    if not cores:
        return []
    if performance_cpus:
        fast = [c for c in cores if set(c) <= set(performance_cpus)]
        if not fast:
            return []
        cores = fast
    off_boot = [c for c in cores if 0 not in c]
    if not off_boot:
        return list(cores)
    if isolated_cpus:
        confined = [c for c in off_boot if c <= set(isolated_cpus)]
        if confined:
            short = max(0, need - len(confined))
            if not short:
                return confined
            spare = sorted((c for c in off_boot if c not in confined),
                           key=min, reverse=True)
            return confined + spare[:short]
    return off_boot


def assign_radiod_cores(units: "list[str]",
                        topology_cpu_affinity: Optional[dict] = None,
                        *,
                        cores: Optional["list[set]"] = None,
                        isolated_cpus: Optional[set] = None,
                        current: Optional[dict] = None,
                        performance_cpus: Optional[set] = None) -> dict:
    """Map each radiod unit name to the CPU set it should be pinned to.

    THE single placement rule.  ``compute_affinity_plan`` and bin/smd's
    drop-in writer both call this, so the "which cores does radiod get"
    decision exists once — it previously existed three times and two of
    the copies silently kept handing radiod core 0.

    ``[cpu_affinity].radiod_cpus`` in topology.toml overrides everything
    and is shared by every instance.  Otherwise instances take the top
    eligible cores (``eligible_radiod_cores``, asked for one core per
    instance, so a second instance grows past the isolated set rather
    than sharing) in ascending order, so a second instance sits beside
    the first; if there are more instances than cores they share the
    last one.

    ``current`` is {unit: CPUs it is pinned to now}.  An instance whose
    current pin is one of the chosen cores keeps it, and only the others
    are (re)placed, so a change in what is eligible never swaps two
    running radiods.  AI6VN-PM (2026-10-31): before the reboot only {8,9}
    was isolated, so omni kept {8,9} and the new se grew onto {6,7}; after
    the reboot isolated both, ascending order gave omni {6,7} and se {8,9},
    and `smd apply` restarted both radiods to swap them for no gain.
    """
    if not units:
        return {}
    ca = topology_cpu_affinity or {}
    override = parse_cpu_mask(str(ca.get('radiod_cpus', '') or '').strip())
    if override:
        return {u: set(override) for u in units}

    if cores is None:
        cores = get_physical_cores()
    if isolated_cpus is None:
        isolated_cpus = get_isolated_cpus()
    if performance_cpus is None:
        performance_cpus = get_performance_cpus()

    eligible = eligible_radiod_cores(cores, isolated_cpus, need=len(units),
                                     performance_cpus=performance_cpus)
    chosen = [set(c) for c in eligible[-len(units):]] if eligible else []
    out: dict = {}
    free = list(chosen)
    for unit in units:                      # keep what is already right
        have = set((current or {}).get(unit) or ())
        if have in free:
            out[unit] = have
            free.remove(have)
    for unit in units:                      # place the rest, ascending
        if unit in out:
            continue
        if free:
            out[unit] = free.pop(0)
        else:
            out[unit] = set(chosen[-1]) if chosen else set()
    return out


def radiod_core_shortfall(units: "list[str]",
                          *,
                          cores: Optional["list[set]"] = None,
                          isolated_cpus: Optional[set] = None,
                          topology_cpu_affinity: Optional[dict] = None,
                          performance_cpus: Optional[set] = None) -> int:
    """How many radiod instances ``assign_radiod_cores`` would have to
    double up on a core: ``max(0, len(units) - len(eligible))``.

    0 when there are no units or when ``[cpu_affinity].radiod_cpus`` is set
    (the operator chose the shared mask deliberately).  Defaults mirror
    ``assign_radiod_cores``: ``cores`` and ``isolated_cpus`` are each read
    from the host when None, so the count matches the placement.
    """
    if not units:
        return 0
    ca = topology_cpu_affinity or {}
    if parse_cpu_mask(str(ca.get('radiod_cpus', '') or '').strip()):
        return 0
    if cores is None:
        cores = get_physical_cores()
    if isolated_cpus is None:
        isolated_cpus = get_isolated_cpus()
    if performance_cpus is None:
        performance_cpus = get_performance_cpus()
    eligible = eligible_radiod_cores(cores, isolated_cpus, need=len(units),
                                     performance_cpus=performance_cpus)
    return max(0, len(units) - len(eligible))


def compute_host_cpu_layout(
    pairs: "list[list[int]]",
    *,
    local_radiod_count: int = 1,
    reserve_host_pairs: int = 1,
) -> dict:
    """Compute the Proxmox-host CPU layout for the sigmond VM.

    ``pairs`` is the ordered list of host hyperthread sibling pairs (each
    the two host logical-CPU numbers of one physical core), ordered by
    physical core — a sequential-HT host gives ``[[0,1],[2,3],…]`` and a
    split-HT host (AMD/Intel where cpu0's sibling is cpuN/2) gives
    ``[[0,8],[1,9],…]``.

    The last ``reserve_host_pairs`` physical cores stay with the Proxmox
    host; the rest become the VM's vCPUs.  ``reserve_host_pairs=0`` (a
    radiod-only host) gives the VM every core and the host shares the VM's
    worker pairs: ``isolcpus`` then covers only the radiod pairs, so the
    host's own threads and IRQs have the worker CPUs to run on, and
    host-apply.sh herds them there.  The first
    ``local_radiod_count`` of the VM's pairs are radiod cores (kept at
    full clock); the remainder are decode/worker cores (clock-capped).

    The crucial output is ``vcpu_to_pcpu``: the *pair-order* flattening
    of the VM's pairs.  The guest always presents consecutive sibling
    pairs (guest core k = guest vCPUs 2k, 2k+1), so mapping guest vCPU i
    to ``vcpu_to_pcpu[i]`` places guest core k onto host physical core
    k's two real siblings.  radiod — pinned guest-side to guest cores
    0..R-1 — therefore lands on real host sibling pairs and its FFT /
    block threads share L1/L2.  On a sequential host this reduces to the
    identity map; on a split host it is the non-trivial interleave the
    old "sequential-only" path could not express.

    Returns a dict: ``vm_pairs, radiod_pairs, worker_pairs`` (lists of
    pairs), ``radiod_cpus, worker_cpus, vcpu_to_pcpu`` (flat host-CPU
    lists in pair order), ``isolcpus`` (sorted host CPUs to
    isolate: all the VM's, or only radiod's when ``reserve_host_pairs`` is
    0, so then it is NOT the VM's affinity — that is ``vcpu_to_pcpu``),
    ``vm_cores, vm_threads, vm_vcpu_count``.
    """
    pairs = [sorted(p) for p in pairs]
    if local_radiod_count < 1:
        raise ValueError("local_radiod_count must be >= 1")
    if reserve_host_pairs < 0:
        raise ValueError("reserve_host_pairs must be >= 0")
    widths = {len(p) for p in pairs}
    # ⛔ NON-SMT HOSTS ARE NORMAL, NOT EXOTIC.  This used to demand 2-way
    # pairs, so a 4-core i5-6500T (no Hyper-Threading) fell to the appliance's
    # "layout failed" path: the VM ran unpinned, and the finalizer then
    # skipped host tuning, USB passthrough AND its power-off, leaving the
    # install apparently hung after the wizard (v3.87, 2026-11-10).  A
    # non-SMT core is a one-CPU "pair"; everything downstream (host-apply,
    # the pin hookscript) already reads VM_THREADS and the flat
    # VCPU_TO_PCPU, so the only thing that changes is threads=1.
    # Mixed widths (SMT partly off, hybrid P/E parts) still need a human.
    if widths not in ({1}, {2}):
        raise ValueError(
            f"host CPU layout requires every core to have the same thread "
            f"count (1 or 2); got widths {sorted(widths)} — asymmetric "
            f"host, configure manually"
        )
    threads = widths.pop()
    total = len(pairs)
    need = reserve_host_pairs + local_radiod_count + 1  # +1 worker pair min
    if total < need:
        unit = "HT pairs" if threads == 2 else "cores"
        raise ValueError(
            f"need >= {need} {unit} ({threads * need} CPUs) for "
            f"{local_radiod_count} radiod instance(s) + workers + "
            f"{reserve_host_pairs} reserved host core(s); host has {total}"
        )
    vm_pairs = pairs[: total - reserve_host_pairs]
    # radiod takes the HIGHEST VM pairs, not the lowest: vm_pairs[0] always
    # holds the host's boot CPU, which the kernel will not tick-isolate (see
    # eligible_radiod_cores).  The `need` check above guarantees at least one
    # worker pair is left below them.
    radiod_pairs = vm_pairs[-local_radiod_count:]
    worker_pairs = vm_pairs[:-local_radiod_count]

    def flat(ps: "list[list[int]]") -> "list[int]":
        return [c for p in ps for c in p]

    vcpu_to_pcpu = flat(vm_pairs)
    return {
        "vm_pairs": vm_pairs,
        "radiod_pairs": radiod_pairs,
        "worker_pairs": worker_pairs,
        "radiod_cpus": flat(radiod_pairs),
        "worker_cpus": flat(worker_pairs),
        "vcpu_to_pcpu": vcpu_to_pcpu,
        # With a host-only pair the VM's whole set is isolated; without one
        # the worker pairs are the host's housekeeping CPUs and stay out.
        "isolcpus": sorted(vcpu_to_pcpu if reserve_host_pairs
                           else flat(radiod_pairs)),
        "vm_cores": len(vm_pairs),
        "vm_threads": threads,
        "vm_vcpu_count": len(vcpu_to_pcpu),
    }


def _cpus_to_range_str(cpus: "list[int]") -> str:
    """Compact a sorted CPU list to a kernel range string: ``0-6,8-14``."""
    out: "list[str]" = []
    cpus = sorted(cpus)
    i = 0
    while i < len(cpus):
        j = i
        while j + 1 < len(cpus) and cpus[j + 1] == cpus[j] + 1:
            j += 1
        out.append(str(cpus[i]) if i == j else f"{cpus[i]}-{cpus[j]}")
        i = j + 1
    return ",".join(out)


def layout_shell_vars(layout: dict) -> str:
    """Render ``compute_host_cpu_layout`` output as shell assignments.

    Consumed by bootstrap.sh via ``eval`` so the bash side doesn't have
    to parse JSON.  Frequency-cap lists (RADIOD_CPUS/WORKER_CPUS) and the
    vCPU→pCPU map are space-separated (the hookscript reads them as bash
    arrays); ISOLCPUS is a compact kernel range string for
    ``isolcpus=`` / ``qm --affinity``.
    """
    sp = lambda xs: " ".join(str(x) for x in xs)
    return "\n".join([
        f'RADIOD_CPUS="{sp(layout["radiod_cpus"])}"',
        f'WORKER_CPUS="{sp(layout["worker_cpus"])}"',
        f'VCPU_TO_PCPU="{sp(layout["vcpu_to_pcpu"])}"',
        f'ISOLCPUS_RANGE="{_cpus_to_range_str(layout["isolcpus"])}"',
        f'VM_CORES="{layout["vm_cores"]}"',
        f'VM_THREADS="{layout["vm_threads"]}"',
        f'VM_VCPU_COUNT="{layout["vm_vcpu_count"]}"',
    ])


def read_proc_cpus(pid_or_tid: str) -> Optional[str]:
    """Return Cpus_allowed_list string for a PID or TID, or None on error."""
    try:
        text = Path(f'/proc/{pid_or_tid}/status').read_text()
        line = next((l for l in text.splitlines()
                     if l.startswith('Cpus_allowed_list:')), None)
        return line.split(':', 1)[1].strip() if line else None
    except OSError:
        return None


def thread_affinity_groups(pid: str) -> dict:
    """Return {cpu_mask: [(tid, thread_name), ...]} for every thread in pid."""
    groups: dict = {}
    task_dir = Path(f'/proc/{pid}/task')
    if not task_dir.exists():
        return groups
    for td in task_dir.iterdir():
        tid = td.name
        try:
            text = (td / 'status').read_text()
        except OSError:
            continue
        name_line = next((l for l in text.splitlines() if l.startswith('Name:')), '')
        tname = name_line.split(':', 1)[1].strip() if name_line else tid
        mask_line = next((l for l in text.splitlines()
                          if l.startswith('Cpus_allowed_list:')), '')
        mask = mask_line.split(':', 1)[1].strip() if mask_line else '?'
        groups.setdefault(mask, []).append((tid, tname))
    return groups


# ---------------------------------------------------------------------------
# Systemd queries (shell out but read-only)
# ---------------------------------------------------------------------------

def _run_capture(cmd: list[str]) -> subprocess.CompletedProcess:
    """Run a command and capture output (internal helper)."""
    return subprocess.run(cmd, capture_output=True, text=True)


def get_radiod_instances() -> list[str]:
    """Return sorted list of radiod@*.service unit names.

    The authoritative source is /etc/radio/radiod@*.conf or .conf.d (matching the
    ka9q-radio shim deploy.toml conf_dir).  Instances with a conf file
    exist regardless of whether they have ever been started.  Drop-in dirs
    are NOT used as a source because they are artifacts of past smd runs and
    will persist after an instance is removed, creating ghost entries.

    systemctl list-units is checked as a secondary source ONLY for units
    that are currently active/activating but whose conf file may have been
    removed mid-session.  Loaded-but-inactive units are deliberately
    excluded: a disabled, dead, conf-less instance (e.g. one left resident
    in systemd's memory from a past reference) is a ghost, not a real
    instance — counting it would consume a CPU core in the affinity plan
    and, because uppercase names sort first, could steal CPU 0's hyperthread
    pair from the actually-running radiod.
    """
    found: set[str] = set()

    # Source 1: /etc/radio/radiod@<id>.conf or radiod@<id>.conf.d/ — the
    # authoritative configured instances (radiod reads either layout).
    from .radiod_confs import radiod_conf_instances
    for instance in radiod_conf_instances(Path('/etc/radio')):
        found.add(f'radiod@{instance}.service')

    # Source 2: units currently ACTIVE in systemd whose conf file may have
    # been removed mid-session.  We filter on active state so that loaded-
    # but-dead ghosts (disabled, conf-less, lingering in systemd memory) are
    # NOT mistaken for real instances and allocated a CPU core.
    r = _run_capture(['systemctl', 'list-units', '--no-legend', '--no-pager',
                      '--all', '--output=json', 'radiod@*.service'])
    try:
        for u in json.loads(r.stdout):
            name = u.get('unit', '')
            # Running only.  A conf-less instance in a restart loop sits in
            # activating/auto-restart; counting it took a core in the
            # placement and widened the wisdom planner's pin (KJ6MKI,
            # 2026-11-12: radiod@rx888-wsprdaemon -> pin [8, 9, 10, 11]).
            if name and u.get('active', '') == 'active' and u.get('sub', '') == 'running':
                found.add(name)
    except Exception:
        pass

    return sorted(found)


def get_radiod_cpus_by_unit() -> dict:
    """{radiod unit: set of CPUs} from each unit's systemd CPUAffinity.

    Both unit families: ``radiod@<id>.service`` under sigmond's management
    and ``ka9q-radio@<vid>-<pid>-<serial>.service`` from ka9q-radio's udev
    autostart — a host on the latter otherwise plans for nothing at all
    (wsprdaemon 4261efd, ON5KQ).
    """
    r = _run_capture(['systemctl', 'list-units', '--no-legend', '--no-pager',
                      '--all', '--output=json', 'radiod@*.service',
                      'ka9q-radio@*.service'])
    try:
        units = json.loads(r.stdout)
    except Exception:
        units = []

    by_unit: dict = {}
    for u in units:
        name = u.get('unit', '')
        if not name:
            continue
        r2 = _run_capture(['systemctl', 'show', '-p', 'CPUAffinity',
                           '-p', 'Environment', name])
        props = dict(l.split('=', 1) for l in r2.stdout.splitlines() if '=' in l)
        # A non-SMT radiod's CPUAffinity also spans the shared worker CPUs
        # (radiod_unit_grant); its own core is the one the marker names.
        own = radiod_fft_cpus_from_env(props.get('Environment', ''))
        mask = props.get('CPUAffinity', '').strip()
        if own:
            by_unit[name] = own
        elif mask:
            by_unit[name] = parse_cpu_mask(mask)
    return by_unit


def get_radiod_cpus() -> set:
    """Return the set of CPU numbers assigned to radiod via systemd CPUAffinity."""
    cpus: set = set()
    for c in get_radiod_cpus_by_unit().values():
        cpus.update(c)
    return cpus


# ---------------------------------------------------------------------------
# Clock policy: which CPUs run fast
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ClockPlan:
    """Which CPUs get the radiod clock and which are capped.

    ``fast_cpus`` receive ``radiod_max_mhz``; every other CPU — including,
    in ``fft-pair`` mode, radiod's own non-fft CPUs (``capped_radiod_cpus``)
    — receives ``other_max_mhz``.  ``fft_cpus`` names the CPU each instance's
    fft thread is parked on (sigmond-radiod-pin-threads: the LOWEST CPU of
    the unit's affinity set), one per unit.
    """
    mode: str
    fast_cpus: frozenset
    capped_radiod_cpus: frozenset
    fft_cpus: dict          # {unit: cpu}

    def label(self) -> str:
        return 'fft pair(s)' if self.mode == 'fft-pair' else 'radiod cpus'


def sibling_set(cpu: int, physical_cores: list) -> set:
    """The SMT sibling set containing ``cpu`` (just ``{cpu}`` when unknown).

    SMT siblings share ONE physical clock, so the unit of "fast" is the pair,
    never a single thread.
    """
    for core in physical_cores:
        if cpu in core:
            return set(core)
    return {cpu}


def plan_clock_policy(radiod_by_unit: dict, physical_cores: list,
                      fast_mode: str = 'radiod') -> ClockPlan:
    """Decide the fast set from the per-unit radiod CPU sets.

    ``radiod``   — every radiod CPU is fast (default, long-standing).
    ``fft-pair`` — per instance, only the sibling pair holding its fft
                   thread (the lowest CPU of its set, matching the pinner).
                   The rest of radiod's CPUs join the capped pool.  A unit
                   with an empty set contributes nothing; an unknown mode
                   falls back to ``radiod``.
    """
    all_radiod: set = set()
    for cpus in radiod_by_unit.values():
        all_radiod.update(cpus)
    if fast_mode != 'fft-pair' or not radiod_by_unit:
        return ClockPlan('radiod', frozenset(all_radiod), frozenset(), {})
    fast: set = set()
    fft: dict = {}
    for unit, cpus in radiod_by_unit.items():
        if not cpus:
            continue
        fft_cpu = min(cpus)
        fft[unit] = fft_cpu
        fast.update(sibling_set(fft_cpu, physical_cores))
    return ClockPlan('fft-pair', frozenset(fast), frozenset(all_radiod - fast), fft)


# ---------------------------------------------------------------------------
# Plan computation
# ---------------------------------------------------------------------------

def l3_island_cpus_for(l3_islands: list, cpus: set) -> set:
    """Union of all L3 islands containing any CPU in ``cpus``.

    On a split-L3 processor (AMD Zen with multiple CCXs, some Intel hybrids)
    this is the full set of logical CPUs that share an L3 slice with radiod —
    i.e. the cores that, if they ran other work, would evict radiod's FFT
    working set from its L3 half.  Returns ``set(cpus)`` unchanged when no
    island covers them (host exposes no L3 topology).
    """
    owned: set = set()
    for isle in l3_islands:
        isle_cpus = set(getattr(isle, 'cpus', isle))
        if isle_cpus & cpus:
            owned |= isle_cpus
    return owned or set(cpus)


def is_split_l3(l3_islands: list, logical_cpus: int) -> bool:
    """True when confining other work away from radiod's L3 half is meaningful.

    A single unified L3 (one island spanning every CPU) returns False — there
    is nothing to segregate, so the plan keeps its legacy behaviour.  More than
    one island, where at least one is smaller than the whole host, is a split
    L3 worth segregating.
    """
    real = [set(getattr(i, 'cpus', i)) for i in l3_islands]
    real = [c for c in real if c]
    if len(real) <= 1:
        return False
    return any(len(c) < logical_cpus for c in real)


def recommended_isolcpus(plan: "AffinityPlan") -> set:
    """CPUs to hand the kernel ``isolcpus=`` so the general scheduler keeps all
    non-pinned work off radiod's cores.

    On a split-L3 host this is radiod's *entire* L3 island, so every core
    sharing radiod's L3 slice stays quiet (cores beyond radiod's own pin sit
    idle by design — that is the cost of an uncontested L3 half).  Otherwise it
    is just radiod's own cores.

    The whole island is used only when the plan actually segregated it, i.e.
    other work was kept out of it.  With one radiod on each island (AC0G-B1,
    Ryzen 5700U, two RX888s, 2026-09-29) the islands cover every CPU, the
    plan does not segregate, and taking them anyway rendered
    ``isolcpus=0-15``: every CPU fenced off from the general scheduler.
    """
    if (plan.cache_split and plan.radiod_l3_cpus
            and plan.radiod_l3_cpus.isdisjoint(plan.other_cpus)):
        return set(plan.radiod_l3_cpus)
    out: set = set()
    for cpus in plan.radiod.values():
        out |= set(cpus)
    return out


# ---------------------------------------------------------------------------
# Guest-side kernel isolation (tuning doc Part 4b)
# ---------------------------------------------------------------------------
#
# CPUAffinity= and AllowedCPUs= keep *sigmond's own services* off radiod's
# cores.  Neither keeps the GUEST KERNEL off them, nor anything sigmond does not
# manage.  On W3USR-06 on 2026-09-28 that meant chronyd, systemd-udevd, qemu-ga,
# unattended-upgrades and ~30 other names were all free to run on radiod's pair.
#
# AFFINITY_UNITS is a hand-maintained list, so it grows holes: station-web was
# the third service found unconfined (bee1 2026-05-09, B4-100 2026-05-30,
# W3USR-06 2026-09-28).  isolcpus= fences everything at once and does not need
# maintaining, which is why it is the durable half of the answer.
#
# It CANNOT be baked into an image: the set depends on where this host's radiod
# landed, which is computed from its topology.  The tuning doc's table says
# isolcpus=0-(2N-1), assuming radiod on the low CPUs; smd placed radiod at 12-13
# on W3USR-06, so following that table literally would have fenced the decoders
# and left radiod exposed — the exact inverse.  Always derive it from the plan.

GUEST_ISOLATION_PATH = Path('/etc/default/grub.d/sigmond-cpu-isolation.cfg')


def is_hypervisor_host() -> bool:
    """True on a Proxmox host, where scripts/proxmox/host-apply.sh owns grub.

    That writes /etc/default/grub.d/sigmond.cfg with an isolcpus= covering the
    VM's whole affinity range, for a different reason (keep the *host*
    scheduler off the vCPUs).  Two writers with two meanings on one file set is
    how a host ends up isolating the wrong cores, so this side stands down.
    """
    return Path('/etc/pve').is_dir() or Path('/usr/sbin/qm').exists()


def render_guest_isolation(cpus: set) -> str:
    """grub.d drop-in fencing the guest kernel off radiod's cores."""
    cpu_str = _cpus_to_range_str(sorted(cpus))
    return textwrap.dedent(f"""\
        # /etc/default/grub.d/sigmond-cpu-isolation.cfg — managed by smd.
        # Do not edit: regenerate with `smd admin diag cpu-affinity --apply`.
        #
        # Fences the guest kernel off radiod's cores (tuning doc Part 4b).
        # Derived from this host's computed radiod placement — NOT from the
        # doc's 0-(2N-1) table, which assumes radiod on the low CPUs and would
        # isolate the wrong cores wherever smd placed radiod elsewhere.
        #
        # nohz_full also gives the guest the same VIRT_CPU_ACCOUNTING_GEN the
        # Proxmox host uses.  Without it the guest under-reports its own CPU by
        # several points against both the host and MPERF/TSC, so the operator's
        # in-guest numbers disagree with the host's for no visible reason.
        GRUB_CMDLINE_LINUX_DEFAULT="${{GRUB_CMDLINE_LINUX_DEFAULT}} isolcpus={cpu_str} nohz_full={cpu_str} rcu_nocbs={cpu_str}"
        """)


def guest_isolation_reboot_pending(want: set, cmdline: Optional[str] = None) -> bool:
    """True when the running kernel does not yet isolate ``want``.

    Writing the drop-in changes nothing until the next boot, so every caller
    has to be able to say "staged, reboot required" rather than "done".
    """
    if not want:
        return False
    if cmdline is None:
        cmdline = _read_text_or_none('/proc/cmdline') or ''
    return not want.issubset(parse_cmdline_cpu_param(cmdline, 'isolcpus'))


def compute_affinity_plan(
    topology_cpu_affinity: Optional[dict] = None,
    *,
    l3_islands: Optional[list] = None,
    logical_cpus: Optional[int] = None,
    isolated_cpus: Optional[set] = None,
) -> AffinityPlan:
    """Compute the CPU affinity plan from hardware topology and running radiod instances.

    Args:
        topology_cpu_affinity: The ``[cpu_affinity]`` section from topology.toml,
            e.g. ``{'radiod_cpus': '', 'other_cpus': ''}``.  Empty strings or
            None means auto-compute from hardware.  Set ``cache_aware = false``
            to disable split-L3 segregation (e.g. a host where the idle cores
            in radiod's island are genuinely needed for other work).
        l3_islands: L3 ``CacheIsland`` list; gathered from /sys when None.
            Injectable for testing.
        logical_cpus: total logical CPU count; ``os.cpu_count()`` when None.

    Returns:
        AffinityPlan with radiod per-instance assignments and other_cpus pool.

    Split-L3 segregation: when the host's L3 is split into islands and
    ``cache_aware`` is on, ``other_cpus`` excludes radiod's *whole* L3 island
    rather than only its pinned cores — so no other Linux process shares
    radiod's L3 slice.  ``recommended_isolcpus(plan)`` returns the matching
    kernel ``isolcpus=`` set for full scheduler-level enforcement.
    """
    cores = get_physical_cores()
    instances = get_radiod_instances()
    ca = topology_cpu_affinity or {}
    if logical_cpus is None:
        logical_cpus = os.cpu_count() or 16
    if l3_islands is None:
        l3_islands = get_cache_islands(3)

    # Operator override: ``[cpu_affinity].radiod_cpus`` in topology.toml
    # gives radiod a specific CPU pool (e.g. an entire CCX so radiod's
    # threads share one L3 cache and aren't evicted by decoder workloads
    # running on the other CCX).  When set, all radiod instances share
    # the same pool — multi-instance deployments that need per-instance
    # carving should leave this empty and let auto-compute distribute
    # one physical core per instance.
    try:
        current = get_radiod_cpus_by_unit()
    except Exception:
        current = {}
    radiod_plan = assign_radiod_cores(instances, ca, cores=cores,
                                      isolated_cpus=isolated_cpus,
                                      current=current)

    radiod_all: set = set()
    for cpus in radiod_plan.values():
        radiod_all.update(cpus)

    all_cpus = set(range(logical_cpus))

    cache_aware = ca.get('cache_aware', True)
    if isinstance(cache_aware, str):
        cache_aware = cache_aware.strip().lower() not in ('false', '0', 'no', 'off')

    split = is_split_l3(l3_islands, logical_cpus)
    radiod_l3 = l3_island_cpus_for(l3_islands, radiod_all) if radiod_all else set()
    segregate = (split and cache_aware and bool(radiod_l3)
                 and radiod_l3 != all_cpus)

    other_spec = ca.get('other_cpus', '').strip()
    if other_spec:
        # Explicit operator pool always wins.
        other_cpus = parse_cpu_mask(other_spec)
    elif segregate:
        # Split-L3: keep ALL other work off radiod's entire L3 island so it
        # cannot evict radiod's FFT working set from its L3 slice.
        other_cpus = all_cpus - radiod_l3
    else:
        other_cpus = all_cpus - radiod_all

    # Cores inside radiod's L3 island that nothing is allowed to use — idle by
    # design so radiod owns its L3 half outright.
    reserved_idle = (radiod_l3 - radiod_all - other_cpus) if segregate else set()

    return AffinityPlan(
        radiod=radiod_plan,
        other_cpus=other_cpus,
        physical_cores=cores,
        cache_split=split,
        radiod_l3_cpus=radiod_l3,
        reserved_idle_cpus=reserved_idle,
    )


# ---------------------------------------------------------------------------
# Mutating operations (write drop-ins, remove foreign, apply runtime)
# ---------------------------------------------------------------------------

def radiod_fft_cpus_from_env(env: str) -> set:
    """The CPUs named by RADIOD_FFT_ENV in a systemd ``Environment=`` value
    (space-separated ``K=V`` pairs, as ``systemctl show -p Environment``
    prints it), or an empty set when it is absent."""
    for tok in (env or '').split():
        if tok.startswith(RADIOD_FFT_ENV + '='):
            return parse_cpu_mask(tok.split('=', 1)[1])
    return set()


def radiod_unit_grant(core_cpus: set, all_radiod_cpus: set,
                      logical_cpus: int,
                      topology_cpu_affinity: Optional[dict] = None
                      ) -> "tuple[set, set]":
    """The CPUs to grant one radiod unit, and its fft CPU(s) when that differs
    from "the lowest CPU of the grant".

    On an SMT host radiod's core is a sibling PAIR: the pinners put fft on one
    sibling and every other radiod thread on the other, and the grant is just
    the core -- ``(core, set())``, unchanged.

    ⛔ On a NON-SMT host the core is ONE CPU, and confining radiod to it puts
    fft, proc_rx888 (the USB drain), agc and libusb_event all on that one CPU.
    AI6VN-2 (i5-6500T, 4 cores no HT, RX888 at 129.6 Msps, 2026-11-10): fft
    84% + proc_rx888 16% saturated vCPU 2 and radiod lost 26.7 s of samples in
    one burst.  With fft alone on vCPU 2 and the rest moved to the decoder
    CPUs 0-1, loss went to zero over a full WSPR decode cycle (fft 99.9%,
    proc_rx888 25%, cpu0 30%).  So here the grant is radiod's core PLUS the
    shared worker pool, and the returned fft set names the core so the pinners
    keep fft there alone.  The worker pool is ``[cpu_affinity].other_cpus``
    when set, else every CPU no radiod owns.  radiod runs at Nice=-10, so on
    the shared CPUs its threads win against the decoders.
    """
    core = set(core_cpus)
    if len(core) != 1:
        return core, set()
    ca = topology_cpu_affinity or {}
    spec = str(ca.get('other_cpus', '') or '').strip()
    pool = (parse_cpu_mask(spec) if spec
            else set(range(logical_cpus)) - set(all_radiod_cpus))
    pool -= core
    if not pool:
        return core, set()
    return core | pool, core


def render_drop_in(cpus: set, label: str,
                   exec_start_post: Optional[str] = None,
                   fft_cpus: Optional[set] = None) -> str:
    """Render a systemd drop-in file for CPU affinity.

    exec_start_post, when given, appends ExecStartPost= line(s) (run as
    root via the '+' prefix); a string is one hook, a list runs in order.
    The radiod drop-ins use it to re-run sigmond-rx888-irq-affinity on
    every unit start (the RX888's xhci IRQ numbers change whenever the
    device re-enumerates, so a boot-time oneshot alone loses the pinning
    the next time radiod reopens the radio — AI6VN, 2026-08-26).  Thread
    parking is NOT hooked here: sigmond-radiod-pin-threads runs from the
    sigmond-radiod-park@%i companion unit, because start-post context
    proved unreliable for it (B4, 2026-08-30).
    """
    cpu_str = cpu_list_str(cpus)
    body = textwrap.dedent(f"""\
        # CPU affinity managed by smd — do not edit manually.
        # Role: {label}
        # Regenerate: smd admin diag cpu-affinity --apply
        [Service]
        CPUAffinity=
        CPUAffinity={cpu_str}
        AllowedCPUs=
        AllowedCPUs={cpu_str}
    """)
    if fft_cpus:
        # radiod_unit_grant: a non-SMT radiod shares the worker CPUs; this
        # names its own core, where fft runs alone.
        body += f"Environment={RADIOD_FFT_ENV}={cpu_list_str(fft_cpus)}\n"
    if exec_start_post:
        hooks = ([exec_start_post] if isinstance(exec_start_post, str)
                 else list(exec_start_post))
        for hook in hooks:
            body += f"ExecStartPost=+{hook}\n"
    return body


# ---------------------------------------------------------------------------
# System capability gathering — read-only inspection of the host
# ---------------------------------------------------------------------------
#
# Motivation: sigmond's CPU affinity subsystem exists to keep radiod's
# USB3/FFT path uncontested on co-located hosts.  Per Phil Karn (ka9q-radio
# author), radiod needs only one physical core (HT sibling pair) per
# instance — not a full L3 island.  These capability functions surface the
# hardware layout so operators can reason about contention, and so the
# AffinityReport can flag governor/drop-in/runtime mismatches against the
# minimal-reservation plan.

PREFERRED_RADIOD_GOVERNORS = ('performance',)


@dataclass(frozen=True)
class CacheIsland:
    """A group of CPUs that share a given cache level."""
    level: int
    cache_type: str             # 'Unified' / 'Data' / 'Instruction'
    cpus: frozenset


@dataclass
class SystemCapabilities:
    """Read-only snapshot of host CPU topology and scheduling policy."""
    logical_cpus: int = 0
    physical_cores: list = field(default_factory=list)   # list[set]
    l2_islands: list = field(default_factory=list)       # list[CacheIsland]
    l3_islands: list = field(default_factory=list)       # list[CacheIsland]
    isolated_cpus: set = field(default_factory=set)
    cmdline_isolcpus: set = field(default_factory=set)
    cmdline_nohz_full: set = field(default_factory=set)
    cmdline_rcu_nocbs: set = field(default_factory=set)
    governors: dict = field(default_factory=dict)        # {cpu: governor}


def _read_text_or_none(path) -> Optional[str]:
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def get_isolated_cpus() -> set:
    """CPUs kernel has isolated from the scheduler's default pool."""
    text = _read_text_or_none('/sys/devices/system/cpu/isolated')
    return parse_cpu_mask(text) if text else set()


def parse_cmdline_cpu_param(cmdline: str, key: str) -> set:
    """Return CPU set for a kernel cmdline key like ``isolcpus=0-3``.

    Tolerates leading flag tokens such as ``isolcpus=domain,managed_irq,0-3``
    — tokens that don't parse as CPU ranges are ignored (they're flags).
    """
    result: set = set()
    for token in cmdline.split():
        if not token.startswith(key + '='):
            continue
        value = token.split('=', 1)[1]
        for chunk in value.split(','):
            parsed = parse_cpu_mask(chunk.strip())
            if parsed:
                result.update(parsed)
    return result


def get_cmdline_params() -> dict:
    """Return cpu-policy kernel cmdline params as {name: set[int]}."""
    cmdline = _read_text_or_none('/proc/cmdline') or ''
    return {
        'isolcpus':  parse_cmdline_cpu_param(cmdline, 'isolcpus'),
        'nohz_full': parse_cmdline_cpu_param(cmdline, 'nohz_full'),
        'rcu_nocbs': parse_cmdline_cpu_param(cmdline, 'rcu_nocbs'),
    }


def get_cache_islands(level: int) -> list:
    """Unique cache islands at the given level (typically 2 or 3).

    Deduplicates across CPUs that share the same cache, returns sorted by
    lowest CPU in each island.
    """
    seen: dict = {}
    n = os.cpu_count() or 1
    for cpu in range(n):
        idx = 0
        while True:
            base = Path(f'/sys/devices/system/cpu/cpu{cpu}/cache/index{idx}')
            if not base.exists():
                break
            idx += 1
            lvl_raw = _read_text_or_none(base / 'level')
            try:
                lvl = int(lvl_raw)
            except (TypeError, ValueError):
                continue
            if lvl != level:
                continue
            ctype = _read_text_or_none(base / 'type') or ''
            cpu_list_raw = _read_text_or_none(base / 'shared_cpu_list')
            if not cpu_list_raw:
                continue
            cpus = frozenset(parse_cpu_mask(cpu_list_raw))
            if not cpus:
                continue
            key = (level, ctype, cpus)
            if key not in seen:
                seen[key] = CacheIsland(level=level, cache_type=ctype, cpus=cpus)
    return sorted(seen.values(), key=lambda isle: min(isle.cpus))


def get_governors() -> dict:
    """Return {cpu: governor} for every CPU exposing cpufreq."""
    out: dict = {}
    n = os.cpu_count() or 1
    for cpu in range(n):
        gov = _read_text_or_none(
            f'/sys/devices/system/cpu/cpu{cpu}/cpufreq/scaling_governor')
        if gov:
            out[cpu] = gov
    return out


def gather_capabilities() -> SystemCapabilities:
    """Snapshot host CPU topology and scheduling policy."""
    cmdline = get_cmdline_params()
    return SystemCapabilities(
        logical_cpus=os.cpu_count() or 0,
        physical_cores=get_physical_cores(),
        l2_islands=get_cache_islands(2),
        l3_islands=get_cache_islands(3),
        isolated_cpus=get_isolated_cpus(),
        cmdline_isolcpus=cmdline['isolcpus'],
        cmdline_nohz_full=cmdline['nohz_full'],
        cmdline_rcu_nocbs=cmdline['rcu_nocbs'],
        governors=get_governors(),
    )


# ---------------------------------------------------------------------------
# Observed affinity state — runtime facts per managed unit
# ---------------------------------------------------------------------------

@dataclass
class UnitAffinity:
    """Observed affinity state for one systemd unit."""
    unit: str
    role: str                               # 'radiod' | 'other'
    main_pid: Optional[str] = None
    systemd_mask: set = field(default_factory=set)
    observed_mask: set = field(default_factory=set)
    # Raw Cpus_allowed_list string from /proc (e.g. '0-1' or '2-7,10-15').
    # Preserved separately because thread_groups keys use this exact format,
    # so display/comparison code can match thread masks against the process
    # mask without normalizing through parse_cpu_mask + cpu_list_str.
    observed_mask_raw: str = ""
    thread_groups: dict = field(default_factory=dict)
    drop_in_present: bool = False
    foreign_drop_ins: list = field(default_factory=list)

    @property
    def unpinned_radiod(self) -> bool:
        """A running radiod that systemd does not confine to any CPUs: it then
        runs wherever the scheduler puts it, on the decoders' cores when the
        kernel isolates radiod's (KFS-OMNI 2026-11-28)."""
        return self.role == 'radiod' and bool(self.main_pid) and not self.systemd_mask

    @property
    def mask_mismatch(self) -> bool:
        """True if systemd said one thing and the process is actually on another."""
        return (bool(self.systemd_mask)
                and bool(self.observed_mask)
                and self.systemd_mask != self.observed_mask)


def _smd_drop_in_path(unit: str) -> Path:
    return Path(f'/etc/systemd/system/{unit}.d/{SMD_AFFINITY_DROP_IN}')


def _template_name(unit: str) -> Optional[str]:
    """Return template name for a templated instance, or None for concrete units.

    e.g. 'wd-decode@KA9Q_0-10.service' → 'wd-decode@.service'
    """
    if '@' not in unit:
        return None
    at_idx = unit.index('@')
    dot_idx = unit.rfind('.')
    if dot_idx <= at_idx:
        return None
    return unit[:at_idx + 1] + '.' + unit[dot_idx + 1:]


def _read_drop_in_cpus(path: Path) -> set:
    """Parse the effective CPUAffinity from an smd-cpu-affinity.conf file.

    Returns the last non-empty CPUAffinity= value (systemd uses the last
    assignment, and the file always resets then sets).
    """
    try:
        for line in reversed(path.read_text().splitlines()):
            line = line.strip()
            if line.startswith('CPUAffinity=') and line != 'CPUAffinity=':
                return parse_cpu_mask(line.split('=', 1)[1])
    except OSError:
        pass
    return set()


def _find_smd_drop_in(unit: str) -> Optional[Path]:
    """Return the smd drop-in Path that applies to this unit, or None.

    Checks the per-instance drop-in first, then the template-level drop-in.
    Template-level drop-ins (e.g. wd-decode@.service.d/) are written by
    ``smd admin diag cpu-affinity --apply`` and apply to all instances of that template.
    """
    inst_path = _smd_drop_in_path(unit)
    if inst_path.exists():
        return inst_path
    tmpl = _template_name(unit)
    if tmpl:
        tmpl_path = _smd_drop_in_path(tmpl)
        if tmpl_path.exists():
            return tmpl_path
    return None


def _foreign_drop_in_paths(unit: str) -> list:
    """Return existing foreign drop-in Paths for this unit and its template."""
    found = []
    for name in FOREIGN_AFFINITY_DROP_INS:
        p = Path(f'/etc/systemd/system/{unit}.d/{name}')
        if p.exists():
            found.append(p)
    tmpl = _template_name(unit)
    if tmpl:
        for name in FOREIGN_AFFINITY_DROP_INS:
            p = Path(f'/etc/systemd/system/{tmpl}.d/{name}')
            if p.exists() and p not in found:
                found.append(p)
    return found


def _systemctl_main_pid(unit: str) -> Optional[str]:
    r = _run_capture(['systemctl', 'show', '-p', 'MainPID', '--value', unit])
    pid = r.stdout.strip()
    return pid if pid and pid != '0' else None


def _systemctl_cpu_affinity(unit: str) -> set:
    r = _run_capture(['systemctl', 'show', '-p', 'CPUAffinity', '--value', unit])
    return parse_cpu_mask(r.stdout.strip())


def expand_template_instances(template: str) -> list:
    """Expand a systemd template unit name to the concrete instances
    known to systemd.  Non-template names are returned as a single-entry
    list containing the name unchanged.

    Prefer expand_all_template_instances() for bulk expansion — this
    single-template version is kept for call sites that need just one.
    """
    if '@.' not in template:
        return [template]
    pattern = template.replace('@.service', '@*.service')
    r = _run_capture(['systemctl', 'list-units', '--no-legend', '--no-pager',
                      '--all', '--output=json', pattern])
    try:
        units = json.loads(r.stdout)
    except Exception:
        return []
    return sorted(u.get('unit', '') for u in units if u.get('unit', ''))


def _expand_all_templates_bulk(templates: dict) -> dict[str, list[str]]:
    """Expand all template unit names to concrete instances in ONE systemctl call.

    Returns a dict mapping each template name to its list of concrete instances.
    Non-template names map to [name] directly without a subprocess call.
    """
    non_templates = {t: [t] for t in templates if '@.' not in t}
    tmpl_list = [t for t in templates if '@.' in t]
    if not tmpl_list:
        return non_templates

    patterns = [t.replace('@.service', '@*.service') for t in tmpl_list]
    r = _run_capture(
        ['systemctl', 'list-units', '--no-legend', '--no-pager',
         '--all', '--output=json'] + patterns
    )
    all_units: list = []
    try:
        all_units = json.loads(r.stdout)
    except Exception:
        pass

    # Map each returned unit back to the template it came from.
    result: dict[str, list[str]] = {t: [] for t in tmpl_list}
    result.update(non_templates)
    for u in all_units:
        name = u.get('unit', '')
        if not name:
            continue
        # Match e.g. 'wd-decode@foo.service' back to 'wd-decode@.service'
        at_idx = name.find('@')
        dot_idx = name.rfind('.')
        if at_idx >= 0 and dot_idx > at_idx:
            tmpl_key = name[:at_idx + 1] + '.' + name[dot_idx + 1:]
            if tmpl_key in result:
                result[tmpl_key].append(name)
    for key in result:
        result[key] = sorted(result[key]) if result[key] != [key] else result[key]
    return result


def observe_unit(unit: str, role: str) -> UnitAffinity:
    """Collect observed affinity facts for a single unit."""
    ua = UnitAffinity(unit=unit, role=role)
    ua.main_pid = _systemctl_main_pid(unit)
    ua.systemd_mask = _systemctl_cpu_affinity(unit)
    if ua.main_pid:
        proc = read_proc_cpus(ua.main_pid)
        ua.observed_mask_raw = proc or ""
        ua.observed_mask = parse_cpu_mask(proc) if proc else set()
        ua.thread_groups = thread_affinity_groups(ua.main_pid)
    ua.drop_in_present = _smd_drop_in_path(unit).exists()
    ua.foreign_drop_ins = [str(p) for p in _foreign_drop_in_paths(unit) if p.exists()]
    return ua


# ---------------------------------------------------------------------------
# Runtime contention — non-radiod processes allowed on radiod cores
# ---------------------------------------------------------------------------

@dataclass
class ContendingProcess:
    """A process whose Cpus_allowed_list intersects the radiod reservation."""
    pid: str
    comm: str
    allowed: set
    overlap: set
    is_default: bool                # allowed spans every CPU on the host


def _read_proc_status_fields(pid: str) -> dict:
    out: dict = {}
    try:
        for line in Path(f'/proc/{pid}/status').read_text().splitlines():
            if ':' not in line:
                continue
            k, v = line.split(':', 1)
            out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def _is_kernel_thread(status: dict) -> bool:
    # Kernel threads are children of kthreadd (pid 2) or pid 2 itself.
    return status.get('PPid') in ('2', '0') or status.get('Pid') == '2'


# Process `comm` prefixes that are known-benign helpers inheriting
# radiod's cgroup cpuset.  These are advertised by ka9q-radio for mDNS
# and run idle except for occasional network responses; their overlap
# with radiod cores has no measurable scheduling cost AND can't be
# fixed at the process level (radiod's `AllowedCPUs=` cpuset is
# enforced at the cgroup, so `taskset` returns EINVAL on children).
# Suppress them from the contention list so the harmonize rule's
# "N pinned process(es) overlap radiod cores" warning isn't tripped
# by a side effect of correct radiod isolation.
_BENIGN_RADIOD_HELPER_COMMS = ('avahi-publish-',)


def find_contending_processes(
    radiod_cpus: set,
    exclude_pids: Optional[set] = None,
) -> list:
    """Return ContendingProcess entries for non-kernel processes whose
    CPU affinity mask intersects ``radiod_cpus``.

    Runtime contention is a scheduling-permission signal, not a live
    placement observation — a process may be *allowed* on a radiod core
    without being scheduled there right now.  Processes with default
    (full-range) affinity are reported with ``is_default=True`` so callers
    can choose to summarize them rather than list each one.

    Known-benign helpers that ka9q-radio spawns under its own cgroup
    (mDNS publishers via avahi-publish) are silently excluded — their
    presence on radiod cores is a side effect of correct isolation,
    not a contention problem.  See ``_BENIGN_RADIOD_HELPER_COMMS``.

    Cost: a single ``/proc`` walk (~hundreds of PIDs).  Call per report, not
    in a loop.
    """
    exclude = exclude_pids or set()
    results: list = []
    if not radiod_cpus:
        return results
    all_cpus = set(range(os.cpu_count() or 1))
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        pid = entry.name
        if pid in exclude:
            continue
        status = _read_proc_status_fields(pid)
        if not status or _is_kernel_thread(status):
            continue
        mask_raw = status.get('Cpus_allowed_list', '')
        if not mask_raw:
            continue
        allowed = parse_cpu_mask(mask_raw)
        overlap = allowed & radiod_cpus
        if not overlap:
            continue
        comm = status.get('Name', '') or pid
        # Filter out known-benign helpers — see comment on the
        # `_BENIGN_RADIOD_HELPER_COMMS` constant.  Comparison is on
        # the `Name:` field from /proc/<pid>/status (truncated comm,
        # typically 15 chars); we match a prefix to handle the
        # `avahi-publish-s` / `avahi-publish-a` variants together.
        if comm.startswith(_BENIGN_RADIOD_HELPER_COMMS):
            continue
        results.append(ContendingProcess(
            pid=pid,
            comm=comm,
            allowed=allowed,
            overlap=overlap,
            is_default=(allowed >= all_cpus),
        ))
    return results


# ---------------------------------------------------------------------------
# Full report — capabilities + plan + observed + warnings
# ---------------------------------------------------------------------------

@dataclass
class AffinityReport:
    """Everything an operator or a TUI screen needs in one object."""
    capabilities: SystemCapabilities
    plan: AffinityPlan
    units: list = field(default_factory=list)          # list[UnitAffinity]
    contention: list = field(default_factory=list)     # list[ContendingProcess]
    warnings: list = field(default_factory=list)       # list[str]

    @property
    def radiod_cpus(self) -> set:
        """Union of every CPU the plan dedicates to radiod."""
        out: set = set()
        for cpus in self.plan.radiod.values():
            out.update(cpus)
        return out

    @property
    def pinned_contention(self) -> list:
        """Contending processes that are explicitly pinned (not default mask)."""
        return [c for c in self.contention if not c.is_default]


def _proc_unit_pid_map() -> dict[str, str]:
    """Walk /proc once and return {unit_name: main_pid_str}.

    Reads each process's cgroup file to extract its systemd unit name.
    The main PID is the smallest PID in the unit's cgroup — the ExecStart
    process is always spawned first and thus has the lowest PID.

    ~40-60 ms on a busy system; avoids a slow ``systemctl show`` call.
    """
    unit_pids: dict[str, list[int]] = {}
    for entry in Path('/proc').iterdir():
        if not entry.name.isdigit():
            continue
        try:
            text = (entry / 'cgroup').read_text()
        except OSError:
            continue
        for line in text.splitlines():
            if not line.startswith('0::'):
                continue
            # cgroup path: /system.slice/system-wd\x2ddecode.slice/wd-decode@foo.service
            unit = line[3:].rsplit('/', 1)[-1]
            if unit.endswith('.service'):
                unit_pids.setdefault(unit, []).append(int(entry.name))
            break
    return {unit: str(min(pids)) for unit, pids in unit_pids.items()}


def _batch_systemctl_show(unit_names: list[str]) -> dict[str, dict[str, str]]:
    """Fetch MainPID and CPUAffinity for all units in a single systemctl call.

    Returns {unit_name: {'MainPID': ..., 'CPUAffinity': ...}}.
    """
    if not unit_names:
        return {}
    r = _run_capture(
        ['systemctl', 'show', '-p', 'MainPID,CPUAffinity'] + unit_names
    )
    result: dict[str, dict[str, str]] = {}
    current_unit_idx = 0
    current_fields: dict[str, str] = {}
    for line in r.stdout.splitlines():
        line = line.strip()
        if not line:
            # Blank line separates units in multi-unit output.
            if current_unit_idx < len(unit_names):
                result[unit_names[current_unit_idx]] = current_fields
                current_unit_idx += 1
                current_fields = {}
            continue
        if '=' in line:
            k, _, v = line.partition('=')
            current_fields[k.strip()] = v.strip()
    if current_fields and current_unit_idx < len(unit_names):
        result[unit_names[current_unit_idx]] = current_fields
    return result


def unpinned_radiod_warnings(units: list) -> list:
    """One warning per running radiod with no systemd CPU pinning."""
    return [f"{u.unit} is running with no CPU pinning (no CPUAffinity): it "
            f"shares the decoders' cores. Fix: `smd admin diag cpu-affinity --apply`"
            for u in units if u.unpinned_radiod]


def build_affinity_report(
    topology_cpu_affinity: Optional[dict] = None,
    topology_cpu_freq: Optional[dict] = None,
) -> AffinityReport:
    """Build a complete affinity report from live host state.

    Read-only: reads /sys, /proc, and shells out to ``systemctl show``.
    No mutations.  Uses batched systemctl calls to minimise subprocess count.
    """
    caps = gather_capabilities()
    plan = compute_affinity_plan(topology_cpu_affinity)

    # Expand all AFFINITY_UNITS templates in a single systemctl list-units call.
    expanded = _expand_all_templates_bulk(affinity_units())

    # Collect all unit names we need to observe.
    radiod_unit_names = list(plan.radiod.keys())
    other_unit_names: list[str] = []
    for units_for_template in expanded.values():
        other_unit_names.extend(units_for_template)

    all_unit_names = radiod_unit_names + other_unit_names

    # Build unit→PID map from /proc in one fast walk (~50 ms).
    # CPUAffinity is read directly from drop-in files — no systemctl show needed.
    proc_pid_map = _proc_unit_pid_map()

    units: list = []
    radiod_main_pids: set = set()

    def _observe_unit_fast(unit: str, role: str) -> UnitAffinity:
        ua = UnitAffinity(unit=unit, role=role)
        ua.main_pid = proc_pid_map.get(unit)
        # Read CPUAffinity directly from the drop-in file (instance or template level).
        drop_in = _find_smd_drop_in(unit)
        if drop_in is not None:
            ua.systemd_mask = _read_drop_in_cpus(drop_in)
            ua.drop_in_present = True
        if ua.main_pid:
            proc = read_proc_cpus(ua.main_pid)
            ua.observed_mask_raw = proc or ""
            ua.observed_mask = parse_cpu_mask(proc) if proc else set()
            ua.thread_groups = thread_affinity_groups(ua.main_pid)
        ua.foreign_drop_ins = [str(p) for p in _foreign_drop_in_paths(unit)]
        return ua

    for unit in radiod_unit_names:
        ua = _observe_unit_fast(unit, role='radiod')
        units.append(ua)
        if ua.main_pid:
            radiod_main_pids.add(ua.main_pid)
    for unit in other_unit_names:
        units.append(_observe_unit_fast(unit, role='other'))

    radiod_cpus_set: set = set()
    for cpus in plan.radiod.values():
        radiod_cpus_set.update(cpus)

    # Only scan /proc for contention when at least one radiod instance is
    # actually running — if none are active the walk is wasted work.
    if radiod_main_pids:
        contention = find_contending_processes(
            radiod_cpus_set,
            exclude_pids=radiod_main_pids,
        )
    else:
        contention = []

    warnings: list = unpinned_radiod_warnings(units)

    # Expected governor is configurable via topology.toml
    # [cpu_affinity] radiod_governor.  Defaults to 'performance' for
    # max-throughput hosts; operators with thermal budgets can set
    # 'schedutil' or another governor.
    expected_gov = (topology_cpu_affinity or {}).get(
        'radiod_governor', 'performance')
    # In fft-pair clock mode only the fft pair runs the radiod governor; the
    # rest of radiod's CPUs are capped, and a cap is inert under
    # 'performance' (that governor drives the core to its top P-state
    # regardless of scaling_max_freq — measured at KX4AZ-T), so they are
    # deliberately on powersave/schedutil and must not be flagged.
    fast_mode = (topology_cpu_freq or {}).get('fast_mode', 'radiod')
    clock = plan_clock_policy(plan.radiod, caps.physical_cores, fast_mode)
    for cpu in sorted(clock.fast_cpus):
        gov = caps.governors.get(cpu)
        if gov and gov != expected_gov:
            warnings.append(
                f"governor {gov!r} on radiod cpu{cpu} — expected "
                f"{expected_gov!r}"
            )
    for cpu in sorted(clock.capped_radiod_cpus):
        gov = caps.governors.get(cpu)
        if gov == 'performance':
            warnings.append(
                f"governor 'performance' on capped radiod cpu{cpu} — the "
                f"fft-pair cap is inert under it; run `smd admin diag cpu-freq --apply`"
            )

    isol = caps.cmdline_isolcpus or caps.isolated_cpus
    if radiod_cpus_set and not radiod_cpus_set.issubset(isol):
        outside = sorted(radiod_cpus_set - isol)
        if not isol:
            # The `if isol and ...` guard this replaces made the WORST case --
            # nothing isolated at all -- the one case that said nothing.  That
            # is how W3USR-06 ran without guest isolation from build until
            # 2026-09-28 with a clean bill of health from this very check.
            warnings.append(
                f"guest kernel is NOT fenced off radiod's cores {outside}: "
                f"no isolcpus= on the kernel cmdline. Everything unmanaged "
                f"(chronyd, udev, unattended-upgrades, the guest's own "
                f"kworkers) is free to run there. Fix: "
                f"`smd admin diag cpu-affinity --apply`, then reboot."
            )
        else:
            warnings.append(
                f"radiod plan uses cpus outside isolated pool: {outside} "
                f"(isolated={sorted(isol)})"
            )

    # Split-L3 segregation needs the kernel to keep all non-pinned work off
    # radiod's *whole* L3 island, not just its pinned cores.  Recommend the
    # matching isolcpus= set when the cmdline under-isolates the island.
    if plan.cache_split and plan.radiod_l3_cpus:
        want_isol = recommended_isolcpus(plan)
        if not want_isol.issubset(isol):
            leaky = sorted((plan.radiod_l3_cpus - isol) & want_isol)
            warnings.append(
                f"split L3: cpus {leaky} share radiod's L3 island but aren't "
                f"isolated — other work there evicts radiod's L3 cache; set "
                f"isolcpus={_cpus_to_range_str(sorted(want_isol))} "
                f"(currently {_cpus_to_range_str(sorted(isol)) or 'none'})"
            )

    # Foreign drop-in warnings, deduplicated by path.
    # Skip entirely when smd's own drop-in (smd-cpu-affinity.conf, which sorts
    # after 99-wdctl-cpu-affinity.conf) is already in place on every affected
    # unit — CPU affinity is correct; the leftover file is harmless dead weight
    # that will be removed on the next smd apply.
    _foreign_paths: dict = {}          # path -> list[UnitAffinity]
    for ua in units:
        for path in ua.foreign_drop_ins:
            _foreign_paths.setdefault(path, []).append(ua)
    for path, affected_uas in sorted(_foreign_paths.items()):
        if all(ua.drop_in_present for ua in affected_uas):
            continue  # smd drop-in overrides this; no action needed
        affected_names = [ua.unit for ua in affected_uas]
        if len(affected_names) == 1:
            warnings.append(
                f"foreign drop-in on {affected_names[0]}: {path} "
                "— run: smd apply"
            )
        else:
            dir_name = Path(path).parent.name
            tmpl = dir_name[:-2] if dir_name.endswith('.d') else dir_name
            warnings.append(
                f"foreign drop-in affects {len(affected_names)} {tmpl} instances: "
                f"{path} — run: smd apply"
            )

    for ua in units:
        if ua.role == 'radiod' and ua.main_pid and not ua.drop_in_present:
            warnings.append(
                f"{ua.unit} running without smd drop-in — affinity not enforced"
            )
        if ua.mask_mismatch:
            warnings.append(
                f"{ua.unit}: observed cpus {sorted(ua.observed_mask)} "
                f"differ from systemd CPUAffinity {sorted(ua.systemd_mask)} "
                "(sched_setaffinity override — AllowedCPUs cgroup ceiling defeats this)"
            )

    pinned = [c for c in contention if not c.is_default]
    if pinned:
        sample = ', '.join(f'{c.comm}({c.pid})' for c in pinned[:5])
        more = f' (+{len(pinned) - 5} more)' if len(pinned) > 5 else ''
        warnings.append(
            f"{len(pinned)} pinned process(es) overlap radiod cores: {sample}{more}"
        )

    return AffinityReport(
        capabilities=caps,
        plan=plan,
        units=units,
        contention=contention,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Serialization — JSON-safe dict for smd admin diag cpu-affinity --json and
# future consumers.  Sets become sorted lists; frozensets in CacheIsland
# are flattened.  Thread groups are summarized by count rather than dumped
# in full — the text renderer is the right tool for per-thread detail.
# ---------------------------------------------------------------------------

def _island_to_dict(isle: CacheIsland) -> dict:
    return {
        'level': isle.level,
        'cache_type': isle.cache_type,
        'cpus': sorted(isle.cpus),
    }


def affinity_report_to_dict(report: AffinityReport) -> dict:
    """Render AffinityReport as a JSON-safe dict."""
    caps = report.capabilities
    return {
        'capabilities': {
            'logical_cpus':      caps.logical_cpus,
            'physical_cores':    [sorted(c) for c in caps.physical_cores],
            'l2_islands':        [_island_to_dict(i) for i in caps.l2_islands],
            'l3_islands':        [_island_to_dict(i) for i in caps.l3_islands],
            'isolated_cpus':     sorted(caps.isolated_cpus),
            'cmdline_isolcpus':  sorted(caps.cmdline_isolcpus),
            'cmdline_nohz_full': sorted(caps.cmdline_nohz_full),
            'cmdline_rcu_nocbs': sorted(caps.cmdline_rcu_nocbs),
            'governors':         {str(cpu): gov
                                  for cpu, gov in sorted(caps.governors.items())},
        },
        'plan': {
            'radiod':         {unit: sorted(cpus)
                               for unit, cpus in report.plan.radiod.items()},
            'other_cpus':     sorted(report.plan.other_cpus),
            'physical_cores': [sorted(c) for c in report.plan.physical_cores],
            'cache_split':        report.plan.cache_split,
            'radiod_l3_cpus':     sorted(report.plan.radiod_l3_cpus),
            'reserved_idle_cpus': sorted(report.plan.reserved_idle_cpus),
            'recommended_isolcpus': sorted(recommended_isolcpus(report.plan)),
        },
        'radiod_cpus': sorted(report.radiod_cpus),
        'units': [
            {
                'unit':               u.unit,
                'role':               u.role,
                'main_pid':           u.main_pid,
                'systemd_mask':       sorted(u.systemd_mask),
                'observed_mask':      sorted(u.observed_mask),
                'mask_mismatch':      u.mask_mismatch,
                'drop_in_present':    u.drop_in_present,
                'foreign_drop_ins':   list(u.foreign_drop_ins),
                'thread_group_count': len(u.thread_groups),
            }
            for u in report.units
        ],
        'contention': [
            {
                'pid':        c.pid,
                'comm':       c.comm,
                'allowed':    sorted(c.allowed),
                'overlap':    sorted(c.overlap),
                'is_default': c.is_default,
            }
            for c in report.contention
        ],
        'warnings': list(report.warnings),
    }
