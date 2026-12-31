"""`smd watch chirp` reads chirp-recorder's rows/ files (sigmond.chirp_watch)."""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_chirp_catalog as tcc  # noqa: E402
from sigmond import chirp_watch as cw  # noqa: E402


def utc(*a):
    return datetime(*a, tzinfo=timezone.utc)


# Trimmed from AC0G-ND, 2026-12-27T22:18:42Z.
def arrival(delay=25919330, level=13.18, centre=13475000.0, rate=95583.106,
            **kw):
    return {"table": "arrival", "time": "2026-12-27T22:18:42Z", "tx_id": "",
            "centre_hz": centre, "rate_hz_per_s": rate, "delay_ns": delay,
            "level_db": level, "margin_db": 9.63, "doppler_hz": None,
            "engineering": {"t_level": "T6"}, **kw}


def capture(centre=13475000.0, rate=95583.106, expected=("SCI1", "COP1")):
    return {"table": "capture", "time": "2026-12-27T22:18:41.717Z",
            "centre_hz": centre, "rate_hz_per_s": rate, "n_found": 0,
            "expected": {k: 1.0 for k in expected}}


def text(*rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


def test_tail_starts_at_the_end_and_waits_for_a_whole_line(tmp_path):
    f = tmp_path / "2026-12-27.jsonl"
    f.write_text(text(arrival(delay=1)))
    now = utc(2026, 12, 27, 22, 19)
    t = cw.RowTail(tmp_path, now)
    assert t.read(now) == []
    line = text(arrival(delay=2))
    with open(f, "a") as fh:
        fh.write(line[:40])
    assert t.read(now) == []
    with open(f, "a") as fh:
        fh.write(line[40:])
    assert [r["delay_ns"] for r in t.read(now)] == [2]
    assert t.read(now) == []


def test_tail_follows_the_change_of_day_and_keeps_late_rows(tmp_path):
    (tmp_path / "2026-12-27.jsonl").write_text(text(arrival(delay=1)))
    t = cw.RowTail(tmp_path, utc(2026, 12, 27, 23, 59))
    with open(tmp_path / "2026-12-27.jsonl", "a") as fh:
        fh.write(text(arrival(delay=2)))
    (tmp_path / "2026-12-28.jsonl").write_text(text(arrival(delay=3)))
    assert [r["delay_ns"] for r in t.read(utc(2026, 12, 28, 0, 0, 30))] == [2, 3]


def test_a_broken_line_costs_only_itself(tmp_path):
    now = utc(2026, 12, 27)
    t = cw.RowTail(tmp_path, now)
    (tmp_path / "2026-12-27.jsonl").write_text(
        "{nonsense}\n[1]\n" + text(arrival(delay=5)))
    assert [r["delay_ns"] for r in t.read(now)] == [5]


def test_silence_and_a_stopped_recorder_read_differently():
    heard_nothing = cw.format_window(cw.rollup([capture()]), "22:19:00", 0)
    assert "echoes=  0" in heard_nothing[0] and "sweeps=0/1" in heard_nothing[0]
    nothing = cw.format_window({}, "22:19:00", 0)
    assert "is chirp-recorder running?" in nothing[0]


def test_two_sweeps_on_one_frequency_stay_apart():
    s = cw.rollup([arrival(), arrival(level=20.0), capture(),
                   arrival(rate=-99260.0), capture(rate=-99260.0)])
    assert {k: len(v["arrivals"]) for k, v in s.items()} == {
        "13.4750 +95.58": 2, "13.4750 -99.26": 1}
    line = cw.format_window(s, "22:19:00", 0)
    assert len(line) == 1
    assert "echoes=  3" in line[0] and "sweeps=2/2" in line[0]
    assert "+13.2/+20.0 dB" in line[0]


def test_n_and_verbose_list_the_echoes():
    s = cw.rollup([arrival(), arrival(delay=49043781), arrival(), capture()])
    two = cw.format_window(s, "22:19:00", 2)
    assert "one of COP1, SCI1" in two[1]
    assert "delay=  25.919 ms" in two[2] and "delay=  49.044 ms" in two[3]
    assert "clock=T6" in two[2]
    assert two[4].strip() == "... (1 more)"
    every = cw.format_window(s, "22:19:00", None)
    assert len(every) == 5 and "more" not in every[-1]


def test_the_command_prefers_rows_over_a_missing_physics_tree(monkeypatch):
    """The fault of 2026-12-27: rows/ stood there and the watch said
    "no data directory at .../physics"."""
    seen = []
    monkeypatch.setattr(cw, "run", lambda d, cap, **kw: seen.append((str(d), cap)) or 0)
    rc, out = tcc._run_view("chirp", "/var/lib/elsewhere",
                            extra=("/var/lib/chirp-recorder/AC0G-B4/rows",))
    assert rc == 0, out
    assert seen[0][0].endswith("/var/lib/chirp-recorder/AC0G-B4/rows")
    assert seen[0][1] == 0


def test_a_configured_output_dir_moves_the_rows_too(monkeypatch):
    seen = []
    monkeypatch.setattr(cw, "run", lambda d, cap, **kw: seen.append(str(d)) or 0)
    rc, out = tcc._run_view("chirp", "/var/lib/elsewhere", extra=("/srv/c/rows",),
                            config='[paths]\noutput_dir = "@ROOT@/srv/c"\n')
    assert rc == 0, out
    assert seen[0].endswith("/srv/c/rows")


def test_run_prints_one_window_and_stops_on_ctrl_c(tmp_path):
    t0 = utc(2026, 12, 27, 22, 19, 5).timestamp()
    clock, lines = [t0], []

    def sleep(s):
        if clock[0] > t0:
            raise KeyboardInterrupt
        clock[0] += s
        (tmp_path / "2026-12-27.jsonl").write_text(text(arrival(), capture()))

    assert cw.run(tmp_path, 0, out=lines.append, clock=lambda: clock[0],
                  sleep=sleep) == 130
    assert len(lines) == 1 and "win UTC 22:19:30" in lines[0]
    assert "echoes=  1" in lines[0]


def test_one_empty_window_does_not_raise_the_question(tmp_path):
    clock, lines = [utc(2026, 12, 27, 22, 19, 5).timestamp()], []

    def sleep(s):
        if len(lines) == 2:
            raise KeyboardInterrupt
        clock[0] += s

    cw.run(tmp_path, 0, out=lines.append, clock=lambda: clock[0], sleep=sleep)
    assert "no rows yet" in lines[0] and "running?" not in lines[0]
    assert "is chirp-recorder running?" in lines[1]
