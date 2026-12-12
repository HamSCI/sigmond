"""The per-minute sampler, with every source faked (plan Task 4)."""
import json
from datetime import datetime, timezone

import pytest

from sigmond import integrity_sources as src

RATE = 129_600_000.0


def epoch(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


NOW = epoch("2026-12-12T18:01:30Z")


class Fake:
    """Two radiods; status advances exactly one minute of samples per call."""

    def __init__(self, radiods=(("b4", "b4-status.local"), ("b1-b", "b1b-status.local")),
                 poll_error=None):
        self.radiods = list(radiods)
        self.poll_error = poll_error
        self.polls = []
        self.t = {r: (1_000 * 10**9, 10**12) for r, _ in radiods}

    def running_radiods(self):
        return self.radiods

    def journal_since(self, unit, cursor):
        return [], "cursor-" + unit

    def poll_status(self, addr, ssrcs, all_channels):
        self.polls.append((addr, all_channels))
        if self.poll_error:
            return None, None, self.poll_error, ssrcs
        rid = [r for r, a in self.radiods if a == addr][0]
        gps, n = self.t[rid]
        self.t[rid] = (gps + 60 * 10**9, n + int(60 * RATE))
        st = {"gps_time_ns": gps, "input_samples": n, "samprate": RATE}
        return st, ({1: 0, 2: 0} if all_channels else None), None, [1, 2]

    def closed_sidecars(self, base, since_mtime):
        return [], since_mtime

    def unit_downtime(self, unit, since, now):
        return {"radiod_down_s": 0.0, "nrestarts": 0}

    def sdr_events_since(self, path, since):
        return []

    def client_lines(self, now, since):
        return [{"kind": "client", "utc": "x", "client": "wspr-recorder@B4.service",
                 "down_s": 0.0, "nrestarts": 0}]

    def authority(self):
        return {"t_level_active": "T6", "a_level": "A1"}

    def gpsdo_reports(self):
        return []


def lines(d, day="20261212"):
    return [json.loads(l) for l in (d / f"{day}.jsonl").read_text().splitlines()]


def paths(tmp_path):
    return {"integrity_dir": str(tmp_path), "raw_buffer": str(tmp_path / "rb"),
            "sdr_events": str(tmp_path / "ev.jsonl")}


def test_writes_one_row_per_radiod_and_a_sampler_line(tmp_path):
    src.sample_once(NOW, paths(tmp_path), Fake())
    got = lines(tmp_path)
    kinds = [l["kind"] for l in got]
    assert kinds.count("radiod") == 2
    assert kinds.count("client") == 1
    assert kinds[-1] == "sampler" and got[-1]["cpu_s"] >= 0


def test_state_survives_between_runs(tmp_path):
    fake = Fake()
    src.sample_once(NOW, paths(tmp_path), fake)
    src.sample_once(NOW + 60, paths(tmp_path), fake)
    rows = [l for l in lines(tmp_path) if l["kind"] == "radiod"]
    assert [r["ruler_state"] for r in rows] == ["first", "first", "ok", "ok"]
    assert rows[-1]["input_shortfall_samples"] == 0
    assert rows[-1]["t_level"] == "T6"


def test_corrupt_state_file_is_first_run(tmp_path):
    (tmp_path / "state.json").write_text("{")
    src.sample_once(NOW, paths(tmp_path), Fake())
    rows = [l for l in lines(tmp_path) if l["kind"] == "radiod"]
    assert rows and all(r["ruler_state"] == "first" for r in rows)


def test_all_channels_polled_on_fifth_minute(tmp_path):
    fake = Fake(radiods=(("b4", "b4-status.local"),))
    src.sample_once(epoch("2026-12-12T18:05:30Z"), paths(tmp_path), fake)
    src.sample_once(epoch("2026-12-12T18:06:30Z"), paths(tmp_path), fake)
    assert [a for _, a in fake.polls] == [True, False]


def test_prunes_files_older_than_30_days(tmp_path):
    (tmp_path / "20261111.jsonl").write_text("{}\n")
    (tmp_path / "20261113.jsonl").write_text("{}\n")
    src.sample_once(NOW, paths(tmp_path), Fake())
    assert not (tmp_path / "20261111.jsonl").exists()
    assert (tmp_path / "20261113.jsonl").exists()


def test_status_error_still_writes_row(tmp_path):
    src.sample_once(NOW, paths(tmp_path), Fake(poll_error="timeout"))
    rows = [l for l in lines(tmp_path) if l["kind"] == "radiod"]
    assert rows and all(r["ruler_state"] == "no-status" for r in rows)
    assert rows[0]["status_error"] == "timeout"


def test_no_radiod_running_writes_only_sampler_line(tmp_path):
    src.sample_once(NOW, paths(tmp_path), Fake(radiods=()))
    assert [l["kind"] for l in lines(tmp_path)] == ["client", "sampler"]


def test_restart_count_is_a_delta(tmp_path):
    fake = Fake(radiods=(("b4", "b4-status.local"),))
    counts = iter([3, 5])
    fake.unit_downtime = lambda unit, since, now: {"radiod_down_s": 0.0, "nrestarts": next(counts)}
    src.sample_once(NOW, paths(tmp_path), fake)
    src.sample_once(NOW + 60, paths(tmp_path), fake)
    rows = [l for l in lines(tmp_path) if l["kind"] == "radiod"]
    assert [r["restarts"] for r in rows] == [None, 2]


def test_status_address_from_conf(tmp_path):
    conf = tmp_path / "radiod@b4.conf"
    conf.write_text("[global]\nstatus = b4-status.local  # comment\n")
    assert src.status_address("b4", conf_dir=str(tmp_path)) == "b4-status.local"
    assert src.status_address("zz", conf_dir=str(tmp_path)) == "zz-status.local"


def test_journal_json_parsing():
    out = ('{"__CURSOR":"c1","MESSAGE":"radiod: hello"}\n'
           '{"__CURSOR":"c2","MESSAGE":"RX888 FX3 reports PIB errors +3 (last arg 0x0001), '
           'streaming faults +0, boot count 7 \\u2014 FX3 OVERFLOW"}\n')
    parsed, cursor = src.parse_journal_json(out)
    assert cursor == "c2" and [p["kind"] for p in parsed] == ["fx3"]


def test_systemctl_show_parsing():
    text = ("ActiveState=active\nActiveEnterTimestamp=@1797098460\n"
            "InactiveEnterTimestamp=@1797098455\nNRestarts=4\n")
    d = src.downtime_from_show(text, since=1797098430.0, now=1797098490.0)
    assert d == {"radiod_down_s": 5.0, "nrestarts": 4}
    idle = src.downtime_from_show("ActiveState=failed\nInactiveEnterTimestamp=@1797098450\nNRestarts=4\n",
                                  since=1797098430.0, now=1797098490.0)
    assert idle["radiod_down_s"] == 40.0
