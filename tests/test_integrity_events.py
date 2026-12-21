"""Events by stage, with their likely causes (per-machine integrity, Task 3)."""
import json
import os
import re
import pytest

from sigmond import integrity, integrity_events as ev
from sigmond import integrity_sources as src
from test_integrity_machine import Sources
from test_integrity_sampler import NOW, epoch

UTC = "2026-12-19T21:34:12Z"


def row(utc=UTC, machine="AC0G-B2", usb=None, fft=None, sending=None, wire=None,
        receive_queue=None, client=None, **evidence):
    stages = {}
    for name, val in (("usb", usb), ("fft", fft), ("sending", sending), ("wire", wire),
                      ("receive_queue", receive_queue), ("client", client)):
        if val is not None:
            stages[name] = val
    base = {"compact_stall": 0, "pgscan_direct": 0, "thp_fault_fallback": 0,
            "psi_cpu_avg10": 1.0, "cpu_busy_max_pct": 10.0, "cpu_at_cap": False,
            "freq_cap_mhz": 1400, "thp": "always"}
    base.update(evidence)
    return {"kind": "machine", "utc": utc, "machine": machine, "role": "both",
            "stages": stages, "not_counted": [], "cause_evidence": base}


def causes(stage_row, radiod_rows=(), client_lines=(), stage="receive_queue"):
    return ev.causes_for(stage, stage_row, list(radiod_rows), list(client_lines))


Q = {"hfdl-recorder": 14}


# --- one rule each, only that evidence moved -------------------------------

def test_compaction_needs_thp_not_never():
    assert causes(row(receive_queue=Q, compact_stall=3)) == ["compaction"]
    assert causes(row(receive_queue=Q, pgscan_direct=9)) == ["compaction"]
    assert causes(row(receive_queue=Q, compact_stall=3, thp="never")) == []


def test_cpu_at_cap_with_cpufreq_needs_the_clock_at_cap():
    r = row(receive_queue=Q, cpu_busy_max_pct=97, cpu_at_cap=True)
    assert causes(r) == ["cpu_at_cap"]
    r = row(receive_queue=Q, psi_cpu_avg10=31.0, cpu_at_cap=True)
    assert causes(r) == ["cpu_at_cap"]
    assert causes(row(receive_queue=Q, cpu_busy_max_pct=97, cpu_at_cap=False)) == []
    assert causes(row(receive_queue=Q, cpu_busy_max_pct=50, cpu_at_cap=True)) == []


def test_cpu_at_cap_in_a_guest_fires_on_busy_or_psi_alone():
    g = dict(cpu_at_cap=None, freq_cap_mhz=None, clock="not visible in a guest")
    r = row(receive_queue=Q, cpu_busy_max_pct=97, **g)
    assert causes(r) == ["cpu_at_cap"]
    assert causes(row(receive_queue=Q, psi_cpu_avg10=25.0, **g)) == ["cpu_at_cap"]
    assert causes(row(receive_queue=Q, **g)) == []
    e = ev.minute_events(row(receive_queue=Q, cpu_busy_max_pct=97, **g), [], [], 1)[0]
    assert e["evidence"]["freq_cap_mhz"] is None
    assert e["evidence"]["clock"] == "not visible in a guest"


def test_fragmentation():
    assert causes(row(receive_queue=Q, wire={"reasm_fails": 2}),
                  stage="wire") == ["fragmentation"]
    assert causes(row(wire={"reasm_timeout": 1}), stage="wire") == ["fragmentation"]
    assert causes(row(wire={"reasm_fails": 0, "reasm_timeout": None}), stage="wire") == []


def test_sender_buffer():
    assert causes(row(sending={"sndbuf_errors": 4}), stage="sending") == ["sender_buffer"]
    assert causes(row(sending={"sndbuf_errors": 0}), stage="sending") == []


def test_fft_late():
    r = row(fft={"garbled_blocks": 136, "worst_lag": 17.6})
    assert causes(r, stage="fft") == ["fft_late"]
    assert causes(row(fft={"garbled_blocks": 0, "worst_lag": 17.6}), stage="fft") == []


