"""release/canary-timing.py: a canary must show its timing products."""
import importlib.util
import pathlib

import pytest

PATH = pathlib.Path(__file__).resolve().parent.parent / "release" / "canary-timing.py"
spec = importlib.util.spec_from_file_location("canary_timing", PATH)
canary = importlib.util.module_from_spec(spec)
spec.loader.exec_module(canary)

RATE = 24000


def test_labels_that_run_on_show_no_step():
    assert canary.label_step((1000.0, 5, RATE), (1600.0, 5 + 600 * RATE, RATE)) == 0


def test_the_first_v4_canary_shows_its_step():
    early = 5 + 600 * RATE - int(0.3 * RATE)
    assert canary.label_step((1000.0, 5, RATE), (1600.0, early, RATE)) == pytest.approx(-0.3)


def test_the_counter_may_wrap_in_between():
    start = 2 ** 32 - 100
    after = (start + 600 * RATE) % 2 ** 32
    assert canary.label_step((1000.0, start, RATE), (1600.0, after, RATE)) == 0


def test_the_first_correction_of_each_channel_counts():
    log = ("INFO x: A: ring anchor updated with judged correction +0.302000s (rtp_timesnap=1)\n"
           "INFO x: B: ring anchor updated with judged correction -0.001000s (rtp_timesnap=2)\n"
           "INFO x: A: ring anchor updated with judged correction +0.001000s (rtp_timesnap=3)\n")
    assert canary.corrections(log) == {"A": 0.302, "B": -0.001}
