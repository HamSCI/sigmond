"""Tests for the `smd doctor` glue in bin/smd that isn't already covered
by tests/test_doctor.py (which tests sigmond.doctor directly): the
ExecStart parsing in `_unit_exec_expected`, the `_manifest_usable`
branch wiring, and the widened venv-sibling probing
(`_editable_siblings` / `_sibling_probe` / `_venv_sibling_skew`) added
to close the "only ka9q-python is checked" gap.

Loads bin/smd directly via SourceFileLoader, following the pattern
established in tests/test_start_autoenable.py.
"""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import shutil
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from sigmond.doctor import MIN_COMPONENT_ROWS

REPO = Path(__file__).resolve().parent.parent


def _load_smd():
    # bin/smd re-execs into the production venv unless told not to; suppress
    # that so importing the script just defines its functions.
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader(
        "smd_under_test_doctor_glue", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_doctor_glue", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


smd = _load_smd()


def _fake_run(stdout_by_unit: dict):
    """Stand-in for `_run`/`smd._run`: returns an object with `.stdout`
    keyed off the unit name (the last element of the command list), so
    tests never touch a real systemd."""
    def run(cmd, **kwargs):
        return types.SimpleNamespace(stdout=stdout_by_unit.get(cmd[-1], ''))
    return run


class UnitExecExpectedTests(unittest.TestCase):
    """`_unit_exec_expected`'s ExecStart= parsing, in isolation from
    systemd via the injected `run` callable."""

    def setUp(self):
        self.tdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tdir, True)

    def _unit_file(self, name: str, text: str) -> Path:
        p = self.tdir / name
        p.write_text(text)
        return p

    def test_plain_exec_start(self):
        f = self._unit_file('a.service', 'ExecStart=/usr/local/sbin/radiod\n')
        run = _fake_run({'a.service': str(f)})
        self.assertEqual(
            smd._unit_exec_expected('a.service', run=run),
            '/usr/local/sbin/radiod')

    def test_exec_start_with_arguments(self):
        f = self._unit_file(
            'b.service',
            'ExecStart=/usr/local/sbin/radiod --config /etc/radiod.conf --foo\n')
        run = _fake_run({'b.service': str(f)})
        self.assertEqual(
            smd._unit_exec_expected('b.service', run=run),
            '/usr/local/sbin/radiod')

    def test_prefix_modifier_dash(self):
        f = self._unit_file('c.service', 'ExecStart=-/usr/bin/foo\n')
        run = _fake_run({'c.service': str(f)})
        self.assertEqual(smd._unit_exec_expected('c.service', run=run), '/usr/bin/foo')

    def test_prefix_modifier_at(self):
        f = self._unit_file('d.service', 'ExecStart=@/usr/bin/foo\n')
        run = _fake_run({'d.service': str(f)})
        self.assertEqual(smd._unit_exec_expected('d.service', run=run), '/usr/bin/foo')

    def test_prefix_modifier_plus(self):
        f = self._unit_file('e.service', 'ExecStart=+/usr/bin/foo\n')
        run = _fake_run({'e.service': str(f)})
        self.assertEqual(smd._unit_exec_expected('e.service', run=run), '/usr/bin/foo')

    def test_prefix_modifier_bang(self):
        f = self._unit_file('f.service', 'ExecStart=!/usr/bin/foo\n')
        run = _fake_run({'f.service': str(f)})
        self.assertEqual(smd._unit_exec_expected('f.service', run=run), '/usr/bin/foo')

    def test_no_exec_start_line_at_all(self):
        f = self._unit_file('g.service', '[Unit]\nDescription=x\n[Service]\nType=notify\n')
        run = _fake_run({'g.service': str(f)})
        self.assertIsNone(smd._unit_exec_expected('g.service', run=run))

    def test_multiple_exec_start_lines_last_one_wins(self):
        # Documented as incidental (a side effect of overwriting on every
        # match), not deliberately chosen multi-command semantics — see
        # the comment above the parsing loop. Still must behave
        # predictably: last line wins.
        f = self._unit_file(
            'h.service', 'ExecStart=/bin/first\nExecStart=/bin/second\n')
        run = _fake_run({'h.service': str(f)})
        self.assertEqual(smd._unit_exec_expected('h.service', run=run), '/bin/second')

    def test_unreadable_unit_file(self):
        # FragmentPath pointing at a directory makes Path.read_text()
        # raise IsADirectoryError (an OSError subclass) unconditionally
        # — reliable regardless of the test runner's uid/permissions.
        run = _fake_run({'i.service': str(self.tdir)})
        self.assertIsNone(smd._unit_exec_expected('i.service', run=run))

    def test_empty_fragment_path(self):
        # systemctl returning nothing for FragmentPath (unit unknown to
        # systemd, or the query itself came back empty).
        run = _fake_run({})
        self.assertIsNone(smd._unit_exec_expected('missing.service', run=run))