def test_minute_burst_rides_beside_other_causes_when_a_late_start_is_in_seconds_0_to_10():
    t5 = epoch("2026-12-19T21:34:05Z")
    t30 = epoch("2026-12-19T21:34:30Z")
    assert causes(row(receive_queue=Q), [{"fft_late_starts": [t5]}]) == ["minute_burst"]
    assert causes(row(receive_queue=Q), [{"fft_late_starts": [t30]}]) == []
    assert causes(row(receive_queue=Q, compact_stall=1),
                  [{"fft_late_starts": [t5]}]) == ["compaction", "minute_burst"]
    fft = row(fft={"garbled_blocks": 9, "worst_lag": 5.0})
    assert causes(fft, [{"fft_late_starts": [t5]}], stage="fft") == ["fft_late", "minute_burst"]
    assert causes(fft, [{"fft_late_starts": [t30]}], stage="fft") == ["fft_late"]


def test_usb():
    assert causes(row(usb={"failed_samples": 8192}), stage="usb") == ["usb"]
    assert causes(row(usb={"short_xfers": 1}), stage="usb") == ["usb"]
    assert causes(row(usb={"failed_samples": 0, "short_xfers": 0}), stage="usb") == []


def test_restart_of_a_radiod_or_a_client():
    assert causes(row(receive_queue=Q), [{"restarts": 1}]) == ["restart"]
    assert causes(row(receive_queue=Q), [{"restarts": 0, "radiod_down_s": 0.0}]) == []
    assert causes(row(receive_queue=Q), [], [{"restarts": 1}]) == ["restart"]
    # a unit down for part of the minute and active now restarted
    assert causes(row(receive_queue=Q), [],
                  [{"down_s": 12.0, "active": True}]) == ["restart"]


def test_a_stopped_client_unit_is_not_a_restart():
    stopped = {"down_s": 60.0, "active": False, "nrestarts": 0}
    assert causes(row(receive_queue=Q), [], [stopped]) == []
    assert causes(row(receive_queue=Q), [], [{"down_s": 60.0, "active": True}]) == []


# --- events -----------------------------------------------------------------

def test_no_rule_fits_reads_unknown():
    e = ev.minute_events(row(receive_queue={"hfdl-recorder": 14}), [], [], 1)
    assert e[0]["cause"] == "unknown" and e[0]["causes"] == []


def test_several_rules_list_strongest_first():
    e = ev.minute_events(row(receive_queue={"x": 1}, compact_stall=3, thp="always",
                             cpu_busy_max_pct=97, cpu_at_cap=True), [], [], 1)
    assert e[0]["causes"] == ["compaction", "cpu_at_cap"]
    assert e[0]["cause"] == "compaction"


def test_a_null_delta_makes_no_event():
    assert ev.minute_events(row(wire={"reasm_fails": None}), [], [], 1) == []
    assert ev.minute_events(row(receive_queue={"x": None}), [], [], 1) == []
    assert ev.minute_events(row(usb={"failed_samples": 0}), [], [], 1) == []


def test_event_id_shape_and_exact_fields():
    e = ev.minute_events(row(receive_queue={"x": 5}), [], [], 1)
    assert re.fullmatch(r"B2-\d{8}T\d{6}Z-receive_queue-\d+", e[0]["id"])
    assert e[0]["id"] == "B2-20261219T213412Z-receive_queue-1"
    assert list(e[0]) == ["id", "t", "end", "machine", "stage", "counter", "amount",
                          "unit", "client", "stream", "cause", "causes", "evidence", "note"]
    assert e[0]["t"] == e[0]["end"] == UTC and e[0]["note"] is None
    assert e[0]["machine"] == "AC0G-B2" and e[0]["client"] == "x"
    assert e[0]["counter"] == "socket_drops" and e[0]["amount"] == 5


def test_ids_differ_within_one_minute():
    e = ev.minute_events(row(wire={"reasm_fails": 1, "nic_rx_drops": 2}), [], [], 1)
    assert len({x["id"] for x in e}) == 2


def test_units():
    e = ev.minute_events(row(usb={"failed_samples": 1, "short_xfers": 2,
                                  "stepped_lost_samples": 3},
                             fft={"garbled_blocks": 4}, sending={"sndbuf_errors": 5}),
                         [], [], 1)
    unit = {x["counter"]: x["unit"] for x in e}
    assert unit["failed_samples"] == "samples" and unit["stepped_lost_samples"] == "samples"
    assert unit["garbled_blocks"] == "blocks" and unit["sndbuf_errors"] == "packets"
    # C2: each counter keeps its own unit, so no reader sums different ones.
    assert unit["short_xfers"] == "transfers"
    e = ev.minute_events(row(usb={"zero_blocks": 6}), [], [], 1)
    assert e[0]["unit"] == "blocks"


