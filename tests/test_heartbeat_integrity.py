"""The heartbeat's integrity block, counted in the rollup; timing names its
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


def test_integrity_counts_in_rollup():
    """No tolerable loss level (Michael, 12-19): a lost transfer turns the
    headline INVALID, and the headline names the integrity block."""
    blocks = {n: valid() for n in heartbeat_schema.BLOCK_NAMES}
    blocks["integrity"] = {"verdict": "INVALID", "reason": "b4: input 1 xfer"}
    assert rollup(blocks) == {"verdict": "INVALID",
                              "reason": "integrity: b4: input 1 xfer"}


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
    assert b["reason"] == ("b4: input 0 smp (floor 1 xfer, total) · zeros 0 blk · "
                           "garbled ? blk · down 0 s")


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
    assert b["reason"] == ("b4: input 0 smp (floor 1 xfer, total) · zeros 0 blk · "
                           "garbled ? blk · down 0 s")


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


# --- 12-14: the in-radiod ruler outranks the status ruler -------------------------
# AC0G-B4 and SIGMA: the fork's rate and STEPPED lines showed no loss for 11 h,
# yet 9 of 10 hours read INVALID "input 674502 smp (floor 5 ms, total)" from the
# status ruler (INPUT_SAMPLES against the host clock, 5-12 ms/h of noise).

def fork_hour(**kw):
    # A fork whose rate lines carry an FX3 count (fork_fx3); the slipfix fork
    # on B4 and SIGMA carries none: see no_fx3_hour.
    base = dict(ruler="fork", journal_source="fork", fork_rate_lines=1,
                fork_xfers_failed=0, fork_xfers_short=0, usb_failed_samples=0,
                floor_samples=648_000, floor_ms=5.0, fork_ppm=[0.0],
                fork_fx3=True, fx3_pib=0)
    base.update(kw)
    return hour(**base)


def _status_noise(rows, at=20, size=674_502):
    rows[at]["input_shortfall_samples"] = size       # held: the envelope keeps it
    return rows


def test_fork_fx3_hour_with_status_noise_is_valid():
    b = _map_integrity({"rows": _status_noise(fork_hour()), "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert b["verdict"] == "VALID", b["reason"]
    assert d["ruler"] == "fork" and d["input_lost_samples"] == 0
    # the status ruler is still reported, for information only
    assert d["status_lost_samples"] == 674_502 and d["status_loss_minutes"] == 1
    assert d["ruler_coverage"] == 1.0
    assert d["floor_samples"] == 259_200
    assert b["reason"].startswith("b4: input 0 smp (fork+fx3, floor 1 xfer, total)")
    assert d["fork_fx3"] is True


def test_rows_from_before_the_fix_still_pick_the_fork_ruler():
    # 12-14 rows say ruler "status" and carry no fork_* fields, only journal_source.
    rows = _status_noise(hour(journal_source="fork", usb_failed_samples=0,
                              floor_samples=648_000, floor_ms=5.0, fx3_pib=0))
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["verdict"] == "VALID", b["reason"]
    assert b["data"]["radiods"]["b4"]["ruler"] == "fork"


def test_fork_stepped_loss_is_input_loss():
    rows = fork_hour()
    rows[30]["steps"] = [{"kind": "stepped", "move_s": 0.007, "over_s": 1.0,
                          "samples": 926_124, "missing": True, "usb_failures": 0,
                          "cumulative_s": 0.007, "t": rows[30]["_t"] if "_t" in rows[30] else None}]
    b = _map_integrity({"rows": rows, "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert b["verdict"] == "INVALID"
    assert d["input_lost_samples"] == 926_124 and d["loss_minutes"] == 1
    assert "input 926124 smp (fork" in b["reason"]


def test_fork_extra_samples_step_is_not_loss():
    rows = fork_hour()
    rows[30]["steps"] = [{"kind": "stepped", "move_s": -0.007, "over_s": 1.0,
                          "samples": 926_124, "missing": False, "usb_failures": 0,
                          "cumulative_s": -0.007}]
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["verdict"] == "VALID"
    assert b["data"]["radiods"]["b4"]["steps_extra"] == 1


def test_fork_shutdown_steps_are_counted_apart():
    rows = fork_hour()
    rows[30]["shutdown_steps"] = [{"kind": "stepped", "move_s": 0.007, "samples": 926_124,
                                   "missing": True, "usb_failures": 0}]
    b = _map_integrity({"rows": rows, "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert b["verdict"] == "VALID" and d["input_lost_samples"] == 0
    assert d["shutdown_steps"] == 1


def test_a_step_before_a_stop_in_the_next_minute_is_a_shutdown_artifact():
    rows = fork_hour()
    t = NOW - 60 * 29 - 1.0
    rows[30]["steps"] = [{"kind": "stepped", "move_s": 0.007, "samples": 926_124,
                          "missing": True, "usb_failures": 0, "t": t}]
    rows[31]["stops"] = [t + 1.5]
    b = _map_integrity({"rows": rows, "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert b["verdict"] == "VALID" and d["shutdown_steps"] == 1


def test_fork_failed_or_short_transfers_are_loss():
    for key in ("fork_xfers_failed", "fork_xfers_short"):
        rows = fork_hour()
        rows[10][key] = 1
        b = _map_integrity({"rows": rows, "now": NOW})
        assert b["verdict"] == "INVALID", key
        assert b["data"]["radiods"]["b4"][key] == 1


def test_fork_fx3_overflow_is_loss():
    rows = fork_hour()
    rows[10]["fx3_pib"] = 3
    assert _map_integrity({"rows": rows, "now": NOW})["verdict"] == "INVALID"


def test_sparse_fork_lines_fall_back_to_the_status_ruler():
    rows = _status_noise(hour(floor_samples=648_000, floor_ms=5.0))
    for r in rows[:10]:
        r.update(ruler="fork", journal_source="fork", fork_rate_lines=1)
    b = _map_integrity({"rows": rows, "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert d["ruler"] == "status" and b["verdict"] == "INVALID"
    assert d["input_lost_samples"] == 674_502


def test_fork_hour_without_status_reads_is_not_blind_on_input():
    rows = fork_hour(state="first")
    b = _map_integrity({"rows": rows, "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert d["input_lost_samples"] == 0 and d["status_lost_samples"] is None
    assert b["verdict"] == "VALID"


def test_rob_ruler_outranks_status():
    rows = _status_noise(_rob_rows([0] * 60))
    b = _map_integrity({"rows": rows, "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert d["ruler"] == "rob" and b["verdict"] == "VALID", b["reason"]
    assert d["input_lost_samples"] == 0 and d["status_lost_samples"] == 674_502


def test_stock_status_hour_reads_as_before():
    b = _map_integrity({"rows": _status_noise(hour(floor_samples=648_000, floor_ms=5.0)),
                        "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert d["ruler"] == "status" and b["verdict"] == "INVALID"
    assert b["reason"].startswith("b4: input 674502 smp (floor 5 ms, total)")
    assert d["status_lost_samples"] == d["input_lost_samples"] == 674_502


# --- review of 24c2d6b: the fork ruler judges alone only with an FX3 count ------
# STEPPED fires only above the clock-step threshold (50 ms) and never adds up
# smaller moves, so on a fork whose rate lines say "FX3 PIB errors n/a" (the
# slipfix fork on B4 and SIGMA, SDDC 2.2 firmware) an FX3 overflow below 50 ms
# shows nowhere in the fork's lines.  The status ruler (5 ms floor) still sees it.

def no_fx3_hour(**kw):
    return fork_hour(**{"fork_fx3": False, "fx3_pib": None, **kw})


def test_no_fx3_fork_hour_with_a_status_loss_is_invalid_and_says_status():
    b = _map_integrity({"rows": _status_noise(no_fx3_hour()), "now": NOW})
    d = b["data"]["radiods"]["b4"]
    assert b["verdict"] == "INVALID", b["reason"]
    assert d["ruler"] == "fork" and d["fork_fx3"] is False
    assert d["input_lost_samples"] == 0 and d["status_lost_samples"] == 674_502
    assert b["reason"].startswith(
        "b4: input 0 smp (fork (no FX3), floor 50 ms steps + status 5 ms, total)")
    assert "status 674502 smp past its floor" in b["reason"]


def test_no_fx3_fork_hour_with_a_fork_loss_is_invalid_and_says_fork():
    rows = no_fx3_hour()
    rows[30]["steps"] = [{"kind": "stepped", "move_s": 0.07, "over_s": 1.0,
                          "samples": 926_124, "missing": True, "usb_failures": 0,
                          "cumulative_s": 0.07}]
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["verdict"] == "INVALID"
    assert "input 926124 smp (fork (no FX3)" in b["reason"]
    assert "past its floor" not in b["reason"]


def test_no_fx3_fork_hour_without_loss_on_either_ruler_is_valid():
    b = _map_integrity({"rows": no_fx3_hour(), "now": NOW})
    assert b["verdict"] == "VALID", b["reason"]


def test_one_no_fx3_minute_takes_the_fx3_ruler_away():
    rows = fork_hour()
    rows[5].update(fork_fx3=False)
    b = _map_integrity({"rows": _status_noise(rows), "now": NOW})
    assert b["verdict"] == "INVALID"
    assert b["data"]["radiods"]["b4"]["fork_fx3"] is False


def test_old_fork_rows_without_an_fx3_count_fall_back_on_status():
    rows = _status_noise(hour(journal_source="fork", usb_failed_samples=0,
                              floor_samples=648_000, floor_ms=5.0))
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["data"]["radiods"]["b4"]["ruler"] == "fork"
    assert b["verdict"] == "INVALID"


def test_old_rows_naming_rob_beside_fork_lines_pick_fork():
    """Rows from 24c2d6b with both lines said ruler fork, journal_source rob."""
    rows = _status_noise(fork_hour(journal_source="rob"))
    b = _map_integrity({"rows": rows, "now": NOW})
    assert b["data"]["radiods"]["b4"]["ruler"] == "fork"
    assert b["verdict"] == "VALID", b["reason"]



# --- the machine's events by stage (per-machine integrity, Task 6) ---------------

def mrow(t=None, role="client", stages=None, not_counted=None, **kw):
    t = NOW - 30 if t is None else t
    if stages is None:
        stages = {"wire": {"reasm_fails": 0, "udp_in_errors": 0},
                  "receive_queue": {"w2naf": 0, "rcvbuf_errors": 0},
                  "client": {}}
    r = {"kind": "machine", "utc": utc(t), "machine": "AC0G-B2", "role": role,
         "radiods": [], "clients": [], "stages": stages,
         "not_counted": not_counted or [], "cause_evidence": {}}
    r.update(kw)
    return r


def ev(n=1, stage="receive_queue", cause="cpu_at_cap", notes=None, **kw):
    e = {"id": f"B2-20261212T18{n:02d}00Z-{stage}-{n}", "t": utc(NOW - 600 * n),
         "end": utc(NOW - 600 * n), "machine": "AC0G-B2", "stage": stage,
         "counter": "drops", "amount": 5, "unit": "packets", "client": "w2naf",
         "stream": None, "cause": cause, "causes": [cause], "evidence": {},
         "note": None, "notes": notes or []}
    e.update(kw)
    return e


def machine_raw(machine=None, events=None, rows=None):
    return {"rows": rows or [], "machine": machine or [mrow()],
            "events": events or [], "now": NOW}


def assembled(raw):
    readers = {n: (lambda: None) for n in heartbeat_schema.BLOCK_NAMES}
    readers["integrity"] = lambda: raw
    env = assemble(NOW, CONFIG, readers)
    assert heartbeat_schema.validate(env) == []
    return env["blocks"]["integrity"]


def test_deferred_stages_match_the_events_module():
    from sigmond import integrity_events
    assert heartbeat.DEFERRED_STAGES == integrity_events.DEFERRED_STAGES
    assert heartbeat.DEFERRED_STAGES == {"client": "stream-quality snapshot, v3.101"}


def test_client_machine_with_an_event_reads_invalid_by_stage():
    es = [ev(1), ev(2), ev(3, notes=[{"text": "known"}])]
    b = assembled(machine_raw(events=es))
    assert b["verdict"] == "INVALID"
    assert b["reason"].startswith("receive_queue 3 events (cpu_at_cap); 2 without a note")
    d = b["data"]
    assert d["role"] == "client"
    assert d["events_total"] == 3 and d["events_unnoted"] == 2
    assert d["by_stage"]["receive_queue"] == {
        "events": 3, "amount": 15, "unit": "packets", "causes": ["cpu_at_cap"],
        "amounts": {"packets": 15}}
    e = d["events"][0]
    assert set(e) == {"id", "t", "end", "stage", "counter", "amount", "unit",
                      "client", "stream", "cause", "noted"}
    assert e["t"] >= d["events"][-1]["t"]            # newest first
    assert [x["noted"] for x in d["events"]].count(True) == 1


def test_events_listed_at_most_fifty_but_counted_all():
    es = [ev(1, id=f"x{i}") for i in range(60)]
    d = assembled(machine_raw(events=es))["data"]
    assert len(d["events"]) == 50 and d["events_total"] == 60


def test_all_noted_events_still_invalid():
    b = assembled(machine_raw(events=[ev(1, notes=[{"text": "n"}])]))
    assert b["verdict"] == "INVALID" and b["data"]["events_unnoted"] == 0
    assert "without a note" not in b["reason"]


def test_deferred_client_stage_is_valid_and_listed():
    row = mrow(not_counted=["client:psk-recorder"])
    b = assembled(machine_raw(machine=[row]))
    assert b["verdict"] == "VALID"
    assert b["data"]["not_counted"] == ["client:psk-recorder"]
    assert "stream-quality snapshot, v3.101" in b["reason"]


def test_receiver_with_sending_unread_is_indeterminate():
    stages = {"usb": {"failed": 0}, "fft": {"late": 0}, "sending": None}
    b = assembled(machine_raw(machine=[mrow(role="receiver", stages=stages)]))
    assert b["verdict"] == "INDETERMINATE"
    assert "sending" in b["reason"]


def test_clean_machine_valid():
    b = assembled(machine_raw())
    assert b["verdict"] == "VALID" and b["data"]["events_total"] == 0
    assert b["data"]["events"] == [] and b["data"]["by_stage"] == {}


def test_stale_machine_row_is_indeterminate_in_the_mapper():
    b = assembled(machine_raw(machine=[mrow(t=NOW - 400)]))
    assert b["verdict"] == "INDETERMINATE"


def test_radiod_loss_without_events_still_invalid():
    rows = hour()
    rows[30]["input_shortfall_samples"] = 300_000
    b = assembled(machine_raw(machine=[mrow(role="receiver", stages={
        "usb": {"failed": 0}, "fft": {"late": 0}, "sending": {"sndbuf_errors": 0}})],
        rows=rows))
    assert b["verdict"] == "INVALID"
    assert b["data"]["radiods"]["b4"]["loss_minutes"] == 1
    assert b["data"]["events_total"] == 0


def test_reader_returns_machine_rows_and_events(tmp_path):
    write(tmp_path, [mrow()])
    e = ev(1)
    day = datetime.fromtimestamp(NOW, tz=timezone.utc).strftime("%Y%m%d")
    (tmp_path / f"events-{day}.jsonl").write_text(json.dumps(e) + "\n")
    raw = _read_integrity(str(tmp_path), now=NOW)
    assert [r["kind"] for r in raw["machine"]] == ["machine"]
    assert [x["id"] for x in raw["events"]] == [e["id"]]
    assert assembled(raw)["verdict"] == "INVALID"


def test_reader_machine_rows_alone_are_fresh(tmp_path):
    write(tmp_path, [mrow()])
    assert _read_integrity(str(tmp_path), now=NOW)["rows"] == []


def test_reader_stale_machine_row_is_unavailable(tmp_path):
    write(tmp_path, [mrow(t=NOW - 400)])
    with pytest.raises(ReaderUnavailable):
        _read_integrity(str(tmp_path), now=NOW)


# --- final fix wave ------------------------------------------------------------

def test_counter_step_failure_reads_indeterminate_not_valid():
    """The sampler writes stages={} when its counter step raised: every stage
    the role plays is then blind (A2)."""
    b = assembled(machine_raw(machine=[mrow(role="both", stages={})]))
    assert b["verdict"] == "INDETERMINATE"
    for stage in ("usb", "fft", "sending", "wire", "receive_queue"):
        assert stage in b["reason"]
    b = assembled(machine_raw(machine=[mrow(role="client", stages={
        "wire": {"reasm_fails": 0}, "client": {}})]))
    assert b["verdict"] == "INDETERMINATE" and "receive_queue" in b["reason"]


def test_one_blind_rule_levels_and_build_only_counters_do_not_blind():
    """B7: worst_lag (a level) and failed_samples (the fork's line only) never
    make a stage read not counted; any other null counter does."""
    ok = {"usb": {"failed_samples": None, "short_xfers": 0, "zero_blocks": 0,
                  "stepped_lost_samples": 0},
          "fft": {"garbled_blocks": 0, "worst_lag": None},
          "sending": {"sndbuf_errors": 0}}
    assert assembled(machine_raw(machine=[mrow(role="receiver", stages=ok)]))["verdict"] \
        == "VALID"
    bad = dict(ok, usb=dict(ok["usb"], zero_blocks=None))
    b = assembled(machine_raw(machine=[mrow(role="receiver", stages=bad)]))
    assert b["verdict"] == "INDETERMINATE" and "usb" in b["reason"]


def test_by_stage_never_sums_different_units():
    """C2: each USB counter keeps its own unit; the block totals per unit."""
    es = [ev(1, stage="usb", counter="short_xfers", amount=2, unit="transfers"),
          ev(2, stage="usb", counter="failed_samples", amount=8192, unit="samples"),
          ev(3, stage="usb", counter="stepped_lost_samples", amount=8, unit="samples")]
    d = assembled(machine_raw(events=es))["data"]["by_stage"]["usb"]
    assert d["amounts"] == {"transfers": 2, "samples": 8200}
    assert d["amount"] is None and d["unit"] is None
    one = assembled(machine_raw(events=[ev(1)]))["data"]["by_stage"]["receive_queue"]
    assert one["amount"] == 5 and one["unit"] == "packets"
    assert one["amounts"] == {"packets": 5}


def test_an_event_without_a_unit_never_keys_none():
    d = assembled(machine_raw(events=[ev(1, unit=None)]))["data"]["by_stage"]["receive_queue"]
    assert d["amounts"] == {"unknown": 5} and "None" not in d["amounts"]
