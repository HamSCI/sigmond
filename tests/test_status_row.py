"""The sigmondb.station_status row the five-minute tick queues."""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import pytest

from sigmond import heartbeat_schema, status_row, status_slow

COLUMNS = {
    "time", "reporter_id", "station", "host_key", "role", "rx_call", "rx_grid",
    "uptime_s", "interval_sec", "verdict", "reason", "blocks_json",
    "services_json", "devices_json", "clients_json", "timing_json",
    "uploads_json", "schema_version"}


def _coord(call="AC0G-B4", grid="EM38ww"):
    return SimpleNamespace(
        station=SimpleNamespace(designator=call),
        heartbeat=SimpleNamespace(station=call),
        host=SimpleNamespace(call=call, grid=grid, lat=0.0, lon=0.0))


def _rx888():
    return {"type": "rx888", "model": "RX888 mk2", "state": "ok"}


def _env(verdict="VALID", n_units=2, **over):
    blocks = {n: {"verdict": "VALID", "reason": "ok", "age_s": None}
              for n in heartbeat_schema.BLOCK_NAMES}
    blocks["doctor"] = {"verdict": verdict, "reason": "findings", "age_s": 600,
                        "data": {"big": "x" * 5000}}
    blocks["resources"]["data"] = {"services": {"units": {
        f"u{i}.service": {"auto_restarts": i, "manual_restarts": 0,
                          "peak_bytes": 1, "memcg_oom": 0}
        for i in range(n_units)}}}
    blocks["timing"]["data"] = {"tier": "T6", "sigma_ns": 40,
                                "t6_authority_state": "locked",
                                "junk": "y" * 3000}
    blocks["uploads"]["data"] = {
        "pipelines": [{"name": "p1", "deliverable_count": 0,
                       "dead_letter_count": 0, "arrival": {"big": "z" * 2000}}],
        "cursors": [{"source_id": "sqlite:sigmondb.station_status@sigmond",
                     "dest_id": "wsprdaemon-tar-sftp:p1", "table_name": "sigmondb.station_status",
                     "last_ack": "2026-12-23T00:00:00Z", "cursor_len": 12,
                     "superseded_by": []}]}
    env = {"kind": "heartbeat", "station": "AC0G-B4", "callsign": "AC0G",
           "grid": "EM38ww", "emitted_at": "2026-12-23T12:00:00Z",
           "interval_sec": 300, "uptime_s": 1234,
           "rollup": {"verdict": verdict, "reason": "doctor: findings"},
           "blocks": blocks}
    env.update(over)
    return env


def _big_env():
    return _env(n_units=400)


class _NoopWriter:
    is_noop = True


def _row():
    return status_row.build(_env(), coord=_coord(), devices=[], clients={})


def test_row_columns_and_identity():
    row = status_row.build(_env(verdict="INVALID"), coord=_coord("AC0G-B4", "EM38ww"),
                           devices=[_rx888()], clients={"wspr-recorder": "active"})
    assert row["reporter_id"] == row["station"] == row["rx_call"] == "AC0G-B4"
    assert row["verdict"] == "WORKING" and row["interval_sec"] == 300
    assert row["schema_version"] == 1 and row["rx_grid"] == "EM38ww"
    assert json.loads(row["blocks_json"])["doctor"]["age_s"] == 600
    assert json.loads(row["blocks_json"])["timing"]["age_s"] is None
    assert row["time"] == "2026-12-23T12:00:00Z"
    assert json.loads(row["clients_json"]) == {"wspr-recorder": "active"}


def test_row_key_set_is_exactly_the_design_columns():
    assert set(_row()) == COLUMNS


def test_verdict_is_the_condition_and_not_the_rollup():
    for v in heartbeat_schema.VERDICTS:         # the doctor block and the rollup
        row = status_row.build(_env(verdict=v), coord=_coord(), devices=[_rx888()], clients={})
        assert row["verdict"] == "WORKING"
        assert json.loads(row["blocks_json"])["doctor"]["verdict"] == v
    row = status_row.build(_env(), coord=_coord(), clients={},
                           devices=[{"type": "rx888", "model": "RX888", "state": "absent"}])
    assert (row["verdict"], row["reason"]) == ("NOT_RECORDING", "RX888 missing")