def test_worst_lag_never_makes_an_event_but_rides_on_an_fft_event():
    assert ev.minute_events(row(fft={"garbled_blocks": 0, "worst_lag": 3.1}), [], [], 1) == []
    e = ev.minute_events(row(fft={"garbled_blocks": 9, "worst_lag": 17.6}), [], [], 1)
    assert len(e) == 1 and e[0]["evidence"]["worst_lag"] == 17.6


def test_rcvbuf_errors_alone_is_a_hostwide_event():
    e = ev.minute_events(row(receive_queue={"rcvbuf_errors": 7}), [], [], 1)
    assert len(e) == 1 and e[0]["client"] is None
    assert e[0]["counter"] == "rcvbuf_errors" and e[0]["amount"] == 7


def test_rcvbuf_errors_rides_when_a_client_drop_explains_it():
    e = ev.minute_events(row(receive_queue={"x": 3, "rcvbuf_errors": 7}), [], [], 1)
    assert len(e) == 1 and e[0]["client"] == "x"
    assert e[0]["evidence"]["rcvbuf_errors"] == 7


def test_stream_for_receiver_and_client_stages():
    rads = [{"kind": "radiod", "status_addr": "b4-status.local"}]
    e = ev.minute_events(row(sending={"sndbuf_errors": 1}, receive_queue={"x": 2}),
                         rads, [], 1)
    by = {x["stage"]: x for x in e}
    assert by["sending"]["stream"] == {"status": "b4-status.local",
                                       "statuses": ["b4-status"]}
    assert by["receive_queue"]["stream"] is None
    demand = {"clients": {"x": {"status": "b1a-status.local"}}}
    e = ev.minute_events(row(receive_queue={"x": 2}), rads, [], 1, demand=demand)
    assert e[0]["stream"] == {"status": "b1a-status.local", "statuses": ["b1a-status"]}


# --- B2: a cause applies only to the stages it can explain --------------------

def test_a_usb_event_never_takes_fragmentation_from_the_same_minute():
    r = row(usb={"short_xfers": 3}, wire={"reasm_fails": 2})
    by = {x["stage"]: x for x in ev.minute_events(r, [], [], 1)}
    assert "fragmentation" not in by["usb"]["causes"] and by["usb"]["cause"] == "usb"
    assert by["wire"]["causes"] == ["fragmentation"]


def test_a_receive_queue_event_still_takes_cpu_at_cap():
    r = row(usb={"short_xfers": 1}, receive_queue={"x": 4},
            cpu_busy_max_pct=97, cpu_at_cap=True)
    by = {x["stage"]: x for x in ev.minute_events(r, [], [], 1)}
    assert by["receive_queue"]["cause"] == "cpu_at_cap"
    assert "cpu_at_cap" not in by["usb"]["causes"]


def test_a_stage_with_no_fitting_cause_reads_unknown():
    r = row(wire={"nic_rx_drops": 2}, sending={"sndbuf_errors": 1})
    by = {x["stage"]: x for x in ev.minute_events(r, [], [], 1)}
    assert by["wire"]["cause"] == "unknown" and by["wire"]["causes"] == []
    assert by["sending"]["cause"] == "sender_buffer"


def test_the_stage_cause_table_names_every_stage_and_cause():
    assert set(ev.STAGE_CAUSES) == {"usb", "fft", "sending", "wire", "receive_queue",
                                    "client"}
    assert set().union(*ev.STAGE_CAUSES.values()) == set(ev.CAUSES)


# --- B4: the stream join can fire for every receive-side event ------------------

DEMAND2 = {"clients": {"hfdl": {"status": "KFS-OMNI-status.local",
                                "statuses": ["KFS-OMNI-status.local", "b1a-status.local:5006"]},
                       "wspr": {"status": "b1a-status.local"}}}


def test_a_wire_event_carries_every_status_the_machine_receives():
    e = ev.minute_events(row(wire={"reasm_fails": 2}), [], [], 1, demand=DEMAND2)[0]
    assert e["stream"] == {"statuses": ["b1a-status", "kfs-omni-status"]}


