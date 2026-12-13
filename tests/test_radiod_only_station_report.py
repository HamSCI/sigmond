"""A radiod-only host reports for itself (2026-12-08 plan, B6).

It gets hs-uploader (align installs it, the role allows it), a manifest
holding only sigmond's own pipelines, and an uploader identity named by the
station designator.  It still runs no client.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import sys
import tomllib
from pathlib import Path
from unittest import mock

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "lib"))
sys.path.insert(0, str(HERE))

from sigmond import align, station_role  # noqa: E402
from sigmond import uploader_manifest as um  # noqa: E402
from sigmond.coordination import (Coordination, Fleet, Heartbeat, Host,  # noqa: E402
                                  Station, Uploads)
import render_forms_driver as drv  # noqa: E402

DRIFT = frozenset({"sigmondb-tar", "sigmondb-station-drift"})
GATE = DRIFT | {"gate"}


@pytest.fixture
def radiod_only(tmp_path, monkeypatch):
    p = tmp_path / "station-role"
    p.write_text("radiod-only\n")
    monkeypatch.setattr(station_role, "ROLE_PATH", p)


# ---- the role and align ----------------------------------------------------

def test_hs_uploader_is_allowed_on_radiod_only():
    assert station_role.refusal("hs-uploader", station_role.RADIOD_ONLY) is None
    assert station_role.refusal("wspr-recorder", station_role.RADIOD_ONLY)


def test_align_installs_a_missing_hs_uploader_on_any_station():
    install, why = align.missing_decision("hs-uploader", enabled=set(),
                                          install_missing=False)
    assert install is True and "report" in why
    # Other components keep the KJ6MKI rule.
    assert align.missing_decision("hf-tec", enabled=set(),
                                  install_missing=False)[0] is False


# ---- the manifest ----------------------------------------------------------

def _coord(**kw):
    c = Coordination(host=Host(call="AC0G", grid="EM38ww"),
                     station=Station(designator="AC0G-B1"),
                     heartbeat=Heartbeat(enabled=True, station="AC0G-B1",
                                         host="hb.example.org"))
    for k, v in kw.items():
        setattr(c, k, v)
    return c


def _no_probe(*a, **k):
    raise AssertionError("a radiod-only render asked the daemon's venv")


def _render(tmp_path, mode="upload", features=DRIFT, marker=False, coord=None):
    """Render as drv.render does, with every client declaring pipelines:
    a radiod-only render must still render none of them."""
    paths = {}
    for client, body in drv.BODIES.items():
        p = tmp_path / f"{client}.toml"
        p.write_text(body)
        paths[client] = p
    coord = coord or _coord(uploads=Uploads(mode=mode,
                                            enabled=(mode == "upload")))
    with mock.patch.object(um, "list_instances", return_value=[]), \
         mock.patch.object(um, "host_key_file", return_value="/k"), \
         mock.patch.object(um, "find_deploy_toml", side_effect=paths.get), \
         mock.patch.object(um, "hs_uploader_store_version", side_effect=_no_probe), \
         mock.patch.object(um, "hs_uploader_supports_discard", return_value=True):
        return um.generate_forms(drv._Topo(drv.BODIES), coord,
                                 features=features, marker_stands=marker,
                                 store_version=2)


def _names(text):
    return {p["name"] for p in tomllib.loads(text).get("pipeline", [])}


def test_radiod_only_legacy_manifest_holds_only_sigmond_pipelines(
        tmp_path, radiod_only):
    r = _render(tmp_path)
    assert _names(r.legacy_text) == {"heartbeat", um.DRIFT_PIPELINE}
    assert tomllib.loads(r.legacy_text)["identity"]["call"] == "AC0G-B1"


def test_radiod_only_gate_form_renders_no_client_pipeline(tmp_path, radiod_only):
    r = _render(tmp_path, features=GATE, marker=True)
    assert _names(r.legacy_text) == set()
    assert tomllib.loads(r.legacy_text)["identity"]["call"] == "AC0G-B1"
    assert _names(r.sigmond_file) == {"heartbeat", um.DRIFT_PIPELINE}


def test_full_host_still_renders_its_clients_under_the_reporter_call(tmp_path):
    r = _render(tmp_path)
    names = _names(r.legacy_text)
    assert um.DRIFT_PIPELINE in names and len(names) > 2
    assert tomllib.loads(r.legacy_text)["identity"]["call"] == "AC0G"


# ---- smd apply and smd align -----------------------------------------------

def _load_smd():
    spec = importlib.util.spec_from_loader("smd_mod_b6", loader=None)
    smd = importlib.util.module_from_spec(spec)
    smd.__dict__["__file__"] = "bin/smd"
    src = REPO / "bin" / "smd"
    with mock.patch.dict(os.environ, {"SIGMOND_NO_VENV_REEXEC": "1"}):
        exec(compile(src.read_text(), str(src), "exec"), smd.__dict__)
    return smd


@pytest.fixture(scope="module")
def smd():
    return _load_smd()


def _coord_participating(on=True):
    return Coordination(station=Station(designator="AC0G-B1"),
                        fleet=Fleet(participate=on))


def test_apply_writes_the_manifest_on_radiod_only(smd, radiod_only, monkeypatch):
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: _coord_participating())
    with mock.patch.object(smd, "_apply_uploader_manifest",
                           return_value=True) as m:
        assert smd._apply_uploads_step(dry_run=False) is True
    m.assert_called_once_with()


def test_apply_skips_the_manifest_when_the_station_opted_out(
        smd, radiod_only, monkeypatch):
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: _coord_participating(False))
    # Rewritten without the report (review L6), the daemon not enabled.
    with mock.patch.object(smd, "_apply_uploader_manifest",
                           return_value=True) as m:
        assert smd._apply_uploads_step(dry_run=False) is True
    m.assert_called_once_with(enable=False)


def test_align_station_uploader_on_radiod_only(smd, radiod_only, monkeypatch):
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: _coord_participating())
    monkeypatch.setattr("sigmond.uploader_manifest.hs_uploader_installed",
                        lambda *a, **k: True)
    with mock.patch.object(smd, "_apply_uploader_manifest",
                           return_value=True) as m:
        smd._align_station_uploader()
    m.assert_called_once_with()


def test_align_station_uploader_leaves_a_full_host_alone(smd, tmp_path,
                                                         monkeypatch):
    monkeypatch.setattr(station_role, "ROLE_PATH", tmp_path / "absent")
    with mock.patch.object(smd, "_apply_uploader_manifest") as m:
        smd._align_station_uploader()
    m.assert_not_called()


def test_align_provisions_the_sink_before_installing_hs_uploader(
        smd, radiod_only, monkeypatch):
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: _coord_participating())
    monkeypatch.setattr("sigmond.uploader_manifest.hs_uploader_installed",
                        lambda *a, **k: False)
    monkeypatch.setattr(smd.os, "geteuid", lambda: 0)
    calls = []
    monkeypatch.setattr("sigmond.bringup.provision_sink",
                        lambda *a, **k: calls.append(1) or (True, "ok"))
    smd._align_station_sink()
    assert calls == [1]


def test_align_sink_untouched_once_hs_uploader_is_there(smd, radiod_only,
                                                        monkeypatch):
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: _coord_participating())
    monkeypatch.setattr("sigmond.uploader_manifest.hs_uploader_installed",
                        lambda *a, **k: True)
    monkeypatch.setattr(smd.os, "geteuid", lambda: 0)
    with mock.patch("sigmond.bringup.provision_sink") as run:
        smd._align_station_sink()
    run.assert_not_called()


def test_align_sink_needs_root(smd, radiod_only, monkeypatch):
    monkeypatch.setattr(smd.os, "geteuid", lambda: 1000)
    with mock.patch("sigmond.bringup.provision_sink") as run:
        smd._align_station_sink()
    run.assert_not_called()


def test_align_apply_runs_sink_then_apply_then_uploader_then_report(
        smd, monkeypatch):
    order = []
    monkeypatch.setattr(smd, "_align_station_sink", lambda: order.append("sink"))
    monkeypatch.setattr(smd, "_align_apply",
                        lambda a: order.append("apply") or 0)
    monkeypatch.setattr(smd, "_align_station_uploader",
                        lambda: order.append("uploader"))
    monkeypatch.setattr(smd, "_align_refresh_drift",
                        lambda a: order.append("report"))
    args = argparse.Namespace(apply=True, report=False, json=False,
                              verify=False, accept=None, reason=None,
                              test=False, until=None, release=None)
    assert smd.cmd_align(args) == 0
    assert order == ["sink", "apply", "uploader", "report"]


def test_bringup_shares_the_sink_command():
    from sigmond import bringup
    src = Path(bringup.__file__).read_text()
    assert "argv=SINK_PROVISION_ARGV" in src
