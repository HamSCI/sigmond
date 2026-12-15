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


# --- 12-14: the lines AC0G-B4 and SIGMA logged while the status ruler cried loss ------

B4_RATE_1214 = ("RX888 measured sample rate: 129,600,000.1 Hz vs nominal 129,600,000.000000 Hz "
                "(+0.00 ppm); USB xfers ok +30000 failed +0 short +0 (zero-filled 0 samples)")
B4_STEPPED_1214 = ("RX888 RTP<->GPS offset STEPPED +0.007 s over 1.0 s (~926,124 samples missing; "
                   "USB xfer failures +0; cumulative +0.007 s) — SAMPLE LOSS (no USB failure "
                   "flagged — investigate)")


def test_b4_rate_line_1214():
    r = parse_line(B4_RATE_1214)
    assert r["kind"] == "rate"
    assert (r["xfers_ok"], r["xfers_failed"], r["xfers_short"]) == (30000, 0, 0)
    assert r["missing_samples"] == 0 and r["fx3_pib"] is None


def test_b4_rate_line_c_locale():
    r = parse_line(B4_RATE_1214.replace("129,600,000", "129600000"))
    assert r["kind"] == "rate" and r["rate_hz"] == 129_600_000.1


def test_b4_stepped_line_1214():
    r = parse_line(B4_STEPPED_1214)
    assert r["kind"] == "stepped" and r["missing"] is True
    assert r["move_s"] == 0.007 and r["samples"] == 926_124
    assert parse_line(B4_STEPPED_1214.replace("926,124", "926124"))["samples"] == 926_124


def test_rate_line_with_the_coming_fx3_suffix():
    # The next radiod build appends "; FX3 PIB errors (n/a|+N)" to the line.
    for form in ("(zero-filled 0 samples)", "(missing 0 samples)"):
        base = B4_RATE_1214.replace("(zero-filled 0 samples)", form)
        assert parse_line(base + "; FX3 PIB errors n/a")["fx3_pib"] is None
        assert parse_line(base + "; FX3 PIB errors +0")["fx3_pib"] == 0
        r = parse_line(base + "; FX3 PIB errors +17")
        assert r["kind"] == "rate" and r["fx3_pib"] == 17


def test_stop_lines():
    assert parse_line("rx888 stopped") == {"kind": "stop", "what": "rx888 stopped"}
    r = parse_line("Stopping radiod@b4.service - ka9q-radio SDR daemon for b4...")
    assert r == {"kind": "stop", "what": "systemd stopping"}
    assert parse_line("Stopped radiod@b4.service - ka9q-radio SDR daemon.") is None
    assert parse_line("RX888 measured sample rate error: 1 Hz vs nominal 2 Hz") is None



# rx888 2591a1a5: fixed-width fields and the FX3 DMA rate at the end.
ALIGNED = ("RX888 measured sample rate:   129,601,352.8 Hz vs nominal 129,600,000.000000 Hz "
           "(   +10.44 ppm); USB xfers ok  +29667 failed    +0 short    +0 "
           "(zero-filled             0 samples); FX3 PIB errors +0  ; FX3 DMA     -0.12 ppm")


def test_aligned_rate_line_parses():
    r = parse_line(ALIGNED)
    assert r["kind"] == "rate"
    assert r["rate_hz"] == 129601352.8 and r["nominal_hz"] == 129600000.0
    assert r["ppm"] == 10.44
    assert (r["xfers_ok"], r["xfers_failed"], r["xfers_short"]) == (29667, 0, 0)
    assert r["missing_samples"] == 0 and r["fx3_pib"] == 0
    assert r["fx3_dma_ppm"] == -0.12


def test_aligned_rate_line_dma_na_and_c_locale():
    line = ("RX888 measured sample rate:     127676196.2 Hz vs nominal 129600000.000000 Hz "
            "(-14844.17 ppm); USB xfers ok  +29225 failed   +12 short    +3 "
            "(zero-filled       4194304 samples); FX3 PIB errors n/a ; FX3 DMA n/a")
    r = parse_line(line)
    assert r["ppm"] == -14844.17 and r["xfers_failed"] == 12 and r["xfers_short"] == 3
    assert r["missing_samples"] == 4194304
    assert r["fx3_pib"] is None and r["fx3_dma_ppm"] is None


def test_old_rate_line_has_no_dma():
    line = ("RX888 measured sample rate: 129,598,076.7 Hz vs nominal 129,600,000.000000 Hz "
            "(-14.84 ppm); USB xfers ok +29666 failed +0 short +0 (zero-filled 0 samples); "
            "FX3 PIB errors +0")
    r = parse_line(line)
    assert r["fx3_pib"] == 0 and r["fx3_dma_ppm"] is None and r["ppm"] == -14.84