def test_a_hostwide_receive_queue_event_carries_every_status():
    e = ev.minute_events(row(receive_queue={"rcvbuf_errors": 3}), [], [], 1,
                         demand=DEMAND2)[0]
    assert e["client"] is None
    assert e["stream"]["statuses"] == ["b1a-status", "kfs-omni-status"]


def test_a_client_event_carries_every_instance_status():
    e = ev.minute_events(row(receive_queue={"hfdl": 3}), [], [], 1, demand=DEMAND2)[0]
    assert e["stream"] == {"status": "KFS-OMNI-status.local",
                           "statuses": ["b1a-status", "kfs-omni-status"]}


def test_a_sending_event_carries_every_local_radiod():
    rads = [{"status_addr": "B4-status.local"}, {"status_addr": "b4b-status.local:5006"}]
    e = ev.minute_events(row(sending={"sndbuf_errors": 1}), rads, [], 1)[0]
    assert e["stream"]["statuses"] == ["b4-status", "b4b-status"]


def test_status_addresses_normalise():
    n = ev.normalise_status
    assert n("KFS-OMNI-status.local") == n("kfs-omni-status") == "kfs-omni-status"
    assert n("b1a-status.local:5006") == "b1a-status"
    assert n("b1a-status.local.") == "b1a-status"
    assert n("239.1.2.3:5006") == "239.1.2.3"
    assert n("") is None and n(None) is None and n(5) is None


def test_client_stage_event_for_fill():
    e = ev.minute_events(row(client={"hf-timestd": 960}), [], [], 1)
    assert e[0]["stage"] == "client" and e[0]["client"] == "hf-timestd"
    assert e[0]["amount"] == 960 and e[0]["unit"] == "samples"


def test_deferred_stages():
    assert ev.DEFERRED_STAGES == {"client": "stream-quality snapshot, v3.101"}
    assert ev.CAUSES == ("compaction", "cpu_at_cap", "fragmentation", "sender_buffer",
                         "fft_late", "minute_burst", "usb", "restart")


# --- merge ------------------------------------------------------------------

def minute(m, n):
    return ev.minute_events(row(utc=f"2026-12-19T21:{m:02d}:12Z", receive_queue={"x": n}),
                            [], [], 1)


def test_consecutive_minutes_merge_and_a_quiet_minute_closes():
    t = lambda m: epoch(f"2026-12-19T21:{m:02d}:12Z")
    open_, closed = ev.merge([], minute(34, 10), t(34))
    assert len(open_) == 1 and closed == []
    open_, closed = ev.merge(open_, minute(35, 5), t(35))
    assert len(open_) == 1 and closed == []
    assert open_[0]["amount"] == 15
    open_, closed = ev.merge(open_, minute(36, 0), t(36))      # nothing this minute
    assert open_ == [] and len(closed) == 1
    c = closed[0]
    assert c["amount"] == 15 and c["t"] == "2026-12-19T21:34:12Z"
    assert c["end"] == "2026-12-19T21:35:12Z"
    assert c["id"] == "B2-20261219T213412Z-receive_queue-1"


def test_a_different_cause_does_not_continue_an_event():
    t = lambda m: epoch(f"2026-12-19T21:{m:02d}:12Z")
    a = minute(34, 10)
    b = ev.minute_events(row(utc="2026-12-19T21:35:12Z", receive_queue={"x": 4},
                             compact_stall=1), [], [], 1)
    open_, closed = ev.merge(a, b, t(35))
    assert len(open_) == 1 and len(closed) == 1 and open_[0]["cause"] == "compaction"


def test_an_event_closes_after_sixty_minutes():
    t0 = epoch("2026-12-19T21:00:12Z")
    open_ = ev.minute_events(row(utc="2026-12-19T21:00:12Z", receive_queue={"x": 1}),
                             [], [], 1)
    for m in range(1, 61):
        now = t0 + 60 * m
        stamp = integrity._utc_text(now)
        new = ev.minute_events(row(utc=stamp, receive_queue={"x": 1}), [], [], 1)
        open_, closed = ev.merge(open_, new, now)
        if closed:
            break
    assert m == 60 and len(closed) == 1 and closed[0]["amount"] == 60
    assert len(open_) == 1 and open_[0]["t"] == stamp


# --- files ------------------------------------------------------------------

