"""One row per radiod per minute (plan Task 3)."""
from sigmond.integrity import build_row, parse_line

RATE_HZ = 129_600_000.0
NOW = 1_765_550_040.0
T0_NS = 1_765_549_980 * 10**9
S0 = 10**12

ROB = ("RX888 loss accounting: USB xfers ok +29669 fail +0 (total 0) short +0; host discarded 0 samples "
       "total; cumulative offset -0.000269 s = -34889 samples = -0.1 xfers since 1139 s ago")
RATE = ("RX888 measured sample rate: 129,600,003.2 Hz vs nominal 129,600,000.000000 Hz (+0.02 ppm); "
        "USB xfers ok +30000 failed +0 short +1 (missing 4,096 samples); FX3 PIB errors +2")

DECL_A1 = {"a_level": "A1", "serial": "S1", "note": "gpsdo S1"}
MEAS_A1 = {"a_level": "A1", "median_ppm": 0.0, "note": ""}
NONE_A = {"a_level": None, "median_ppm": None, "note": "not declared"}


def prev(drops=None):
    return {"gps_time_ns": T0_NS, "input_samples": S0, "drops": drops or {},
            "rob_cumulative_samples": None}


def status(d_samples, d_s=60.0):
    return {"gps_time_ns": T0_NS + int(d_s * 1e9), "input_samples": S0 + d_samples,
            "samprate": RATE_HZ}


def row(p=None, st=None, drops=None, journal=(), sidecars=(), downtime=None,
        t_level="T6", declared=DECL_A1, measured=MEAS_A1):
    return build_row("b4", NOW, p, st, drops, list(journal), list(sidecars),
                     downtime or {"radiod_down_s": 0.0, "restarts": 0, "causes": []},
                     t_level, declared, measured)


def test_clean_minute_zero_shortfall():
    r, nxt = row(prev(), status(7_776_000_000))
    assert r["input_shortfall_samples"] == 0
    assert r["ruler"] == "status" and r["ruler_state"] == "ok"
    assert r["floor_samples"] == 648_000 and r["floor_ms"] == 5.0   # status ruler, 5 ms
    assert r["floor_total"] is True
    assert nxt["input_samples"] == S0 + 7_776_000_000


def test_one_transfer_lost():
    r, _ = row(prev(), status(7_776_000_000 - 259_200))
    assert r["input_shortfall_samples"] == 259_200
    assert round(r["input_ppm"], 1) == -33.3


def test_radiod_restart_rebases():
    r, nxt = row(prev(), {"gps_time_ns": T0_NS + 60 * 10**9, "input_samples": 5,
                          "samprate": RATE_HZ})
    assert r["ruler_state"] == "re-based"
    assert r["input_shortfall_samples"] is None and r["input_ppm"] is None
    assert nxt["input_samples"] == 5


def test_long_gap_rebases():
    r, _ = row(prev(), status(7_776_000_000 * 11, d_s=660.0))
    assert r["ruler_state"] == "re-based"


def test_first_run():
    r, nxt = row(None, status(7_776_000_000))
    assert r["ruler_state"] == "first" and r["input_shortfall_samples"] is None
    assert nxt["gps_time_ns"] == T0_NS + 60 * 10**9


def test_no_status():
    r, nxt = row(prev({1: 3}), None,
                 downtime={"radiod_down_s": None, "restarts": None, "causes": [],
                           "status_error": "timeout"})
    assert r["ruler_state"] == "no-status"
    assert r["input_shortfall_samples"] is None and r["input_ppm"] is None
    assert r["status_error"] == "timeout"
    assert nxt["drops"] == {1: 3}


def test_drops_delta_and_recreated_channel():
    r, nxt = row(prev({1: 5, 2: 9}), status(7_776_000_000), drops={1: 7, 2: 1, 3: 4})
    assert r["zero_blocks"] == 2 + 1 + 0     # ch 3 has no baseline yet
    assert nxt["drops"] == {1: 7, 2: 1, 3: 4}


def test_drops_not_read_this_minute():
    r, nxt = row(prev({1: 5}), status(7_776_000_000), drops=None)
    assert r["zero_blocks"] is None
    assert nxt["drops"] == {1: 5}


def test_rob_and_fork_both_present():
    r, nxt = row(prev(), status(7_776_000_000),
                 journal=[parse_line(ROB), parse_line(RATE)])
    assert r["ruler"] == "status" and r["journal_source"] == "rob"
    assert r["input_total_samples"] == -34889
    assert r["usb_failed_samples"] == 4096
    assert r["fx3_pib"] == 2
    assert r["input_shortfall_samples"] == 0          # status ruler still runs
    assert nxt["rob_cumulative_samples"] == -34889


def test_fork_rate_line_sets_ruler_fork():
    r, _ = row(prev(), status(7_776_000_000), journal=[parse_line(RATE)])
    assert r["journal_source"] == "fork"


