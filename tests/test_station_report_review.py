"""Review fixes for the station report (2026-12-08).

M3: a station writes schema 2 only when its installed hs-uploader manifest
accepts 2 for station_drift; otherwise a schema-1 row, so an `smd update`
that only pulls code never stalls the pipeline on stale-schema.
L6: [fleet] participate = false never installs hs-uploader implicitly, and
a radiod-only host that opts out rewrites its manifest without the report.
L7: a designator carries no '_' (the server reads KFS_EM38 as call+grid).
Cosmetic: a bootloader RX888 is one card, not also an absent serial.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "lib"))

from sigmond import align, station_role  # noqa: E402
from sigmond.coordination import (DESIGNATOR_RE, Coordination, Fleet,  # noqa: E402
                                  Host, Station, normalize_designator)
from sigmond.drift import instruments as ins  # noqa: E402
from sigmond.drift import publish  # noqa: E402
from sigmond.drift.model import Report  # noqa: E402

SCHEMA1 = {"time", "reporter_id", "host_key", "hostname", "receivers_json",
           "release", "baseline", "n_fault", "n_drift", "n_accepted",
           "counts_json", "faults_json", "reminders_json", "schema_version"}


# ---- M3: the installed manifest decides the row's schema -------------------

def _pipeline(accepted, table="station_drift"):
    return (f'[[pipeline]]\nname = "sigmond-sigmondb-drift"\n'
            f'[pipeline.source]\ntype = "sqlite"\ndatabase = "sigmondb"\n'
            f'table = "{table}"\naccepted_schema_versions = {accepted}\n')


def test_schema_2_when_the_legacy_manifest_accepts_it(tmp_path):
    m = tmp_path / "pipelines.toml"
    m.write_text(_pipeline("[1, 2]"))
    assert publish.row_schema([m, tmp_path / "none.toml"]) == 2


def test_schema_2_when_pipelines_d_accepts_it(tmp_path):
    m = tmp_path / "pipelines.toml"
    m.write_text(_pipeline("[1]", table="spots"))
    d = tmp_path / "sigmond.toml"
    d.write_text(_pipeline("[1, 2]"))
    assert publish.row_schema([m, d]) == 2


def test_schema_1_when_the_installed_manifest_accepts_only_1(tmp_path):
    m = tmp_path / "pipelines.toml"
    m.write_text(_pipeline("[1]"))
    assert publish.row_schema([m]) == 1


def test_schema_1_without_a_manifest_or_with_a_broken_one(tmp_path):
    assert publish.row_schema([tmp_path / "none.toml"]) == 1
    bad = tmp_path / "bad.toml"
    bad.write_text("[[pipeline\n")
    assert publish.row_schema([bad]) == 1


def _report():
    return Report(station="AC0G-B4", release="v3.96", baseline="blessed",
                  generated_at="2026-12-08T00:00:00Z")


def _mid(tmp_path):
    p = tmp_path / "mid"
    p.write_text("abc\n")
    return p


def test_a_schema_1_row_has_only_the_old_columns(tmp_path):
    coord = Coordination(host=Host(call="AC0G", grid="EM38ww"),
                         station=Station(designator="AC0G-B4"))
    row = publish.build_row(_report(), machine_id=_mid(tmp_path), coord=coord,
                            receivers=[], hostname="b4", instruments=[],
                            versions={}, clients={}, role="full",
                            schema_version=1, legacy_name="AC0G/B4")
    assert set(row) == SCHEMA1 and row["schema_version"] == 1
    # Filed under the name the old manifest's tar uses, as schema 1 was.
    assert row["reporter_id"] == "AC0G/B4"
    rx = json.loads(row["receivers_json"])
    assert all("instrument" not in r for r in rx)


class _W:
    is_noop = False
    buffered = 0

    def __init__(self):
        self.rows = []

    def insert(self, rows):
        self.rows += rows

    def flush(self):
        pass


@pytest.mark.parametrize("accepted,want", [("[1, 2]", 2), ("[1]", 1)])
def test_publish_writes_the_schema_the_manifest_accepts(tmp_path, monkeypatch,
                                                         accepted, want):
    m = tmp_path / "pipelines.toml"
    m.write_text(_pipeline(accepted))
    monkeypatch.setattr(publish, "manifest_files", lambda: [m])
    made = {}
    w = _W()

    def make_writer(schema_version=publish.SCHEMA_VERSION):
        made["v"] = schema_version
        return w
    monkeypatch.setattr(publish, "make_writer", make_writer)
    monkeypatch.setattr(publish, "_legacy_name", lambda coord: "AC0G/B4")
    for name in ("_live_instruments", "_live_versions", "_live_clients"):
        monkeypatch.setattr(publish, name, lambda *a, **k: {})
    coord = Coordination(station=Station(designator="AC0G-B4"))
    assert publish.publish(_report(), path=tmp_path / "drift.json",
                           machine_id=_mid(tmp_path), coord=coord,
                           receivers=[], hostname="b4")
    assert made["v"] == want
    assert w.rows[0]["schema_version"] == want
    assert ("station" in w.rows[0]) is (want == 2)


# ---- L6: participate -------------------------------------------------------

def test_hs_uploader_not_implicit_when_the_station_opted_out():
    install, _ = align.missing_decision("hs-uploader", enabled=set(),
                                        install_missing=False,
                                        participate=False)
    assert install is False
    assert align.missing_decision("hs-uploader", enabled=set(),
                                  install_missing=False)[0] is True


def _load_smd():
    spec = importlib.util.spec_from_loader("smd_mod_review", loader=None)
    smd = importlib.util.module_from_spec(spec)
    smd.__dict__["__file__"] = "bin/smd"
    src = REPO / "bin" / "smd"
    with mock.patch.dict(os.environ, {"SIGMOND_NO_VENV_REEXEC": "1"}):
        exec(compile(src.read_text(), str(src), "exec"), smd.__dict__)
    return smd


@pytest.fixture(scope="module")
def smd():
    return _load_smd()


@pytest.fixture
def radiod_only(tmp_path, monkeypatch):
    p = tmp_path / "station-role"
    p.write_text("radiod-only\n")
    monkeypatch.setattr(station_role, "ROLE_PATH", p)


def test_align_missing_notes_pass_participate(smd, monkeypatch):
    import argparse
    monkeypatch.setattr(smd, "_station_participates", lambda: False)
    monkeypatch.setattr(smd, "_load_topology", lambda p: None)
    monkeypatch.setattr(smd, "_enabled_components", lambda t: [])
    plan = [align.Item("hs-uploader", "missing", None, "a" * 40)]
    _, skip = smd._align_missing_notes(plan, argparse.Namespace())
    assert skip == {"hs-uploader"}


def test_radiod_only_opt_out_rewrites_without_enabling(smd, radiod_only,
                                                       monkeypatch):
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: Coordination(fleet=Fleet(participate=False)))
    with mock.patch.object(smd, "_apply_uploader_manifest",
                           return_value=True) as m:
        assert smd._apply_uploads_step(dry_run=False) is True
    m.assert_called_once_with(enable=False)


def test_align_radiod_only_opt_out_rewrites_without_enabling(smd, radiod_only,
                                                             monkeypatch):
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: Coordination(fleet=Fleet(participate=False)))
    monkeypatch.setattr("sigmond.uploader_manifest.hs_uploader_installed",
                        lambda *a, **k: True)
    with mock.patch.object(smd, "_apply_uploader_manifest",
                           return_value=True) as m:
        smd._align_station_uploader()
    m.assert_called_once_with(enable=False)


# ---- L7: no '_' in a designator --------------------------------------------

def test_designator_refuses_an_underscore():
    assert DESIGNATOR_RE.fullmatch("AC0G-B1")
    for bad in ("KFS_EM38", "AC0G_B1", "KFS_"):
        assert not DESIGNATOR_RE.fullmatch(bad)
    assert normalize_designator("kfs_em38") == "KFS-EM38"


# ---- cosmetic: a bootloader card counts once -------------------------------

def _usb(root, name, **files):
    d = root / name
    d.mkdir(parents=True)
    for k, v in files.items():
        (d / k).write_text(v + "\n")


def test_bootloader_card_takes_the_place_of_its_absent_serial(tmp_path):
    _usb(tmp_path, "1-1", idVendor="04b4", idProduct="00f3", busnum="1",
         speed="480")
    out = ins.rx888_entries(sysfs_root=tmp_path, radiod_serials={"a": "S1"})
    assert [(e["state"], e["detail"].get("radiod")) for e in out] == [
        ("bootloader", "a")]