def test_read_events_returns_closed_and_open(tmp_path):
    closed = ev.minute_events(row(receive_queue={"x": 3}), [], [], 1)[0]
    day = tmp_path / "events-20261219.jsonl"
    day.write_text(json.dumps(closed) + "\n")
    (tmp_path / "events-notes.jsonl").write_text(json.dumps({"id": "n"}) + "\n")
    op = ev.minute_events(row(utc="2026-12-19T22:00:12Z", receive_queue={"x": 2}),
                          [], [], 1)[0]
    (tmp_path / "state.json").write_text(json.dumps({"_open_events": [op]}))
    got = ev.read_events(str(tmp_path), epoch("2026-12-19T00:00:00Z"),
                         epoch("2026-12-20T00:00:00Z"))
    assert [g["amount"] for g in got] == [3, 2]
    assert not got[0].get("open") and got[1]["open"] is True
    assert ev.read_events(str(tmp_path), epoch("2026-12-20T00:00:00Z"),
                          epoch("2026-12-21T00:00:00Z")) == []


# --- the sampler ------------------------------------------------------------

class Lossy(Sources):
    """A client machine whose socket drops rise each call."""

    def __init__(self):
        super().__init__(radiods=[], clients=[
            {"kind": "client", "utc": "x", "client": "hfdl-recorder@a.service",
             "down_s": 0.0, "nrestarts": 0, "active": True}])
        self.drops = 100

    def client_uids(self):
        return {1001: "hfdl-recorder"}

    def load_texts(self):
        self.drops += 10
        return {"udp_sockets": "sl local_address x x x x x uid x inode x x drops\n"
                f" 0: 0100007F:1F90 0 0 0 0 0 1001 0 555 1 0 0 {self.drops}\n"}


def test_sampler_keeps_open_events_and_writes_a_closed_one_once(tmp_path):
    s = Lossy()
    p = {"integrity_dir": str(tmp_path)}
    src.sample_once(NOW, p, s)                               # first run: no delta
    src.sample_once(NOW + 60, p, s)                          # +10 drops
    st = json.loads((tmp_path / "state.json").read_text())
    assert len(st["_open_events"]) == 1 and st["_open_events"][0]["amount"] == 10
    assert not list(tmp_path.glob("events-2*.jsonl"))
    s.load_texts = lambda: {"udp_sockets": "sl\n 0: 0100007F:1F90 0 0 0 0 0 1001 0 555 1 0 0 "
                            f"{s.drops}\n"}                   # quiet minute
    src.sample_once(NOW + 120, p, s)
    day = tmp_path / "events-20261212.jsonl"
    got = [json.loads(l) for l in day.read_text().splitlines()]
    assert len(got) == 1 and got[0]["amount"] == 10 and got[0]["client"] == "hfdl-recorder"
    assert json.loads((tmp_path / "state.json").read_text())["_open_events"] == []
    src.sample_once(NOW + 180, p, s)
    assert len(day.read_text().splitlines()) == 1            # never rewritten


def test_sampler_files_stay_readable_whatever_the_umask(tmp_path):
    """Doctor and align run as the operator, not as sigmond: every file they
    read must stay world-readable even under a tight umask (A1)."""
    old = os.umask(0o077)
    try:
        s = Lossy()
        p = {"integrity_dir": str(tmp_path)}
        src.sample_once(NOW, p, s)
        src.sample_once(NOW + 60, p, s)
        s.load_texts = lambda: {"udp_sockets": "sl\n 0: 0100007F:1F90 0 0 0 0 0 1001 0 555 "
                                f"1 0 0 {s.drops}\n"}
        src.sample_once(NOW + 120, p, s)                    # closes the event
    finally:
        os.umask(old)
    for name in ("state.json", "20261212.jsonl", "events-20261212.jsonl"):
        assert (tmp_path / name).stat().st_mode & 0o777 == 0o644, name


def test_a_note_file_stays_readable_whatever_the_umask(tmp_path):
    closed, _ = _noted_dir(tmp_path)
    old = os.umask(0o077)
    try:
        ev.add_note(str(tmp_path), closed["id"], "x", "mjh", NOW)
    finally:
        os.umask(old)
    assert (tmp_path / ev.NOTES_FILE).stat().st_mode & 0o044 == 0o044


def test_an_unreadable_state_file_raises_never_reads_as_no_events(tmp_path):
    """A reader that cannot see the open events must not answer "none" (A1)."""
    (tmp_path / "state.json").mkdir()                   # exists, cannot be read
    with pytest.raises(OSError):
        ev.read_events(str(tmp_path), 0.0, NOW)
    (tmp_path / "state.json").rmdir()
    assert ev.read_events(str(tmp_path), 0.0, NOW) == []  # absent: nothing open


