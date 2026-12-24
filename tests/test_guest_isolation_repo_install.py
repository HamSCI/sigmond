"""Kernel isolation on every install that runs a local radiod, unless the owner says no.

Rob, 2026-12-16: a bare-OS (repo) install gets the same boot-line isolation the
image writes; the tuning proven on KJ6MKI belongs to every station.  Before that,
a repo install only printed the isolcpus/nohz_full change and left GRUB alone
(spec 4.1, F16).  An owner who wants GRUB untouched sets
`[cpu_affinity] write_kernel_isolation = false`: smd then prints the change and
writes nothing.  An existing drop-in sigmond wrote (AC0G-B1) stays current,
never deleted (controller ruling, 2026-11-05).
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sigmond import provenance
from sigmond.cpu import render_guest_isolation

REPO = Path(__file__).resolve().parent.parent


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader("smd_under_test_isol", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_isol", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class _Harness(unittest.TestCase):
    def setUp(self):
        self.smd = _load_smd()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'sigmond-cpu-isolation.cfg'
        self.calls = []

    def run_ensure(self, appliance, topo=None, want=frozenset({6, 7})):
        def fake_run(cmd, *a, **kw):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, '', '')
        with mock.patch('sigmond.cpu.GUEST_ISOLATION_PATH', self.path), \
             mock.patch('sigmond.cpu.is_hypervisor_host', return_value=False), \
             mock.patch('sigmond.cpu.compute_affinity_plan', return_value=object()), \
             mock.patch('sigmond.cpu.recommended_isolcpus', return_value=set(want)), \
             mock.patch('sigmond.cpu.guest_isolation_reboot_pending', return_value=False), \
             mock.patch('sigmond.provenance.is_appliance_install', create=True,
                        return_value=appliance), \
             mock.patch('subprocess.run', side_effect=fake_run):
            return self.smd._ensure_guest_cpu_isolation(topo)

    def grub_runs(self):
        return [c for c in self.calls if c and c[0] in ('update-grub', 'grub-mkconfig')]


class RepoInstall(_Harness):

    def test_a_repo_install_writes_isolation_by_default(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            changed = self.run_ensure(appliance=False)
        self.assertTrue(changed)
        self.assertEqual(self.path.read_text(), render_guest_isolation({6, 7}))
        self.assertEqual(len(self.grub_runs()), 1)

    def test_a_repo_install_that_opts_out_prints_isolation_and_leaves_grub_alone(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            changed = self.run_ensure(appliance=False,
                                      topo={'write_kernel_isolation': False})
        out = buf.getvalue()
        self.assertFalse(changed)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.grub_runs(), [])
        self.assertIn('isolcpus=6-7', out)
        self.assertIn('nohz_full=6-7', out)
        self.assertIn('write_kernel_isolation', out)

    def test_the_topology_opt_in_writes_on_a_repo_install(self):
        changed = self.run_ensure(appliance=False,
                                  topo={'write_kernel_isolation': True})
        self.assertTrue(changed)
        self.assertEqual(self.path.read_text(), render_guest_isolation({6, 7}))
        self.assertEqual(len(self.grub_runs()), 1)

    def test_an_existing_drop_in_on_a_repo_install_is_kept_current(self):
        self.path.write_text(render_guest_isolation({15}))
        self.assertIn('isolcpus=15', self.path.read_text())
        changed = self.run_ensure(appliance=False,
                                  topo={'write_kernel_isolation': False})
        self.assertTrue(changed)
        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.read_text(), render_guest_isolation({6, 7}))
        self.assertEqual(len(self.grub_runs()), 1)


class FromToml(_Harness):
    """The opt-in must survive the real loader, not just a hand-built dict."""

    def _topo(self, body):
        from sigmond.topology import load_topology
        f = Path(self.tmp.name) / 'topology.toml'
        f.write_text(body)
        return load_topology(f).cpu_affinity

    def test_toml_opt_in_reaches_the_writer_on_a_repo_install(self):
        topo = self._topo('[cpu_affinity]\nwrite_kernel_isolation = true\n')
        self.assertTrue(self.run_ensure(appliance=False, topo=topo))
        self.assertEqual(self.path.read_text(), render_guest_isolation({6, 7}))

    def test_toml_without_the_key_defaults_to_true(self):
        topo = self._topo('[cpu_affinity]\nradiod_cpus = "6-7"\n')
        self.assertIs(topo['write_kernel_isolation'], True)
        self.assertTrue(self.run_ensure(appliance=False, topo=topo))
        self.assertEqual(self.path.read_text(), render_guest_isolation({6, 7}))

    def test_toml_opt_out_keeps_grub_untouched(self):
        topo = self._topo('[cpu_affinity]\nwrite_kernel_isolation = false\n')
        self.assertIs(topo['write_kernel_isolation'], False)
        self.assertFalse(self.run_ensure(appliance=False, topo=topo))
        self.assertFalse(self.path.exists())

    def test_a_non_boolean_value_is_not_an_opt_out(self):
        topo = self._topo('[cpu_affinity]\nwrite_kernel_isolation = "no"\n')
        self.assertIs(topo['write_kernel_isolation'], True)


class ImageInstall(_Harness):

    def test_an_image_install_still_writes_the_drop_in(self):
        changed = self.run_ensure(appliance=True)
        self.assertTrue(changed)
        self.assertEqual(self.path.read_text(), render_guest_isolation({6, 7}))
        self.assertEqual(len(self.grub_runs()), 1)


class ApplianceSignal(unittest.TestCase):

    def test_is_appliance_install_reads_the_image_version_file(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertFalse(provenance.is_appliance_install(root))
            d = Path(root) / 'etc' / 'sigmond-appliance'
            d.mkdir(parents=True)
            (d / 'version').write_text('v3.85\n')
            self.assertTrue(provenance.is_appliance_install(root))

    def test_the_golden_vm_marker_counts_from_the_first_boot(self):
        # Final review, 2026-11-05: sigmond-wisdom.service runs at the golden
        # VM's first boot, before sigmond-wizard.sh stamps version, so the
        # image's baked wisdom read as a repo install's.  provision-components.sh
        # writes this marker at build time.
        with tempfile.TemporaryDirectory() as root:
            d = Path(root) / 'etc' / 'sigmond-appliance'
            d.mkdir(parents=True)
            (d / 'golden-image').write_text('built 2026-11-05\n')
            self.assertTrue(provenance.is_appliance_install(root))


if __name__ == '__main__':
    unittest.main()


class AlignKeepsIsolationCurrent(_Harness):
    """`smd align` re-plans service CPUs through `admin diag cpu-affinity
    --apply --services` (_apply_service_affinity).  SIGMA, 2026-12-24: an
    `smd apply` while a phantom radiod counted wrote isolcpus=4-7; align
    retired the phantom and moved the clients onto 4-5, but left the grub
    drop-in, so the next reboot would isolate the clients' cores.  The
    services step now keeps a drop-in sigmond already wrote current; it
    never creates one."""

    def run_services(self, existing):
        if existing is not None:
            self.path.write_text(existing)
        calls = []

        def fake_ensure(ca):
            calls.append(ca)
            return True
        plan = mock.Mock(other_cpus={0, 1, 2, 3, 4, 5})
        with mock.patch('sigmond.cpu.GUEST_ISOLATION_PATH', self.path), \
             mock.patch.object(self.smd, '_service_cpu_set', return_value=('ok', plan)), \
             mock.patch.object(self.smd, '_ensure_other_affinity_drop_ins', return_value=False), \
             mock.patch.object(self.smd, '_ensure_guest_cpu_isolation', side_effect=fake_ensure):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                rc = self.smd._apply_service_affinity({'cpu_affinity': {'radiod_cpus': '6-7'}})
        return rc, calls

    def test_an_existing_drop_in_is_brought_current(self):
        rc, calls = self.run_services(render_guest_isolation({4, 5, 6, 7}))
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [{'radiod_cpus': '6-7'}])

    def test_no_drop_in_means_grub_stays_untouched(self):
        rc, calls = self.run_services(None)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [])
