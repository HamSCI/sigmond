"""Journal line parsers for the sample-integrity sampler (plan Task 1)."""
from sigmond.integrity import TRANSFER_SAMPLES, parse_line

RATE = ("RX888 measured sample rate: 129,600,003.2 Hz vs nominal 129,600,000.000000 Hz (+0.02 ppm); "
        "USB xfers ok +30000 failed +0 short +1 (missing 4,096 samples); FX3 PIB errors +2")
RATE_NA = RATE.replace("FX3 PIB errors +2", "FX3 PIB errors n/a")
STEPPED = ("RX888 RTP<->GPS offset STEPPED +0.012 s over 1.0 s (~1,555,200 samples missing; "
           "USB xfer failures +0; cumulative +0.036 s) — SAMPLE LOSS (no USB failure flagged — investigate)")
FX3 = ("RX888 FX3 reports PIB errors +3 (last arg 0x0001), streaming faults +0, boot count 7 — "
       "FX3 OVERFLOW: ADC samples dropped before USB")
FX3_RESET = FX3.replace("boot count 7", "boot count 8 (CHANGED: firmware reset)")
ROB = ("RX888 loss accounting: USB xfers ok +29669 fail +0 (total 0) short +0; host discarded 0 samples "
       "total; cumulative offset -0.000269 s = -34889 samples = -0.1 xfers since 1139 s ago")


def test_transfer_samples():
    assert TRANSFER_SAMPLES == 259_200


def test_rate_line():
    r = parse_line(RATE)
    assert r["kind"] == "rate"
    assert r["ppm"] == 0.02
    assert r["rate_hz"] == 129_600_003.2
    assert r["nominal_hz"] == 129_600_000.0
    assert (r["xfers_ok"], r["xfers_failed"], r["xfers_short"]) == (30000, 0, 1)
    assert r["missing_samples"] == 4096
    assert r["fx3_pib"] == 2


def test_rate_line_fx3_na():
    assert parse_line(RATE_NA)["fx3_pib"] is None


def test_stepped_line():
    r = parse_line(STEPPED)
    assert r["kind"] == "stepped"
    assert r["move_s"] == 0.012
    assert r["over_s"] == 1.0
    assert r["samples"] == 1_555_200
    assert r["missing"] is True
    assert r["usb_failures"] == 0
    assert r["cumulative_s"] == 0.036


def test_stepped_extra_samples():
    r = parse_line(STEPPED.replace("+0.012", "-0.012").replace("missing;", "extra;"))
    assert r["move_s"] == -0.012 and r["missing"] is False


def test_fx3_line():
    r = parse_line(FX3)
    assert r["kind"] == "fx3"
    assert (r["pib"], r["faults"], r["boot"], r["reset"]) == (3, 0, 7, False)


def test_fx3_reset():
    assert parse_line(FX3_RESET)["reset"] is True


def test_rob_line():
    r = parse_line(ROB)
    assert r["kind"] == "rob"
    assert (r["xfers_ok"], r["xfers_failed"], r["xfers_short"]) == (29669, 0, 0)
    assert r["host_discarded"] == 0
    assert r["cumulative_s"] == -0.000269
    assert r["cumulative_samples"] == -34889
    assert r["since_s"] == 1139


def test_unrelated_line():
    assert parse_line("radiod: starting") is None
    assert parse_line("") is None
    assert parse_line(None) is None


def test_journal_prefix_tolerated():
    assert parse_line("radiod[812]: " + ROB)["kind"] == "rob"


def test_apostrophe_separators():
    r = parse_line(RATE.replace("4,096", "4'096"))
    assert r["missing_samples"] == 4096


def test_rate_line_older_fork_form():
    # AC0G-B4's radiod (slipfix fork), 12-12: "(zero-filled N samples)", no FX3 field.
    line = ("RX888 measured sample rate: 129597402.8 Hz vs nominal 129600000.000000 Hz "
            "(-20.04 ppm); USB xfers ok +29665 failed +0 short +0 (zero-filled 0 samples)")
    r = parse_line(line)
    assert r["kind"] == "rate" and r["ppm"] == -20.04
    assert r["missing_samples"] == 0 and r["fx3_pib"] is None
    assert r["xfers_ok"] == 29665
