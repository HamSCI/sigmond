"""The integrity monitor counts input radiod's FFT read too late (ka9q/ka9q-radio#326).

USB counts, sample counts and FILTER_DROPS all stay clean while every channel
gets a wrong block, so without this an hour of garbled data reads VALID.
"""
import json
from datetime import datetime, timezone

from sigmond import fft_late, heartbeat, heartbeat_schema
from sigmond.heartbeat import _map_integrity, assemble
from sigmond.integrity import build_row, parse_line
from sigmond.integrity_sources import parse_journal_json

# Real lines: AI6VN-1 2026-12-16 (LATE), Firebat 2026-12-17 (MARGIN).
LATE = ("FFT LATE: 136 input blocks overwritten before the FFT read them, over 2.72 s from GPS time "
        "1481472571692108515 ns; worst lag 17.6 blocks, limit 3.8; total 201")
LATE2 = ("FFT LATE: 30 input blocks overwritten before the FFT read them, over 0.60 s from GPS time "
         "1481480119400124901 ns; worst lag 5.2 blocks, limit 3.8; total 263")
MARGIN = "FFT margin: worst lag 1.01 of 3.8 blocks in 3001 blocks; overwritten +0, total 0"
MARGIN_AFTER = "FFT margin: worst lag 17.60 of 3.8 blocks in 3001 blocks; overwritten +136, total 201"
RATE = ("RX888 measured sample rate: 129,600,003.2 Hz vs nominal 129,600,000.000000 Hz (+0.02 ppm); "
        "USB xfers ok +29666 failed +0 short +0 (zero-filled 0 samples); FX3 PIB errors +0")
NOW = datetime(2026, 12, 17, 18, 30, 30, tzinfo=timezone.utc).timestamp()


def row(*lines, now=NOW):
    parsed = [p for p in map(parse_line, lines) if p]
    r, _ = build_row("b4", now, None, None, {}, parsed, [],
                     {"radiod_down_s": 0.0, "restarts": 0, "causes": []}, "T6",
                     {"a_level": "A1"}, {"a_level": "A1"})
    return r


def hour(*lines, at=()):
    """60 minutes of rows; ``at`` = {minute: lines} replaces single minutes."""
    at = dict(at)
    rows = []
    for i in range(60):
        r = row(*at.get(i, lines), now=NOW - 60 * (59 - i))
        r.update(ruler_state="ok", input_shortfall_samples=0)
        rows.append(r)
    return {"rows": rows, "now": NOW}


# --- parsing ---------------------------------------------------------------

def test_late_line():
    p = parse_line(LATE)
    assert p["kind"] == "fft_late"
    assert (p["blocks"], p["seconds"], p["worst_lag"], p["limit"]) == (136, 2.72, 17.6, 3.8)


def test_margin_line():
    p = parse_line(MARGIN)
    assert p["kind"] == "fft_margin"
    assert (p["worst_lag"], p["limit"]) == (1.01, 3.8)


def test_a_comma_locale_parses():
    p = parse_line(MARGIN.replace("1.01", "1,01").replace("3.8", "3,8"))
    assert (p["worst_lag"], p["limit"]) == (1.01, 3.8)


def test_the_journal_reader_keeps_both_lines():
    text = "\n".join(json.dumps({"__CURSOR": "c", "__REALTIME_TIMESTAMP": "1", "MESSAGE": m})
                     for m in (LATE, MARGIN))
    parsed, _ = parse_journal_json(text)
    assert [p["kind"] for p in parsed] == ["fft_late", "fft_margin"]


def test_status_and_the_monitor_share_one_parser():
    assert fft_late.summarize([LATE, LATE2])["blocks"] == \
        sum(parse_line(x)["blocks"] for x in (LATE, LATE2))


# --- the minute row --------------------------------------------------------

def test_clean_minute_is_a_measured_zero():
    r = row(RATE, MARGIN)
    assert r["fft_garbled_blocks"] == 0 and r["fft_late_episodes"] == 0
    assert (r["fft_worst_lag"], r["fft_lag_limit"]) == (1.01, 3.8)
    assert r["causes"] == []


def test_no_counter_is_none_never_zero():
    r = row(RATE)
    for k in ("fft_garbled_blocks", "fft_garbled_s", "fft_late_episodes",
              "fft_worst_lag", "fft_lag_limit"):
        assert r[k] is None, k


def test_garbled_minute_counts_each_block_once():
    # The margin line repeats the episode's blocks in "overwritten +136".
    r = row(RATE, LATE, MARGIN_AFTER)
    assert r["fft_garbled_blocks"] == 136 and r["fft_late_episodes"] == 1
    assert r["fft_garbled_s"] == 2.72 and r["fft_worst_lag"] == 17.6
    assert r["causes"] == ["fft late: 136 input blocks garbled (17.6 of 3.8 blocks behind)"]


def test_a_radiod_that_never_catches_up_writes_only_late_lines():
    # KJ6MKI 2026-12-16: no margin line appears while the FFT stays behind.
    assert row(LATE, LATE2)["fft_garbled_blocks"] == 166


# --- the hour --------------------------------------------------------------

def test_one_garbled_block_makes_the_hour_invalid():
    b = _map_integrity(hour(RATE, MARGIN, at={30: (RATE, LATE)}))
    d = b["data"]["radiods"]["b4"]
    assert b["verdict"] == "INVALID"
    assert d["fft_garbled_blocks"] == 136 and d["fft_late_minutes"] == 1
    assert d["fft_worst_lag"] == 17.6 and d["input_lost_samples"] == 0
    assert "garbled 136 blk" in b["reason"]


def test_clean_hour_with_the_counter_is_valid_and_says_measured():
    b = _map_integrity(hour(RATE, MARGIN))
    d = b["data"]["radiods"]["b4"]
    assert b["verdict"] == "VALID" and "garbled 0 blk" in b["reason"]
    assert d["fft_minutes"] == 60 and d["fft_garbled_blocks"] == 0


def test_hour_without_the_counter_keeps_its_verdict_and_says_unknown():
    b = _map_integrity(hour(RATE))
    assert b["verdict"] == "VALID" and "garbled ? blk" in b["reason"]
    assert b["data"]["radiods"]["b4"]["fft_garbled_blocks"] is None


def test_rows_from_an_older_sampler_read_unknown():
    raw = hour(RATE)
    for r in raw["rows"]:
        for k in [k for k in r if k.startswith("fft_")]:
            del r[k]
    assert "garbled ? blk" in _map_integrity(raw)["reason"]


def test_a_near_miss_shows_but_does_not_move_the_verdict():
    near = MARGIN.replace("1.01", "3.71")
    b = _map_integrity(hour(RATE, MARGIN, at={5: (RATE, near)}))
    assert b["verdict"] == "VALID"
    assert "fft lag 3.7 of 3.8 blk, close" in b["reason"]
    assert "close" not in _map_integrity(hour(RATE, MARGIN))["reason"]


def test_close_matches_smd_status():
    assert heartbeat.FFT_LAG_CLOSE == fft_late.CLOSE


def test_the_block_still_validates():
    readers = {n: (lambda: None) for n in heartbeat_schema.BLOCK_NAMES}
    readers["integrity"] = lambda: hour(RATE, LATE, MARGIN_AFTER)
    env = assemble(NOW, {"station": "AC0G-B4", "interval_sec": 300}, readers)
    assert heartbeat_schema.validate(env) == []
