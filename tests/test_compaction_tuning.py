"""radiod's memory must not be migrated (v3.99.1).

The kernel's compaction (kcompactd, and the passes kswapd starts after a
high-order allocation fails) migrates anonymous pages.  When it migrates the
buffer usbfs is copying a finished RX888 transfer into, radiod's reader thread
waits in migration_entry_wait and the FFT input stalls (KJ6MKI ~hourly,
AI6VN-1 too, 12-18).  radiod now mlocks itself; these host settings make the
lock hold (compact_unevictable_allowed=0) and cut the compaction the
huge-page-hungry clients cause.  12 h on four stations: zero stalls.
"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sigmond import compaction_tuning as ct


class Host:
    """A fake host: proc/sysfs files and config dirs under one temp root."""

    def __init__(self, root: Path, *, unevictable="1", proactiveness="20",
                 defrag="always defer defer+madvise [madvise] never",
                 enabled="[always] madvise never", swappiness="60", pve=False):
        self.root = root
        self.paths = ct.Paths(
            sysctl_conf=root / "etc/sysctl.d" / ct.SYSCTL_CONF_NAME,
            tmpfiles_conf=root / "etc/tmpfiles.d" / ct.TMPFILES_CONF_NAME,
            thp_defrag=root / "sys/kernel/mm/transparent_hugepage/defrag",
            thp_enabled=root / "sys/kernel/mm/transparent_hugepage/enabled",
            proc_vm=root / "proc/sys/vm",
            pve_marker=root / "etc/pve",
            proc=root / "proc",
        )
        self.paths.proc_vm.mkdir(parents=True)
        if unevictable is not None:
            (self.paths.proc_vm / "compact_unevictable_allowed").write_text(unevictable + "\n")
        if proactiveness is not None:
            (self.paths.proc_vm / "compaction_proactiveness").write_text(proactiveness + "\n")
        if swappiness is not None:
            (self.paths.proc_vm / "swappiness").write_text(swappiness + "\n")
        self.paths.thp_defrag.parent.mkdir(parents=True)
        if defrag is not None:
            self.paths.thp_defrag.write_text(defrag + "\n")
        if enabled is not None:
            self.paths.thp_enabled.write_text(enabled + "\n")
        if pve:
            self.paths.pve_marker.mkdir(parents=True)
        self.loaded = []

    def run(self, argv, sudo=False):
        """`sysctl --load=<file>`: apply the file's values to the fake /proc."""
        self.loaded.append(argv)
        for a in argv:
            if a.startswith("--load="):
                for line in Path(a.split("=", 1)[1]).read_text().splitlines():
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    key, val = (s.strip() for s in line.split("=", 1))
                    f = self.paths.proc_vm / key.split(".", 1)[1]
                    if f.exists():
                        f.write_text(val + "\n")
        return mock.Mock(returncode=0, stderr="")

    def live(self, name):
        return (self.paths.proc_vm / name).read_text().strip()

    def defrag(self):
        return self.paths.thp_defrag.read_text().strip()

    def enabled(self):
        return self.paths.thp_enabled.read_text().strip()


class CompactionTuningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def host(self, **kw):
        return Host(self.tmp, **kw)

    def test_defrag_mode_reads_the_bracketed_word(self):
        self.assertEqual(ct.defrag_mode("always defer defer+madvise [madvise] never"), "madvise")
        self.assertEqual(ct.defrag_mode("always defer [never]\n"), "never")
        self.assertEqual(ct.defrag_mode("never\n"), "never")
        self.assertIsNone(ct.defrag_mode("always defer never"))

    def test_stock_host_is_pending_and_a_dry_run_changes_nothing(self):
        h = self.host()
        r = ct.repair(apply=False, run=h.run, paths=h.paths)
        self.assertTrue(r.pending)
        self.assertFalse(r.changed)
        self.assertFalse(h.paths.sysctl_conf.exists())
        self.assertFalse(h.paths.tmpfiles_conf.exists())
        self.assertEqual(h.live("compact_unevictable_allowed"), "1")
        self.assertIn("madvise", h.defrag())
        self.assertEqual(h.loaded, [])

    def test_apply_writes_both_files_and_sets_the_live_values(self):
        h = self.host()
        r = ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertTrue(r.changed)
        self.assertEqual(r.errors, [])
        conf = h.paths.sysctl_conf.read_text()
        self.assertIn("vm.compact_unevictable_allowed = 0", conf)
        self.assertIn("vm.compaction_proactiveness = 0", conf)
        self.assertIn(f"w {h.paths.thp_defrag} - - - - never", h.paths.tmpfiles_conf.read_text())
        self.assertEqual(h.live("compact_unevictable_allowed"), "0")
        self.assertEqual(h.live("compaction_proactiveness"), "0")
        self.assertEqual(h.defrag(), "never")

    def test_second_apply_is_a_no_op(self):
        h = self.host()
        ct.repair(apply=True, run=h.run, paths=h.paths)
        h.loaded.clear()
        r = ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertFalse(r.pending)
        self.assertFalse(r.changed)
        self.assertEqual(h.loaded, [])

    def test_a_reboot_that_reset_the_live_values_reloads_them(self):
        h = self.host()
        ct.repair(apply=True, run=h.run, paths=h.paths)
        (h.paths.proc_vm / "compact_unevictable_allowed").write_text("1\n")
        h.paths.thp_defrag.write_text("always defer defer+madvise [madvise] never\n")
        r = ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertTrue(r.changed)
        self.assertEqual(h.live("compact_unevictable_allowed"), "0")
        self.assertEqual(h.defrag(), "never")

    def test_a_proxmox_host_is_skipped(self):
        # Guest RAM is locked on the PM host; only guests and bare metal need this.
        h = self.host(pve=True)
        r = ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertTrue(r.skipped)
        self.assertFalse(r.changed)
        self.assertFalse(h.paths.sysctl_conf.exists())
        self.assertEqual(h.live("compact_unevictable_allowed"), "1")

    def test_a_kernel_without_a_knob_is_not_an_error(self):
        h = self.host(proactiveness=None, defrag=None)
        r = ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertEqual(r.errors, [])
        self.assertEqual(h.live("compact_unevictable_allowed"), "0")
        self.assertFalse(ct.repair(apply=False, run=h.run, paths=h.paths).pending)

    def test_a_failed_load_is_an_error_not_a_crash(self):
        h = self.host()
        r = ct.repair(apply=True, run=lambda argv, sudo=False: mock.Mock(returncode=1, stderr="denied"),
                      paths=h.paths)
        self.assertTrue(any("denied" in e for e in r.errors))

    def test_findings_name_each_unset_value(self):
        h = self.host()
        kinds = {k for k, _ in ct.findings(paths=h.paths)}
        self.assertIn("compaction-unevictable", kinds)
        self.assertIn("thp-defrag", kinds)
        ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertEqual([k for k, _ in ct.findings(paths=h.paths)
                          if k != "radiod-unlocked"], [])

    def test_findings_flag_a_running_radiod_that_locked_nothing(self):
        h = self.host()
        ct.repair(apply=True, run=h.run, paths=h.paths)
        pid = h.paths.proc / "4242"
        pid.mkdir(parents=True)
        (pid / "comm").write_text("radiod\n")
        (pid / "status").write_text("Name:\tradiod\nVmLck:\t       0 kB\n")
        self.assertIn("radiod-unlocked", {k for k, _ in ct.findings(paths=h.paths)})
        (pid / "status").write_text("Name:\tradiod\nVmLck:\t 4300000 kB\n")
        self.assertNotIn("radiod-unlocked", {k for k, _ in ct.findings(paths=h.paths)})

    def test_findings_on_a_proxmox_host_are_empty(self):
        h = self.host(pve=True)
        self.assertEqual(ct.findings(paths=h.paths), [])

    # Rob, 12-22: every station carries the full memory tuning the test systems proved
    # (THP enabled=madvise, swappiness 10), not only compaction.
    def test_apply_sets_thp_enabled_madvise_and_swappiness_ten(self):
        h = self.host()
        r = ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertEqual(r.errors, [])
        self.assertIn("vm.swappiness = 10", h.paths.sysctl_conf.read_text())
        tmp = h.paths.tmpfiles_conf.read_text()
        self.assertIn(f"w {h.paths.thp_enabled} - - - - madvise", tmp)
        self.assertIn(f"w {h.paths.thp_defrag} - - - - never", tmp)
        self.assertEqual(h.live("swappiness"), "10")
        self.assertEqual(h.enabled(), "madvise")
        self.assertEqual(h.defrag(), "never")
        self.assertFalse(ct.repair(apply=False, run=h.run, paths=h.paths).pending)

    def test_a_reboot_that_reset_thp_enabled_sets_it_again(self):
        h = self.host()
        ct.repair(apply=True, run=h.run, paths=h.paths)
        h.paths.thp_enabled.write_text("[always] madvise never\n")
        r = ct.repair(apply=False, run=h.run, paths=h.paths)
        self.assertIn("THP enabled=madvise (live always)", r.pending)
        ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertEqual(h.enabled(), "madvise")

    def test_a_kernel_without_thp_enabled_or_swappiness_is_not_an_error(self):
        h = self.host(enabled=None, swappiness=None)
        r = ct.repair(apply=True, run=h.run, paths=h.paths)
        self.assertEqual(r.errors, [])
        self.assertFalse(ct.repair(apply=False, run=h.run, paths=h.paths).pending)

    def test_findings_name_thp_enabled_and_swappiness(self):
        h = self.host()
        kinds = {k for k, _ in ct.findings(paths=h.paths)}
        self.assertIn("thp-enabled", kinds)
        self.assertIn("swappiness", kinds)


if __name__ == "__main__":
    unittest.main()
