"""The station report's pipeline (2026-12-08 plan, B5).

The daily drift row is the station's own report: it files under the
station designator, needs no reporter id, renders in both manifest forms,
and no sink switch holds it.  ``[fleet] participate = false`` renders it
nowhere (drift.json is still written on the station).
"""
from __future__ import annotations

import sys
import tomllib
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))
sys.path.insert(0, str(HERE))

from sigmond import uploader_manifest as um  # noqa: E402
from sigmond.coordination import (Coordination, Fleet, Station,  # noqa: E402
                                  Uploads)
import render_forms_driver as drv  # noqa: E402

DRIFT = frozenset({"sigmondb-tar", "sigmondb-station-drift"})
GATE = DRIFT | {"gate"}
NAME = um.DRIFT_PIPELINE


def _by(text):
    return {p["name"]: p for p in tomllib.loads(text).get("pipeline", [])}


def _legacy_by(text):
    data = tomllib.loads(text)
    return {p["name"]: p for p in data.get("pipeline", [])}


def test_no_reporter_call_needed():
    # A radio host: no call, no reporter id, no instances.
    coord = Coordination(station=Station(designator="AC0G-B1"))
    p = um.drift_pipeline(coord, DRIFT)
    assert p is not None
    assert p["transport"]["receiver"] == "AC0G-B1"


def test_files_under_the_designator_not_the_reporter_call():
    coord = drv.coordination("upload")
    coord.station = Station(designator="AC0G-B4", uploader_call="AC0G/B4")
    p = um.drift_pipeline(coord, DRIFT)
    assert p["transport"]["receiver"] == "AC0G-B4"


def test_accepts_schema_1_and_2():
    coord = Coordination(station=Station(designator="AC0G-B1"))
    p = um.drift_pipeline(coord, DRIFT)
    assert p["source"]["accepted_schema_versions"] == [1, 2]


def test_still_needs_the_uploader_features():
    coord = Coordination(station=Station(designator="AC0G-B1"))
    for feats in (None, frozenset(), frozenset({"sigmondb-tar"})):
        assert um.drift_pipeline(coord, feats) is None


def test_participate_false_renders_no_sigmond_pipeline():
    coord = drv.coordination("upload")
    coord.fleet = Fleet(participate=False)
    assert um.drift_pipeline(coord, DRIFT) is None
    assert um.heartbeat_pipeline(coord) is None
    assert um.sigmond_pipeline_file(coord, GATE) is None


def _legacy(tmp_path, mode, features=DRIFT, coord_edit=None):
    if coord_edit is None:
        legacy, sfile = drv.render(um, tmp_path / mode, mode,
                                   forms=dict(features=features,
                                              marker_stands=False))
        assert sfile is None
        return _legacy_by(legacy)
    orig = drv.coordination

    def patched(m, **kw):
        c = orig(m, **kw)
        coord_edit(c)
        return c
    drv.coordination = patched
    try:
        legacy, _ = drv.render(um, tmp_path / mode, mode,
                               forms=dict(features=features,
                                          marker_stands=False))
    finally:
        drv.coordination = orig
    return _legacy_by(legacy)


def test_legacy_form_renders_the_report(tmp_path):
    by = _legacy(tmp_path, "upload")
    assert NAME in by
    assert by[NAME]["source"]["accepted_schema_versions"] == [1, 2]


def test_legacy_form_without_the_features_has_no_report(tmp_path):
    assert NAME not in _legacy(tmp_path, "upload", features=frozenset())


def test_sink_off_still_ships_the_report_and_clients_ship_nothing(tmp_path):
    """Design item 3: the sink switch governs client producers only."""
    # Legacy form, [uploads] mode = discard (the site switch at off): every
    # client pipeline acks without sending; the report keeps its transport.
    by = _legacy(tmp_path, "discard")
    clients = [p for n, p in by.items() if n not in (NAME, "heartbeat")]
    assert clients and all(p.get("discard") is True for p in clients)
    assert NAME in by and "discard" not in by[NAME]
    assert by[NAME]["transport"]["type"] == "wsprdaemon_tar"
    # Legacy hold: no client pipeline at all, the report still there.
    by = _legacy(tmp_path, "hold")
    assert set(by) == {NAME, "heartbeat"}
    # Gate form: the switches live in sinks/; the report sits in
    # pipelines.d/sigmond.toml with governed = false, out of their reach.
    legacy, sfile = drv.render(um, tmp_path / "gate", "discard",
                               forms=dict(features=GATE, marker_stands=True))
    assert NAME not in _legacy_by(legacy)
    p = _by(sfile)[NAME]
    assert p["governed"] is False and "discard" not in p


def test_legacy_form_participate_false_renders_neither(tmp_path):
    by = _legacy(tmp_path, "upload",
                 coord_edit=lambda c: setattr(c, "fleet", Fleet(participate=False)))
    assert NAME not in by and "heartbeat" not in by
    assert any(n.startswith("wspr") or n.startswith("psk") for n in by)


def test_hs_uploader_ships_schema_1_and_2_rows_unchanged(tmp_path):
    """hs-uploader needs no change for schema 2: its sqlite source, built
    from this pipeline's source block, selects both versions.  Cross-repo:
    skipped without an hs-uploader checkout beside this one."""
    import importlib
    import pytest
    src = HERE.parent.parent / "hs-uploader" / "src"
    if not (src / "hs_uploader" / "sources" / "sqlite.py").is_file():
        pytest.skip("no hs-uploader checkout beside this one")
    sys.path.insert(0, str(src))
    try:
        sq = importlib.import_module("hs_uploader.sources.sqlite")
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"hs_uploader not importable here: {exc}")
    finally:
        sys.path.remove(str(src))
    from sigmond.hamsci_sink import _bundled as bw
    db = tmp_path / "sink.db"
    for v in (1, 2, 3):
        w = bw.Writer("sigmondb", "station_drift", schema_version=v,
                      producer="sigmond", batch_rows=1,
                      config=bw.SqliteConfig(path=str(db)),
                      sinks_dir=tmp_path / "no-sinks",
                      marker=tmp_path / "no-marker")
        w.insert([{"time": f"2026-12-08T00:00:0{v}Z", "reporter_id": "AC0G-B1",
                   "schema_version": v}])
        w.flush()
        w.close()
    spec = um.drift_pipeline(Coordination(station=Station(designator="AC0G-B1")),
                             DRIFT)["source"]
    s = sq.SqliteSource(spec["database"], spec["table"],
                        accepted_schema_versions=spec["accepted_schema_versions"],
                        producer=spec["producer"],
                        config=sq._ConnectionConfig(path=str(db)))
    got = []
    for batch in s.iter_batches(s.initial_cursor() or b"", 100):
        got += [r.columns for r in batch.records]
    s.close()
    versions = sorted(c.get("schema_version") for c in got)
    assert versions == [1, 2], got
