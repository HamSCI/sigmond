"""The heartbeat's integrity block, kept out of the rollup; timing names its
A-level (plan Task 6)."""
import json
from datetime import datetime, timezone

import pytest

from sigmond import heartbeat, heartbeat_schema
from sigmond.heartbeat import (ReaderUnavailable, _map_integrity, _map_timing,
                               _read_integrity, assemble, rollup)

NOW = datetime(2026, 12, 12, 18, 30, 30, tzinfo=timezone.utc).timestamp()
CONFIG = {"station": "AC0G-B4", "interval_sec": 300}


def utc(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def rrow(t, rid="b4", shortfall=0, state="ok", total=True, **kw):
    r = {"kind": "radiod", "utc": utc(t), "radiod": rid, "ruler": "status",
         "ruler_state": state, "input_shortfall_samples": shortfall if state == "ok" else None,
         "input_ppm": None, "input_total_samples": None, "usb_failed_samples": None,
         "fx3_pib": None, "steps": [], "zero_blocks": 0, "client_fill_samples": None,
         "client_fill_runs": None, "radiod_down_s": 0.0, "restarts": 0,
         "status_error": None, "causes": [], "t_level": "T6", "a_declared": "A1",
         "a_measured": "A1", "a_disagree": False, "floor_samples": 259_200,
         "floor_total": total}
    r.update(kw)
    return r


def hour(**kw):
    return [rrow(NOW - 60 * i, **kw) for i in range(59, -1, -1)]


def write(tmp_path, rows):
    day = datetime.fromtimestamp(NOW, tz=timezone.utc).strftime("%Y%m%d")
    (tmp_path / f"{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))


def valid(reason="ok"):
    return {"verdict": "VALID", "reason": reason}


def test_integrity_is_a_station_block():
    assert "integrity" in heartbeat_schema.BLOCK_NAMES
    assert heartbeat_schema.BLOCK_NAMES.index("integrity") == \
        heartbeat_schema.BLOCK_NAMES.index("gaps") + 1


def test_integrity_not_in_rollup():
    blocks = {n: valid() for n in heartbeat_schema.BLOCK_NAMES}
    blocks["integrity"] = {"verdict": "INVALID", "reason": "b4: input 1 xfer"}
    assert rollup(blocks)["verdict"] == "VALID"


def test_integrity_block_validates():
    readers = {n: (lambda: None) for n in heartbeat_schema.BLOCK_NAMES}
    readers["integrity"] = lambda: {"rows": hour(), "now": NOW}
    env = assemble(NOW, CONFIG, readers)
    assert "integrity" in env["blocks"]
    assert heartbeat_schema.validate(env) == []


def test_integrity_stale_is_indeterminate(tmp_path):
    write(tmp_path, [rrow(NOW - 200)])
    with pytest.raises(ReaderUnavailable):
        _read_integrity(str(tmp_path), now=NOW)


def test_integrity_missing_dir_is_unavailable(tmp_path):
    with pytest.raises(ReaderUnavailable):
        _read_integrity(str(tmp_path / "absent"), now=NOW)


def test_integrity_reads_last_hour_only(tmp_path):
    write(tmp_path, [rrow(NOW - 4000)] + hour() + [{"kind": "sampler", "utc": utc(NOW - 30)}])
    raw = _read_integrity(str(tmp_path), now=NOW)
    assert len([r for r in raw["rows"] if r["kind"] == "radiod"]) == 60


def test_integrity_clean_hour_valid():
    b = _map_integrity({"rows": hour(), "now": NOW})
    assert b["verdict"] == "VALID"
    assert b["reason"] == "b4: input 0 smp (floor 1 xfer, total) · zeros 0 blk · down 0 s"


def test_integrity_one_transfer_step_invalid():
    rows = hour()
    rows[30]["input_shortfall_samples"] = 300_000
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["verdict"] == "INVALID"
    assert b["data"]["radiods"]["b4"]["loss_minutes"] == 1


def test_integrity_jitter_within_floor_valid():
    rows = hour()
    rows[10]["input_shortfall_samples"] = 200_000
    rows[11]["input_shortfall_samples"] = -200_000
    assert _map_integrity({"rows": rows, "now": NOW})["verdict"] == "VALID"


def test_integrity_steps_only_drift_is_not_loss():
    b = _map_integrity({"rows": hour(shortfall=15_552, total=False), "now": NOW})
    assert b["verdict"] == "VALID"
    assert "steps" in b["reason"]


def test_integrity_steps_only_step_is_loss():
    rows = hour(shortfall=15_552, total=False)
    rows[20]["input_shortfall_samples"] = 15_552 + 300_000
    assert _map_integrity({"rows": rows, "now": NOW})["verdict"] == "INVALID"


def test_integrity_zero_block_invalid():
    rows = hour()
    rows[5]["zero_blocks"] = 1
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["verdict"] == "INVALID" and "zeros 1 blk" in b["reason"]


def test_integrity_no_status_radiod_indeterminate():
    b = _map_integrity({"rows": hour(state="no-status"), "now": NOW})
    assert b["verdict"] == "INDETERMINATE"


def test_integrity_two_radiods_reason_joined():
    rows = hour() + hour(rid="b1-b")
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["reason"].startswith("b1-b: ") and "; b4: " in b["reason"]


def test_timing_reason_leads_with_levels():
    raw = {"t_level_active": "T6", "sigma_ns": 40, "t_level_witnesses": ["T6"],
           "disagreement_flags": [], "source": "hf-timestd-authority", "a_level": "A1",
           "integrity_levels": {"a_declared": "A1", "a_measured": "A1"}}
    b = _map_timing(raw)
    assert b["reason"].startswith("T6 · A1 (declared A1, measured A1)")
    assert b["data"]["a_level"] == "A1"


def test_timing_reason_falls_back_to_authority():
    raw = {"t_level_active": "T6", "sigma_ns": 40, "t_level_witnesses": ["T6"],
           "disagreement_flags": [], "source": "hf-timestd-authority", "a_level": "A1",
           "integrity_levels": None}
    assert _map_timing(raw)["reason"].startswith("T6 · A1?")


def test_timing_reason_unknown_a_level():
    raw = {"t_level_active": "T2", "sigma_ns": None, "t_level_witnesses": ["T2"],
           "disagreement_flags": [], "source": "hf-timestd-authority"}
    assert _map_timing(raw)["reason"].startswith("T2 · A?")


def test_default_readers_include_integrity():
    assert "integrity" in heartbeat.default_readers()


def test_transfer_samples_matches_the_sampler():
    # heartbeat keeps its own copy so sigmond.integrity stays out of smd's
    # preload closure; this pins the two together.
    from sigmond import integrity
    assert heartbeat.INTEGRITY_TRANSFER_SAMPLES == integrity.TRANSFER_SAMPLES


# --- final-review fixes ---------------------------------------------------------

def test_newest_minute_without_status_is_indeterminate():
    rows = hour()
    rows[-1]["ruler_state"] = "no-status"
    rows[-1]["input_shortfall_samples"] = None
    assert _map_integrity({"rows": rows, "now": NOW})["verdict"] == "INDETERMINATE"


def test_one_sided_jitter_is_not_loss():
    rows = hour()
    rows[10]["input_shortfall_samples"] = 300_000
    rows[11]["input_shortfall_samples"] = -300_000
    assert _map_integrity({"rows": rows, "now": NOW})["verdict"] == "VALID"


def test_step_in_the_last_two_minutes_waits_for_confirmation():
    rows = hour()
    rows[-1]["input_shortfall_samples"] = 300_000
    assert _map_integrity({"rows": rows, "now": NOW})["verdict"] == "VALID"


def test_down_radiod_is_invalid_with_its_downtime():
    rows = hour()
    rows[-1].update(ruler_state="down", input_shortfall_samples=None, radiod_down_s=60.0)
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["verdict"] == "INVALID" and "down 60 s" in b["reason"]


def test_unmeasured_input_is_null_in_data():
    b = _map_integrity({"rows": hour(state="no-status"), "now": NOW})
    assert b["data"]["radiods"]["b4"]["input_lost_samples"] is None


def test_rob_failed_transfers_are_loss():
    rows = hour(journal_source="rob", rob_xfers_failed=0, rob_xfers_short=0)
    rows[5]["rob_xfers_failed"] = 2
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["verdict"] == "INVALID" and b["data"]["radiods"]["b4"]["rob_xfers_failed"] == 2


def test_b4_trial_hour_without_loss_reads_no_input_loss():
    # B4 12-12 20:03-21:04Z: real per-minute shortfalls (status ruler), no loss.
    import pathlib
    sh = json.loads((pathlib.Path(__file__).parent / "fixtures" /
                     "integrity_b4_trial_shortfalls.json").read_text())
    rows = [rrow(NOW - 60 * (len(sh) - 1 - i), shortfall=s, floor_samples=648_000)
            for i, s in enumerate(sh)]
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["data"]["radiods"]["b4"]["loss_minutes"] == 0
    assert b["verdict"] == "VALID"


# --- Rob's running total joins the verdict (positive = loss; Rob, 12-12) ------------

def _rob_rows(totals, total=True):
    rows = hour(journal_source="rob", rob_xfers_failed=0, rob_xfers_short=0, total=total)
    for r, t in zip(rows, totals):
        r["input_total_samples"] = t
    return rows


def test_rob_total_step_of_two_transfers_is_loss():
    totals = [0] * 30 + [518_400] * 30
    b = _map_integrity({"rows": _rob_rows(totals), "now": NOW})
    assert b["verdict"] == "INVALID"
    d = b["data"]["radiods"]["b4"]
    assert d["rob_loss_minutes"] == 1 and d["rob_lost_samples"] == 518_400


def test_rob_total_wander_within_a_transfer_is_not_loss():
    totals = [(-1) ** i * 100_000 for i in range(60)]
    assert _map_integrity({"rows": _rob_rows(totals), "now": NOW})["verdict"] == "VALID"


def test_rob_total_reset_by_a_restart_is_not_loss():
    totals = [5_000_000] * 20 + [0] * 40
    assert _map_integrity({"rows": _rob_rows(totals), "now": NOW})["verdict"] == "VALID"


def test_rob_total_absent_reads_none():
    b = _map_integrity({"rows": hour(), "now": NOW})
    assert b["data"]["radiods"]["b4"]["rob_lost_samples"] is None


def test_rob_total_steady_drift_on_a_steps_only_station_is_not_loss():
    # A host clock on internet NTP walks the total slowly (AI6VN-1, Rob 12-12).
    totals = [20_000 * i for i in range(60)]
    b = _map_integrity({"rows": _rob_rows(totals, total=False), "now": NOW})
    assert b["data"]["radiods"]["b4"]["rob_loss_minutes"] == 0


# --- standard timing fields (hf-timestd 2026-12-13): the label shows U --------

from sigmond.heartbeat import _levels_text  # noqa: E402


def test_levels_text_shows_u():
    assert _levels_text({"tier": "T6", "a_level": "A1", "time_uncertainty_ns": 180}).endswith("· U 180 ns")
    assert _levels_text({"tier": "T4", "a_level": "A1", "time_uncertainty_ns": 2_000_000}).endswith("· U 2 ms")
    assert _levels_text({"tier": "T5", "a_level": "A1", "time_uncertainty_ns": 1_500}).endswith("· U 1.5 µs")
    assert _levels_text({"tier": "T2", "a_level": "A1", "time_uncertainty_ns": 50_000_000}).endswith("· U 50 ms")
    assert _levels_text({"tier": "T6", "a_declared": "A1", "a_measured": "A1",
                         "time_uncertainty_ns": 180}) == \
        "T6 · A1 (declared A1, measured A1) · U 180 ns"


def test_levels_text_without_u_is_unchanged():
    assert _levels_text({"tier": "T6", "a_level": "A1"}) == "T6 · A1?"
    assert _levels_text({"tier": "T6", "a_level": "A1", "time_uncertainty_ns": None}) == "T6 · A1?"
    assert _levels_text({"tier": "T6", "a_level": "A1", "time_uncertainty_ns": True}) == "T6 · A1?"


def test_map_timing_passes_the_fields_through():
    raw = {"t_level_active": "T6", "sigma_ns": 40, "t_level_witnesses": ["T6"],
           "disagreement_flags": [], "source": "hf-timestd-authority", "a_level": "A1",
           "time_uncertainty_ns": 180, "time_coverage_factor": 2, "time_source": "GNSS",
           "clock_state": "locked", "time_method": "hamsci:injected-pulse-calibration",
           "frequency_source": "GNSS", "frequency_provenance": "observed",
           "time_floor_source": "chain-delay", "traceability_ref": None}
    b = _map_timing(raw)
    for k in ("time_uncertainty_ns", "time_source", "clock_state", "time_method",
              "frequency_provenance"):
        assert b["data"][k] == raw[k]
    assert b["reason"].startswith("T6 · A1? · U 180 ns, T6 active")


def test_map_timing_from_an_older_producer_reads_as_today():
    raw = {"t_level_active": "T6", "sigma_ns": 40, "t_level_witnesses": ["T6"],
           "disagreement_flags": [], "source": "hf-timestd-authority", "a_level": "A1"}
    b = _map_timing(raw)
    assert b["reason"] == "T6 · A1?, T6 active, sigma 40 ns, 1 witness(es)"
    assert b["data"]["time_uncertainty_ns"] is None


# --- the reason names whatever made the hour INVALID (12-13 board finding) -----

def test_an_invalid_hour_names_its_cause_in_the_reason():
    """B4 showed INVALID with "input 0 smp · zeros 0 blk · down 0 s": the loss
    came from a counter the reason did not print."""
    totals = [0] * 30 + [518_400] * 30
    b = _map_integrity({"rows": _rob_rows(totals), "now": NOW})
    assert b["verdict"] == "INVALID" and "rob total 518400 smp" in b["reason"]
    for key, word in (("client_fill_samples", "client fill 4800 smp"),
                      ("usb_failed_samples", "usb failed 4800 smp"),
                      ("fx3_pib", "fx3 overflow 4800"),
                      ("rob_xfers_failed", "xfers failed 4800")):
        rows = hour()
        rows[-1][key] = 4800
        b = _map_integrity({"rows": rows, "now": NOW})
        assert b["verdict"] == "INVALID" and word in b["reason"], (key, b["reason"])


def test_a_clean_hour_reason_is_unchanged():
    b = _map_integrity({"rows": hour(), "now": NOW})
    assert b["reason"] == "b4: input 0 smp (floor 1 xfer, total) · zeros 0 blk · down 0 s"


def test_u_rolls_over_to_the_next_unit_at_1000():
    """A value that rounds to 1000 in its unit reads in the next unit:
    999.6 ns is "1 µs", never "1000 ns"; 999 960 ns is "1 ms", never "1000 µs"."""
    from sigmond.heartbeat import _u_text
    assert _u_text(999.4) == "999 ns"
    assert _u_text(999.6) == "1 µs"
    assert _u_text(999_940) == "999.9 µs"
    assert _u_text(999_960) == "1 ms"
    assert _u_text(1_000_000) == "1 ms"
    assert _u_text(1_049_999) == "1 ms"
    assert _u_text(1_050_000) == "1.1 ms"


def test_a_non_finite_u_leaves_the_label_without_u():
    for bad in (float("nan"), float("inf")):
        assert _levels_text({"tier": "T6", "a_level": "A1", "time_uncertainty_ns": bad}) == "T6 · A1?"