def test_housekeeping_rides_beside_the_blocks():
    env = _env(verdict="INVALID")
    env["blocks"]["doctor"]["data"] = {"findings": [{"kind": "ownership"}, {"kind": "untracked"}]}
    row = status_row.build(env, coord=_coord(), devices=[_rx888()], clients={})
    assert row["verdict"] == "WORKING"
    assert json.loads(row["blocks_json"])["housekeeping"] == {"n": 2, "reason": "ownership, untracked"}


def test_row_size_under_8kb():
    row = status_row.build(_big_env(), coord=_coord(), devices=[_rx888()] * 300,
                           clients={}, )
    assert len(json.dumps(row)) < 8192
    assert len(json.dumps(status_row.build(_env(), coord=_coord(), devices=[],
                                           clients={}))) < 8192


def test_services_reduced():
    s = json.loads(_row()["services_json"])
    assert set(s["u1.service"]) == {"state", "restarts_24h"}


def test_noop_sink_returns_false():
    assert status_row.insert(_row(), writer=_NoopWriter()) is False


def test_insert_true_when_buffer_drains():
    class W:
        is_noop = False
        buffered = 0
        rows = []
        def insert(self, r): self.rows += r
        def flush(self): pass
    w = W()
    assert status_row.insert(_row(), writer=w) is True and len(w.rows) == 1


def _boom(*a, **k):
    raise AssertionError("the tick spawned a subprocess")


def test_row_path_spawns_no_subprocess(monkeypatch, tmp_path):
    import os
    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(os, "system", _boom)
    monkeypatch.setattr(os, "popen", _boom)
    row = status_row.tick_row(_env(), coord=_coord(), receivers=[],
                              slow_path=tmp_path / "none.json", now=1.0)
    assert set(row) == COLUMNS
    assert json.loads(row["clients_json"]) == {}


def test_tick_row_reads_cached_clients(tmp_path):
    p = tmp_path / "slow.json"
    p.write_text(json.dumps({"written_at": 1000.0, "blocks": {},
                             "clients": {"a": "failed"}}))
    row = status_row.tick_row(_env(), coord=_coord(), receivers=[],
                              slow_path=p, now=1100.0)
    assert json.loads(row["clients_json"]) == {"a": "failed"}


def test_slow_run_caches_clients(tmp_path, monkeypatch):
    monkeypatch.setattr(status_slow, "_live_clients", lambda: {"c": "active"})
    from sigmond import heartbeat as HB
    monkeypatch.setattr(HB, "default_readers", lambda *a, **k: {})
    monkeypatch.setattr(HB, "_assemble_block",
                        lambda n, r: {"verdict": "VALID", "reason": "", "age_s": None})
    p = tmp_path / "s.json"
    status_slow.run(5.0, path=p)
    assert status_slow.cached_clients(10.0, path=p) == {"c": "active"}
    assert status_slow.cached_clients(99999.0, path=p) == {}


def test_uploads_newest_ack_matches_the_cursor_by_dest_id():
    cur = lambda dest, ack: {"source_id": "sqlite:sigmondb.station_status@sigmond",
                             "dest_id": dest, "table_name": "sigmondb.station_status",
                             "last_ack": ack, "cursor_len": 3, "superseded_by": []}
    env = {"blocks": {"uploads": {"data": {
        "pipelines": [{"name": "sigmond-status", "deliverable_count": 2, "dead_letter_count": 0},
                      {"name": "other", "deliverable_count": 0, "dead_letter_count": 0}],
        "cursors": [cur("wsprdaemon-tar-sftp:sigmond-status", "2026-12-23T11:00:00Z"),
                    cur("wsprdaemon-tar-sftp:sigmond-status", "2026-12-23T12:00:00Z"),
                    cur("wsprdaemon-tar-sftp:elsewhere", "2026-12-23T13:00:00Z")]}}}}
    out = status_row._uploads(env)
    assert out["sigmond-status"]["newest_ack"] == "2026-12-23T12:00:00Z"
    assert out["other"]["newest_ack"] is None
