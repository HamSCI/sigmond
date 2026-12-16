"""A unit that floods the journal shows up the day it starts.

Log floods appeared eight times in new places between 08-28 and 12-08.  On
2026-12-16 KFS-NW's psk-recorder wrote over 200,000 lines an hour; it hid its
own onset by pushing the older journal out.  Healthy stations' busiest unit
wrote about 3,400 an hour that day, so 10,000 is the bound."""

import json
import subprocess
from datetime import datetime, timezone

from sigmond import log_rate as L
from sigmond import service_events as S

NOW = datetime(2026, 12, 16, 12, 10, tzinfo=timezone.utc).timestamp()
PSK = "psk-recorder@KFS-SE.service"


def _line(t, unit=PSK):
    d = {"__REALTIME_TIMESTAMP": str(int(t * 1e6))}
    if unit:
        d["_SYSTEMD_UNIT"] = unit
    return json.dumps(d)


def _journal(lines, rc=0, seen=None):
    def run(argv, **kw):
        if seen is not None:
            seen.append(argv)
        return subprocess.CompletedProcess(argv, rc, "\n".join(lines), "no journal" if rc else "")
    return run


def test_lines_count_under_their_hour_and_unit():
    got = L.count(None, NOW, run=_journal(
        [_line(NOW - 5), _line(NOW - 4), _line(NOW - 3, None), "not json"]))
    assert got["hours"] == {"2026-12-16T12": {PSK: 2, "kernel": 1}}
    assert got["read_to"] == int(NOW) and got["error"] is None


def test_a_pass_adds_to_the_last_one_and_reads_only_what_is_new():
    seen = []
    first = L.count(None, NOW, run=_journal([_line(NOW - 5)]))
    got = L.count(first, NOW + 300, run=_journal([_line(NOW + 10)], seen=seen))
    assert got["hours"]["2026-12-16T12"][PSK] == 2
    assert f"--since=@{int(NOW)}" in seen[0] and f"--until=@{int(NOW) + 300}" in seen[0]
    assert any(a.startswith("--output-fields=") for a in seen[0])


def test_a_line_on_the_boundary_counts_once():
    line = _line(int(NOW))
    first = L.count(None, NOW, run=_journal([line]))
    got = L.count(first, NOW + 300, run=_journal([line]))
    assert got["hours"]["2026-12-16T12"][PSK] == 1


def test_after_a_long_gap_it_reads_five_minutes_only():
    seen = []
    L.count({"read_to": int(NOW) - 86400, "hours": {}}, NOW, run=_journal([], seen=seen))
    assert f"--since=@{int(NOW) - 300}" in seen[0]


def test_hours_older_than_a_day_go_and_quiet_units_leave_finished_hours():
    prev = {"read_to": int(NOW) - 300, "hours": {
        "2026-12-15T11": {PSK: 99999}, "2026-12-15T13": {PSK: 20000},
        "2026-12-16T11": {PSK: 20000, "cron.service": 3}}}
    got = L.count(prev, NOW, run=_journal([]))
    assert got["hours"] == {"2026-12-15T13": {PSK: 20000}, "2026-12-16T11": {PSK: 20000}}


def test_a_failed_read_keeps_the_counts_and_says_so():
    prev = {"read_to": int(NOW) - 300, "hours": {"2026-12-16T11": {PSK: 20000}}}
    got = L.count(prev, NOW, run=_journal([], rc=1))
    assert got["hours"] == prev["hours"] and got["read_to"] == prev["read_to"]
    assert "no journal" in got["error"]


def _hours(*counts):
    return {"hours": {f"2026-12-16T{h:02d}": {PSK: n} for h, n in enumerate(counts)}}


def test_three_hours_over_the_bound_is_a_flood():
    assert L.floods(_hours(20000, 50, 10001, 220000)) == {PSK: (3, 220000)}


def test_a_short_burst_is_not():
    assert L.floods(_hours(220000, 220000, 50)) == {}
    assert L.floods(_hours(3400, 3400, 3400, 10000)) == {}
    assert L.floods(None) == {}


def test_drift_item_names_the_unit_and_the_rate():
    (it,) = L.drift_items({"log_lines": _hours(20000, 20000, 220000)})
    assert (it.kind, it.severity, it.subject) == ("unit", "fault", f"log flood {PSK}")
    assert it.detail == f"{PSK} wrote over 10,000 log lines an hour in 3 of the last 24 hours (most: 220,000)"
    assert it.fix == f"journalctl -u {PSK} -n 50"
    assert L.drift_items(None) == []


def test_collect_carries_the_counts_from_the_last_status(tmp_path):
    prev = {"log_lines": {"read_to": int(NOW) - 300, "hours": {"2026-12-16T11": {PSK: 20000}}}}
    doc = S.collect(NOW, run=_journal([]), cgroup_root=tmp_path, units=[], prev=prev)
    assert doc["log_lines"]["hours"] == {"2026-12-16T11": {PSK: 20000}}


def test_last_status_reads_even_a_stale_file(tmp_path):
    p = tmp_path / "s.json"
    assert S.last_status(p) is None
    S.write_status({"generated_at": "2020-01-01T00:00:00Z", "log_lines": {"read_to": 1}}, path=p)
    assert S.last_status(p)["log_lines"] == {"read_to": 1}


def test_the_drift_report_carries_a_flood(tmp_path):
    from tests.test_drift_build_report import _readers
    from sigmond.drift import build_report as br
    r = _readers(tmp_path, service_events=lambda: {"log_lines": _hours(20000, 20000, 20000)})
    assert f"log flood {PSK}" in [i.subject for i in br.build("X", readers=r).items]
