"""The phantom radiod (2026-12-23): apply_fragments wrote client fragments
under the coordination id, radiod@<NAME>-status.local.conf.d/, and a
bring-up then enabled and started radiod@<NAME>-status.local on KV0S-B4,
where it crash-looped with exit 78 (no [global]).  `smd align --apply`
stops and disables such a unit and renames its directory aside."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

from sigmond import radiod_confs as rc

REPO = Path(__file__).resolve().parent.parent
PHANTOM = "AC0G-ND-status.local"
SVC = f"radiod@{PHANTOM}.service"
TIMER = f"sigmond-radiod-park@{PHANTOM}.timer"


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader(
        "smd_under_test_radiod_phantom", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_radiod_phantom", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class FakeSystemctl:
    """systemctl is-enabled / is-active answer from ``state``; stop and
    disable change it.  Every call lands in ``calls``."""

    def __init__(self, state=None, fail=()):
        self.state = {u: dict(s) for u, s in (state or {}).items()}
        self.fail = set(fail)
        self.calls: list = []

    def __call__(self, argv, **_kw):
        self.calls.append(list(argv))
        assert argv[0] == "systemctl", argv
        verb, unit = argv[1], argv[-1]
        s = self.state.setdefault(unit, {"enabled": "disabled", "active": "inactive"})
        if verb == "is-enabled":
            return subprocess.CompletedProcess(argv, 0 if s["enabled"] == "enabled" else 1,
                                               s["enabled"] + "\n", "")
        if verb == "is-active":
            return subprocess.CompletedProcess(argv, 0 if s["active"] == "active" else 3,
                                               s["active"] + "\n", "")
        if (verb, unit) in self.fail:
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        if verb == "stop":
            s["active"] = "inactive"
        elif verb == "disable":
            s["enabled"] = "disabled"
        return subprocess.CompletedProcess(argv, 0, "", "")

    def changes(self):
        return [c for c in self.calls if c[1] in ("stop", "disable")]


@pytest.fixture
def radio(tmp_path):
    d = tmp_path / "radio"; d.mkdir()
    (d / "radiod@AC0G-ND.conf").write_text("[global]\nstatus = AC0G-ND-status\n")
    ph = d / f"radiod@{PHANTOM}.conf.d"; ph.mkdir()
    (ph / "40-hfdl-recorder.conf").write_text("[hfdl]\nfreq = 8977k\n")
    # Phil's split layout: a real radiod, never a phantom.
    split = d / "radiod@KFS-OMNI.conf.d"; split.mkdir()
    (split / "global.conf").write_text("[global]\nstatus = KFS-OMNI-status\n")
    # Fragments beside a real radiod's .conf belong to it.
    own = d / "radiod@AC0G-ND.conf.d"; own.mkdir()
    (own / "40-hfdl-recorder.conf").write_text("[hfdl]\n")
    return d


def _crashlooping():
    return FakeSystemctl({SVC: {"enabled": "enabled", "active": "activating"},
                          TIMER: {"enabled": "disabled", "active": "active"}})


def test_only_the_fragment_only_dir_is_a_phantom(radio):
    assert list(rc.phantom_conf_dirs(radio)) == [PHANTOM]


def test_dry_run_reports_and_changes_nothing(radio):
    run, lines = _crashlooping(), []
    assert rc.retire_phantoms(radio, apply=False, run=run, stamp="20261223",
                              say=lines.append) == 1
    assert run.changes() == []
    assert (radio / f"radiod@{PHANTOM}.conf.d").is_dir()
    text = "\n".join(lines)
    assert SVC in text and TIMER in text and "retired-20261223" in text


def test_apply_stops_disables_and_renames(radio):
    run, lines = _crashlooping(), []
    assert rc.retire_phantoms(radio, apply=True, run=run, stamp="20261223",
                              say=lines.append) == 0
    # The park timer goes first, so it cannot start the radiod again.
    assert run.changes() == [["systemctl", "stop", TIMER],
                             ["systemctl", "stop", SVC],
                             ["systemctl", "disable", SVC]]
    # ...then a best-effort reset-failed clears the crash loop's record.
    assert ["systemctl", "reset-failed", SVC] in run.calls
    last_change = max(i for i, c in enumerate(run.calls) if c[1] in ("stop", "disable"))
    assert run.calls.index(["systemctl", "reset-failed", SVC]) > last_change
    assert not (radio / f"radiod@{PHANTOM}.conf.d").exists()
    kept = radio / f"radiod@{PHANTOM}.conf.d.retired-20261223"
    assert (kept / "40-hfdl-recorder.conf").read_text() == "[hfdl]\nfreq = 8977k\n"
    assert (radio / "radiod@KFS-OMNI.conf.d" / "global.conf").exists()
    assert (radio / "radiod@AC0G-ND.conf.d" / "40-hfdl-recorder.conf").exists()
    assert any("retired" in l and PHANTOM in l for l in lines)
    # A second run finds nothing and changes nothing.
    again, lines2 = FakeSystemctl(run.state), []
    assert rc.retire_phantoms(radio, apply=True, run=again, stamp="20261223",
                              say=lines2.append) == 0
    assert again.calls == [] and lines2 == []


def test_a_unit_that_never_ran_is_left_alone_but_the_dir_retires(radio):
    run = FakeSystemctl()
    assert rc.retire_phantoms(radio, apply=True, run=run, stamp="20261223",
                              say=lambda _l: None) == 0
    assert run.changes() == []
    assert (radio / f"radiod@{PHANTOM}.conf.d.retired-20261223").is_dir()


def test_an_older_retired_copy_is_never_overwritten(radio):
    old = radio / f"radiod@{PHANTOM}.conf.d.retired-20261223"; old.mkdir()
    (old / "keep.conf").write_text("older\n")
    rc.retire_phantoms(radio, apply=True, run=FakeSystemctl(), stamp="20261223",
                       say=lambda _l: None)
    assert (old / "keep.conf").read_text() == "older\n"
    assert (radio / f"radiod@{PHANTOM}.conf.d.retired-20261223.1"
            / "40-hfdl-recorder.conf").exists()


def test_a_failed_stop_keeps_the_dir_and_reports_failure(radio):
    run = _crashlooping()
    run.fail = {("stop", SVC)}
    assert rc.retire_phantoms(radio, apply=True, run=run, stamp="20261223",
                              say=lambda _l: None) == 1
    assert (radio / f"radiod@{PHANTOM}.conf.d").is_dir()


def test_no_restart_leaves_a_running_phantom(radio):
    run, lines = _crashlooping(), []
    assert rc.retire_phantoms(radio, apply=True, run=run, stamp="20261223",
                              say=lines.append, no_restart=True) == 1
    assert run.changes() == []
    assert (radio / f"radiod@{PHANTOM}.conf.d").is_dir()
    assert any("--no-restart" in l and SVC in l for l in lines)


def test_no_restart_still_retires_a_dead_phantom(radio):
    run = FakeSystemctl()
    assert rc.retire_phantoms(radio, apply=True, run=run, stamp="20261223",
                              say=lambda _l: None, no_restart=True) == 0
    assert run.changes() == []
    assert (radio / f"radiod@{PHANTOM}.conf.d.retired-20261223").is_dir()


def test_smd_align_wrapper(radio):
    smd = _load_smd()
    run, lines = _crashlooping(), []
    assert smd._align_phantom_radiods(False, conf_dir=radio, run=run, say=lines.append) == 1
    assert run.changes() == []
    assert smd._align_phantom_radiods(True, conf_dir=radio, run=run, say=lines.append) == 0
    assert ["systemctl", "disable", SVC] in run.changes()
    assert not (radio / f"radiod@{PHANTOM}.conf.d").exists()
    assert smd._align_phantom_radiods(False, conf_dir=radio, run=run, say=lines.append) == 0


def test_align_apply_and_dry_run_call_the_step():
    import re
    src = (REPO / "bin" / "smd").read_text()
    assert re.search(r"_align_phantom_radiods\(\s*True", src)
    assert re.search(r"_align_phantom_radiods\(\s*False", src)


# ── fix round 1 ──────────────────────────────────────────────────────────────

@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_an_unreadable_split_layout_part_counts_as_a_radiod(tmp_path):
    split = tmp_path / "radiod@KFS-OMNI.conf.d"; split.mkdir()
    g = split / "00-global.conf"
    g.write_text("[global]\nstatus = KFS-OMNI-status\n")
    g.chmod(0)
    try:
        assert "KFS-OMNI" in rc.radiod_conf_instances(tmp_path)
        assert rc.phantom_conf_dirs(tmp_path) == {}
        lines = []
        assert rc.retire_phantoms(tmp_path, apply=False, run=FakeSystemctl(),
                                  stamp="20261223", say=lines.append) == 0
        assert lines == []
    finally:
        g.chmod(0o644)


def _fragment_dir(d: Path, inst: str) -> Path:
    ph = d / f"radiod@{inst}.conf.d"; ph.mkdir()
    (ph / "40-hfdl-recorder.conf").write_text("[hfdl]\n")
    return ph


def test_a_conf_directory_beside_it_owns_the_conf_d(tmp_path):
    """ka9q-radio also reads a DIRECTORY named radiod@X.conf."""
    (tmp_path / "radiod@X.conf").mkdir()
    (tmp_path / "radiod@X.conf" / "global.conf").write_text("[global]\nstatus = x\n")
    _fragment_dir(tmp_path, "X")
    assert rc.phantom_conf_dirs(tmp_path) == {}


def test_an_escaped_name_of_a_real_instance_is_no_phantom(tmp_path):
    (tmp_path / "radiod@AC0G-ND.conf").write_text("[global]\nstatus = AC0G-ND-status\n")
    _fragment_dir(tmp_path, "AC0G\\x2dND")
    assert rc.phantom_conf_dirs(tmp_path) == {}
    # ...and the reverse: a plain-named fragment dir beside an escaped conf.
    other = tmp_path / "o"; other.mkdir()
    (other / "radiod@KV0S\\x2dB4.conf").write_text("[global]\nstatus = KV0S-B4-status\n")
    _fragment_dir(other, "KV0S-B4")
    assert rc.phantom_conf_dirs(other) == {}


class _Lock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_align_apply_no_restart_leaves_a_running_phantom_and_exits_1(radio, monkeypatch, capsys):
    """Through _align_apply: every other step stubbed, the phantom step real."""
    import types
    from sigmond import align, align_apply, catalog
    smd = _load_smd()
    run = _crashlooping()
    monkeypatch.setattr(smd, "_RADIOD_CONF_DIR", radio)
    monkeypatch.setattr(smd, "_run", lambda argv, **kw: run(argv))
    nothing = lambda *a, **k: []                                  # noqa: E731
    for name, val in {
            "_preload_sigmond_modules": lambda *a: None,
            "_need_root": lambda *a: False,
            "lifecycle_lock": lambda **k: _Lock(),
            "_align_target": lambda a: types.SimpleNamespace(candidate=False),
            "_align_warn_unit_load": lambda: None,
            "_align_live_state": lambda b: ({}, {}, {}, {}),
            "_locally_managed": lambda: (),
            "_align_ancestry": lambda *a: None,
            "_align_missing_notes": lambda items, args: ([], set()),
            "_align_own_units": nothing, "_align_radiod_dropins": nothing,
            "_align_hfdl_priority": nothing, "_align_sysctl_rmem": nothing,
            "_align_compaction": nothing,
            "_align_station_pins": lambda *a, **k: 0,
            "_align_catalog_prune": lambda *a, **k: 0,
            "_align_ka9q_web_migration": lambda *a, **k: True,
            "_align_native_decoders": lambda *a, **k: 0,
            "_align_make_live": lambda *a, **k: 0,
            "_align_start_timers": lambda **k: None}.items():
        monkeypatch.setattr(smd, name, val)
    monkeypatch.setattr(align_apply, "verify_release", lambda *a, **k: None)
    monkeypatch.setattr(align_apply, "repoint_origins", lambda *a, **k: None)
    monkeypatch.setattr(align_apply, "apply_plan", lambda *a, **k: [])
    monkeypatch.setattr(align, "plan_align", lambda *a, **k: [])
    monkeypatch.setattr(align, "classify", lambda *a, **k: [])
    monkeypatch.setattr(catalog, "load_catalog", lambda *a, **k: {})
    args = types.SimpleNamespace(no_restart=True, base=str(radio.parent / "git"))
    assert smd._align_apply(args) == 1
    out = capsys.readouterr().out
    assert SVC in out and "--no-restart" in out
    assert "phantom radiod" in out
    assert run.changes() == []
    assert (radio / f"radiod@{PHANTOM}.conf.d").is_dir()
