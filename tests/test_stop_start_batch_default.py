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