def test_no_journal_lines_leaves_fork_fields_unmeasured():
    r, _ = row(prev(), status(7_776_000_000))
    assert r["usb_failed_samples"] is None and r["fx3_pib"] is None
    assert r["input_total_samples"] is None and r["steps"] == []


def test_disagreement_flag():
    r, _ = row(prev(), status(7_776_000_000), measured={"a_level": "A0"})
    assert r["a_disagree"] is True and r["a_declared"] == "A1" and r["a_measured"] == "A0"
    r2, _ = row(prev(), status(7_776_000_000), declared=NONE_A)
    assert r2["a_disagree"] is None
    # declared absent -> the floor uses the measured A-level
    assert r2["floor_total"] is True


def test_sidecar_fill_summed():
    sc = [{"fill_runs": [[0, 480], [100, 580]], "minute_boundary": 1, "file_duration_sec": 600},
          {"fill_runs": [[0, 480]], "minute_boundary": 601, "file_duration_sec": 600}]
    r, _ = row(prev(), status(7_776_000_000), sidecars=sc)
    assert r["client_fill_samples"] == 1440 and r["client_fill_runs"] == 3
    assert r["sidecar_spans"] == [[1, 601], [601, 1201]]


def test_no_sidecars_is_unmeasured():
    r, _ = row(prev(), status(7_776_000_000))
    assert r["client_fill_samples"] is None and r["client_fill_runs"] is None


def test_row_carries_identity_and_downtime():
    r, _ = row(prev(), status(7_776_000_000),
               downtime={"radiod_down_s": 4.0, "restarts": 1, "causes": ["radiod-exit"]})
    assert r["kind"] == "radiod" and r["radiod"] == "b4"
    assert r["utc"] == "2025-12-12T14:34:00Z"
    assert r["radiod_down_s"] == 4.0 and r["restarts"] == 1
    assert "radiod-exit" in r["causes"]
    assert r["t_level"] == "T6"


# --- final-review fixes ---------------------------------------------------------

def test_missing_drops_baseline_counts_nothing():
    # First all-channel read after deploy: lifetime counters are not this minute's.
    r, nxt = row(prev({}), status(7_776_000_000), drops={1: 5000, 2: 7000})
    assert r["zero_blocks"] is None
    assert nxt["drops"] == {1: 5000, 2: 7000}


def test_channel_missing_this_minute_keeps_its_baseline():
    r, nxt = row(prev({1: 7000, 2: 3}), status(7_776_000_000), drops={2: 4})
    assert r["zero_blocks"] == 1
    assert nxt["drops"] == {1: 7000, 2: 4}
    r2, _ = row(dict(nxt, gps_time_ns=T0_NS, input_samples=S0), status(7_776_000_000),
                drops={1: 7001, 2: 4})
    assert r2["zero_blocks"] == 1


def test_new_channel_beside_known_ones_counts_nothing_for_itself():
    r, nxt = row(prev({1: 5}), status(7_776_000_000), drops={1: 6, 9: 400})
    assert r["zero_blocks"] == 1 and nxt["drops"][9] == 400


def test_restart_within_the_minute_rebases_even_if_samples_grew():
    r, _ = row(prev(), status(7_776_000_000 - 5_184_000_000),
               downtime={"radiod_down_s": 0.0, "restarts": 1, "causes": []})
    assert r["ruler_state"] == "re-based" and r["input_shortfall_samples"] is None
    r2, _ = row(prev(), status(7_776_000_000 - 5_184_000_000),
                downtime={"radiod_down_s": 3.0, "restarts": 0, "causes": []})
    assert r2["ruler_state"] == "re-based"


def test_reference_channel_change_rebases():
    p = dict(prev(), ssrc=1)
    st = dict(status(7_776_000_000), ssrc=2)
    r, nxt = row(p, st)
    assert r["ruler_state"] == "re-based" and nxt["ssrc"] == 2


def test_malformed_sidecar_is_rejected_not_fatal():
    sc = [{"fill_runs": [[0, None], ["a", 5], [0, 480]], "minute_boundary": "x",
           "file_duration_sec": 600},
          {"fill_runs": "junk", "minute_boundary": 1, "file_duration_sec": None}]
    r, _ = row(prev(), status(7_776_000_000), sidecars=sc)
    assert r["client_fill_samples"] == 480 and r["client_fill_runs"] == 1
    assert r["sidecars_rejected"] >= 1


def test_ruler_names_the_status_source_and_journal_source_separately():
    r, _ = row(prev(), status(7_776_000_000), journal=[parse_line(ROB)])
    assert r["ruler"] == "status" and r["journal_source"] == "rob"
    assert r["rob_xfers_failed"] == 0 and r["rob_xfers_short"] == 0
