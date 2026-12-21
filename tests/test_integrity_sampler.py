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
                 poll_error=None, inactive=()):
        self.radiods = list(radiods)
        self.inactive = set(inactive)
        self.poll_error = poll_error
        self.polls = []
        self.t = {r: (1_000 * 10**9, 10**12) for r, _ in radiods}

    def configured_radiods(self):
        return [(r, a, r not in self.inactive) for r, a in self.radiods]

    def journal_since(self, unit, cursor):
        return [], "cursor-" + unit

    def snapshot(self, addr, listen_s):
        self.polls.append(addr)
        if self.poll_error:
            return None, None, self.poll_error
        rid = [r for r, a in self.radiods if a == addr][0]
        gps, n = self.t[rid]
        self.t[rid] = (gps + 60 * 10**9, n + int(60 * RATE))
        st = {"gps_time_ns": gps, "input_samples": n, "samprate": RATE, "ssrc": 1}
        return st, {1: 0, 2: 0}, None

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

    def radiod_references(self):
        return {}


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


def test_sources_never_name_a_channel():
    # Polling a named SSRC makes radiod create it if absent (review, Critical 1).
    assert not hasattr(src.Sources, "poll_status")
    assert hasattr(src.Sources, "snapshot")


def test_status_from_packets_picks_lowest_ssrc_and_all_drops():
    pk = [{"ssrc": 7, "gps_time": 5, "input_samples": 10, "input_samprate": 64.8e6, "filter_drops": 2},
          {"ssrc": 3, "gps_time": 6, "input_samples": 11, "input_samprate": 64.8e6, "filter_drops": 0},
          {"ssrc": 9, "gps_time": None, "input_samples": None, "input_samprate": None, "filter_drops": 1}]
    st, drops = src.status_from_packets(pk)
    assert st == {"gps_time_ns": 6, "input_samples": 11, "samprate": 64.8e6, "ssrc": 3}
    assert drops == {7: 2, 3: 0, 9: 1}
    assert src.status_from_packets([]) == (None, None)


def test_stopped_radiod_still_gets_a_row(tmp_path):
    fake = Fake(inactive=("b1-b",))
    fake.unit_downtime = lambda unit, since, now: {
        "radiod_down_s": 60.0 if "b1-b" in unit else 0.0, "nrestarts": 0}
    src.sample_once(NOW, paths(tmp_path), fake)
    rows = {l["radiod"]: l for l in lines(tmp_path) if l["kind"] == "radiod"}
    assert rows["b1-b"]["ruler_state"] == "down"
    assert rows["b1-b"]["radiod_down_s"] == 60.0
    assert "b1b-status.local" not in fake.polls


def test_one_broken_radiod_does_not_cost_the_others_their_rows(tmp_path):
    fake = Fake()
    real = fake.journal_since
    def journal(unit, cursor):
        if "b1-b" in unit:
            raise RuntimeError("journal wedged")
        return real(unit, cursor)
    fake.journal_since = journal
    src.sample_once(NOW, paths(tmp_path), fake)
    rows = {l["radiod"]: l for l in lines(tmp_path) if l["kind"] == "radiod"}
    assert rows["b4"]["ruler_state"] == "first"
    assert "journal wedged" in rows["b1-b"]["status_error"]


def test_deadline_skips_the_rest(tmp_path, monkeypatch):
    fake = Fake()
    monkeypatch.setattr(src, "RUN_DEADLINE_S", -1.0)
    src.sample_once(NOW, paths(tmp_path), fake)
    rows = [l for l in lines(tmp_path) if l["kind"] == "radiod"]
    assert len(rows) == 2 and all("deadline" in r["status_error"] for r in rows)
    assert fake.polls == []


def test_bad_sidecar_does_not_stop_the_run(tmp_path):
    fake = Fake(radiods=(("b4", "b4-status.local"),))
    fake.closed_sidecars = lambda base, since: ([{"fill_runs": [[0, None]], "minute_boundary": "x"}], since + 1)
    src.sample_once(NOW, paths(tmp_path), fake)
    rows = [l for l in lines(tmp_path) if l["kind"] == "radiod"]
    assert rows[0]["sidecars_rejected"] == 1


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
    assert [l["kind"] for l in lines(tmp_path)] == ["client", "load", "machine", "sampler"]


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


def test_listing_failures_still_write_a_sampler_line(tmp_path):
    import subprocess
    fake = Fake()
    def boom(*a, **k):
        raise subprocess.TimeoutExpired("systemctl", 20)
    fake.configured_radiods = boom
    fake.client_lines = boom
    src.sample_once(NOW, paths(tmp_path), fake)
    got = lines(tmp_path)
    assert got[-1]["kind"] == "sampler" and "TimeoutExpired" in got[-1]["error"]


def test_sdr_events_with_string_timestamps(tmp_path):
    ev = tmp_path / "ev.jsonl"
    ev.write_text(
        '{"opened": "2026-12-12T18:00:00Z", "kinds": ["usb-remove"]}\n'
        '{"opened": "2026-12-12T18:01:10Z", "kinds": ["power-cycle"]}\n'
        '{"opened": 1797098490.0, "kinds": ["radiod-exit"]}\n'
        'not json\n')
    kinds = src.Sources().sdr_events_since(str(ev), epoch("2026-12-12T18:01:00Z"))
    assert kinds == ["power-cycle", "radiod-exit"]


def test_sdr_events_failure_is_not_fatal(tmp_path):
    fake = Fake(radiods=(("b4", "b4-status.local"),))
    def boom(path, since):
        raise TypeError("bad record")
    fake.sdr_events_since = boom
    src.sample_once(NOW, paths(tmp_path), fake)
    got = lines(tmp_path)
    assert got[-1]["kind"] == "sampler" and "bad record" in got[-1]["error"]
    assert any(l["kind"] == "radiod" for l in got)



def test_config_reference_declares_the_a_level(tmp_path):
    fake = Fake(radiods=(("KFS-NW", "KFS-NW-status.local"),))
    fake.radiod_references = lambda: {"KFS-NW": {"reference": "gpsdo:9DC7A57146", "radio_conf": ""}}
    src.sample_once(NOW, paths(tmp_path), fake)
    row = [l for l in lines(tmp_path) if l["kind"] == "radiod"][0]
    assert row["a_declared"] == "A1"
    assert "config: gpsdo 9DC7A57146" in row["a_declared_note"]
    assert row["a_config_disagrees"] is False
    assert row["floor_total"] is True          # T6 + A1


def test_unreadable_config_is_not_fatal(tmp_path):
    fake = Fake(radiods=(("b4", "b4-status.local"),))
    def boom():
        raise PermissionError("coordination.toml")
    fake.radiod_references = boom
    src.sample_once(NOW, paths(tmp_path), fake)
    got = lines(tmp_path)
    assert any(l["kind"] == "radiod" for l in got)
    assert "coordination.toml" in got[-1]["error"]


def test_journal_json_carries_each_line_time():
    out = ('{"__CURSOR":"c1","__REALTIME_TIMESTAMP":"1797098461250000","MESSAGE":"rx888 stopped"}\n'
           '{"__CURSOR":"c2","MESSAGE":"rx888 stopped"}\n')
    parsed, _ = src.parse_journal_json(out)
    assert parsed[0] == {"kind": "stop", "what": "rx888 stopped", "t": 1797098461.25}
    assert "t" not in parsed[1]
