"""drift/instruments.py: what the station has attached, one reader per type.

Each reader takes its inputs (a sysfs tree, a run directory, a status file,
the receiver list) so these tests build fakes; none probes a device, and a
reader that fails yields one entry in state "unknown" instead of raising.
"""
from __future__ import annotations

import json
import os
import sys
import time

import pytest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond.drift import instruments as ins  # noqa: E402
from sigmond.receivers import Receiver  # noqa: E402

KEYS = {"type", "model", "state", "serial", "detail"}
STATES = {"ok", "absent", "fault", "unknown", "bootloader", "unlocked"}


def _usb(root, name, **files):
    d = root / name
    d.mkdir(parents=True)
    for k, v in files.items():
        (d / k).write_text(v + "\n")
    return d


def _shape(entries):
    for e in entries:
        assert set(e) == KEYS, e
        assert e["state"] in STATES, e
        assert isinstance(e["detail"], dict)
        json.dumps(e)


# ---- rx888 -----------------------------------------------------------------

def test_rx888_programmed_card_is_ok_with_firmware_and_radiod(tmp_path):
    _usb(tmp_path, "2-1", idVendor="04b4", idProduct="00f1", busnum="2",
         serial="abc123", speed="5000", bcdDevice="0104", product="RX888mk2")
    out = ins.rx888_entries(sysfs_root=tmp_path,
                            radiod_serials={"ac0g-b1-a": "ABC123"})
    _shape(out)
    assert out == [{"type": "rx888", "model": "RX888mk2", "state": "ok",
                    "serial": "ABC123",
                    "detail": {"speed": "5000", "firmware": "0104",
                               "radiod": "ac0g-b1-a"}}]


def test_rx888_bootloader_and_slow_and_absent(tmp_path):
    _usb(tmp_path, "1-1", idVendor="04b4", idProduct="00f3", busnum="1",
         speed="480")
    _usb(tmp_path, "2-2", idVendor="04b4", idProduct="00f1", busnum="2",
         serial="S2", speed="480")
    out = ins.rx888_entries(sysfs_root=tmp_path,
                            radiod_serials={"a": "S2", "b": "GONE",
                                            "c": "ALSO"})
    _shape(out)
    by = {(e["serial"], e["state"]) for e in out}
    assert ("", "bootloader") in by
    assert ("S2", "fault") in by
    # The bootloader card stands for the first missing serial; the other
    # serial reads absent.
    assert ("ALSO", "absent") in by and ("GONE", "absent") not in by
    boot = next(e for e in out if e["state"] == "bootloader")
    assert boot["detail"]["radiod"] == "b"
    absent = next(e for e in out if e["state"] == "absent")
    assert absent["detail"]["radiod"] == "c"


def test_rx888_ignores_other_usb_devices(tmp_path):
    _usb(tmp_path, "3-1", idVendor="1d6b", idProduct="0003", busnum="3")
    assert ins.rx888_entries(sysfs_root=tmp_path, radiod_serials={}) == []


# ---- gpsdo -----------------------------------------------------------------

def _gpsdo_report(run, serial, *, model="LBE-1421", pll=True, fix="3D",
                  age=0.0, now=None):
    run.mkdir(parents=True, exist_ok=True)
    p = run / f"{serial}.json"
    p.write_text(json.dumps({
        "device": {"model": model, "serial": serial, "pid": "2444",
                   "firmware": "1.2"},
        "health": {"pll_locked": pll, "outputs_enabled": True,
                   "gps_fix": fix, "latitude": 38.9, "longitude": -92.3,
                   "grid": "EM38ww"}}))
    if now is not None:
        os.utime(p, (now - age, now - age))
    return p


