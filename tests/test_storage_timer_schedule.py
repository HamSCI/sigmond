"""The storage pass runs every 10 minutes in the quiet part of the minute.

At :00 the decoders, hf-timestd's metrology and radiod's FFT peak together
(W2NAF, 2026-12-20: 11.7 cores busy in seconds 0-5, about 4 in seconds
40-55).  The pass guards against disks that fill over hours, so it needs
neither the 2-minute pace it had nor the top of the minute."""
import configparser
from pathlib import Path

TIMER = Path(__file__).resolve().parent.parent / "systemd" / "sigmond-storage.timer"


def _timer():
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read(TIMER)
    return cp["Timer"]


def _seconds(v: str) -> float:
    v = v.strip()
    if v.endswith("ms"):
        return float(v[:-2]) / 1000
    if v.endswith("s"):
        return float(v[:-1])
    if v.endswith("min"):
        return float(v[:-3]) * 60
    return float(v)


def test_every_ten_minutes_at_second_forty():
    assert _timer()["OnCalendar"] == "*:0/10:40"


def test_the_random_delay_cannot_reach_the_next_minute_s_burst():
    # 40 s + delay + accuracy must stay inside :55.
    t = _timer()
    assert 40 + _seconds(t["RandomizedDelaySec"]) + _seconds(t["AccuracySec"]) <= 55


def test_accuracy_is_set_so_systemd_cannot_slide_it_a_minute():
    # systemd's default AccuracySec is 1 min, which may fire the timer up to
    # a minute late and undo the placement.
    assert _seconds(_timer()["AccuracySec"]) <= 1
