"""The RX888 wait reaches existing stations through `smd align` and `smd apply`.

⛔ The trap: a drop-in or sbin helper added after a station's install never
lands through an update.  install.sh lays radiod's drop-ins down only when it
runs, and `smd doctor --fix` and the native radiod install write the drop-ins
but link no helper.  The sdr-event drop-in already held itself back until its
writer existed, and only install.sh made that link.  So align and apply now
link the helpers into /usr/local/sbin and then write radiod's drop-ins.
"""
import contextlib
import io
import subprocess
import tempfile
import types
from pathlib import Path
from unittest import mock

from sigmond import align, align_apply
from tests.test_align_cli import _apply_args, _apply_patches, smd

REPO = Path(__file__).resolve().parent.parent
WAIT_PAIR = ("radiod-rx888-wait.conf", "radiod@.service.d/20-sigmond-rx888-wait.conf")
REL = align.Release(tag="v3.98", manifest_text="m", appliance_commit="a" * 40,
                    components={"sigmond": "daba1f6"})


def test_the_dropin_is_in_radiods_set():
    assert WAIT_PAIR in smd._RADIOD_DROPINS


def test_install_sh_links_the_helper_and_lays_down_the_dropin():
    sh = (REPO / "install.sh").read_text()
    assert 'ln -sf "$REPO_DIR/bin/sigmond-rx888-wait" /usr/local/sbin/sigmond-rx888-wait' in sh
    assert '"$REPO_DIR/systemd/radiod-rx888-wait.conf"' in sh
    assert "radiod@.service.d/20-sigmond-rx888-wait.conf" in sh


# -- an existing station ---------------------------------------------------------

def _station(tmp):
    """A station installed before v3.98: radiod's template and its older
    drop-ins in place, the sdr-event link in place, no RX888-wait helper."""
    tmp = Path(tmp)
    repo = tmp / "opt" / "sigmond"
    (repo / "bin").mkdir(parents=True)
    (repo / "systemd").mkdir()
    for name in ("sigmond-rx888-wait", "sigmond-sdr-event"):
        (repo / "bin" / name).write_text("#!/bin/sh\nexit 0\n")
        (repo / "bin" / name).chmod(0o755)
    for src, _ in smd._RADIOD_DROPINS:
        (repo / "systemd" / src).write_bytes((REPO / "systemd" / src).read_bytes())
    sysd = tmp / "etc-systemd"
    sbin = tmp / "sbin"
    sbin.mkdir()
    (sbin / "sigmond-sdr-event").symlink_to(repo / "bin" / "sigmond-sdr-event")
    for src, rel in smd._RADIOD_DROPINS:
        if src == WAIT_PAIR[0]:
            continue
        (sysd / rel).parent.mkdir(parents=True, exist_ok=True)
        (sysd / rel).write_bytes((repo / "systemd" / src).read_bytes())
    return repo, sysd, sbin