def test_an_unreadable_event_file_raises(tmp_path):
    (tmp_path / "events-20261219.jsonl").mkdir()
    with pytest.raises(OSError):
        ev.read_events(str(tmp_path), 0.0, NOW)


def test_prune_covers_event_files_but_never_the_notes(tmp_path):
    for name in ("20260101", "20261211"):
        (tmp_path / f"{name}.jsonl").write_text("")
        (tmp_path / f"events-{name}.jsonl").write_text("")
    (tmp_path / "events-notes.jsonl").write_text("{}\n")
    src._prune(tmp_path, NOW)
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == ["20261211.jsonl", "events-20261211.jsonl", "events-notes.jsonl"]


def test_radiod_row_carries_the_late_start_times():
    from test_integrity_fft_late import row as late_row, LATE, RATE
    r = late_row(RATE, LATE)
    assert isinstance(r["fft_late_starts"], list) and len(r["fft_late_starts"]) == 1


def test_sampler_deltas_client_nrestarts_and_keeps_the_demand_map_in_state(tmp_path):
    s = Lossy()
    p = {"integrity_dir": str(tmp_path)}
    src.sample_once(NOW, p, s)
    n = {"v": 0}
    base = s.client_lines
    s.client_lines = lambda now, since: [dict(c, nrestarts=n["v"]) for c in base(now, since)]
    src.sample_once(NOW + 60, p, s)
    st = json.loads((tmp_path / "state.json").read_text())
    assert "restart" not in st["_open_events"][0]["causes"]
    n["v"] = 1
    st["_demand"] = {"clients": {"hfdl-recorder": {"status": "b1a-status.local"}}}
    (tmp_path / "state.json").write_text(json.dumps(st))
    src.sample_once(NOW + 120, p, s)
    e = json.loads((tmp_path / "state.json").read_text())["_open_events"]
    assert any("restart" in x["causes"] for x in e)
    assert any(x["stream"] == {"status": "b1a-status.local", "statuses": ["b1a-status"]}
               for x in e)


# --- notes ------------------------------------------------------------------

def _noted_dir(tmp_path):
    closed = ev.minute_events(row(receive_queue={"x": 3}), [], [], 1)[0]
    (tmp_path / "events-20261219.jsonl").write_text(json.dumps(closed) + "\n")
    op = ev.minute_events(row(utc="2026-12-19T22:00:12Z", receive_queue={"x": 2}),
                          [], [], 1)[0]
    (tmp_path / "state.json").write_text(json.dumps({"_open_events": [op]}))
    return closed, op


def _window():
    return epoch("2026-12-19T00:00:00Z"), epoch("2026-12-20T00:00:00Z")


def test_a_note_attaches_to_a_closed_and_an_open_event(tmp_path):
    closed, op = _noted_dir(tmp_path)
    ev.add_note(str(tmp_path), closed["id"], "switch swapped", "mjh", NOW)
    ev.add_note(str(tmp_path), op["id"], "ledger-123", "rob", NOW)
    got = ev.read_events(str(tmp_path), *_window())
    assert [g["notes"][0]["note"] for g in got] == ["switch swapped", "ledger-123"]
    n = got[0]["notes"][0]
    assert set(n) == {"id", "t", "author", "note"}
    assert n["id"] == closed["id"] and n["author"] == "mjh"
    assert n["t"] == integrity._utc_text(NOW)


def test_a_second_note_appends_and_both_stay(tmp_path):
    closed, _ = _noted_dir(tmp_path)
    ev.add_note(str(tmp_path), closed["id"], "first", "mjh", NOW)
    ev.add_note(str(tmp_path), closed["id"], "second", "rob", NOW + 5)
    got = ev.read_events(str(tmp_path), *_window())
    assert [n["note"] for n in got[0]["notes"]] == ["first", "second"]
    assert [n["note"] for n in ev.notes_by_event(str(tmp_path))[closed["id"]]] == \
        ["first", "second"]


def test_an_unknown_id_raises_and_writes_nothing(tmp_path):
    _noted_dir(tmp_path)
    with pytest.raises(KeyError):
        ev.add_note(str(tmp_path), "B2-nope-1", "x", "mjh", NOW)
    assert not (tmp_path / "events-notes.jsonl").exists()


