"""smd status tells the operator when radiod garbled its own input (sigmond.fft_late)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond import fft_late  # noqa: E402
from sigmond.commands.check import Unreadable  # noqa: E402

# Real lines, AI6VN-1 2026-12-16.
LATE = ("FFT LATE: 136 input blocks overwritten before the FFT read them, over 2.72 s from GPS time "
        "1481472571692108515 ns; worst lag 17.6 blocks, limit 3.8; total 201")
LATE2 = ("FFT LATE: 30 input blocks overwritten before the FFT read them, over 0.60 s from GPS time "
         "1481480119400124901 ns; worst lag 5.2 blocks, limit 3.8; total 263")
MARGIN = "FFT margin: worst lag 0.91 of 3.8 blocks in 3001 blocks; overwritten +0, total 233"
U = "radiod@AI6VN.service"


def test_garbled_blocks_warn_with_count_and_last_time():
    rows = fft_late.lines_for(U, fft_late.summarize([MARGIN] * 150 + [LATE, "other", LATE2]))
    level, text = rows[0]
    assert level == "warn"
    assert "radiod@AI6VN garbled 166 blocks, 2 times in the last 2 h (3.3 s in all)" in text
    assert "last at 12-16 18:15:01 UTC" in text
    assert "17.6 blocks behind, limit 3.8" in rows[1][1]
    assert "Garbled input blocks" in rows[2][1]


def test_the_doc_section_it_names_exists():
    doc = Path(__file__).resolve().parent.parent / "docs" / "PACKET-LOSS-DIAGNOSTICS.md"
    assert "## Garbled input blocks" in doc.read_text()


def test_clean_radiod_is_ok_and_says_how_long():
    assert fft_late.lines_for(U, fft_late.summarize([MARGIN] * 30)) == [
        ("ok", "radiod@AI6VN: no garbled blocks in the last 30 min; "
               "FFT at most 0.9 blocks behind, limit 3.8")]


def test_a_near_miss_warns():
    near = MARGIN.replace("0.91", "3.71")
    level, text = fft_late.lines_for(U, fft_late.summarize([MARGIN, near]))[0]
    assert level == "warn" and text.endswith("close")


def test_no_counter_is_unknown_never_clean():
    assert fft_late.summarize(["RX888 measured sample rate"]) is None
    level, text = fft_late.lines_for(U, None)[0]
    assert level == "info" and "does not report" in text


def test_a_comma_locale_still_parses():
    s = fft_late.summarize([LATE.replace("2.72", "2,72").replace("17.6", "17,6").replace("3.8", "3,8")])
    assert (s["seconds"], s["worst"], s["limit"]) == (2.72, 17.6, 3.8)


def test_an_unreadable_log_says_so_and_no_radiod_says_nothing():
    def read(units, minutes):
        raise Unreadable("the journal")
    assert "cannot read" in fft_late.status_lines([U], read)[0][1]
    assert fft_late.status_lines([], read) == []