def test_gpsdo_locked_is_ok_and_carries_no_position(tmp_path):
    run = tmp_path / "run"
    _gpsdo_report(run, "G1")
    (run / "index.json").write_text("{}")
    out = ins.gpsdo_entries(run_dir=run, sysfs_root=tmp_path / "nosys")
    _shape(out)
    assert len(out) == 1
    e = out[0]
    assert (e["model"], e["serial"], e["state"]) == ("LBE-1421", "G1", "ok")
    assert e["detail"]["fix"] == "3D" and e["detail"]["firmware"] == "1.2"
    flat = json.dumps(out).lower()
    for bad in ("latitude", "longitude", "em38", "38.9"):
        assert bad not in flat


def test_gpsdo_unlocked_and_stale(tmp_path):
    now = time.time()
    run = tmp_path / "run"
    _gpsdo_report(run, "G1", pll=False, now=now)
    _gpsdo_report(run, "G2", age=3600, now=now)
    out = {e["serial"]: e for e in ins.gpsdo_entries(
        run_dir=run, sysfs_root=tmp_path / "nosys", now=lambda: now)}
    assert out["G1"]["state"] == "unlocked"
    assert out["G2"]["state"] == "unknown"


def test_gpsdo_on_the_bus_without_a_report_reads_unknown(tmp_path):
    sysfs = tmp_path / "sys"
    _usb(sysfs, "1-4", idVendor="1dd2", idProduct="2444", busnum="1",
         serial="LB9", product="LBE-1421")
    out = ins.gpsdo_entries(run_dir=tmp_path / "none", sysfs_root=sysfs)
    _shape(out)
    assert [(e["serial"], e["state"], e["model"]) for e in out] == [
        ("LB9", "unknown", "LBE-1421")]


def test_no_gpsdo_no_entry(tmp_path):
    assert ins.gpsdo_entries(run_dir=tmp_path / "x",
                             sysfs_root=tmp_path / "y") == []


# ---- magnetometer ----------------------------------------------------------

def test_magnetometer_fresh_samples_ok(tmp_path):
    now = time.time()
    dev = tmp_path / "ttyMAG0"
    dev.write_text("")
    spool = tmp_path / "spool"
    spool.mkdir()
    s = spool / "samples-2026-12-08.jsonl"
    s.write_text("{}\n")
    os.utime(s, (now - 30, now - 30))
    out = ins.magnetometer_entries(dev_path=dev, sysfs_root=tmp_path / "n",
                                   spool=spool, declared=True,
                                   now=lambda: now)
    _shape(out)
    assert out[0]["state"] == "ok" and out[0]["model"] == "RM3100"
    assert out[0]["detail"]["last_sample_age_s"] == 30


def test_magnetometer_stale_is_fault_missing_is_absent(tmp_path):
    now = time.time()
    dev = tmp_path / "ttyMAG0"
    dev.write_text("")
    spool = tmp_path / "spool"
    spool.mkdir()
    s = spool / "samples-2026-12-08.jsonl"
    s.write_text("{}\n")
    os.utime(s, (now - 7200, now - 7200))
    out = ins.magnetometer_entries(dev_path=dev, sysfs_root=tmp_path / "n",
                                   spool=spool, declared=True, now=lambda: now)
    assert out[0]["state"] == "fault"
    out = ins.magnetometer_entries(dev_path=tmp_path / "gone",
                                   sysfs_root=tmp_path / "n", spool=spool,
                                   declared=True, now=lambda: now)
    assert out[0]["state"] == "absent"
    assert ins.magnetometer_entries(dev_path=tmp_path / "gone",
                                    sysfs_root=tmp_path / "n", spool=spool,
                                    declared=False) == []


@pytest.mark.parametrize("seen", [True, False])
def test_an_absent_magnetometer_says_whether_it_was_ever_here(tmp_path, monkeypatch, seen):
    out = ins.magnetometer_entries(dev_path=tmp_path / "gone", sysfs_root=tmp_path / "n",
                                   spool=tmp_path, declared=True, seen_before=lambda: seen)
    assert out[0]["detail"] == {"seen_before": seen}
    # The live reader asks the record the drift report keeps.
    from sigmond.drift import devices
    asked = []
    monkeypatch.setattr(devices, "seen_before", lambda name: asked.append(name) or seen)
    monkeypatch.setattr(ins, "_mag_declared", lambda: True)
    monkeypatch.setattr(ins.magnetometer_entries, "__kwdefaults__",
                        dict(ins.magnetometer_entries.__kwdefaults__,
                             dev_path=tmp_path / "gone", sysfs_root=tmp_path / "n"))
    got = ins.station_readers()["magnetometer"]()
    assert got[0]["detail"] == {"seen_before": seen} and asked == ["mag-recorder"]