class ManifestUsableTests(unittest.TestCase):
    """`_manifest_usable` — the extracted branch condition cmd_doctor
    uses to decide "unassessed" vs. "run manifest_drift()"."""

    def test_none_text_is_not_usable(self):
        self.assertFalse(smd._manifest_usable(None))

    def test_missing_header_is_not_usable(self):
        self.assertFalse(smd._manifest_usable('not a manifest at all\n'))

    def test_below_row_floor_is_not_usable(self):
        text = 'components (live):\n' + ''.join(
            f'    comp{i} abc{i:04d}\n' for i in range(MIN_COMPONENT_ROWS - 1))
        self.assertFalse(smd._manifest_usable(text))

    def test_at_row_floor_is_usable(self):
        text = 'components (live):\n' + ''.join(
            f'    comp{i} abc{i:04d}\n' for i in range(MIN_COMPONENT_ROWS))
        self.assertTrue(smd._manifest_usable(text))


class ManifestUsableWiringTests(unittest.TestCase):
    """The manifest_usable branch as actually wired into cmd_doctor:
    an unusable manifest must produce a distinct 'unassessed' finding
    (and a non-zero exit), a usable one must not."""

    def setUp(self):
        self.tdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tdir, True)
        self.base = self.tdir / 'base'
        self.base.mkdir()
        self._orig_manifest_path = smd.MANIFEST_PATH
        self._orig_topology_path = smd.TOPOLOGY_PATH
        # Point at a nonexistent topology file so _load_topology takes
        # its "no topology file" default path deterministically, rather
        # than picking up whatever the host running the tests has.
        smd.TOPOLOGY_PATH = self.tdir / 'no-such-topology.toml'
        # Drop-in families would ask the host's `systemctl cat`;
        # tests/conftest.py fails that loudly.
        for _fam in ('_qga_dropin_findings', '_radiod_dropins_findings',
                     '_hfdl_priority_findings'):
            _p = mock.patch.object(smd, _fam, return_value=[])
            _p.start()
            self.addCleanup(_p.stop)

    def tearDown(self):
        smd.MANIFEST_PATH = self._orig_manifest_path
        smd.TOPOLOGY_PATH = self._orig_topology_path

    def _run_doctor(self):
        args = types.SimpleNamespace(base=str(self.base), fix=False)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = smd.cmd_doctor(args)
        return rc, buf.getvalue()

    def test_missing_manifest_reports_unassessed(self):
        smd.MANIFEST_PATH = self.tdir / 'no-such-manifest.txt'
        rc, out = self._run_doctor()
        self.assertEqual(rc, 1)
        self.assertIn('unassessed', out)
        self.assertIn('NOT the same as', out)

    def test_usable_manifest_does_not_report_unassessed(self):
        manifest = self.tdir / 'manifest.txt'
        manifest.write_text('components (live):\n' + ''.join(
            f'    comp{i} abc{i:04d}\n' for i in range(MIN_COMPONENT_ROWS)))
        smd.MANIFEST_PATH = manifest
        rc, out = self._run_doctor()
        self.assertNotIn('unassessed', out)


