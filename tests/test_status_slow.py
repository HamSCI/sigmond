"""The hourly slow job and the five-minute tick that reads its cache."""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import pytest

from sigmond import heartbeat as HB
from sigmond import heartbeat_schema, status_slow

NOW = 1_800_000_000.0


def _boom(*a, **k):
    raise AssertionError("the tick spawned a subprocess")


def _write_slow(tmp_path, written_at, **blocks):
    p = tmp_path / "status-slow.json"
    p.write_text(json.dumps({"written_at": written_at, "blocks": blocks}))
    return p


def _cfg():
    return {"station": "T1", "callsign": "N0CALL", "grid": "EM38ww",
            "interval_sec": 300}


def _paths(tmp_path):
    t = str(tmp_path)
    # A station with hf-timestd and a radiod, so gaps and integrity apply.
    (tmp_path / "timestd").mkdir()
    (tmp_path / "conf").mkdir()
    (tmp_path / "conf" / "radiod@x.conf").write_text("")
    return HB.HeartbeatPaths(
        base=t, manifest_path=t + "/none", authority_json=t + "/none",
        gap_tsv=t + "/none", integrity_dir=t + "/integrity",
        watermarks_db=t + "/none", hs_uploader_src=t + "/none",
        spool_dir=t + "/spool", drift_json=t + "/none",
        hf_timestd_dir=t + "/timestd", radio_conf_dir=t + "/conf")


def test_cached_blocks_missing_file(tmp_path):
    b = status_slow.cached_blocks(NOW, path=tmp_path / "none.json")
    assert {v["verdict"] for v in b.values()} == {"INDETERMINATE"}
    assert b["doctor"]["reason"] == "no hourly check yet"


def test_cached_blocks_stale(tmp_path):
    p = _write_slow(tmp_path, written_at=NOW - 7201,
                    doctor={"verdict": "VALID", "reason": ""})
    assert status_slow.cached_blocks(NOW, path=p)["doctor"]["reason"] == "hourly check stale"


def test_cached_blocks_fresh_carries_age(tmp_path):
    p = _write_slow(tmp_path, written_at=NOW - 600,
                    doctor={"verdict": "INVALID", "reason": "2 findings"})
    d = status_slow.cached_blocks(NOW, path=p)["doctor"]
    assert (d["verdict"], d["age_s"]) == ("INVALID", 600)


def test_tick_spawns_no_subprocess(monkeypatch, tmp_path):
    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    monkeypatch.setattr(os, "system", _boom)
    monkeypatch.setattr(os, "popen", _boom)
    env = HB.assemble(NOW, _cfg(), HB.default_readers(_paths(tmp_path), slow=True))
    assert set(env["blocks"]) == set(heartbeat_schema.BLOCK_NAMES)


def test_run_writes_atomically_and_round_trips(tmp_path):
    p = tmp_path / "sub" / "status-slow.json"
    doc = status_slow.run(NOW, path=p, paths=_paths(tmp_path),
                          doctor_reader=lambda: (True, []))
    assert set(doc["blocks"]) == {"versions", "manifest", "uploads", "doctor"}
    assert json.loads(p.read_text())["written_at"] == NOW
    assert [x.name for x in p.parent.iterdir()] == ["status-slow.json"]
    assert status_slow.cached_blocks(NOW + 60, path=p)["doctor"]["age_s"] == 60


def test_slow_timer_unit_cadence():
    text = (Path(__file__).resolve().parents[1] / "systemd" / "sigmond-status-slow.timer").read_text()
    for line in ("OnBootSec=2min", "OnCalendar=hourly",
                 "RandomizedDelaySec=10min", "Persistent=true"):
        assert line in text.splitlines()