def test_magnetometer_found_by_usb_id(tmp_path):
    sysfs = tmp_path / "sys"
    _usb(sysfs, "1-2", idVendor="1ffb", idProduct="2503", busnum="1",
         serial="P1")
    out = ins.magnetometer_entries(dev_path=tmp_path / "gone",
                                   sysfs_root=sysfs, spool=tmp_path / "none",
                                   declared=False)
    assert [(e["serial"], e["state"]) for e in out] == [("P1", "unknown")]


# ---- ts1 -------------------------------------------------------------------

def _authority(path, available, active):
    path.write_text(json.dumps({
        "t_level_active": active, "t_level_available": available,
        "t_level_witnesses": [], "updated_at": "2026-12-08T00:00:00Z"}))
    return path


def test_ts1_witnessed_is_ok(tmp_path):
    a = _authority(tmp_path / "authority.json", ["T3", "T6"], "T6")
    out = ins.ts1_entries(authority_path=a, status_path=tmp_path / "none")
    _shape(out)
    assert out[0]["state"] == "ok"
    assert out[0]["detail"] == {"pilot_seen": True, "t6_active": True}


def test_ts1_configured_but_not_witnessed_is_unlocked(tmp_path):
    a = _authority(tmp_path / "authority.json", ["T3"], "T3")
    st = tmp_path / "status.json"
    st.write_text(json.dumps({"t6_pps": {"costas_locked": False}}))
    out = ins.ts1_entries(authority_path=a, status_path=st)
    assert out[0]["state"] == "unlocked"
    assert out[0]["detail"]["pilot_seen"] is False


def test_no_ts1_no_entry(tmp_path):
    a = _authority(tmp_path / "authority.json", ["T3"], "T3")
    st = tmp_path / "status.json"
    st.write_text(json.dumps({"t6_pps": None}))
    assert ins.ts1_entries(authority_path=a, status_path=st) == []
    assert ins.ts1_entries(authority_path=tmp_path / "x",
                           status_path=tmp_path / "y") == []


# ---- kiwisdr ---------------------------------------------------------------

def test_kiwisdr_from_receivers_config_only():
    recs = [Receiver(reporter_id="AC0G/K", kiwisdr="kiwi.lan:8073"),
            Receiver(reporter_id="AC0G/B1", radiod="b1-status.local")]
    out = ins.kiwisdr_entries(recs)
    _shape(out)
    assert out == [{"type": "kiwisdr", "model": "KiwiSDR", "state": "unknown",
                    "serial": "", "detail": {"reporter_id": "AC0G/K"}}]
    assert "kiwi.lan" not in json.dumps(out)


# ---- the whole list, never raising -----------------------------------------

def test_a_reader_that_raises_becomes_one_unknown_entry():
    def boom(**kw):
        raise OSError("sysfs gone")
    out = ins.read_all(readers={"rx888": boom, "kiwisdr": lambda **kw: []})
    _shape(out)
    assert out == [{"type": "rx888", "model": "", "state": "unknown",
                    "serial": "", "detail": {"error": "sysfs gone"}}]


def test_read_all_orders_by_type():
    out = ins.read_all(readers={
        "kiwisdr": lambda **kw: [ins.entry("kiwisdr", "KiwiSDR", "unknown")],
        "rx888": lambda **kw: [ins.entry("rx888", "RX888", "ok", "S")]})
    assert [e["type"] for e in out] == ["rx888", "kiwisdr"]


def test_read_station_on_this_host_never_raises():
    out = ins.read_station(coord=None, receivers=[])
    _shape(out)