class EditableSiblingsTests(unittest.TestCase):
    """`_editable_siblings` reads the declared [tool.uv.sources] editable
    path dependencies from a component's OWN pyproject.toml."""

    def setUp(self):
        self.tdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tdir, True)

    def test_reads_declared_editable_path_sources(self):
        comp = self.tdir / 'wspr-recorder'
        comp.mkdir()
        (self.tdir / 'ka9q-python').mkdir()
        (self.tdir / 'hs-uploader').mkdir()
        (comp / 'pyproject.toml').write_text(
            '[tool.uv.sources]\n'
            'ka9q-python = { path = "../ka9q-python", editable = true }\n'
            'hs-uploader = { path = "../hs-uploader", editable = true }\n')
        siblings = smd._editable_siblings(comp)
        self.assertEqual(set(siblings), {'ka9q-python', 'hs-uploader'})
        self.assertEqual(siblings['ka9q-python'], self.tdir / 'ka9q-python')

    def test_ignores_non_editable_and_pathless_sources(self):
        comp = self.tdir / 'consumer'
        comp.mkdir()
        (comp / 'pyproject.toml').write_text(
            '[tool.uv.sources]\n'
            'wheel-only = { index = "https://example" }\n'
            'not-editable = { path = "../not-editable", editable = false }\n')
        self.assertEqual(smd._editable_siblings(comp), {})

    def test_missing_pyproject_returns_empty(self):
        comp = self.tdir / 'no-pyproject'
        comp.mkdir()
        self.assertEqual(smd._editable_siblings(comp), {})

    def test_malformed_toml_returns_empty(self):
        comp = self.tdir / 'broken'
        comp.mkdir()
        (comp / 'pyproject.toml').write_text('this is not [ valid toml\n')
        self.assertEqual(smd._editable_siblings(comp), {})


class _FakeCompletedProcess:
    def __init__(self, returncode, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeSubprocessModule:
    """Stand-in for the `subprocess` module as seen by `_sibling_probe`'s
    closure: `responses` maps a package name (parsed out of the probe
    script it's handed) to the CompletedProcess it should get back."""

    def __init__(self, responses: dict):
        self.responses = responses

    def run(self, cmd, **kwargs):
        code = cmd[2]
        # The probe script always contains `name = 'pkg'` — see
        # _sibling_probe. Pull it back out rather than hardcoding.
        marker = "name = '"
        start = code.index(marker) + len(marker)
        pkg = code[start:code.index("'", start)]
        return self.responses.get(pkg, _FakeCompletedProcess(3))


class SiblingProbeTests(unittest.TestCase):
    """`_sibling_probe` must distinguish "package absent from this venv"
    (silently skipped, matching venv_skew's existing contract) from
    "package present per metadata but import failed" (recorded into
    `unassessable` instead of silently reading as clean) — closing the
    audit's gap 2."""

    def setUp(self):
        self.tdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tdir, True)
        self.venv = self.tdir / 'venv'
        (self.venv / 'bin').mkdir(parents=True)
        (self.venv / 'bin' / 'python').touch()
        self._orig_subprocess = smd.subprocess

    def tearDown(self):
        smd.subprocess = self._orig_subprocess

    def test_absent_package_is_silently_skipped(self):
        smd.subprocess = _FakeSubprocessModule(
            {'hamsci-dsp': _FakeCompletedProcess(3)})
        unassessable = []
        probe = smd._sibling_probe('hamsci-dsp', 'compA', unassessable)
        self.assertIsNone(probe(str(self.venv)))
        self.assertEqual(unassessable, [])

    def test_successful_probe_returns_location_and_version(self):
        smd.subprocess = _FakeSubprocessModule({
            'hamsci-dsp': _FakeCompletedProcess(
                0, stdout='/opt/git/sigmond/hamsci-dsp/src/hamsci_dsp\n0.3.0\n')})
        unassessable = []
        probe = smd._sibling_probe('hamsci-dsp', 'compA', unassessable)
        info = probe(str(self.venv))
        self.assertEqual(info, {
            'location': '/opt/git/sigmond/hamsci-dsp/src/hamsci_dsp',
            'version': '0.3.0'})
        self.assertEqual(unassessable, [])

    def test_import_failure_is_recorded_as_unassessable_not_skipped(self):
        # Distribution metadata resolves (exit 3 was NOT taken) but the
        # actual import raised — e.g. a stale .pth pointing at a moved
        # checkout. Must NOT be silently treated the same as "absent".
        smd.subprocess = _FakeSubprocessModule({
            'hamsci-dsp': _FakeCompletedProcess(
                4, stderr='ModuleNotFoundError: no module named hamsci_dsp')})
        unassessable = []
        probe = smd._sibling_probe('hamsci-dsp', 'compA', unassessable)
        self.assertIsNone(probe(str(self.venv)))
        self.assertEqual(len(unassessable), 1)
        self.assertEqual(unassessable[0]['component'], 'compA')
        self.assertEqual(unassessable[0]['package'], 'hamsci-dsp')
        self.assertIn('ModuleNotFoundError', unassessable[0]['detail'])

    def test_no_python_in_venv_is_silently_skipped(self):
        empty_venv = self.tdir / 'no-python-venv'
        empty_venv.mkdir()
        smd.subprocess = _FakeSubprocessModule({})  # never called
        unassessable = []
        probe = smd._sibling_probe('hamsci-dsp', 'compA', unassessable)
        self.assertIsNone(probe(str(empty_venv)))
        self.assertEqual(unassessable, [])


