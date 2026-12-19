"""smd's compaction steps (v3.99.1): align reports and applies
sigmond.compaction_tuning, doctor lists its findings, and the radiod
memlock drop-in ships with the other radiod drop-ins."""
from __future__ import annotations

import importlib.util
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sigmond import compaction_tuning as ct
from tests.test_compaction_tuning import Host

REPO = Path(__file__).resolve().parent.parent


def _load_smd():
    spec = importlib.util.spec_from_loader("smd_mod_compaction", loader=None)
    smd = importlib.util.module_from_spec(spec)
    smd.__dict__["__file__"] = "bin/smd"
    src = REPO / "bin" / "smd"
    with mock.patch.dict(os.environ, {"SIGMOND_NO_VENV_REEXEC": "1"}):
        exec(compile(src.read_text(), str(src), "exec"), smd.__dict__)
    return smd


smd = _load_smd()


class AlignCompactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.h = Host(self.tmp)

    def test_dry_run_reports_due_and_changes_nothing(self):
        with mock.patch("builtins.print"):
            due = smd._align_compaction(False, run=self.h.run, paths=self.h.paths)
        self.assertTrue(due)
        self.assertFalse(self.h.paths.sysctl_conf.exists())

    def test_apply_returns_one_installed_step(self):
        steps = smd._align_compaction(True, run=self.h.run, paths=self.h.paths)
        self.assertEqual([s.outcome for s in steps], ["installed"])
        self.assertEqual(self.h.live("compact_unevictable_allowed"), "0")
        self.assertEqual(smd._align_compaction(True, run=self.h.run, paths=self.h.paths), [])

    def test_a_proxmox_host_yields_no_step(self):
        h = Host(self.tmp / "pve", pve=True)
        self.assertEqual(smd._align_compaction(True, run=h.run, paths=h.paths), [])

    def test_doctor_findings_are_sigmond_findings(self):
        kinds = {f.kind for f in smd._compaction_findings(paths=self.h.paths)}
        self.assertIn("compaction-unevictable", kinds)


class MemlockDropinTests(unittest.TestCase):
    def test_the_dropin_raises_memlock_and_is_installed(self):
        text = (REPO / "systemd" / "radiod-memlock.conf").read_text()
        self.assertIn("[Service]", text)
        self.assertIn("LimitMEMLOCK=infinity", text)
        self.assertIn(("radiod-memlock.conf", "radiod@.service.d/55-sigmond-memlock.conf"),
                      smd._RADIOD_DROPINS)
        self.assertIn("55-sigmond-memlock.conf", (REPO / "install.sh").read_text())


if __name__ == "__main__":
    unittest.main()
