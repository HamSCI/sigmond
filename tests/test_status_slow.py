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


# --- the reporter call: resolved hourly, read by the tick -----------------

from types import SimpleNamespace


def _coord(uploader_call="", host_call="AC0G"):
    return SimpleNamespace(station=SimpleNamespace(uploader_call=uploader_call),
                           host=SimpleNamespace(call=host_call))


def _slow_doc(tmp_path, written_at, **extra):
    p = tmp_path / "status-slow.json"
    p.write_text(json.dumps(dict({"written_at": written_at, "blocks": {}}, **extra)))
    return p


def test_cached_reporter_reads_the_hourly_answer(tmp_path):
    p = _slow_doc(tmp_path, NOW - 600, reporter="AC0G/S")
    assert status_slow.cached_reporter(NOW, _coord(), path=p) == "AC0G/S"


def test_cached_reporter_operator_choice_wins(tmp_path):
    p = _slow_doc(tmp_path, NOW - 600, reporter="AC0G/S")
    assert status_slow.cached_reporter(NOW, _coord("W1AW/5"), path=p) == "W1AW/5"


@pytest.mark.parametrize("how", ["missing", "stale", "garbled", "no-key"])
def test_cached_reporter_falls_back_to_the_host_call(tmp_path, how):
    p = tmp_path / "status-slow.json"
    if how == "stale":
        _slow_doc(tmp_path, NOW - 7201, reporter="AC0G/S")
    elif how == "garbled":
        p.write_text("{nope")
    elif how == "no-key":
        _slow_doc(tmp_path, NOW - 60)
    assert status_slow.cached_reporter(NOW, _coord(), path=p) == "AC0G"


def test_cached_reporter_never_lists_instances(tmp_path, monkeypatch):
    from sigmond import instance
    monkeypatch.setattr(instance, "list_instances", _boom)
    monkeypatch.setattr(subprocess, "run", _boom)
    assert status_slow.cached_reporter(NOW, _coord(), path=tmp_path / "none") == "AC0G"


def test_run_stores_the_reporter_call(tmp_path, monkeypatch):
    from sigmond import uploader_manifest
    seen = []
    monkeypatch.setattr(uploader_manifest, "reporter_call",
                        lambda c: seen.append(c) or "AC0G/S")
    c = _coord()
    p = tmp_path / "sub" / "status-slow.json"
    doc = status_slow.run(NOW, path=p, paths=_paths(tmp_path),
                          doctor_reader=lambda: (True, []), coord=c)
    assert doc["reporter"] == "AC0G/S" and seen == [c]
    assert json.loads(p.read_text())["reporter"] == "AC0G/S"


def test_run_survives_a_failing_reporter_call(tmp_path, monkeypatch):
    from sigmond import uploader_manifest

    def bad(c):
        raise RuntimeError("systemctl gone")
    monkeypatch.setattr(uploader_manifest, "reporter_call", bad)
    doc = status_slow.run(NOW, path=tmp_path / "s.json", paths=_paths(tmp_path),
                          doctor_reader=lambda: (True, []), coord=_coord())
    assert "reporter" not in doc and "doctor" in doc["blocks"]


# --- the whole emit command spawns nothing --------------------------------

def _load_smd():
    import importlib.machinery
    import importlib.util
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    root = Path(__file__).resolve().parents[1]
    loader = importlib.machinery.SourceFileLoader("smd_under_test_tick", str(root / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_tick", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_emit_command_spawns_no_subprocess(monkeypatch, tmp_path):
    import contextlib
    import io
    from unittest import mock
    from sigmond import instance
    from sigmond.coordination import Coordination, Heartbeat, Host

    smd = _load_smd()
    real_cached = status_slow.cached_reporter
    real_blocks = status_slow.cached_blocks
    # reporter_call swallows what list_instances raises, so a raise alone
    # would hide the regression: every tripwire also records its call.
    tripped = []

    def trip(name):
        def f(*a, **k):
            tripped.append(name)
            _boom()
        return f
    monkeypatch.setattr(subprocess, "run", trip("subprocess.run"))
    monkeypatch.setattr(subprocess, "Popen", trip("subprocess.Popen"))
    monkeypatch.setattr(os, "system", trip("os.system"))
    monkeypatch.setattr(os, "popen", trip("os.popen"))
    # What reporter_call reached through, and what the tick must not touch.
    monkeypatch.setattr(instance, "list_instances", trip("list_instances"))

    paths = _paths(tmp_path)
    real_readers = HB.default_readers
    monkeypatch.setattr(HB, "default_readers",
                        lambda *a, **k: real_readers(paths, slow=k.get("slow", False)))
    monkeypatch.setattr(smd, "HEARTBEAT_SPOOL_DIR", tmp_path / "spool")
    coord = Coordination(host=Host(call="AC0G", grid="EM38ww"),
                         heartbeat=Heartbeat(enabled=True, station="T1", interval_sec=300))
    monkeypatch.setattr(smd, "load_coordination", lambda *a, **k: coord)
    # The real row build runs under the tripwire; only its paths move to tmp.
    from sigmond import site_profile, status_row
    real_tick_row = status_row.tick_row
    slow = tmp_path / "run" / "status-slow.json"
    monkeypatch.setattr(site_profile, "SITE_PROFILE_PATH", tmp_path / "none-site.toml")
    monkeypatch.setattr(status_slow, "SLOW_PATH", slow)
    monkeypatch.setattr(status_slow, "cached_reporter",
                        lambda now, c, path=None, **k: real_cached(now, c, path=slow, **k))
    monkeypatch.setattr(status_slow, "cached_blocks",
                        lambda now, path=None, **k: real_blocks(now, path=slow, **k))
    monkeypatch.setattr(status_row, "tick_row",
                        lambda env, **k: real_tick_row(env, slow_path=slow, **k))
    with mock.patch("sigmond.status_row.insert", return_value=True), \
         contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        rc = smd.cmd_admin_heartbeat_emit(SimpleNamespace(dry_run=False))
    assert tripped == []
    assert rc == 0
    [tick] = list((tmp_path / "spool").glob("*.json"))
    assert json.loads(tick.read_text())["callsign"] == "AC0G"