class VenvSiblingSkewTests(unittest.TestCase):
    """`_venv_sibling_skew` end-to-end: real `_editable_siblings` +
    real `venv_skew()` (unmodified), with only the subprocess boundary
    faked — proving the widened probing actually wires together."""

    def setUp(self):
        self.tdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tdir, True)
        self.comp = self.tdir / 'consumer'
        (self.comp / 'venv' / 'bin').mkdir(parents=True)
        (self.comp / 'venv' / 'bin' / 'python').touch()
        (self.tdir / 'hamsci-dsp').mkdir()
        (self.comp / 'pyproject.toml').write_text(
            '[tool.uv.sources]\n'
            'hamsci-dsp = { path = "../hamsci-dsp", editable = true }\n')
        self._orig_subprocess = smd.subprocess

    def tearDown(self):
        smd.subprocess = self._orig_subprocess

    def test_private_copy_is_reported_as_skew(self):
        # Resolves OUTSIDE the shared checkout -> skew.
        smd.subprocess = _FakeSubprocessModule({
            'hamsci-dsp': _FakeCompletedProcess(
                0, stdout='/some/private/venv/site-packages/hamsci_dsp\n0.1.0\n')})
        skew, unassessable = smd._venv_sibling_skew([self.comp])
        self.assertEqual(len(skew), 1)
        self.assertEqual(skew[0]['component'], 'consumer')
        self.assertEqual(skew[0]['package'], 'hamsci-dsp')
        self.assertEqual(unassessable, [])

    def test_shared_checkout_location_is_not_skew(self):
        shared_loc = str(self.tdir / 'hamsci-dsp' / 'src' / 'hamsci_dsp')
        smd.subprocess = _FakeSubprocessModule({
            'hamsci-dsp': _FakeCompletedProcess(0, stdout=f'{shared_loc}\n0.3.0\n')})
        skew, unassessable = smd._venv_sibling_skew([self.comp])
        self.assertEqual(skew, [])
        self.assertEqual(unassessable, [])

    def test_import_failure_surfaces_as_unassessable_not_skew(self):
        smd.subprocess = _FakeSubprocessModule({
            'hamsci-dsp': _FakeCompletedProcess(4, stderr='boom')})
        skew, unassessable = smd._venv_sibling_skew([self.comp])
        self.assertEqual(skew, [])
        self.assertEqual(len(unassessable), 1)
        self.assertEqual(unassessable[0]['component'], 'consumer')


