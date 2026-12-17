"""Background jobs yield the CPU to the recorders (v3.99).

On AC0G-B4, sigmond's 5-minute jobs and the HFDL recorder had equal shares.
When the jobs, WSPR and FT8 decoding overlapped, the recorder fell behind and
the kernel dropped its packets (33,646 in one burst, 2026-12-15 21:30Z).
With these priorities set by hand on 2026-12-16, B4 dropped none.

hfdl-recorder@ is a template, so systemd puts it in a slice of its own, and the
kernel weighs that slice against the other services.  CPUWeight in the unit
would weigh an instance only against its siblings; the weight must sit on the
slice.
"""
import importlib.machinery
import importlib.util
import os
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
HFDL = "system-hfdl\\x2drecorder.slice.d/20-sigmond-cpu-weight.conf"
SQUITTERS = ("system-hfdl\\x2drecorder\\x2dsquitters.slice.d/"
             "20-sigmond-cpu-weight.conf")


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader(
        "smd_under_test_cpu_priority", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_cpu_priority", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


smd = _load_smd()


def settings(text, wanted):
    out, section = [], None
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line
        elif line and not line.startswith("#") and section == wanted:
            out.append(line)
    return out


def fake_run(calls, hfdl=True):
    """Answers systemctl, performs `install` without the chown."""
    def run(cmd, **kw):
        calls.append(list(cmd))
        rc = 0
        if cmd[:2] == ["systemctl", "cat"]:
            assert cmd[2] == "hfdl-recorder@.service", cmd
            rc = 0 if hfdl else 1
        elif cmd[0] == "install":
            if "-d" in cmd:
                Path(cmd[-1]).mkdir(parents=True, exist_ok=True)
            else:
                Path(cmd[-1]).write_bytes(Path(cmd[-2]).read_bytes())
        else:
            assert cmd == ["systemctl", "daemon-reload"], cmd
        return types.SimpleNamespace(returncode=rc, stdout="", stderr="")
    return run


class BackgroundUnits(unittest.TestCase):
    def test_periodic_jobs_take_only_idle_cpu(self):
        for name in ("snapshot", "heartbeat", "storage", "storage-expire",
                     "storage-trim-all"):
            with self.subTest(name):
                text = (REPO / "systemd" / f"sigmond-{name}.service").read_text()
                self.assertIn("CPUWeight=idle", settings(text, "[Service]"))


class HfdlSlices(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.etc = Path(tmp.name)
        self.calls = []

    def align(self, **kw):
        return smd._align_hfdl_priority(REPO, systemd_dir=self.etc,
                                        run=fake_run(self.calls, **kw))

    def test_recorder_slice_outweighs_default_and_analysis_is_idle(self):
        steps = self.align()
        self.assertEqual(["installed"], [s.outcome for s in steps])
        self.assertEqual(["CPUWeight=500"],
                         settings((self.etc / HFDL).read_text(), "[Slice]"))
        self.assertEqual(["CPUWeight=idle"],
                         settings((self.etc / SQUITTERS).read_text(), "[Slice]"))

    def test_second_run_writes_and_reloads_nothing(self):
        self.align()
        self.calls.clear()
        self.assertEqual([], self.align())
        self.assertNotIn(["systemctl", "daemon-reload"], self.calls)

    def test_station_without_hfdl_gets_nothing(self):
        self.assertEqual([], self.align(hfdl=False))
        self.assertEqual([], list(self.etc.iterdir()))

    def test_doctor_reports_a_missing_weight_then_goes_quiet(self):
        find = lambda: smd._hfdl_priority_findings(
            systemd_dir=self.etc, run=fake_run(self.calls))
        self.assertEqual(["hfdl-priority-missing"], [f.kind for f in find()])
        self.align()
        self.assertEqual([], find())


if __name__ == "__main__":
    unittest.main()