def _fake_run(calls):
    def run(cmd, **kw):
        calls.append(list(cmd))
        if cmd[:2] == ["systemctl", "cat"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["systemctl", "daemon-reload"]:
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd and cmd[0] == "install":
            args = [a for i, a in enumerate(cmd[1:])
                    if a not in ("-m", "-o", "-g", "-d")
                    and cmd[1:][i - 1] not in ("-m", "-o", "-g")]
            if "-d" in cmd:
                for a in args:
                    Path(a).mkdir(parents=True, exist_ok=True)
            else:
                Path(args[1]).write_bytes(Path(args[0]).read_bytes())
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return subprocess.run(cmd, capture_output=True, text=True)
    return run


def test_align_step_links_the_helper_and_writes_the_dropin_on_an_existing_station():
    with tempfile.TemporaryDirectory() as tmp:
        repo, sysd, sbin = _station(tmp)
        calls = []
        with mock.patch.object(smd, "_RX888_WAIT_HELPER", sbin / "sigmond-rx888-wait"), \
             mock.patch.object(smd, "_SDR_EVENT_WRITER", sbin / "sigmond-sdr-event"):
            steps = smd._align_radiod_dropins(repo, systemd_dir=sysd, sbin_dir=sbin,
                                              run=_fake_run(calls))
        link = sbin / "sigmond-rx888-wait"
        assert link.is_symlink() and link.resolve() == (repo / "bin" / "sigmond-rx888-wait").resolve()
        dest = sysd / WAIT_PAIR[1]
        assert dest.read_bytes() == (REPO / "systemd" / WAIT_PAIR[0]).read_bytes()
        assert [c for c in calls if c[:2] == ["systemctl", "daemon-reload"]]
        assert not any("restart" in c or "start" in c for c in calls)
        assert [s.outcome for s in steps] == ["installed"]
        assert "20-sigmond-rx888-wait.conf" in steps[0].detail
        assert "sigmond-rx888-wait" in steps[0].detail


def test_align_step_is_silent_when_the_station_is_current():
    with tempfile.TemporaryDirectory() as tmp:
        repo, sysd, sbin = _station(tmp)
        with mock.patch.object(smd, "_RX888_WAIT_HELPER", sbin / "sigmond-rx888-wait"), \
             mock.patch.object(smd, "_SDR_EVENT_WRITER", sbin / "sigmond-sdr-event"):
            smd._align_radiod_dropins(repo, systemd_dir=sysd, sbin_dir=sbin, run=_fake_run([]))
            calls = []
            steps = smd._align_radiod_dropins(repo, systemd_dir=sysd, sbin_dir=sbin,
                                              run=_fake_run(calls))
        assert steps == []
        assert not [c for c in calls if c[:1] in (["ln"], ["install"])]


def test_align_step_does_nothing_without_sigmond_sources():
    with tempfile.TemporaryDirectory() as tmp:
        calls = []
        steps = smd._align_radiod_dropins(Path(tmp) / "nosuch", systemd_dir=Path(tmp),
                                          sbin_dir=Path(tmp), run=_fake_run(calls))
        assert steps == [] and calls == []


def test_the_dropin_waits_for_its_helper(tmp_path):
    repo, sysd, sbin = _station(tmp_path)
    with mock.patch.object(smd, "_RX888_WAIT_HELPER", sbin / "sigmond-rx888-wait"), \
         mock.patch.object(smd, "_SDR_EVENT_WRITER", sbin / "sigmond-sdr-event"):
        written = smd._ensure_radiod_dropins(systemd_dir=sysd, src_dir=repo / "systemd",
                                             run=_fake_run([]))
    assert not any("20-sigmond-rx888-wait.conf" in w for w in written)


# -- align --apply and apply call it ----------------------------------------------

def _drive_align(outcome="current", dry=False):
    seen = []
    out = io.StringIO()
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as st:
        _apply_patches(st, rel=REL, live={"sigmond": "daba1f6"})
        st.enter_context(mock.patch("sigmond.drift.units.install_own_units",
                                    lambda *a, **k: []))
        st.enter_context(mock.patch("sigmond.align_apply.apply_plan",
                                    return_value=[align_apply.Step("sigmond", outcome)]))
        st.enter_context(mock.patch.object(
            smd, "_align_radiod_dropins",
            lambda repo, **k: seen.append(Path(repo)) or
            [align_apply.Step("radiod-dropins", "installed", "x")]))
        with contextlib.redirect_stdout(out):
            smd.cmd_align(_apply_args(tmp, apply=not dry))
        return seen, out.getvalue(), tmp


def test_align_apply_installs_radiods_dropins_and_helpers():
    seen, out, tmp = _drive_align()
    assert seen == [Path(tmp) / "sigmond"]


def test_align_dry_run_installs_none():
    seen, _, _ = _drive_align(dry=True)
    assert seen == []


def test_a_blocked_sigmond_step_installs_none():
    seen, _, _ = _drive_align(outcome="failed")
    assert seen == []


def test_smd_apply_installs_radiods_dropins_and_helpers(tmp_path):
    seen = []
    args = types.SimpleNamespace(topology=None, dry_run=False)
    with mock.patch.object(smd, "_align_radiod_dropins",
                           lambda repo, **k: seen.append(Path(repo)) or []), \
         mock.patch.object(smd, "_need_root", return_value=False), \
         mock.patch.object(smd, "_load_topology", return_value={}), \
         mock.patch.object(smd, "_heading", lambda *a: None), \
         mock.patch.object(smd, "_netdiag_auto_refresh",
                           side_effect=RuntimeError("stop here")):
        try:
            smd.cmd_apply(args)
        except RuntimeError:
            pass
    assert seen == [smd._RADIOD_DROPIN_SRC_DIR.parent]


def test_smd_apply_dry_run_installs_none():
    seen = []
    args = types.SimpleNamespace(topology=None, dry_run=True)
    with mock.patch.object(smd, "_align_radiod_dropins",
                           lambda repo, **k: seen.append(Path(repo)) or []), \
         mock.patch.object(smd, "_need_root", return_value=False), \
         mock.patch.object(smd, "_load_topology", return_value={}), \
         mock.patch.object(smd, "_heading", lambda *a: None), \
         mock.patch.object(smd, "_netdiag_auto_refresh",
                           side_effect=RuntimeError("stop here")):
        try:
            smd.cmd_apply(args)
        except RuntimeError:
            pass
    assert seen == []
