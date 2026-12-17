"""A crashed recorder is not one the operator stopped.

WB6CXC, 2026-12-14: hf-timestd's core recorder was crash-looping while
`smd align` ran.  Align read "not active" as the operator's stop, so it
linked and enabled none of hf-timestd's units, held its unit moves, and said
nothing of the links.  The station then ran without its timing authority."""

import subprocess
from pathlib import Path
from unittest import mock

import pytest

from sigmond import unit_moves
from sigmond.drift import build_report
from sigmond.drift.units import unit_items
from tests.test_align_cli import smd
from tests.test_align_unit_moves import _git, _moves, _physics_repo

_TIMER = "[Timer]\nOnCalendar=hourly\n\n[Install]\nWantedBy=timers.target\n"


def _systemctl(word, enabled=True):
    """subprocess.run stand-in: x.service reads ``word``; its timer is off."""
    calls = []

    def run(argv, **kw):
        argv = list(argv)
        calls.append(argv)
        verb, unit = argv[1], argv[-1]
        if verb == "is-active":
            w = word if unit == "x.service" else "inactive"
            return subprocess.CompletedProcess(argv, 0 if w == "active" else 3, w + "\n", "")
        if verb == "is-enabled":
            on = enabled and unit == "x.service"
            return subprocess.CompletedProcess(
                argv, 0 if on else 1, "enabled\n" if on else "disabled\n", "")
        if verb == "cat":
            return subprocess.CompletedProcess(argv, 0, _TIMER, "")
        return subprocess.CompletedProcess(argv, 0, "", "")
    run.calls = calls
    return run


def _enable_step(tmp_path, word, enabled=True):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "deploy.toml").write_text(
        '[systemd]\nunits = ["x.service", "x-new.timer"]\n')
    unit_dir = tmp_path / "units"
    unit_dir.mkdir()
    for u in ("x.service", "x-new.timer"):
        (unit_dir / u).write_text(_TIMER)
    run, lines = _systemctl(word, enabled), []
    with mock.patch("sigmond.catalog.load_catalog", return_value={"x": object()}), \
            mock.patch("sigmond.drift.build_report.topology_enabled", return_value={"x": True}), \
            mock.patch("sigmond.drift.exceptions.DEFAULT_PATH", tmp_path / "none.toml"), \
            mock.patch.object(smd, "_locally_managed", lambda: set()), \
            mock.patch.object(smd, "_ALIGN_UNIT_DIR", unit_dir), \
            mock.patch("subprocess.run", run):
        smd._align_enable_declared_units(True, base=tmp_path, say=lines.append)
    return [c[-1] for c in run.calls if c[:2] == ["systemctl", "enable"]], lines


@pytest.mark.parametrize("word", ["active", "failed", "activating"])
def test_align_enables_the_units_of_a_component_in_use(tmp_path, word):
    enables, _ = _enable_step(tmp_path, word)
    assert "x-new.timer" in enables


@pytest.mark.parametrize("word,enabled", [("inactive", True), ("failed", False)])
def test_align_leaves_a_stopped_component_and_says_so(tmp_path, word, enabled):
    enables, lines = _enable_step(tmp_path, word, enabled)
    assert enables == []
    assert "  x: x.service is stopped, so its declared timers stay as they are" in lines


def _owner(tmp_path, state):
    _, new = _physics_repo(tmp_path)
    _git(tmp_path / "hamsci-physics", "checkout", "-q", new)
    steps, _, _ = _moves(True, tmp_path, states={
        "timestd-vtec.service": ("enabled", "active"),
        "hamsci-physics-fusion.service": state})
    return steps[0]


def test_a_crashed_owner_does_not_hold_its_moves(tmp_path):
    assert _owner(tmp_path, ("enabled", "failed")).outcome == "moved"


@pytest.mark.parametrize("state", [("enabled", "inactive"), ("disabled", "failed")])
def test_a_stopped_owner_still_holds_its_moves(tmp_path, state):
    assert "is stopped" in _owner(tmp_path, state).detail


def _drift(tmp_path, crashed):
    (tmp_path / "x").mkdir()
    (tmp_path / "x" / "deploy.toml").write_text(
        '[systemd]\nunits = ["x.service", "x-new.timer", "x-gone.timer"]\n')
    ud = tmp_path / "units"
    ud.mkdir()
    for u in ("x.service", "x-new.timer"):
        (ud / u).write_text(_TIMER)
    (tmp_path / "sigmond" / "systemd").mkdir(parents=True)
    return [(i.severity, i.subject, i.detail) for i in unit_items(
        tmp_path, {"x": True}, sigmond_repo=tmp_path / "sigmond", unit_dir=ud,
        is_enabled=lambda u: u == "x.service", service_active=lambda u: False,
        service_crashed=lambda u: crashed, template_instances=lambda t: 0)
        if i.subject.startswith("x")]


def test_drift_lists_the_missing_units_of_a_crashed_component(tmp_path):
    got = _drift(tmp_path, True)
    assert got[0] == ("drift", "x.service",
                      "x is enabled but x.service has failed or is still starting")
    assert [g[:2] for g in got[1:]] == [("fault", "x-new.timer"), ("fault", "x-gone.timer")]


def test_drift_says_only_not_running_of_a_stopped_component(tmp_path):
    assert _drift(tmp_path, False) == [
        ("drift", "x.service", "x is enabled but x.service is not running")]


@pytest.mark.parametrize("word,enabled,crashed", [
    ("failed", True, True), ("activating", True, True), ("failed", False, False),
    ("inactive", True, False), ("active", True, False), ("", True, False)])
def test_systemctl_crashed(word, enabled, crashed):
    with mock.patch("subprocess.run", _systemctl(word, enabled)):
        assert build_report.systemctl_crashed("x.service") is crashed


def test_the_report_asks_systemd_about_crashes():
    assert build_report.Readers.__dataclass_fields__[
        "service_crashed"].default is build_report.systemctl_crashed