def test_a_noted_event_still_counts(tmp_path):
    closed, _ = _noted_dir(tmp_path)
    before = ev.read_events(str(tmp_path), *_window())
    ev.add_note(str(tmp_path), closed["id"], "explained", "mjh", NOW)
    after = ev.read_events(str(tmp_path), *_window())
    assert len(after) == len(before) == 2
    assert [a["amount"] for a in after] == [3, 2]
    assert after[0]["note"] is None          # the event file is not rewritten


def test_a_symlinked_notes_file_is_refused_and_its_target_untouched(tmp_path):
    closed, _ = _noted_dir(tmp_path)
    target = tmp_path / "victim"
    target.write_text("keep\n")
    (tmp_path / "events-notes.jsonl").symlink_to(target)
    with pytest.raises(OSError):
        ev.add_note(str(tmp_path), closed["id"], "x", "mjh", NOW)
    assert target.read_text() == "keep\n"


def test_a_notes_file_that_is_not_regular_is_refused(tmp_path):
    closed, _ = _noted_dir(tmp_path)
    (tmp_path / "events-notes.jsonl").mkdir()
    with pytest.raises(OSError):
        ev.add_note(str(tmp_path), closed["id"], "x", "mjh", NOW)


def test_a_normal_note_write_still_works_after_hardening(tmp_path):
    closed, _ = _noted_dir(tmp_path)
    ev.add_note(str(tmp_path), closed["id"], "ok", "mjh", NOW)
    assert (tmp_path / "events-notes.jsonl").stat().st_mode & 0o777 in (0o664, 0o644, 0o640, 0o660)
    assert ev.notes_by_event(str(tmp_path))[closed["id"]][0]["note"] == "ok"


def test_a_hard_linked_notes_file_is_refused_and_untouched(tmp_path):
    closed, _ = _noted_dir(tmp_path)
    other = tmp_path / "elsewhere"
    other.write_text("")
    os.link(other, tmp_path / "events-notes.jsonl")      # nlink == 2
    with pytest.raises(OSError):
        ev.add_note(str(tmp_path), closed["id"], "x", "mjh", NOW)
    assert other.read_text() == ""


def test_the_drop_runs_before_the_notes_file_is_opened(tmp_path, monkeypatch):
    calls = []
    real_open = os.open

    def spy_open(path, *a, **kw):
        calls.append(("open", str(path)))
        return real_open(path, *a, **kw)

    monkeypatch.setattr(os, "open", spy_open)
    ev._write_note(tmp_path, b"{}\n", lambda st: calls.append(("drop", st.st_uid)))
    names = [c[0] for c in calls]
    assert names == ["open", "drop", "open"]
    assert calls[0][1] == str(tmp_path) and calls[2][1] == ev.NOTES_FILE


def test_root_writes_through_a_child_that_drops_to_the_dir_owner(tmp_path, monkeypatch):
    closed, _ = _noted_dir(tmp_path)
    order = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(ev, "_drop_to_owner", lambda st: order.append("drop"))
    monkeypatch.setattr(ev, "_in_child", lambda fn: (order.append("child"), fn()))
    ev.add_note(str(tmp_path), closed["id"], "x", "mjh", NOW)
    assert order == ["child", "drop"]
    assert ev.notes_by_event(str(tmp_path))[closed["id"]][0]["note"] == "x"


def test_root_owned_directory_is_written_directly(tmp_path, monkeypatch):
    closed, _ = _noted_dir(tmp_path)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    real = os.fstat

    class Root:                     # the directory looks root-owned
        def __init__(self, st): self._st = st
        st_uid = 0
        def __getattr__(self, k): return getattr(self._st, k)

    monkeypatch.setattr(ev.os, "fstat", lambda fd: Root(real(fd)) if _is_dir(fd) else real(fd))
    monkeypatch.setattr(ev, "_in_child", lambda fn: pytest.fail("forked"))
    ev.add_note(str(tmp_path), closed["id"], "x", "mjh", NOW)
    assert (tmp_path / "events-notes.jsonl").exists()


def _is_dir(fd):
    import stat as _s
    return _s.S_ISDIR(os.stat(fd).st_mode)


def test_the_child_exit_code_decides(monkeypatch):
    with pytest.raises(OSError):
        ev._in_child(lambda: (_ for _ in ()).throw(OSError("no")))
    ev._in_child(lambda: None)
