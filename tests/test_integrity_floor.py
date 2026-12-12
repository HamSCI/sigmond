"""A-level (declared and measured) and the input floor (plan Task 2)."""
from datetime import datetime, timezone

from sigmond.integrity import declared_a_level, input_floor, measured_a_level

NOW = 1_765_550_000.0


def iso(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rep(governs, hint="A1", age=10, serial="S1", interval=10):
    return {"schema": "v1", "written_utc": iso(NOW - age), "probe_interval_sec": interval,
            "governs": governs, "a_level_hint": hint, "device": {"serial": serial}}


def test_declared_governed():
    r = declared_a_level([rep(["radiod:b4"])], "b4", NOW)
    assert r["a_level"] == "A1" and r["serial"] == "S1"


def test_declared_bare_id():
    assert declared_a_level([rep(["b4"], hint="A0")], "b4", NOW)["a_level"] == "A0"


def test_declared_stale():
    r = declared_a_level([rep(["radiod:b4"], age=31)], "b4", NOW)
    assert r["a_level"] is None and r["note"] == "not declared"


def test_declared_default_interval_when_absent():
    old = rep(["radiod:b4"], age=59)
    del old["probe_interval_sec"]
    assert declared_a_level([old], "b4", NOW)["a_level"] == "A1"
    old2 = rep(["radiod:b4"], age=61)
    del old2["probe_interval_sec"]
    assert declared_a_level([old2], "b4", NOW)["a_level"] is None


def test_declared_other_radiod():
    assert declared_a_level([rep(["radiod:b1-a"])], "b4", NOW)["a_level"] is None


def test_declared_wrong_schema_or_junk_ignored():
    bad = rep(["radiod:b4"])
    bad["schema"] = "v0"
    assert declared_a_level([bad, "junk", {"schema": "v1"}], "b4", NOW)["a_level"] is None


def test_declared_ambiguous():
    r = declared_a_level([rep(["radiod:b4"]), rep(["radiod:b4"], serial="S2")], "b4", NOW)
    assert r["a_level"] is None and r["note"].startswith("ambiguous")


def test_measured_below_t4():
    r = measured_a_level([0.0] * 30, "T3")
    assert r["a_level"] is None and r["note"] == "not measured below T4"


def test_measured_locked():
    r = measured_a_level([0.02, -0.03] * 10, "T6")
    assert r["a_level"] == "A1" and abs(r["median_ppm"]) <= 0.1


def test_measured_crystal():
    assert measured_a_level([-2.0] * 20, "T4")["a_level"] == "A0"


def test_measured_too_few():
    r = measured_a_level([0.0] * 9, "T6")
    assert r["a_level"] is None and r["note"] == "too few minutes"


def test_measured_ignores_none():
    assert measured_a_level([None] * 20 + [0.0] * 5, "T6")["a_level"] is None


def test_floor_total():
    assert input_floor("T6", "A1") == {"floor_samples": 259200, "total": True}


def test_floor_steps_only_a0():
    assert input_floor("T6", "A0")["total"] is False


def test_floor_steps_only_t3():
    assert input_floor("T3", "A1")["total"] is False


def test_floor_unknown():
    assert input_floor(None, None) == {"floor_samples": 259200, "total": False}


# --- status-ruler floor measured on B4 (12-12 trial) ------------------------------

def test_status_ruler_floor_is_five_ms_at_the_sample_rate():
    f = input_floor("T6", "A1", samprate=129_600_000.0)
    assert f["floor_samples"] == 648_000 and f["floor_ms"] == 5.0 and f["total"] is True


def test_floor_never_below_one_transfer():
    assert input_floor("T6", "A1", samprate=10_000_000.0)["floor_samples"] == 259_200


# --- a radiod's reference declared in sigmond's own config (12-12) --------------

from sigmond.integrity import config_a_level, combine_declared, reference_for


def test_config_reference_gpsdo_is_a1():
    r = config_a_level("gpsdo:9DC7A57146")
    assert r["a_level"] == "A1" and "9DC7A57146" in r["note"]


def test_config_reference_crystal_is_a0():
    assert config_a_level("crystal")["a_level"] == "A0"


def test_config_reference_absent_or_odd():
    assert config_a_level("")["a_level"] is None
    r = config_a_level("rubidium")
    assert r["a_level"] is None and r["note"].startswith("unrecognized")


def test_local_gpsdo_file_wins_and_disagreement_is_noted():
    gps = {"a_level": "A1", "serial": "S1", "note": "gpsdo S1"}
    cfg = {"a_level": "A0", "note": "config: crystal"}
    r = combine_declared(gps, cfg)
    assert r["a_level"] == "A1" and r["config_disagrees"] is True


def test_config_fills_in_when_no_local_file():
    none = {"a_level": None, "serial": None, "note": "not declared"}
    cfg = {"a_level": "A1", "note": "config: gpsdo 9DC7A57146"}
    r = combine_declared(none, cfg)
    assert r["a_level"] == "A1" and r["note"] == "config: gpsdo 9DC7A57146"
    assert r["config_disagrees"] is False


def test_reference_found_by_id_status_name_or_conf():
    refs = {"AC0G-B4-status.local": {"reference": "gpsdo:X", "radio_conf": "/etc/radio/radiod@AC0G-B4.conf"},
            "KFS-NW": {"reference": "crystal", "radio_conf": ""}}
    assert reference_for(refs, "KFS-NW", "KFS-NW-status.local") == "crystal"
    assert reference_for(refs, "AC0G-B4", "AC0G-B4-status.local") == "gpsdo:X"
    assert reference_for({"x": {"reference": "gpsdo:Y", "radio_conf": "/etc/radio/radiod@b1-a.conf"}},
                         "b1-a", "b1a-status.local") == "gpsdo:Y"
    assert reference_for(refs, "nope", "nope-status.local") == ""