class CollectFindingsTests(unittest.TestCase):
    """`smd.collect_findings()` — the extraction (sigmond#task-6) of the
    five check families `cmd_doctor` used to compose inline. Exercised
    directly, not through `cmd_doctor`, because the whole point of the
    extraction is a caller (the fleet heartbeat assembler, Task 7) that
    gets `(clean, findings)` in-process, without going through the CLI.
    """

    def setUp(self):
        self.tdir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tdir, True)
        self.base = self.tdir / 'base'
        self.base.mkdir()
        self._orig_manifest_path = smd.MANIFEST_PATH
        self._orig_topology_path = smd.TOPOLOGY_PATH
        self._orig_manifest_usable = smd._manifest_usable
        import sigmond.doctor as _doctor_mod
        self._doctor_mod = _doctor_mod
        self._orig_manifest_drift = _doctor_mod.manifest_drift
        self._orig_git_state = _doctor_mod.git_state
        self._orig_foreign_owned = _doctor_mod.foreign_owned
        # No topology file — matches ManifestUsableWiringTests: makes
        # _load_topology take its deterministic "no topology file"
        # default rather than picking up whatever the test host has.
        smd.TOPOLOGY_PATH = self.tdir / 'no-such-topology.toml'
        # Native build records live on the host; this one may hold real
        # decoder builds (the devbox does).  Point them at nothing.
        for name, path in (('_DECODER_DIR', self.tdir / 'decoders'),
                           ('_BUILD_MANIFEST_DIR', self.tdir / 'manifests'),
                           ('_NATIVE_BUILD_FAILED',
                            self.tdir / 'native-build-failed')):
            p = mock.patch.object(smd, name, path)
            p.start()
            self.addCleanup(p.stop)
        # The guest-agent family asks the host's systemd whether the agent
        # unit exists; keep these tests independent of the machine they run on.
        # So does radiod's drop-in family; tests/conftest.py fails a real
        # `systemctl cat` loudly.
        for _fam in ('_qga_dropin_findings', '_radiod_dropins_findings',
                     '_hfdl_priority_findings'):
            _p = mock.patch.object(smd, _fam, return_value=[])
            _p.start()
            self.addCleanup(_p.stop)

    def tearDown(self):
        smd.MANIFEST_PATH = self._orig_manifest_path
        smd.TOPOLOGY_PATH = self._orig_topology_path
        smd._manifest_usable = self._orig_manifest_usable
        self._doctor_mod.manifest_drift = self._orig_manifest_drift
        self._doctor_mod.git_state = self._orig_git_state
        self._doctor_mod.foreign_owned = self._orig_foreign_owned

    def _force_manifest_clean(self):
        # manifest_drift()'s own branching is exhaustively covered by
        # tests/test_doctor.py already — here we only need the "usable,
        # nothing drifted" branch collect_findings takes, not a real
        # manifest text laid out to match a real live read.
        smd._manifest_usable = lambda text: True
        self._doctor_mod.manifest_drift = lambda live, path, ancestry=None: []

    def _make_component(self, name='comp1'):
        comp = self.base / name
        (comp / '.git').mkdir(parents=True)
        # Not a real git repository — stub git_state() so the (untested
        # here) git family doesn't add its own findings from that.
        self._doctor_mod.git_state = lambda d: {
            'error': None, 'dirty': [], 'untracked': [], 'ahead': 0,
            'detached': False}
        return comp

    def test_clean_tree_examined_nothing_found(self):
        self._force_manifest_clean()
        clean, findings = smd.collect_findings(base=str(self.base))
        self.assertIs(clean, True)
        self.assertEqual(findings, [])

    def test_seeded_finding_manifest_unassessed(self):
        # Mirrors ManifestUsableWiringTests.test_missing_manifest_reports_unassessed,
        # but through collect_findings() directly rather than cmd_doctor.
        smd.MANIFEST_PATH = self.tdir / 'no-such-manifest.txt'
        clean, findings = smd.collect_findings(base=str(self.base))
        self.assertIs(clean, False)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].component, 'manifest')
        self.assertEqual(findings[0].kind, 'unassessed')

    def test_strict_defaults_true_matching_cmd_doctor(self):
        smd.MANIFEST_PATH = self.tdir / 'no-such-manifest.txt'
        clean, findings = smd.collect_findings(str(self.base))
        self.assertIs(clean, False)  # not None — strict=True is the default

    def test_strict_false_converts_raising_family_to_unassessed(self):
        self._force_manifest_clean()
        self._make_component()

        def _boom(root, expected_uid, **kwargs):
            raise RuntimeError('boom')
        self._doctor_mod.foreign_owned = _boom

        clean, findings = smd.collect_findings(base=str(self.base), strict=False)
        self.assertIsNone(clean)
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f.component, 'ownership')
        self.assertEqual(f.kind, 'ownership-unassessed')
        self.assertIn('boom', f.detail)

    def test_strict_true_lets_family_exception_propagate(self):
        # The CLI path (cmd_doctor -> collect_findings(), strict=True
        # default) must reproduce cmd_doctor's pre-extraction behaviour:
        # nothing here caught a family's own exception before, so
        # nothing here catches it now either.
        self._force_manifest_clean()
        self._make_component()

        def _boom(root, expected_uid, **kwargs):
            raise RuntimeError('boom')
        self._doctor_mod.foreign_owned = _boom

        with self.assertRaises(RuntimeError):
            smd.collect_findings(base=str(self.base))

    # -- site-profile [components] locally_managed (KFS, 2026-11-07) ---------
    #
    # Phil keeps ka9q-radio himself, so where its checkout sits, who owns its
    # files and whether it matches the image manifest are his business.

    def _phils_ka9q_radio(self):
        comp = self._make_component('ka9q-radio')
        self._doctor_mod.git_state = lambda d: {
            'error': None, 'dirty': ['src/main.c'], 'untracked': ['x.o'],
            'ahead': 2, 'detached': True, 'pin': '', 'head': 'deb7bdd',
            'at_pin': False}
        self._doctor_mod.foreign_owned = lambda root, uid, **kw: [comp / 'src']
        smd._manifest_usable = lambda text: True
        self._doctor_mod.manifest_drift = lambda live, path, ancestry=None: [
            {'component': 'ka9q-radio', 'status': 'moved',
             'manifest': '401992c', 'live': 'deb7bdd'}]

    def test_a_locally_managed_checkout_has_no_findings(self):
        import sigmond.site_profile as sp
        self._phils_ka9q_radio()
        # Without the list, every family reports it.
        _clean, findings = smd.collect_findings(base=str(self.base))
        self.assertEqual({f.kind for f in findings if f.component == 'ka9q-radio'},
                         {'ownership', 'dirty', 'untracked', 'unpushed', 'detached', 'drift'})
        sp.SITE_PROFILE_PATH.write_text(
            '[components]\nlocally_managed = ["ka9q-radio"]\nlocally_managed_by = "Phil"\n')
        clean, findings = smd.collect_findings(base=str(self.base))
        self.assertEqual(findings, [])
        self.assertIs(clean, True)

    def test_doctor_reports_it_as_locally_managed(self):
        import sigmond.site_profile as sp
        sp.SITE_PROFILE_PATH.write_text(
            '[components]\nlocally_managed = ["ka9q-radio"]\nlocally_managed_by = "Phil"\n')
        self._make_component('ka9q-radio')
        out = io.StringIO()
        with mock.patch.object(smd, 'collect_findings', return_value=(True, [])), \
                mock.patch.object(smd, '_checkout_short_head', return_value='deb7bdd'), \
                contextlib.redirect_stdout(out):
            rc = smd.cmd_doctor(types.SimpleNamespace(base=str(self.base), fix=False))
        self.assertEqual(rc, 0)
        self.assertIn('ka9q-radio: locally managed (Phil) — left as is at deb7bdd',
                      out.getvalue())

    def test_doctor_fix_never_chowns_a_locally_managed_checkout(self):
        import sigmond.site_profile as sp
        sp.SITE_PROFILE_PATH.write_text('[components]\nlocally_managed = ["ka9q-radio"]\n')
        comp = self._make_component('ka9q-radio')
        self._doctor_mod.foreign_owned = lambda root, uid, **kw: [comp / 'src']
        with mock.patch.object(smd, 'collect_findings', return_value=(True, [])), \
                mock.patch.object(smd, '_repair_and_recheck', side_effect=AssertionError), \
                mock.patch.object(smd, '_need_root', side_effect=AssertionError), \
                mock.patch.object(smd, '_ensure_radiod_dropins', return_value=[]), \
                mock.patch.object(smd, '_ensure_qga_dropin', return_value=[]), \
                mock.patch.object(smd, '_ensure_hfdl_priority', return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = smd.cmd_doctor(types.SimpleNamespace(base=str(self.base), fix=True))
        self.assertEqual(rc, 0)

    def test_readonly_never_repairs_ownership(self):
        # collect_findings() has no --fix concept at all: it must never
        # invoke chown, even when it detects a foreign-owned path.
        self._force_manifest_clean()
        comp = self._make_component()
        bad_path = comp / 'file.txt'
        bad_path.write_text('x')
        chown_calls = []
        self._doctor_mod.foreign_owned = lambda root, uid, **kw: [bad_path]
        orig_chown_tree = smd._chown_tree
        smd._chown_tree = lambda *a, **kw: chown_calls.append(a)
        try:
            clean, findings = smd.collect_findings(base=str(self.base))
        finally:
            smd._chown_tree = orig_chown_tree
        self.assertEqual(chown_calls, [])
        self.assertIs(clean, False)
        self.assertEqual(findings[0].kind, 'ownership')
        self.assertTrue(findings[0].fixable)


    # -- native build pins (2026-10-08) --------------------------------------
    #
    # wsjtx sits on a detached HEAD at the commit sigmond's build pins; it
    # has no `.pin` file.  `smd update` now says "HELD — pinned by sigmond's
    # native build", so doctor must not call the same state "detached with
    # no .pin".

    SHA = 'ccdfaf3c1c109010d15399674ce278167cfde848'

    def _detached_wsjtx(self, head):
        comp = self._make_component('wsjtx')
        self._doctor_mod.git_state = lambda d: {
            'error': None, 'dirty': [], 'untracked': [], 'ahead': 0,
            'detached': True, 'pin': '', 'head': head, 'at_pin': False}
        return comp

    def _detached_kinds(self):
        _clean, findings = smd.collect_findings(base=str(self.base))
        return [f for f in findings if f.kind == 'detached']

    def test_detached_at_a_native_build_pin_is_not_drift(self):
        self._force_manifest_clean()
        self._detached_wsjtx(self.SHA)
        orig, smd._WSJTX_COMMIT = smd._WSJTX_COMMIT, self.SHA
        try:
            self.assertEqual(self._detached_kinds(), [])
        finally:
            smd._WSJTX_COMMIT = orig

    def test_detached_off_a_native_build_pin_is_drift(self):
        self._force_manifest_clean()
        self._detached_wsjtx('0' * 40)
        orig, smd._WSJTX_COMMIT = smd._WSJTX_COMMIT, self.SHA
        try:
            found = self._detached_kinds()
        finally:
            smd._WSJTX_COMMIT = orig
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].component, 'wsjtx')
        self.assertIn(f'drifted off its pin {self.SHA[:12]}', found[0].detail)

    def test_detached_with_no_pin_of_any_kind_is_still_drift(self):
        self._force_manifest_clean()
        comp = self._make_component('some-client')
        self._doctor_mod.git_state = lambda d: {
            'error': None, 'dirty': [], 'untracked': [], 'ahead': 0,
            'detached': True, 'pin': '', 'head': self.SHA, 'at_pin': False}
        found = self._detached_kinds()
        self.assertEqual(len(found), 1)
        self.assertIn('no .pin records', found[0].detail)

    def test_on_a_branch_off_a_native_build_pin_is_a_finding(self):
        """ubersdr_wsprd on v3.85 sat ON branch main at 529ec5d after the
        pin moved to 8719788 (2026-11-09).  Not detached, so the detached
        check said nothing, and doctor called the host clean."""
        self._force_manifest_clean()
        self._make_component('ubersdr_wsprd')
        self._doctor_mod.git_state = lambda d: {
            'error': None, 'dirty': [], 'untracked': [], 'ahead': 0,
            'detached': False, 'pin': '', 'head': '529ec5d2' + '0' * 32,
            'at_pin': False}
        with mock.patch.object(smd, '_UBERSDR_COMMIT', self.SHA):
            _clean, findings = smd.collect_findings(base=str(self.base))
        found = [f for f in findings if f.kind == 'off-pin']
        self.assertEqual(len(found), 1, findings)
        self.assertEqual(found[0].component, 'ubersdr_wsprd')
        self.assertIn(f"off sigmond's build pin {self.SHA[:12]}",
                      found[0].detail)
        self.assertIn('smd update --apply', found[0].detail)
        self.assertIn('ubersdr-decoders', found[0].detail)

    def test_on_a_branch_at_a_native_build_pin_is_not_a_finding(self):
        self._force_manifest_clean()
        self._make_component('ubersdr_wsprd')
        self._doctor_mod.git_state = lambda d: {
            'error': None, 'dirty': [], 'untracked': [], 'ahead': 0,
            'detached': False, 'pin': '', 'head': self.SHA, 'at_pin': False}
        with mock.patch.object(smd, '_UBERSDR_COMMIT', self.SHA):
            _clean, findings = smd.collect_findings(base=str(self.base))
        self.assertEqual([f for f in findings
                          if f.kind in ('off-pin', 'detached')], [])

    def test_a_failed_native_build_record_is_a_finding(self):
        self._force_manifest_clean()
        smd._NATIVE_BUILD_FAILED.mkdir()
        (smd._NATIVE_BUILD_FAILED / 'ubersdr-decoders').write_text(
            'component = "ubersdr-decoders"\nreason = "parity"\n'
            'at = "2026-11-09T15:00:00Z"\n')
        _clean, findings = smd.collect_findings(base=str(self.base))
        found = [f for f in findings if f.kind == 'native-build-failed']
        self.assertEqual(len(found), 1, findings)
        self.assertIn('parity', found[0].detail)

    def test_at_a_native_pin_with_a_stale_build_is_a_finding(self):
        self._force_manifest_clean()
        self._make_component('ubersdr_wsprd')
        self._doctor_mod.git_state = lambda d: {
            'error': None, 'dirty': [], 'untracked': [], 'ahead': 0,
            'detached': True, 'pin': '', 'head': self.SHA, 'at_pin': False}
        marker = smd._DECODER_DIR / 'ubersdr' / '.provenance'
        marker.parent.mkdir(parents=True)
        marker.write_text(f"ubersdr-decoders {'5' * 40} parity=verified\n")
        with mock.patch.object(smd, '_UBERSDR_COMMIT', self.SHA):
            _clean, findings = smd.collect_findings(base=str(self.base))
        found = [f for f in findings if f.kind == 'off-pin']
        self.assertEqual(len(found), 1, findings)
        self.assertIn('installed build came from 555555555555',
                      found[0].detail)


if __name__ == '__main__':
    unittest.main()
