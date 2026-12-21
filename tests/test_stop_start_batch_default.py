"""Bare `smd stop` / `smd start` act in parallel by default (Rob, 2026-12-21).

AI6VN-1, 12-21: a serial `smd stop` took minutes -- one `systemctl stop` per
unit, waiting for each (hfdl-recorder 39 s, timestd-metrology 21 s,
timestd-l2-calibration 16 s+).  The batch path (_systemctl_batch: one
systemctl call for the clients, then one for radiod, still last) already
existed for `wisdom suspend`; the CLI now defaults to it.  `--serial` keeps
the old one-at-a-time path.  Programmatic callers that build their own
Namespace keep their current behaviour.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_smd():
    spec = importlib.util.spec_from_loader("smd_mod_batch_default", loader=None)
    smd = importlib.util.module_from_spec(spec)
    smd.__dict__["__file__"] = "bin/smd"
    src = REPO / "bin" / "smd"
    with mock.patch.dict(os.environ, {"SIGMOND_NO_VENV_REEXEC": "1"}):
        exec(compile(src.read_text(), str(src), "exec"), smd.__dict__)
    return smd


smd = _load_smd()


@pytest.mark.parametrize("verb", ["stop", "start"])
def test_bare_verb_defaults_to_batch(verb):
    args = smd._build_parser().parse_args([verb])
    assert args.batch is True


@pytest.mark.parametrize("verb", ["stop", "start"])
def test_serial_flag_keeps_the_old_path(verb):
    args = smd._build_parser().parse_args([verb, "--serial"])
    assert args.batch is False


@pytest.mark.parametrize("verb", ["stop", "start"])
def test_named_components_also_batch(verb):
    args = smd._build_parser().parse_args([verb, "psk-recorder", "wspr-recorder"])
    assert args.batch is True


def _unit(name, component, kind="service"):
    return SimpleNamespace(unit=name, component=component, kind=kind, orphaned=False)


def _stop_with(monkeypatch, argv):
    units = [_unit("radiod@X.service", "ka9q-radio"),
             _unit("psk-recorder@X.service", "psk-recorder"),
             _unit("hfdl-recorder@X.service", "hfdl-recorder"),
             _unit("timestd-metrology@WWV_10000.service", "hf-timestd")]
    calls = []

    def fake_run(argv, sudo=False, **kw):
        calls.append(list(argv))
        # every unit reads inactive after its stop
        rc = 3 if argv[:2] == ["systemctl", "is-active"] else 0
        return SimpleNamespace(returncode=rc, stdout="", stderr="")

    monkeypatch.setattr(smd, "_need_root", lambda verb: False)
    monkeypatch.setattr(smd, "_load_topology", lambda p: {"components": {}})
    monkeypatch.setattr(smd, "_resolve_only_list", lambda *a, **k: None)
    monkeypatch.setattr(smd, "_enabled_components", lambda t, only: ["c"])
    monkeypatch.setattr(smd, "resolve_units", lambda a, b: list(units))
    monkeypatch.setattr(smd, "_HAS_SIGMOND_LIB", False)
    monkeypatch.setattr(smd, "_augment_stop_list_with_timer_services", lambda names: names)
    monkeypatch.setattr(smd, "_run", fake_run)
    for name in ("_ok", "_err", "_info", "_heading"):
        monkeypatch.setattr(smd, name, lambda *a, **k: None)
    args = smd._build_parser().parse_args(argv)
    args.topology = None
    assert smd._cmd_stop_enabled(args) == 0
    return [c for c in calls if c[:2] == ["systemctl", "stop"]]


def test_bare_stop_issues_one_call_for_clients_then_one_for_radiod(monkeypatch):
    stops = _stop_with(monkeypatch, ["stop"])
    assert len(stops) == 2
    assert "radiod@X.service" not in stops[0] and len(stops[0]) == 2 + 3
    assert stops[1] == ["systemctl", "stop", "radiod@X.service"]


def test_serial_stop_issues_one_call_per_unit_radiod_last(monkeypatch):
    stops = _stop_with(monkeypatch, ["stop", "--serial"])
    assert len(stops) == 4
    assert all(len(s) == 3 for s in stops)
    assert stops[-1] == ["systemctl", "stop", "radiod@X.service"]


# AI6VN-1 / KJ6MKI, 2026-12-21: a stale hfdl-recorder@<old> instance (renamed
# to <radiod>-status.local in Nov) kept running beside the configured one, and
# a bare `smd stop` left its 7 dumphfdl running because orphans were filtered
# out silently.  A bulk stop now stops a RUNNING orphan too, and says so.
def _stop_orphans(monkeypatch, argv, *, orphan_active, only=None):
    units = [_unit("radiod@X.service", "ka9q-radio"),
             _unit("hfdl-recorder@X-status.local.service", "hfdl-recorder"),
             SimpleNamespace(unit="hfdl-recorder@old.service", component="hfdl-recorder",
                             kind="service", orphaned=True, instance="old")]
    calls, warned = [], []

    def fake_run(argv, sudo=False, **kw):
        calls.append(list(argv))
        if argv[:2] == ["systemctl", "is-active"]:
            unit = argv[-1]
            if unit == "hfdl-recorder@old.service" and not any(
                    c[:2] == ["systemctl", "stop"] and unit in c for c in calls[:-1]):
                return SimpleNamespace(returncode=0 if orphan_active else 3, stdout="", stderr="")
            return SimpleNamespace(returncode=3, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(smd, "_need_root", lambda verb: False)
    monkeypatch.setattr(smd, "_load_topology", lambda p: {"components": {}})
    monkeypatch.setattr(smd, "_resolve_only_list", lambda *a, **k: only)
    monkeypatch.setattr(smd, "_enabled_components", lambda t, o: ["c"])
    monkeypatch.setattr(smd, "resolve_units", lambda a, b: list(units))
    monkeypatch.setattr(smd, "_HAS_SIGMOND_LIB", False)
    monkeypatch.setattr(smd, "_augment_stop_list_with_timer_services", lambda names: names)
    monkeypatch.setattr(smd, "_run", fake_run)
    monkeypatch.setattr(smd, "_warn", lambda m, *a, **k: warned.append(m))
    for name in ("_ok", "_err", "_info", "_heading"):
        monkeypatch.setattr(smd, name, lambda *a, **k: None)
    args = smd._build_parser().parse_args(argv)
    args.topology = None
    assert smd._cmd_stop_enabled(args) == 0
    stopped = [u for c in calls if c[:2] == ["systemctl", "stop"] for u in c[2:]]
    return stopped, warned


def test_bulk_stop_also_stops_a_running_orphan_and_warns(monkeypatch):
    stopped, warned = _stop_orphans(monkeypatch, ["stop"], orphan_active=True)
    assert "hfdl-recorder@old.service" in stopped
    assert any("hfdl-recorder@old" in w and "smd admin instance remove hfdl-recorder old" in w
               for w in warned)


def test_bulk_stop_leaves_an_inactive_orphan_alone(monkeypatch):
    stopped, warned = _stop_orphans(monkeypatch, ["stop"], orphan_active=False)
    assert "hfdl-recorder@old.service" not in stopped
    assert not warned


def test_named_stop_never_touches_orphans(monkeypatch):
    stopped, _ = _stop_orphans(monkeypatch, ["stop", "hfdl-recorder"], orphan_active=True,
                               only=["hfdl-recorder"])
    assert "hfdl-recorder@old.service" not in stopped


# Release ladder v3.100, nested test 2026-12-21: first-run bring-up runs
# `smd start --components hamsci-physics`, which took the batch path since the
# default changed.  hamsci-physics-vtec carries ConditionPathExists=gnss-vtec.toml;
# with no VTEC GNSS systemd skips it (rc 0, inactive, ConditionResult=no), and the
# batch read that as a failed start.  Bring-up reported INCOMPLETE on every station
# without the GNSS, and the nest refused the image.
def _batch_run(states, cond):
    """fake _run: `is-active` from ``states``; `show -p ConditionResult` from
    ``cond``; the start itself succeeds."""
    calls = []

    def run(argv, sudo=False, **kw):
        calls.append(list(argv))
        if argv[:2] == ["systemctl", "is-active"]:
            return SimpleNamespace(returncode=0 if states[argv[-1]] else 3,
                                   stdout="", stderr="")
        if argv[:2] == ["systemctl", "show"]:
            return SimpleNamespace(returncode=0, stderr="",
                                   stdout=f"ConditionResult={cond.get(argv[2], 'yes')}\n")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    run.calls = calls
    return run


def test_batch_start_counts_a_condition_skip_as_no_failure(monkeypatch):
    run = _batch_run({"hamsci-physics-fusion.service": True,
                      "hamsci-physics-vtec.service": False},
                     {"hamsci-physics-vtec.service": "no"})
    monkeypatch.setattr(smd, "_run", run)
    assert smd._systemctl_batch("start", ["hamsci-physics-fusion.service",
                                          "hamsci-physics-vtec.service"]) == []


def test_batch_start_still_fails_a_unit_that_did_not_start(monkeypatch):
    run = _batch_run({"psk-recorder@X.service": False}, {})
    monkeypatch.setattr(smd, "_run", run)
    bad = smd._systemctl_batch("start", ["psk-recorder@X.service"])
    assert [u for u, _ in bad] == ["psk-recorder@X.service"]


def test_batch_stop_never_asks_about_conditions(monkeypatch):
    run = _batch_run({"psk-recorder@X.service": True}, {})
    monkeypatch.setattr(smd, "_run", run)
    bad = smd._systemctl_batch("stop", ["psk-recorder@X.service"])
    assert [u for u, _ in bad] == ["psk-recorder@X.service"]
    assert not any(c[:2] == ["systemctl", "show"] for c in run.calls)
