"""Tests for the cpu module — pure helpers and the affinity report shape.

Filesystem-dependent helpers (get_cache_islands, get_governors,
get_isolated_cpus) are validated through an integration test against the
live host rather than faked sysfs; their logic is a thin wrapper over
parse_cpu_mask which is covered directly.
"""

import shutil
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'lib'))

from sigmond.cpu import (
    AffinityPlan,
    AffinityReport,
    CacheIsland,
    ContendingProcess,
    PREFERRED_RADIOD_GOVERNORS,
    SystemCapabilities,
    UnitAffinity,
    _cpus_to_range_str,
    _is_kernel_thread,
    affinity_report_to_dict,
    assign_radiod_cores,
    build_affinity_report,
    compute_affinity_plan,
    compute_host_cpu_layout,
    eligible_radiod_cores,
    expand_template_instances,
    gather_capabilities,
    get_performance_cpus,
    is_split_l3,
    l3_island_cpus_for,
    layout_shell_vars,
    parse_cmdline_cpu_param,
    parse_cpu_mask,
    parse_ht_pairs,
    radiod_core_shortfall,
    recommended_isolcpus,
)
from unittest import mock


class ParseCpuMaskTests(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(parse_cpu_mask(''), set())

    def test_single(self):
        self.assertEqual(parse_cpu_mask('3'), {3})

    def test_range(self):
        self.assertEqual(parse_cpu_mask('0-3'), {0, 1, 2, 3})

    def test_mixed_space_and_comma(self):
        self.assertEqual(parse_cpu_mask('0-2, 5 7'), {0, 1, 2, 5, 7})

    def test_tolerates_garbage(self):
        self.assertEqual(parse_cpu_mask('0-2 xx 4'), {0, 1, 2, 4})


class ParseCmdlineCpuParamTests(unittest.TestCase):
    def test_absent(self):
        cmdline = 'BOOT_IMAGE=/vmlinuz root=/dev/sda1 ro quiet'
        self.assertEqual(parse_cmdline_cpu_param(cmdline, 'isolcpus'), set())

    def test_simple(self):
        cmdline = 'root=/dev/sda1 isolcpus=0-3 quiet'
        self.assertEqual(parse_cmdline_cpu_param(cmdline, 'isolcpus'),
                         {0, 1, 2, 3})

    def test_with_flags(self):
        """isolcpus= supports leading flag tokens like 'domain,managed_irq,0-3'."""
        cmdline = 'isolcpus=domain,managed_irq,0-3 other=x'
        self.assertEqual(parse_cmdline_cpu_param(cmdline, 'isolcpus'),
                         {0, 1, 2, 3})

    def test_multiple_keys_disjoint(self):
        cmdline = 'isolcpus=0-3 nohz_full=0-3 rcu_nocbs=0-3'
        self.assertEqual(parse_cmdline_cpu_param(cmdline, 'nohz_full'),
                         {0, 1, 2, 3})
        self.assertEqual(parse_cmdline_cpu_param(cmdline, 'rcu_nocbs'),
                         {0, 1, 2, 3})

    def test_keyed_substring_not_matched(self):
        """Guard against 'isolcpus=' matching 'foo_isolcpus=' etc."""
        cmdline = 'fake_isolcpus=9 isolcpus=0-3'
        self.assertEqual(parse_cmdline_cpu_param(cmdline, 'isolcpus'),
                         {0, 1, 2, 3})

    def test_multiple_segments(self):
        cmdline = 'isolcpus=0-1,4-5'
        self.assertEqual(parse_cmdline_cpu_param(cmdline, 'isolcpus'),
                         {0, 1, 4, 5})


class KernelThreadDetectionTests(unittest.TestCase):
    def test_pid_2_is_kthread(self):
        self.assertTrue(_is_kernel_thread({'Pid': '2', 'PPid': '0'}))

    def test_child_of_kthreadd(self):
        self.assertTrue(_is_kernel_thread({'Pid': '42', 'PPid': '2'}))

    def test_normal_process(self):
        self.assertFalse(_is_kernel_thread({'Pid': '1234', 'PPid': '1'}))

    def test_init_process(self):
        # init (pid 1, PPid 0) is a user process, not a kthread.
        # Our simple heuristic treats PPid==0 as kthread; init is the only
        # real exception.  Accept this corner-case — contention detection
        # skipping init is harmless.
        self.assertTrue(_is_kernel_thread({'Pid': '1', 'PPid': '0'}))


class UnitAffinityTests(unittest.TestCase):
    def test_mask_mismatch_true(self):
        ua = UnitAffinity(
            unit='radiod@foo.service', role='radiod',
            main_pid='1234',
            systemd_mask={0, 1},
            observed_mask={0, 1, 2, 3},
        )
        self.assertTrue(ua.mask_mismatch)

    def test_mask_mismatch_equal(self):
        ua = UnitAffinity(
            unit='radiod@foo.service', role='radiod',
            systemd_mask={0, 1}, observed_mask={0, 1},
        )
        self.assertFalse(ua.mask_mismatch)

    def test_mask_mismatch_empty_observed(self):
        # No observed mask (unit not running) — don't flag.
        ua = UnitAffinity(
            unit='radiod@foo.service', role='radiod',
            systemd_mask={0, 1}, observed_mask=set(),
        )
        self.assertFalse(ua.mask_mismatch)

    def test_observed_mask_raw_field(self):
        # observed_mask_raw preserves /proc's exact string so thread
        # mask comparisons (which use the same format) match exactly.
        ua = UnitAffinity(
            unit='radiod@foo.service', role='radiod',
            observed_mask={0, 1}, observed_mask_raw='0-1',
        )
        self.assertEqual(ua.observed_mask_raw, '0-1')
        self.assertEqual(ua.observed_mask, {0, 1})


class AffinityReportTests(unittest.TestCase):
    """Integration tests — build a real report from the current host.

    These don't require radiod to be installed; compute_affinity_plan
    returns an empty radiod plan when no instances are found, and the
    report is still well-formed.
    """

    def test_build_affinity_report_shape(self):
        report = build_affinity_report()
        self.assertIsInstance(report, AffinityReport)
        self.assertIsInstance(report.capabilities, SystemCapabilities)
        self.assertIsInstance(report.plan, AffinityPlan)
        self.assertIsInstance(report.units, list)
        self.assertIsInstance(report.contention, list)
        self.assertIsInstance(report.warnings, list)

    def test_capabilities_reflect_host(self):
        caps = gather_capabilities()
        self.assertEqual(caps.logical_cpus, os.cpu_count() or 0)
        # At least one physical core.
        self.assertGreaterEqual(len(caps.physical_cores), 1)
        # Every physical core's siblings are subsets of 0..N-1.
        for core in caps.physical_cores:
            self.assertTrue(all(0 <= c < caps.logical_cpus for c in core))

    def test_radiod_cpus_subset_of_physical(self):
        report = build_affinity_report()
        all_logical = set()
        for core in report.capabilities.physical_cores:
            all_logical.update(core)
        self.assertTrue(report.radiod_cpus.issubset(all_logical))

    def test_pinned_contention_excludes_default(self):
        report = build_affinity_report()
        for c in report.pinned_contention:
            self.assertFalse(c.is_default)

    def test_preferred_governors_contains_performance(self):
        self.assertIn('performance', PREFERRED_RADIOD_GOVERNORS)


class ContendingProcessTests(unittest.TestCase):
    def test_fields(self):
        c = ContendingProcess(
            pid='1234', comm='nginx',
            allowed={0, 1, 2, 3}, overlap={0, 1}, is_default=False,
        )
        self.assertEqual(c.overlap, {0, 1})
        self.assertFalse(c.is_default)


class FindContendingProcessesBenignFilterTests(unittest.TestCase):
    """Known-benign helpers inheriting radiod's cgroup cpuset (e.g.
    ``avahi-publish-s/a`` spawned by ka9q-radio) must NOT appear in
    the contention list — they can't be moved (kernel returns EINVAL)
    and have negligible CPU cost.  See `_BENIGN_RADIOD_HELPER_COMMS`.
    """

    def _fake_proc(self, monkeypatch, proc_entries):
        """Patch /proc walking + status reading with synthetic data.

        `proc_entries` is a dict mapping pid (str) → status dict.  Each
        status must contain at least 'Cpus_allowed_list' (and optionally
        'Name', 'PPid', 'Pid').  Missing PPid defaults to '1' so the
        entry is treated as a userspace process.
        """
        from sigmond import cpu as cpu_mod

        class _FakeEntry:
            def __init__(self, name):
                self.name = name

        def fake_iterdir(_path=None):
            return [_FakeEntry(pid) for pid in proc_entries]

        def fake_status(pid):
            s = dict(proc_entries.get(pid, {}))
            s.setdefault('PPid', '1')
            s.setdefault('Pid', pid)
            return s

        monkeypatch.setattr(cpu_mod.Path, 'iterdir', fake_iterdir)
        monkeypatch.setattr(cpu_mod, '_read_proc_status_fields', fake_status)

    def test_avahi_publish_helpers_excluded(self):
        # Use unittest's mock.patch instead of pytest's monkeypatch for
        # stdlib-only compat with the rest of the test suite.
        from unittest.mock import patch
        from sigmond import cpu as cpu_mod

        proc = {
            '3201851': {'Name': 'avahi-publish-s', 'Cpus_allowed_list': '0-1'},
            '3201852': {'Name': 'avahi-publish-a', 'Cpus_allowed_list': '0-1'},
            '3201853': {'Name': 'avahi-publish-s', 'Cpus_allowed_list': '0-1'},
            '3201854': {'Name': 'avahi-publish-a', 'Cpus_allowed_list': '0-1'},
            # A real userspace process on radiod cores — should still
            # be reported, proving the filter targets only the avahi
            # comms and isn't a blanket suppression.
            '9999':    {'Name': 'evil-pinned',     'Cpus_allowed_list': '0-1'},
        }

        class _FakeEntry:
            def __init__(self, name):
                self.name = name

        with patch.object(cpu_mod.Path, 'iterdir',
                          lambda self: [_FakeEntry(p) for p in proc]), \
             patch.object(cpu_mod, '_read_proc_status_fields',
                          lambda pid: {**proc[pid],
                                       'PPid': '1', 'Pid': pid}):
            results = cpu_mod.find_contending_processes({0, 1})

        comms = [r.comm for r in results]
        self.assertNotIn('avahi-publish-s', comms)
        self.assertNotIn('avahi-publish-a', comms)
        self.assertIn('evil-pinned', comms)

    def test_benign_prefix_constant_is_string_tuple(self):
        # Guard against the constant being broken to a single string
        # (which would make str.startswith treat each character as a
        # separate prefix).
        from sigmond.cpu import _BENIGN_RADIOD_HELPER_COMMS
        self.assertIsInstance(_BENIGN_RADIOD_HELPER_COMMS, tuple)
        self.assertTrue(all(isinstance(s, str)
                            for s in _BENIGN_RADIOD_HELPER_COMMS))


class CacheIslandTests(unittest.TestCase):
    def test_frozen_hashable(self):
        # CacheIsland must be hashable (frozen dataclass) so it can be
        # used as a dict key in get_cache_islands's dedup.
        isle = CacheIsland(level=3, cache_type='Unified', cpus=frozenset({0, 1, 2, 3}))
        self.assertEqual(hash(isle), hash(isle))


class ExpandTemplateInstancesTests(unittest.TestCase):
    def test_non_template_returns_self(self):
        # A concrete unit name comes back unchanged as a single-entry list.
        self.assertEqual(expand_template_instances('some-non-template.service'),
                         ['some-non-template.service'])

    def test_template_is_list(self):
        # On the live host this may be empty or populated — just assert
        # the shape.  Content is validated through integration tests.
        result = expand_template_instances('wd-decode@.service')
        self.assertIsInstance(result, list)
        for name in result:
            self.assertTrue(name.startswith('wd-decode@'))


class AffinityReportToDictTests(unittest.TestCase):
    def test_is_json_serializable(self):
        import json

        report = build_affinity_report()
        payload = affinity_report_to_dict(report)
        # Must survive json.dumps without custom encoders.
        dumped = json.dumps(payload)
        self.assertIsInstance(dumped, str)
        roundtrip = json.loads(dumped)
        # Spot-check a few keys.
        self.assertIn('capabilities', roundtrip)
        self.assertIn('plan', roundtrip)
        self.assertIn('units', roundtrip)
        self.assertIn('warnings', roundtrip)
        self.assertIn('radiod_cpus', roundtrip)

    def test_set_fields_become_sorted_lists(self):
        report = build_affinity_report()
        d = affinity_report_to_dict(report)
        # radiod_cpus (set) → sorted list
        self.assertIsInstance(d['radiod_cpus'], list)
        self.assertEqual(d['radiod_cpus'], sorted(d['radiod_cpus']))
        # capabilities.isolated_cpus (set) → sorted list
        self.assertIsInstance(d['capabilities']['isolated_cpus'], list)
        # each physical core sorted
        for core in d['capabilities']['physical_cores']:
            self.assertEqual(core, sorted(core))

    def test_thread_groups_summarized(self):
        # affinity_report_to_dict deliberately summarizes threads by
        # count rather than dumping every thread — the text renderer
        # handles that.
        report = build_affinity_report()
        d = affinity_report_to_dict(report)
        for unit in d['units']:
            self.assertIsInstance(unit['thread_group_count'], int)
            self.assertNotIn('thread_groups', unit)


class ParseHtPairsTests(unittest.TestCase):
    def test_sequential(self):
        self.assertEqual(parse_ht_pairs('0,1 2,3 4,5'), [[0, 1], [2, 3], [4, 5]])

    def test_split(self):
        self.assertEqual(parse_ht_pairs('0,8 1,9 2,10'), [[0, 8], [1, 9], [2, 10]])

    def test_range_form(self):
        self.assertEqual(parse_ht_pairs('0-1 2-3'), [[0, 1], [2, 3]])

    def test_singletons(self):
        self.assertEqual(parse_ht_pairs('0 1 2'), [[0], [1], [2]])

    def test_empty(self):
        self.assertEqual(parse_ht_pairs(''), [])


def _seq_pairs(n_cpus):
    return [[i, i + 1] for i in range(0, n_cpus, 2)]


def _split_pairs(n_cpus):
    half = n_cpus // 2
    return [[i, i + half] for i in range(half)]


class ComputeHostCpuLayoutTests(unittest.TestCase):
    def test_sequential_16cpu_layout_shape(self):
        """Sequential host, 1 radiod: radiod on the top VM pair (12,13),
        workers 0..11, identity vCPU map, 7 cores."""
        lay = compute_host_cpu_layout(_seq_pairs(16), local_radiod_count=1)
        self.assertEqual(lay['radiod_cpus'], [12, 13])
        self.assertEqual(lay['worker_cpus'], list(range(12)))
        self.assertEqual(lay['vcpu_to_pcpu'], list(range(14)))  # identity
        self.assertEqual(lay['isolcpus'], list(range(14)))
        self.assertEqual(lay['vm_cores'], 7)
        self.assertEqual(lay['vm_vcpu_count'], 14)

    def test_split_16cpu_interleaves(self):
        """Split host (cpu0<->cpu8): radiod must get a REAL sibling pair
        — the top one, {6,14} — and the vCPU map must interleave so guest
        pairs land on host pairs."""
        lay = compute_host_cpu_layout(_split_pairs(16), local_radiod_count=1)
        self.assertEqual(lay['radiod_cpus'], [6, 14])          # real sibling pair
        self.assertEqual(lay['vcpu_to_pcpu'][:2], [0, 8])      # guest core0 -> host core0
        self.assertEqual(lay['vcpu_to_pcpu'][2:4], [1, 9])     # guest core1 -> host core1
        self.assertEqual(
            lay['vcpu_to_pcpu'],
            [0, 8, 1, 9, 2, 10, 3, 11, 4, 12, 5, 13, 6, 14],
        )
        self.assertEqual(lay['worker_cpus'], [0, 8, 1, 9, 2, 10, 3, 11, 4, 12, 5, 13])
        self.assertEqual(lay['isolcpus'], [0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14])
        self.assertEqual(lay['vm_cores'], 7)

    def test_two_local_radiods_sequential(self):
        """Second local radiod gets the next physical core's pair down."""
        lay = compute_host_cpu_layout(_seq_pairs(16), local_radiod_count=2)
        self.assertEqual(lay['radiod_pairs'], [[10, 11], [12, 13]])
        self.assertEqual(lay['radiod_cpus'], [10, 11, 12, 13])
        self.assertEqual(lay['worker_cpus'], list(range(10)))

    def test_two_local_radiods_split(self):
        lay = compute_host_cpu_layout(_split_pairs(16), local_radiod_count=2)
        self.assertEqual(lay['radiod_pairs'], [[5, 13], [6, 14]])
        self.assertEqual(lay['radiod_cpus'], [5, 13, 6, 14])

    def test_reserves_last_pair_for_host(self):
        lay = compute_host_cpu_layout(_seq_pairs(16), local_radiod_count=1)
        # host CPUs 14,15 (last physical core) are NOT in the VM set.
        self.assertNotIn(14, lay['isolcpus'])
        self.assertNotIn(15, lay['isolcpus'])

    def test_non_smt_4core_layout(self):
        # i5-6500T: 4 cores, no Hyper-Threading.  host-discover emits
        # HT_PAIRS="0 1 2 3".  Last core stays with the host, radiod takes
        # the highest VM core, the rest are workers, one thread per core.
        lay = compute_host_cpu_layout(parse_ht_pairs("0 1 2 3"),
                                      local_radiod_count=1)
        self.assertEqual(lay['vm_threads'], 1)
        self.assertEqual(lay['vm_cores'], 3)
        self.assertEqual(lay['vm_vcpu_count'], 3)
        self.assertEqual(lay['radiod_cpus'], [2])
        self.assertEqual(lay['worker_cpus'], [0, 1])
        self.assertEqual(lay['vcpu_to_pcpu'], [0, 1, 2])
        self.assertNotIn(3, lay['isolcpus'])
        sh = layout_shell_vars(lay)
        self.assertIn('VM_THREADS="1"', sh)
        self.assertIn('ISOLCPUS_RANGE="0-2"', sh)

    def test_smt_layout_still_two_threads(self):
        lay = compute_host_cpu_layout(_seq_pairs(8), local_radiod_count=1)
        self.assertEqual(lay['vm_threads'], 2)

    def test_rejects_mixed_widths(self):
        # SMT partly disabled, or a hybrid P/E part: not a uniform grid.
        with self.assertRaises(ValueError):
            compute_host_cpu_layout([[0, 1], [2, 3], [4], [5]],
                                    local_radiod_count=1)

    def test_rejects_too_few_non_smt_cores(self):
        # 2 cores, 1 radiod, 1 reserved -> no worker core.
        with self.assertRaises(ValueError):
            compute_host_cpu_layout([[0], [1]], local_radiod_count=1)

    def test_rejects_too_few_pairs(self):
        # 2 pairs, 1 radiod, 1 reserved host -> 0 worker pairs -> error.
        with self.assertRaises(ValueError):
            compute_host_cpu_layout(_seq_pairs(4), local_radiod_count=1)


class RadiodUnitGrantTests(unittest.TestCase):
    def test_smt_pair_is_the_whole_grant(self):
        from sigmond.cpu import radiod_unit_grant
        self.assertEqual(radiod_unit_grant({6, 7}, {6, 7}, 8), ({6, 7}, set()))

    def test_non_smt_core_gets_the_worker_pool(self):
        from sigmond.cpu import radiod_unit_grant
        self.assertEqual(radiod_unit_grant({2}, {2}, 3), ({0, 1, 2}, {2}))

    def test_pool_excludes_every_radiod_core(self):
        from sigmond.cpu import radiod_unit_grant
        grant, fft = radiod_unit_grant({4}, {3, 4}, 6)
        self.assertEqual((grant, fft), ({0, 1, 2, 4, 5}, {4}))

    def test_operator_other_cpus_wins(self):
        from sigmond.cpu import radiod_unit_grant
        self.assertEqual(radiod_unit_grant({2}, {2}, 4, {"other_cpus": "0"}),
                         ({0, 2}, {2}))

    def test_single_cpu_host_has_no_pool(self):
        from sigmond.cpu import radiod_unit_grant
        self.assertEqual(radiod_unit_grant({0}, {0}, 1), ({0}, set()))

    def test_env_marker_parse(self):
        from sigmond.cpu import radiod_fft_cpus_from_env
        self.assertEqual(radiod_fft_cpus_from_env(
            "PYTHONUNBUFFERED=1 SIGMOND_RADIOD_FFT_CPUS=2"), {2})
        self.assertEqual(radiod_fft_cpus_from_env(""), set())


class CpuRangeStrTests(unittest.TestCase):
    def test_contiguous(self):
        self.assertEqual(_cpus_to_range_str([0, 1, 2, 3]), '0-3')

    def test_split(self):
        self.assertEqual(
            _cpus_to_range_str([0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14]),
            '0-6,8-14',
        )

    def test_singletons_and_runs(self):
        self.assertEqual(_cpus_to_range_str([0, 2, 3, 4, 7]), '0,2-4,7')


class LayoutShellVarsTests(unittest.TestCase):
    def test_sequential_render(self):
        lay = compute_host_cpu_layout(_seq_pairs(16), local_radiod_count=1)
        out = layout_shell_vars(lay)
        self.assertIn('RADIOD_CPUS="12 13"', out)
        self.assertIn('WORKER_CPUS="0 1 2 3 4 5 6 7 8 9 10 11"', out)
        self.assertIn('VCPU_TO_PCPU="0 1 2 3 4 5 6 7 8 9 10 11 12 13"', out)
        self.assertIn('ISOLCPUS_RANGE="0-13"', out)
        self.assertIn('VM_CORES="7"', out)

    def test_split_render_isolcpus_is_noncontiguous(self):
        lay = compute_host_cpu_layout(_split_pairs(16), local_radiod_count=1)
        out = layout_shell_vars(lay)
        self.assertIn('ISOLCPUS_RANGE="0-6,8-14"', out)
        self.assertIn('VCPU_TO_PCPU="0 8 1 9 2 10 3 11 4 12 5 13 6 14"', out)


def _isle(level, cpus, ctype='Unified'):
    return CacheIsland(level=level, cache_type=ctype, cpus=frozenset(cpus))


# 5700U-style split L3: two 8-thread islands.
SPLIT_L3 = [_isle(3, range(0, 8)), _isle(3, range(8, 16))]
# Unified L3: one island over all 16 threads.
UNIFIED_L3 = [_isle(3, range(0, 16))]


class L3HelperTests(unittest.TestCase):
    def test_l3_island_for_split(self):
        # radiod on {0,1} owns the whole 0-7 island.
        self.assertEqual(l3_island_cpus_for(SPLIT_L3, {0, 1}), set(range(8)))
        # radiod on {8,9} owns the 8-15 island.
        self.assertEqual(l3_island_cpus_for(SPLIT_L3, {8, 9}), set(range(8, 16)))

    def test_l3_island_for_unified(self):
        self.assertEqual(l3_island_cpus_for(UNIFIED_L3, {0, 1}), set(range(16)))

    def test_l3_island_no_topology_returns_input(self):
        self.assertEqual(l3_island_cpus_for([], {0, 1}), {0, 1})

    def test_is_split_l3(self):
        self.assertTrue(is_split_l3(SPLIT_L3, 16))
        self.assertFalse(is_split_l3(UNIFIED_L3, 16))
        self.assertFalse(is_split_l3([], 16))


class CacheAwarePlanTests(unittest.TestCase):
    """compute_affinity_plan must segregate other work off radiod's whole L3
    island on a split-L3 host, and leave behaviour unchanged when unified."""

    def _plan(self, l3, ca=None, instances=('radiod@rx.service',),
              cores=None):
        cores = cores or [{0, 1}, {2, 3}, {4, 5}, {6, 7},
                          {8, 9}, {10, 11}, {12, 13}, {14, 15}]
        with mock.patch('sigmond.cpu.get_physical_cores', return_value=cores), \
             mock.patch('sigmond.cpu.get_radiod_instances',
                        return_value=list(instances)):
            # isolated_cpus pinned so the plan never reads the test host's
            # own /sys isolation state.
            return compute_affinity_plan(ca, l3_islands=l3, logical_cpus=16,
                                         isolated_cpus=set())

    def test_split_excludes_whole_island(self):
        plan = self._plan(SPLIT_L3)
        self.assertTrue(plan.cache_split)
        self.assertEqual(plan.radiod['radiod@rx.service'], {14, 15})
        self.assertEqual(plan.radiod_l3_cpus, set(range(8, 16)))
        # Other work confined to the *other* island only.
        self.assertEqual(plan.other_cpus, set(range(8)))
        # 8-13 share radiod's L3 → reserved idle, used by no one.
        self.assertEqual(plan.reserved_idle_cpus, {8, 9, 10, 11, 12, 13})
        self.assertEqual(recommended_isolcpus(plan), set(range(8, 16)))

    def test_one_radiod_per_island_isolates_only_radiod_cores(self):
        # AC0G-B1: two RX888s, one radiod per CCX, kernel isolating 2,3,10,11.
        # The islands then cover every CPU; isolating them would fence the
        # whole machine (rendered isolcpus=0-15 on 2026-09-29).
        cores = [{0, 1}, {2, 3}, {4, 5}, {6, 7},
                 {8, 9}, {10, 11}, {12, 13}, {14, 15}]
        with mock.patch('sigmond.cpu.get_physical_cores', return_value=cores), \
             mock.patch('sigmond.cpu.get_radiod_instances',
                        return_value=['radiod@ac0g-b1-a.service',
                                      'radiod@ac0g-b1-b.service']):
            plan = compute_affinity_plan(None, l3_islands=SPLIT_L3,
                                         logical_cpus=16,
                                         isolated_cpus={2, 3, 10, 11})
        self.assertEqual(plan.radiod['radiod@ac0g-b1-a.service'], {2, 3})
        self.assertEqual(plan.radiod['radiod@ac0g-b1-b.service'], {10, 11})
        self.assertEqual(recommended_isolcpus(plan), {2, 3, 10, 11})

    def test_unified_is_legacy_behaviour(self):
        plan = self._plan(UNIFIED_L3)
        self.assertFalse(plan.cache_split)
        # Only radiod's own cores excluded; everything else available.
        self.assertEqual(plan.other_cpus, set(range(16)) - {14, 15})
        self.assertEqual(plan.reserved_idle_cpus, set())
        self.assertEqual(recommended_isolcpus(plan), {14, 15})

    def test_explicit_other_cpus_override_wins(self):
        plan = self._plan(SPLIT_L3, ca={'other_cpus': '10-15'})
        self.assertEqual(plan.other_cpus, {10, 11, 12, 13, 14, 15})

    def test_cache_aware_opt_out(self):
        plan = self._plan(SPLIT_L3, ca={'cache_aware': False})
        # Segregation disabled → legacy: only radiod's cores excluded.
        self.assertEqual(plan.other_cpus, set(range(16)) - {14, 15})
        self.assertEqual(plan.reserved_idle_cpus, set())

    def test_cache_aware_opt_out_string(self):
        plan = self._plan(SPLIT_L3, ca={'cache_aware': 'false'})
        self.assertEqual(plan.other_cpus, set(range(16)) - {14, 15})

    def test_no_radiod_instances_no_segregation(self):
        plan = self._plan(SPLIT_L3, instances=())
        self.assertEqual(plan.radiod_l3_cpus, set())
        self.assertEqual(plan.reserved_idle_cpus, set())


# 8 physical cores, sequential SMT — the B4/bee shape.
_EIGHT_CORES = [{0, 1}, {2, 3}, {4, 5}, {6, 7},
                {8, 9}, {10, 11}, {12, 13}, {14, 15}]


class EligibleRadiodCoresTests(unittest.TestCase):
    """radiod must never be offered the boot CPU's core: the kernel refuses
    to tick-isolate CPU 0 (nohz_full silently drops it), so half of radiod's
    pair would keep taking the timer tick."""

    def test_drops_the_boot_cpu_core(self):
        out = eligible_radiod_cores(_EIGHT_CORES, set())
        self.assertNotIn({0, 1}, out)
        self.assertEqual(out[0], {2, 3})

    def test_restricts_to_kernel_isolated_set_when_present(self):
        out = eligible_radiod_cores(_EIGHT_CORES, set(range(8)))
        self.assertEqual(out, [{2, 3}, {4, 5}, {6, 7}])

    def test_half_isolated_core_is_not_eligible(self):
        # {6,7} is only half inside the isolated set — its sibling would run
        # unisolated work, which defeats the pairing.
        out = eligible_radiod_cores(_EIGHT_CORES, {2, 3, 4, 5, 6})
        self.assertEqual(out, [{2, 3}, {4, 5}])

    def test_falls_back_when_isolation_leaves_nothing(self):
        out = eligible_radiod_cores(_EIGHT_CORES, {0, 1})
        self.assertEqual(out[0], {2, 3})
        self.assertEqual(out[-1], {14, 15})

    def test_never_returns_empty_on_a_single_core_host(self):
        self.assertEqual(eligible_radiod_cores([{0, 1}], set()), [{0, 1}])

    def test_grows_past_isolation_when_more_instances_than_isolated_cores(self):
        """AI6VN-PM 2026-10-31: isolcpus=8-9 was written by smd for one
        radiod; a second card must get the next core, not share the pair."""
        five = [{0, 1}, {2, 3}, {4, 5}, {6, 7}, {8, 9}]
        self.assertEqual(eligible_radiod_cores(five, {8, 9}), [{8, 9}])
        self.assertEqual(eligible_radiod_cores(five, {8, 9}, need=2), [{8, 9}, {6, 7}])
        self.assertEqual(eligible_radiod_cores(five, {8, 9}, need=3),
                         [{8, 9}, {6, 7}, {4, 5}])

    def test_growth_stops_at_the_boot_core(self):
        self.assertEqual(eligible_radiod_cores([{0, 1}, {2, 3}], {2, 3}, need=3), [{2, 3}])


# sigma: Intel i5-1340P.  Four performance cores with two threads each
# (CPUs 0-7), eight single-thread efficiency cores (8-15).
_HYBRID_CORES = [{0, 1}, {2, 3}, {4, 5}, {6, 7},
                 {8}, {9}, {10}, {11}, {12}, {13}, {14}, {15}]
_HYBRID_P = set(range(8))


class HybridCpuPlacementTests(unittest.TestCase):
    """⛔ sigma, 2026-11-04: the top-core rule put radiod on efficiency core 15
    alone.  It lost a full second of samples every second with no USB error
    and quit after 5 s, 64 times over.  radiod belongs on a performance core."""

    def test_efficiency_cores_are_never_eligible_on_a_hybrid_part(self):
        out = eligible_radiod_cores(_HYBRID_CORES, set(),
                                    performance_cpus=_HYBRID_P)
        self.assertEqual(out, [{2, 3}, {4, 5}, {6, 7}])

    def test_a_performance_set_matching_no_core_offers_nothing(self):
        # No core lies wholly inside {1, 3}, so no performance core exists.
        # The answer is nothing, never the efficiency cores: the shortfall
        # then reports the full unit count and bring-up stops.
        self.assertEqual(
            eligible_radiod_cores(_HYBRID_CORES, set(), performance_cpus={1, 3}),
            [])
        self.assertEqual(
            radiod_core_shortfall(['radiod@x.service'], cores=_HYBRID_CORES,
                                  isolated_cpus=set(), performance_cpus={1, 3}),
            1)

    def test_radiod_lands_on_the_top_performance_core(self):
        got = assign_radiod_cores(['radiod@sigma.service'], {},
                                  cores=_HYBRID_CORES, isolated_cpus=set(),
                                  performance_cpus=_HYBRID_P)
        self.assertEqual(got, {'radiod@sigma.service': {6, 7}})

    def test_a_stale_isolcpus_on_an_efficiency_core_does_not_pull_radiod_there(self):
        # bring-up had staged isolcpus=15 before this fix; after a reboot the
        # isolated set would name only an E-core.  The performance filter
        # runs first, so isolation admits no core and the rule degrades to
        # "any performance core but the boot core".
        got = assign_radiod_cores(['radiod@sigma.service'], {},
                                  cores=_HYBRID_CORES, isolated_cpus={15},
                                  performance_cpus=_HYBRID_P)
        self.assertEqual(got, {'radiod@sigma.service': {6, 7}})

    def test_no_hybrid_split_changes_nothing(self):
        self.assertEqual(
            eligible_radiod_cores(_EIGHT_CORES, set(), performance_cpus=set()),
            eligible_radiod_cores(_EIGHT_CORES, set()))

    def test_shortfall_counts_only_performance_cores(self):
        units = [f'radiod@r{i}.service' for i in range(4)]
        self.assertEqual(radiod_core_shortfall(
            units, cores=_HYBRID_CORES, isolated_cpus=set(),
            performance_cpus=_HYBRID_P), 1)

    def test_the_kernel_core_type_files_are_read(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(get_performance_cpus(str(root)), set())
            (root / 'cpu_core').mkdir()
            (root / 'cpu_core' / 'cpus').write_text('0-7\n')
            # Only cpu_atom beside cpu_core marks a hybrid split.
            self.assertEqual(get_performance_cpus(str(root)), set())
            (root / 'cpu_atom').mkdir()
            (root / 'cpu_atom' / 'cpus').write_text('8-15\n')
            self.assertEqual(get_performance_cpus(str(root)), set(range(8)))

    def test_no_growth_when_isolation_already_suffices(self):
        self.assertEqual(eligible_radiod_cores(_EIGHT_CORES, set(range(8)), need=2),
                         [{2, 3}, {4, 5}, {6, 7}])


class AssignRadiodCoresTests(unittest.TestCase):
    """The single placement rule shared by compute_affinity_plan and the
    bin/smd drop-in writer, so the two can't drift apart again."""

    def test_default_avoids_boot_core_and_takes_highest(self):
        out = assign_radiod_cores(['radiod@rx.service'], cores=_EIGHT_CORES,
                                  isolated_cpus=set())
        self.assertEqual(out, {'radiod@rx.service': {14, 15}})

    def test_override_gives_every_instance_the_pool(self):
        out = assign_radiod_cores(['radiod@a.service', 'radiod@b.service'],
                                  {'radiod_cpus': '0-1'},
                                  cores=_EIGHT_CORES, isolated_cpus=set())
        self.assertEqual(out['radiod@a.service'], {0, 1})
        self.assertEqual(out['radiod@b.service'], {0, 1})

    def test_respects_kernel_isolation(self):
        out = assign_radiod_cores(['radiod@rx.service'], cores=_EIGHT_CORES,
                                  isolated_cpus=set(range(8)))
        self.assertEqual(out, {'radiod@rx.service': {6, 7}})

    def test_two_instances_take_top_cores_ascending(self):
        out = assign_radiod_cores(['radiod@a.service', 'radiod@b.service'],
                                  cores=_EIGHT_CORES, isolated_cpus=set())
        self.assertEqual(out['radiod@a.service'], {12, 13})
        self.assertEqual(out['radiod@b.service'], {14, 15})

    def test_more_instances_than_cores_share_the_last(self):
        out = assign_radiod_cores(['a', 'b', 'c'], cores=[{0, 1}, {2, 3}],
                                  isolated_cpus=set())
        self.assertEqual(out['a'], {2, 3})
        self.assertEqual(out['b'], {2, 3})
        self.assertEqual(out['c'], {2, 3})

    def test_no_units_is_empty(self):
        self.assertEqual(
            assign_radiod_cores([], cores=_EIGHT_CORES, isolated_cpus=set()), {})

    FIVE = [{0, 1}, {2, 3}, {4, 5}, {6, 7}, {8, 9}]

    def test_current_pins_are_kept_when_still_eligible(self):
        """AI6VN-PM 2026-10-31: after the reboot isolated both pairs; the
        ascending rule swapped omni and se and apply restarted both."""
        out = assign_radiod_cores(['radiod@omni.service', 'radiod@se.service'],
                                  cores=self.FIVE, isolated_cpus={6, 7, 8, 9},
                                  current={'radiod@omni.service': {8, 9},
                                           'radiod@se.service': {6, 7}})
        self.assertEqual(out, {'radiod@omni.service': {8, 9}, 'radiod@se.service': {6, 7}})

    def test_new_unit_takes_the_core_the_kept_one_left(self):
        out = assign_radiod_cores(['radiod@omni.service', 'radiod@se.service'],
                                  cores=self.FIVE, isolated_cpus={8, 9},
                                  current={'radiod@omni.service': {8, 9}})
        self.assertEqual(out, {'radiod@omni.service': {8, 9}, 'radiod@se.service': {6, 7}})

    def test_current_pin_outside_the_chosen_cores_is_replaced(self):
        out = assign_radiod_cores(['radiod@a.service'], cores=self.FIVE,
                                  isolated_cpus={8, 9},
                                  current={'radiod@a.service': {0, 1}})
        self.assertEqual(out, {'radiod@a.service': {8, 9}})


class RadiodDefaultPlacementTests(unittest.TestCase):
    """compute_affinity_plan's default placement (no topology override)."""

    def _plan(self, ca=None, instances=('radiod@rx.service',),
              isolated=(), cores=None):
        cores = cores or _EIGHT_CORES
        with mock.patch('sigmond.cpu.get_physical_cores', return_value=cores), \
             mock.patch('sigmond.cpu.get_radiod_instances',
                        return_value=list(instances)):
            return compute_affinity_plan(ca, l3_islands=UNIFIED_L3,
                                         logical_cpus=16,
                                         isolated_cpus=set(isolated))

    def test_default_avoids_the_boot_cpu(self):
        plan = self._plan()
        self.assertNotIn(0, plan.radiod['radiod@rx.service'])

    def test_default_is_the_highest_core(self):
        plan = self._plan()
        self.assertEqual(plan.radiod['radiod@rx.service'], {14, 15})

    def test_kernel_isolation_confines_the_choice(self):
        # bee-style bare metal: isolcpus=0-7 must keep radiod inside 0-7.
        plan = self._plan(isolated=range(8))
        self.assertEqual(plan.radiod['radiod@rx.service'], {6, 7})

    def test_two_instances_take_the_top_cores(self):
        plan = self._plan(instances=('radiod@a.service', 'radiod@b.service'))
        self.assertEqual(plan.radiod['radiod@a.service'], {12, 13})
        self.assertEqual(plan.radiod['radiod@b.service'], {14, 15})

    def test_explicit_override_still_wins_even_on_the_boot_core(self):
        plan = self._plan(ca={'radiod_cpus': '0-1'})
        self.assertEqual(plan.radiod['radiod@rx.service'], {0, 1})


class HostLayoutAvoidsBootCoreTests(unittest.TestCase):
    """compute_host_cpu_layout must hand radiod the HIGHEST VM pair, not the
    lowest — vm_pairs[0] always contains the host's boot CPU."""

    def test_radiod_gets_the_highest_vm_pair(self):
        lay = compute_host_cpu_layout(_seq_pairs(16), local_radiod_count=1)
        self.assertEqual(lay['radiod_cpus'], [12, 13])
        self.assertEqual(lay['worker_cpus'], list(range(12)))
        # vCPU map and reserved host pair are unchanged.
        self.assertEqual(lay['vcpu_to_pcpu'], list(range(14)))
        self.assertEqual(lay['vm_cores'], 7)

    def test_split_host_radiod_is_still_a_real_sibling_pair(self):
        lay = compute_host_cpu_layout(_split_pairs(16), local_radiod_count=1)
        self.assertEqual(lay['radiod_cpus'], [6, 14])
        self.assertEqual(lay['vcpu_to_pcpu'][-2:], [6, 14])

    def test_two_radiods_take_the_top_pairs(self):
        lay = compute_host_cpu_layout(_seq_pairs(16), local_radiod_count=2)
        self.assertEqual(lay['radiod_pairs'], [[10, 11], [12, 13]])
        self.assertEqual(lay['worker_cpus'], list(range(10)))

    def test_shell_vars_render_the_new_default(self):
        out = layout_shell_vars(
            compute_host_cpu_layout(_seq_pairs(16), local_radiod_count=1))
        self.assertIn('RADIOD_CPUS="12 13"', out)
        self.assertIn('WORKER_CPUS="0 1 2 3 4 5 6 7 8 9 10 11"', out)


if __name__ == '__main__':
    unittest.main()


class ClockPolicyTests(unittest.TestCase):
    """fft-pair clock mode (wsprdaemon FREQ_FAST_MODE, ported 2026-09-07):
    only the sibling pair holding each instance's fft thread runs fast."""

    CORES = [{0, 1}, {2, 3}, {4, 5}, {6, 7}]      # sequential SMT pairs

    def test_default_mode_makes_every_radiod_cpu_fast(self):
        from sigmond.cpu import plan_clock_policy
        p = plan_clock_policy({'radiod@a.service': {4, 5, 6, 7}}, self.CORES, 'radiod')
        self.assertEqual(p.mode, 'radiod')
        self.assertEqual(set(p.fast_cpus), {4, 5, 6, 7})
        self.assertEqual(set(p.capped_radiod_cpus), set())

    def test_fft_pair_fast_is_the_pair_holding_the_lowest_cpu(self):
        """The pinner parks fft on the LOWEST cpu of the set; its SMT sibling
        shares the clock, so the pair is the unit of 'fast'."""
        from sigmond.cpu import plan_clock_policy
        p = plan_clock_policy({'radiod@a.service': {4, 5, 6, 7}}, self.CORES, 'fft-pair')
        self.assertEqual(p.mode, 'fft-pair')
        self.assertEqual(set(p.fast_cpus), {4, 5})
        self.assertEqual(set(p.capped_radiod_cpus), {6, 7})
        self.assertEqual(p.fft_cpus, {'radiod@a.service': 4})
        self.assertEqual(p.label(), 'fft pair(s)')

    def test_fft_pair_with_two_instances(self):
        from sigmond.cpu import plan_clock_policy
        p = plan_clock_policy({'radiod@a.service': {2, 3, 4, 5},
                               'ka9q-radio@04b4-00f1-X.service': {6, 7}},
                              self.CORES, 'fft-pair')
        self.assertEqual(set(p.fast_cpus), {2, 3, 6, 7})
        self.assertEqual(set(p.capped_radiod_cpus), {4, 5})

    def test_fft_pair_on_a_one_pair_instance_caps_nothing(self):
        """The appliance layout: radiod owns exactly one pair — nothing to cap."""
        from sigmond.cpu import plan_clock_policy
        p = plan_clock_policy({'radiod@a.service': {8, 9}}, self.CORES + [{8, 9}], 'fft-pair')
        self.assertEqual(set(p.fast_cpus), {8, 9})
        self.assertEqual(set(p.capped_radiod_cpus), set())

    def test_no_smt_topology_makes_a_single_cpu_fast(self):
        from sigmond.cpu import plan_clock_policy
        p = plan_clock_policy({'radiod@a.service': {2, 3}}, [{0}, {1}, {2}, {3}], 'fft-pair')
        self.assertEqual(set(p.fast_cpus), {2})
        self.assertEqual(set(p.capped_radiod_cpus), {3})

    def test_unknown_mode_and_no_units_fall_back(self):
        from sigmond.cpu import plan_clock_policy
        self.assertEqual(plan_clock_policy({'u': {0, 1}}, self.CORES, 'bogus').mode, 'radiod')
        self.assertEqual(set(plan_clock_policy({}, self.CORES, 'fft-pair').fast_cpus), set())

    def test_sibling_set_unknown_cpu_is_itself(self):
        from sigmond.cpu import sibling_set
        self.assertEqual(sibling_set(9, self.CORES), {9})
        self.assertEqual(sibling_set(3, self.CORES), {2, 3})


class RadiodCoreShortfallTests(unittest.TestCase):
    def test_shortfall_zero_when_cores_suffice(self):
        self.assertEqual(radiod_core_shortfall(
            ["a", "b"], cores=[{0, 1}, {2, 3}, {4, 5}], isolated_cpus=set()), 0)

    def test_shortfall_counts_instances_beyond_eligible_cores(self):
        # core {0,1} is the boot core, so only {2,3} is eligible
        self.assertEqual(radiod_core_shortfall(
            ["a", "b", "c"], cores=[{0, 1}, {2, 3}], isolated_cpus=set()), 2)

    def test_shortfall_zero_with_override_mask(self):
        self.assertEqual(radiod_core_shortfall(
            ["a", "b", "c"], cores=[{0, 1}, {2, 3}], isolated_cpus=set(),
            topology_cpu_affinity={"radiod_cpus": "2-3"}), 0)

    def test_shortfall_zero_for_no_units(self):
        self.assertEqual(radiod_core_shortfall([], cores=[{0, 1}],
                                               isolated_cpus=set()), 0)

    CORES4 = [{0, 1}, {2, 3}, {4, 5}, {6, 7}]

    def test_second_instance_grows_past_isolcpus_instead_of_sharing(self):
        # isolcpus admits only {2,3}; the second unit takes the highest free
        # off-boot core and the first stays where it is (AI6VN-PM 2026-10-31).
        self.assertEqual(radiod_core_shortfall(
            ["a", "b"], cores=self.CORES4, isolated_cpus={2, 3}), 0)
        from sigmond.cpu import assign_radiod_cores
        placed = assign_radiod_cores(["a", "b"], cores=self.CORES4,
                                     isolated_cpus={2, 3})
        self.assertEqual(placed, {"a": {2, 3}, "b": {6, 7}})

    def test_shortfall_when_isolcpus_and_the_rest_of_the_host_run_out(self):
        self.assertEqual(radiod_core_shortfall(
            ["a", "b", "c"], cores=[{0, 1}, {2, 3}], isolated_cpus={2, 3}), 2)

    def test_shortfall_reads_host_isolcpus_even_when_cores_given(self):
        with mock.patch("sigmond.cpu.get_isolated_cpus",
                        return_value={2, 3}) as iso:
            self.assertEqual(radiod_core_shortfall(
                ["a", "b", "c", "d"], cores=self.CORES4), 1)
        iso.assert_called_once()


class RadiodDropInRefusalTests(unittest.TestCase):
    def _load_smd(self):
        import importlib.util
        spec = importlib.util.spec_from_loader("smd_mod_cpu", loader=None)
        smd = importlib.util.module_from_spec(spec)
        smd.__dict__["__file__"] = "bin/smd"
        src = Path(__file__).resolve().parent.parent / "bin" / "smd"
        with mock.patch.dict(os.environ, {"SIGMOND_NO_VENV_REEXEC": "1"}):
            exec(compile(src.read_text(), str(src), "exec"), smd.__dict__)
        return smd

    @staticmethod
    def _units():
        return [mock.Mock(unit=f"radiod@r{i}.service", instance=f"r{i}")
                for i in range(3)]

    def test_three_units_two_cores_raises_without_writing(self):
        smd = self._load_smd()
        with mock.patch("sigmond.cpu.get_physical_cores",
                        return_value=[{0, 1}, {2, 3}]), \
             mock.patch("sigmond.cpu.get_isolated_cpus", return_value=set()), \
             mock.patch.object(smd, "_err"), \
             mock.patch.object(smd, "_run") as run, \
             mock.patch.object(smd, "_write_affinity_drop_in") as wr:
            with self.assertRaises(smd.RadiodCoreShortfall) as cm:
                smd._ensure_radiod_affinity_drop_ins(self._units())
        self.assertIn("3 radiod instance(s) but only 1 eligible core(s)", str(cm.exception))
        self.assertIn("--allow-shared-radiod-cores", str(cm.exception))
        self.assertIn("[cpu_affinity] allow_shared_radiod_cores = true in "
                      "/etc/sigmond/topology.toml", str(cm.exception))
        run.assert_not_called()
        wr.assert_not_called()

    def test_isolcpus_shortfall_raises_and_host_isolated_read_once(self):
        # isolcpus admits {2,3} and the only other core is the boot core, so
        # the second unit has nowhere of its own to go.
        smd = self._load_smd()
        units = self._units()[:2]
        with mock.patch("sigmond.cpu.get_physical_cores",
                        return_value=[{0, 1}, {2, 3}]), \
             mock.patch("sigmond.cpu.get_isolated_cpus",
                        return_value={2, 3}) as iso, \
             mock.patch.object(smd, "_err"), \
             mock.patch.object(smd, "_run"), \
             mock.patch.object(smd, "_write_affinity_drop_in") as wr:
            with self.assertRaises(smd.RadiodCoreShortfall):
                smd._ensure_radiod_affinity_drop_ins(units)
        self.assertEqual(iso.call_count, 1)
        wr.assert_not_called()

    def test_second_instance_gets_a_core_outside_isolcpus(self):
        """AI6VN-PM 2026-10-31: isolcpus=8-9 served one radiod; the second
        card must get the next free pair, not a refusal and not a shared pair."""
        smd = self._load_smd()
        units = self._units()[:2]
        with mock.patch("sigmond.cpu.get_physical_cores",
                        return_value=[{0, 1}, {2, 3}, {4, 5}, {6, 7}, {8, 9}]), \
             mock.patch("sigmond.cpu.get_isolated_cpus", return_value={8, 9}), \
             mock.patch.object(smd, "_err"), \
             mock.patch.object(smd, "_ok"), \
             mock.patch.object(smd, "_run"), \
             mock.patch.object(smd, "_write_affinity_drop_in",
                               return_value="unchanged") as wr:
            smd._ensure_radiod_affinity_drop_ins(units)
        placed = {c.args[0]: c.args[1] for c in wr.call_args_list}
        self.assertEqual(sorted(placed.values(), key=min), [{6, 7}, {8, 9}])

    def test_existing_drop_ins_keep_their_cores_after_isolation_widens(self):
        """Post-reboot on AI6VN-PM: omni pinned 8,9 and se 6,7 by drop-in;
        isolcpus now 6-9.  Nothing may move."""
        import tempfile
        smd = self._load_smd()
        units = [mock.Mock(unit="radiod@omni.service", instance="omni"),
                 mock.Mock(unit="radiod@se.service", instance="se")]
        sysd = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, sysd, True)
        for u, cpus in (("radiod@omni.service", "8 9"), ("radiod@se.service", "6 7")):
            d = sysd / f"{u}.d"; d.mkdir()
            (d / smd._SMD_AFFINITY_DROP_IN).write_text(f"[Service]\nCPUAffinity=\nCPUAffinity={cpus}\n")
        pins = smd._current_radiod_pins([u.unit for u in units], sys_dir=sysd)
        self.assertEqual(pins, {"radiod@omni.service": {8, 9}, "radiod@se.service": {6, 7}})
        with mock.patch("sigmond.cpu.get_physical_cores",
                        return_value=[{0, 1}, {2, 3}, {4, 5}, {6, 7}, {8, 9}]), \
             mock.patch("sigmond.cpu.get_isolated_cpus", return_value={6, 7, 8, 9}), \
             mock.patch.object(smd, "_current_radiod_pins", return_value=pins), \
             mock.patch.object(smd, "_err"), mock.patch.object(smd, "_ok"), \
             mock.patch.object(smd, "_run"), \
             mock.patch.object(smd, "_write_affinity_drop_in",
                               return_value="unchanged") as wr:
            smd._ensure_radiod_affinity_drop_ins(units)
        placed = {c.args[0]: c.args[1] for c in wr.call_args_list}
        self.assertEqual(placed, {"radiod@omni.service": {8, 9}, "radiod@se.service": {6, 7}})

    def test_topology_allow_shared_proceeds_to_write(self):
        smd = self._load_smd()
        with mock.patch("sigmond.cpu.get_physical_cores",
                        return_value=[{0, 1}, {2, 3}]), \
             mock.patch("sigmond.cpu.get_isolated_cpus", return_value=set()), \
             mock.patch.object(smd, "_err"), \
             mock.patch.object(smd, "_ok"), \
             mock.patch.object(smd, "_run"), \
             mock.patch.object(smd, "_write_affinity_drop_in",
                               return_value="unchanged") as wr:
            smd._ensure_radiod_affinity_drop_ins(
                self._units(), {"allow_shared_radiod_cores": True})
        self.assertEqual(wr.call_count, 3)

    def test_topology_toml_allow_shared_reaches_the_writer(self):
        import tempfile
        smd = self._load_smd()
        with tempfile.TemporaryDirectory() as td:
            topo = Path(td) / "topology.toml"
            topo.write_text("[cpu_affinity]\nallow_shared_radiod_cores = true\n")
            ca = smd._load_topology(topo)["cpu_affinity"]
        self.assertIs(ca.get("allow_shared_radiod_cores"), True)
        with mock.patch("sigmond.cpu.get_physical_cores",
                        return_value=[{0, 1}, {2, 3}]), \
             mock.patch("sigmond.cpu.get_isolated_cpus", return_value=set()), \
             mock.patch.object(smd, "_err"), \
             mock.patch.object(smd, "_ok"), \
             mock.patch.object(smd, "_run"), \
             mock.patch.object(smd, "_write_affinity_drop_in",
                               return_value="unchanged") as wr:
            smd._ensure_radiod_affinity_drop_ins(self._units(), ca)
        self.assertEqual(wr.call_count, 3)

    def test_allow_shared_proceeds_to_write(self):
        smd = self._load_smd()
        with mock.patch("sigmond.cpu.get_physical_cores",
                        return_value=[{0, 1}, {2, 3}]), \
             mock.patch("sigmond.cpu.get_isolated_cpus", return_value=set()), \
             mock.patch.object(smd, "_err"), \
             mock.patch.object(smd, "_ok"), \
             mock.patch.object(smd, "_run"), \
             mock.patch.object(smd, "_write_affinity_drop_in",
                               return_value="unchanged") as wr:
            smd._ensure_radiod_affinity_drop_ins(self._units(), allow_shared=True)
        self.assertEqual(wr.call_count, 3)


class GuestIsolationSmallVmTests(unittest.TestCase):
    """AI6VN-PM VM 101, 2026-11-01: 2 vCPUs got isolcpus=0-1, fencing every CPU."""

    _load_smd = RadiodDropInRefusalTests._load_smd

    def _run(self, ncpu, want, tmp):
        smd = self._load_smd()
        path = Path(tmp) / "iso.cfg"
        with mock.patch("sigmond.cpu.is_hypervisor_host", return_value=False), \
             mock.patch("sigmond.cpu.compute_affinity_plan"), \
             mock.patch("sigmond.cpu.recommended_isolcpus", return_value=want), \
             mock.patch("sigmond.cpu.GUEST_ISOLATION_PATH", path), \
             mock.patch("sigmond.provenance.is_appliance_install",
                        return_value=True), \
             mock.patch("os.cpu_count", return_value=ncpu), \
             mock.patch.object(smd, "_warn") as warn, \
             mock.patch.object(smd, "_info"), \
             mock.patch.object(smd.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr="")
            changed = smd._ensure_guest_cpu_isolation()
        return changed, path, warn

    def test_never_fences_every_cpu(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            changed, path, warn = self._run(2, {0, 1}, tmp)
            self.assertFalse(changed)
            self.assertFalse(path.exists())
            self.assertEqual(warn.call_count, 1)
            msg = warn.call_args[0][0]
            self.assertIn("every CPU", msg)
            self.assertIn("2 cores", msg)

    def test_partial_set_still_written(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            changed, path, _ = self._run(4, {2, 3}, tmp)
            self.assertTrue(changed)
            self.assertTrue(path.exists())


# ── reserve_host_pairs=0: a radiod-only host shares the VM's worker pair ─────
# Ryzen 5 5560U (and the Beelinks on it): 6 cores / 12 threads, split HT —
# cpu0's sibling is cpu6.
FIVE560U_PAIRS = [[i, i + 6] for i in range(6)]
SIX_PAIRS = FIVE560U_PAIRS


def test_layout_reserve_zero_three_radiods_on_six_pairs():
    lay = compute_host_cpu_layout(SIX_PAIRS, local_radiod_count=3,
                                  reserve_host_pairs=0)
    assert len(lay["radiod_pairs"]) == 3 and len(lay["worker_pairs"]) >= 1
    assert set(lay["isolcpus"]) >= set(lay["radiod_cpus"])
    # every host pair is the VM's; radiod takes the top three
    assert lay["vm_pairs"] == SIX_PAIRS
    assert lay["radiod_pairs"] == [[3, 9], [4, 10], [5, 11]]
    assert lay["worker_pairs"] == [[0, 6], [1, 7], [2, 8]]
    # the worker pairs stay with the host scheduler: only radiod is isolated
    assert lay["isolcpus"] == [3, 4, 5, 9, 10, 11]
    assert lay["vcpu_to_pcpu"] == [0, 6, 1, 7, 2, 8, 3, 9, 4, 10, 5, 11]
    assert lay["vm_cores"] == 6 and lay["vm_vcpu_count"] == 12


def test_layout_reserve_zero_shell_vars():
    out = layout_shell_vars(compute_host_cpu_layout(
        SIX_PAIRS, local_radiod_count=3, reserve_host_pairs=0))
    assert 'ISOLCPUS_RANGE="3-5,9-11"' in out
    assert 'WORKER_CPUS="0 6 1 7 2 8"' in out
    assert 'VCPU_TO_PCPU="0 6 1 7 2 8 3 9 4 10 5 11"' in out


def test_layout_reserve_zero_sequential_isolates_only_radiod():
    lay = compute_host_cpu_layout(_seq_pairs(12), local_radiod_count=1,
                                  reserve_host_pairs=0)
    assert lay["radiod_cpus"] == [10, 11]
    assert lay["isolcpus"] == [10, 11]
    assert lay["vcpu_to_pcpu"] == list(range(12))


def test_layout_reserve_zero_still_needs_a_worker_pair():
    # 3 pairs, 3 radiods, nothing reserved -> no worker pair -> refused
    import pytest
    with pytest.raises(ValueError):
        compute_host_cpu_layout(SIX_PAIRS[:3], local_radiod_count=3,
                                reserve_host_pairs=0)
    # 4 pairs is enough
    compute_host_cpu_layout(SIX_PAIRS[:4], local_radiod_count=3,
                            reserve_host_pairs=0)


def test_layout_rejects_negative_reserve():
    import pytest
    with pytest.raises(ValueError):
        compute_host_cpu_layout(SIX_PAIRS, local_radiod_count=1,
                                reserve_host_pairs=-1)


def test_layout_reserve_one_unchanged():   # today's values for the 5560U, verbatim
    lay = compute_host_cpu_layout(FIVE560U_PAIRS, local_radiod_count=1)
    assert lay == {
        'vm_pairs': [[0, 6], [1, 7], [2, 8], [3, 9], [4, 10]],
        'radiod_pairs': [[4, 10]],
        'worker_pairs': [[0, 6], [1, 7], [2, 8], [3, 9]],
        'radiod_cpus': [4, 10],
        'worker_cpus': [0, 6, 1, 7, 2, 8, 3, 9],
        'vcpu_to_pcpu': [0, 6, 1, 7, 2, 8, 3, 9, 4, 10],
        'isolcpus': [0, 1, 2, 3, 4, 6, 7, 8, 9, 10],
        'vm_cores': 5, 'vm_threads': 2, 'vm_vcpu_count': 10,
    }
    assert compute_host_cpu_layout(FIVE560U_PAIRS, local_radiod_count=1,
                                   reserve_host_pairs=1) == lay
    assert layout_shell_vars(lay) == "\n".join([
        'RADIOD_CPUS="4 10"',
        'WORKER_CPUS="0 6 1 7 2 8 3 9"',
        'VCPU_TO_PCPU="0 6 1 7 2 8 3 9 4 10"',
        'ISOLCPUS_RANGE="0-4,6-10"',
        'VM_CORES="5"',
        'VM_THREADS="2"',
        'VM_VCPU_COUNT="10"',
    ])
    two = compute_host_cpu_layout(FIVE560U_PAIRS, local_radiod_count=2)
    assert two['radiod_pairs'] == [[3, 9], [4, 10]]
    assert two['worker_cpus'] == [0, 6, 1, 7, 2, 8]
    assert two['isolcpus'] == [0, 1, 2, 3, 4, 6, 7, 8, 9, 10]


def test_authority_manager_is_placed_with_the_other_timestd_units():
    from sigmond.cpu import AFFINITY_UNITS
    assert AFFINITY_UNITS["timestd-authority-manager.service"] == "other"
