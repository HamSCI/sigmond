"""smd doctor loss: the operator's view of the machine's rows and events."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path

import pytest

from sigmond import doctor_loss, integrity, integrity_events
from sigmond.integrity_capacity import UNMEASURED

REPO = Path(__file__).resolve().parent.parent
NOW = integrity._utc_epoch("2026-12-20T00:00:00Z")


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader("smd_under_test_doctor_loss",
                                                  str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_doctor_loss", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


smd = _load_smd()


def machine_row(role="client", stages=None, not_counted=(), utc="2026-12-19T23:59:12Z"):
    return {"kind": "machine", "utc": utc, "machine": "AC0G-B2", "role": role,
            "stages": stages if stages is not None else {
                "wire": {"reasm_fails": 0, "reasm_timeout": 0},
                "receive_queue": {"hf-timestd": 0, "rcvbuf_errors": 0},
                "client": {}},
            "not_counted": list(not_counted), "cause_evidence": {}}


def demand_row():
    work = {f"c{i}@default": 0.5 for i in range(6)}
    work["c6@default"] = 0.1
    work["c7@default"] = UNMEASURED
    work["c8@default"] = UNMEASURED
    return {"kind": "demand", "utc": "2026-12-19T23:00:00Z", "work": work,
            "streams_in": {
                "hf-timestd@default": {"status": "AC0G-B1-status.local", "channels": 10,
                                       "bytes_per_s": 4_000_000},
                "hfdl@default": {"status": "Firebat-status.local", "channels": 8,
                                 "bytes_per_s": 3_400_000}}}


def supply_row():
    return {"kind": "supply", "utc": "2026-12-19T23:00:00Z", "cpus": 16,
            "freq_cap_mhz": 3200, "mem_total_mb": 12288, "mem_available_low_mb": 5200,
            "thp": "madvise", "interfaces": {"eth0": {"speed_mbps": 1000, "mtu": 1500}},
            "client_cpu_avg": 38.0}


def event(n, stage, amount, client=None, noted=False, cause="cpu_at_cap", unit="packets"):
    e = {"id": f"B2-20261219T2134{n:02d}Z-{stage}-{n}", "t": "2026-12-19T21:34:12Z",
         "end": "2026-12-19T21:35:12Z", "machine": "AC0G-B2", "stage": stage,
         "counter": "x", "amount": amount, "unit": unit, "client": client,
         "stream": None, "cause": cause, "causes": [cause], "evidence": {}, "note": None}
    e["notes"] = [{"id": e["id"], "note": "looked"}] if noted else []
    return e


B2_SAMPLE = """\
Loss, AC0G-B2 (client; radiod on AC0G-B1, Firebat), last 24 h

Demand   18 streams in, 7.4 MB/s; 9 client instances, 3.1 cores (2 unmeasured)
Supply   16 CPUs, cap 3200 MHz; 12.0 GB, 5.1 free; eth0 1 Gb/s, MTU 1500; THP madvise
Reserve  clients 38 % avg (limit 60) · memory 42 % free (limit 33) · link 6 % (limit 50)

Stage            events  amount         cause                      noted
USB              -       (no radiod here)
FFT              -       (no radiod here)
wire             0       0 packets
receive queue    3       1,204 packets  cpu_at_cap (3)             1 of 3
  hf-timestd     2       1,190          cpu_at_cap
  hfdl           1       14             cpu_at_cap
client gaps      2       1,190 packets  (same as above)            2 of 2
  psk, wspr      not counted (no stream-quality snapshot yet)

5 events, 2 without a note.  Not counted: client gaps for psk, wspr."""


def b2_inputs():
    rows = [machine_row(not_counted=["client:psk", "client:wspr"]), demand_row(), supply_row()]
    events = [event(1, "receive_queue", 1000, "hf-timestd", noted=True),
              event(2, "receive_queue", 190, "hf-timestd"),
              event(3, "receive_queue", 14, "hfdl"),
              event(4, "client", 1000, noted=True),
              event(5, "client", 190, noted=True)]
    return rows, events


def test_b2_sample_renders_line_for_line():
    rows, events = b2_inputs()
    text, rc = doctor_loss.report(rows, events, 24, "AC0G-B2")
    assert text == B2_SAMPLE
    assert rc == 1                      # two events carry no note


def test_unnoted_event_exits_1_all_noted_exits_0():
    rows = [machine_row()]
    _, rc = doctor_loss.report(rows, [event(1, "receive_queue", 5, "hfdl")], 24, "AC0G-B2")
    assert rc == 1
    _, rc = doctor_loss.report(rows, [event(1, "receive_queue", 5, "hfdl", noted=True)],
                               24, "AC0G-B2")
    assert rc == 0
    text, rc = doctor_loss.report(rows, [], 24, "AC0G-B2")
    assert rc == 0 and "0 events, 0 without a note." in text


def test_receiver_only_prints_no_clients_here():
    row = machine_row(role="receiver", stages={
        "usb": {"failed_samples": 0}, "fft": {"garbled_blocks": 0},
        "sending": {"sndbuf_errors": 0}})
    text, rc = doctor_loss.report([row], [], 24, "AC0G-F1")
    assert rc == 0
    for label in ("wire", "receive queue", "client gaps"):
        line = [l for l in text.splitlines() if l.startswith(label)][0]
        assert "(no clients here)" in line
    assert "(no radiod here)" not in text
    assert any(l.startswith("sending") for l in text.splitlines())


def test_counted_stage_reading_null_exits_1_but_deferred_client_does_not():
    row = machine_row(stages={"wire": {"reasm_fails": None, "reasm_timeout": 0},
                              "receive_queue": {"hfdl": 0}, "client": {}},
                      not_counted=["client:hfdl"])
    text, rc = doctor_loss.report([row], [], 24, "AC0G-B2")
    assert rc == 1 and "Not counted: wire" in text
    ok = machine_row(not_counted=["client:hfdl"])
    text, rc = doctor_loss.report([ok], [], 24, "AC0G-B2")
    assert rc == 0 and "Not counted: client gaps for hfdl." in text


def test_no_rows_counts_nothing_and_exits_1():
    text, rc = doctor_loss.report([], [], 24, "AC0G-B2")
    assert rc == 1 and "nothing counted" in text


def test_over_limit_reserve_is_marked():
    s = dict(supply_row(), client_cpu_avg=72.0, mem_available_low_mb=2000)
    text, _ = doctor_loss.report([machine_row(), demand_row(), s], [], 24, "AC0G-B2")
    assert "clients 72 % avg (limit 60, over)" in text
    assert "memory 16 % free (limit 33, under)" in text


def test_limits_are_the_planning_doc_section_5_values():
    assert (doctor_loss.LIMIT_CLIENT_CPU_PCT, doctor_loss.LIMIT_MEM_FREE_PCT,
            doctor_loss.LIMIT_LINK_PCT) == (60, 33, 50)


# --- reading from disk, notes, the CLI ------------------------------------

def minute_rows(start, end, step=60, **kw):
    """A machine row each minute, stamped :12, from ``start`` to ``end``."""
    out, t = [], end - 48
    while t >= start:
        out.append(machine_row(utc=integrity._utc_text(t), **kw))
        t -= step
    return out[::-1]


def write_rows(d, rows):
    by = {}
    for r in rows:
        by.setdefault(r["utc"][:10].replace("-", ""), []).append(r)
    for day, rs in by.items():
        with open(d / f"{day}.jsonl", "a") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in rs))


def write_dir(tmp_path, rows=None):
    d = tmp_path / "integrity"
    d.mkdir()
    write_rows(d, (rows if rows is not None else minute_rows(NOW - 25 * 3600, NOW))
               + [demand_row(), supply_row()])
    e = event(1, "receive_queue", 9, "hfdl")
    e.pop("notes")
    (d / "events-20261219.jsonl").write_text(json.dumps(e) + "\n")
    return d, e["id"]


def test_run_reads_the_directory(tmp_path):
    d, _ = write_dir(tmp_path)
    text, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 1 and "1 events, 1 without a note." in text
    text, rc = doctor_loss.run(str(d), 0.5, None, NOW, "AC0G-B2")
    assert "0 events" in text


def test_run_absent_directory_does_not_crash(tmp_path):
    text, rc = doctor_loss.run(str(tmp_path / "none"), 24, None, NOW, "AC0G-B2")
    assert rc == 1 and "never ran" in text


def test_run_with_an_unreadable_state_file_exits_1(tmp_path):
    d, _ = write_dir(tmp_path)
    (d / "state.json").mkdir()                          # exists, cannot be read
    text, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 1 and "cannot read" in text


def test_since_overrides_hours(tmp_path):
    d, _ = write_dir(tmp_path)
    text, _ = doctor_loss.run(str(d), 24, "2026-12-19T22:00Z", NOW, "AC0G-B2")
    assert "0 events" in text and "last 2 h" in text


def test_note_writes_then_event_counts_as_noted(tmp_path):
    d, eid = write_dir(tmp_path)
    assert doctor_loss.add_note(str(d), eid, "hfdl was restarted", "mjh", NOW) == 0
    text, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 0 and "1 events, 0 without a note." in text


def test_note_unknown_id_exits_2_and_writes_nothing(tmp_path, capsys):
    d, _ = write_dir(tmp_path)
    assert doctor_loss.add_note(str(d), "B2-nope", "x", "mjh", NOW) == 2
    assert not (d / integrity_events.NOTES_FILE).exists()
    assert "B2-nope" in capsys.readouterr().err


def test_cli_parser_takes_loss_section_and_note():
    p = smd._build_parser()
    a = p.parse_args(["doctor", "loss", "--hours", "168", "--note", "ID", "text"])
    assert (a.section, a.hours, a.note) == ("loss", 168.0, ["ID", "text"])
    a = p.parse_args(["doctor"])
    assert a.section is None and a.hours == 24.0 and a.since is None


def test_cli_note_elevates_through_need_root(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(smd, "_need_root", lambda name: seen.append(name) or False)
    d, eid = write_dir(tmp_path)
    monkeypatch.setattr(smd, "_INTEGRITY_DIR", str(d))
    monkeypatch.setenv("SUDO_USER", "michael")
    ns = type("A", (), {"section": "loss", "hours": 24.0, "since": None,
                        "note": [eid, "ok"], "fix": False, "base": None})()
    assert smd.cmd_doctor(ns) == 0
    assert seen == ["doctor loss --note"]
    line = json.loads((d / integrity_events.NOTES_FILE).read_text())
    assert line["author"] == "michael" and line["note"] == "ok"


def test_full_doctor_loss_section_names_unnoted_events_in_a_kind_line():
    rows, events = b2_inputs()
    text, rc = doctor_loss.report(rows, events, 24, "AC0G-B2")
    line = doctor_loss.fleet_line(events)
    assert line == "    loss: 2 events without a note (receive_queue)"
    assert doctor_loss.fleet_line([event(1, "wire", 1, noted=True)]) is None


def test_doctor_loss_with_fix_is_an_error(capsys):
    ns = type("A", (), {"section": "loss", "hours": 24.0, "since": None,
                        "note": None, "fix": True, "base": None})()
    assert smd.cmd_doctor(ns) == 2
    assert "--fix" in capsys.readouterr().out


def test_full_doctor_run_prints_a_loss_kind_line_fleet_reads(tmp_path, capsys, monkeypatch):
    from sigmond.fleet import report_kinds
    d, _ = write_dir(tmp_path)
    monkeypatch.setattr(smd, "_INTEGRITY_DIR", str(d))
    monkeypatch.setattr(smd.time, "time", lambda: NOW)
    ns = type("A", (), {"hours": 24.0, "since": None, "note": None})()
    assert smd._doctor_loss(ns, section=False) == 1
    assert "loss" in report_kinds(capsys.readouterr().out)


def test_doctor_loss_alone_prints_no_kind_line(tmp_path, capsys, monkeypatch):
    from sigmond.fleet import report_kinds
    d, _ = write_dir(tmp_path)
    monkeypatch.setattr(smd, "_INTEGRITY_DIR", str(d))
    monkeypatch.setattr(smd.time, "time", lambda: NOW)
    ns = type("A", (), {"hours": 24.0, "since": None, "note": None})()
    assert smd._doctor_loss(ns, section=True) == 1
    assert "loss" not in report_kinds(capsys.readouterr().out)


# --- final fix wave ------------------------------------------------------------

def test_a_stale_sampler_exits_1_even_with_no_events(tmp_path):
    """B6: a sampler dead for 20 hours cannot say there was no loss."""
    d = tmp_path / "integrity"
    d.mkdir()
    write_rows(d, minute_rows(NOW - 24 * 3600, NOW - 20 * 3600))
    text, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 1
    assert "0 events" in text and "newest machine row" in text


def test_a_hole_in_the_rows_is_counted_and_exits_1(tmp_path):
    rows = minute_rows(NOW - 25 * 3600, NOW)
    del rows[-200:-190]                                  # ten minutes missing
    d = tmp_path / "integrity"
    d.mkdir()
    write_rows(d, rows)
    text, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 1 and "10 minutes without a machine row" in text


def test_a_blind_stage_in_the_middle_of_the_window_exits_1(tmp_path):
    rows = minute_rows(NOW - 25 * 3600, NOW)
    rows[-600]["stages"] = dict(rows[-600]["stages"],
                                wire={"reasm_fails": None, "reasm_timeout": 0})
    d = tmp_path / "integrity"
    d.mkdir()
    write_rows(d, rows)
    text, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 1 and "1 minutes with a stage not counted (wire)" in text
    assert "Not counted: wire" not in text               # the newest row counted it


def test_full_coverage_and_no_events_exits_0(tmp_path):
    d = tmp_path / "integrity"
    d.mkdir()
    write_rows(d, minute_rows(NOW - 25 * 3600, NOW))
    text, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 0, text
    assert "Counted  every minute of the window" in text


def test_a_deferred_stage_never_fails_coverage(tmp_path):
    d = tmp_path / "integrity"
    d.mkdir()
    write_rows(d, minute_rows(NOW - 25 * 3600, NOW, not_counted=["client:psk"]))
    _, rc = doctor_loss.run(str(d), 24, None, NOW, "AC0G-B2")
    assert rc == 0


def test_one_row_one_verdict_in_heartbeat_doctor_and_align():
    """B7: the same row reads counted, or not, in all three readers."""
    from sigmond import heartbeat
    ok = {"usb": {"failed_samples": None, "short_xfers": 0, "zero_blocks": 0,
                  "stepped_lost_samples": 0},
          "fft": {"garbled_blocks": 0, "worst_lag": None},
          "sending": {"sndbuf_errors": 0}}
    bad = dict(ok, fft={"garbled_blocks": None, "worst_lag": None})
    for stages, counted in ((ok, True), (bad, False)):
        row = machine_row(role="receiver", stages=stages, utc=integrity._utc_text(NOW - 30))
        hb = heartbeat._map_integrity({"rows": [], "machine": [row], "events": [], "now": NOW})
        _, rc = doctor_loss.report([row], [], 24, "AC0G-B2")
        cov = doctor_loss.coverage([row], NOW - 60, NOW)
        assert (hb["verdict"] == "VALID") is counted
        assert (rc == 0) is counted
        assert (cov["blind"] == 0) is counted


def test_a_blank_note_is_refused_and_writes_nothing(tmp_path, capsys):
    """C1: a blank note would clear the "no note" complaint and say nothing."""
    d, eid = write_dir(tmp_path)
    for text in ("", "   ", "\t\n"):
        assert doctor_loss.add_note(str(d), eid, text, "mjh", NOW) == 2
    assert not (d / integrity_events.NOTES_FILE).exists()
    assert "blank" in capsys.readouterr().err
    with pytest.raises(ValueError):
        integrity_events.add_note(str(d), eid, " ", "mjh", NOW)


def test_usb_amounts_never_sum_different_units():
    """C2: samples and transfers each get their own total."""
    row = machine_row(role="receiver", stages={
        "usb": {"failed_samples": 0, "short_xfers": 0, "zero_blocks": 0,
                "stepped_lost_samples": 0},
        "fft": {"garbled_blocks": 0, "worst_lag": None}, "sending": {"sndbuf_errors": 0}})
    events = [event(1, "usb", 8192, unit="samples", cause="usb"),
              event(2, "usb", 3, unit="transfers", cause="usb"),
              event(3, "usb", 8, unit="samples", cause="usb")]
    text, _ = doctor_loss.report([row], events, 24, "AC0G-F1")
    line = [l for l in text.splitlines() if l.startswith("USB")][0]
    assert "8,200 samples, 3 transfers" in line


def test_cli_blank_note_exits_2_before_elevating(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(smd, "_need_root", lambda name: seen.append(name) or False)
    d, eid = write_dir(tmp_path)
    monkeypatch.setattr(smd, "_INTEGRITY_DIR", str(d))
    ns = type("A", (), {"section": "loss", "hours": 24.0, "since": None,
                        "note": [eid, "  "], "fix": False, "base": None})()
    assert smd.cmd_doctor(ns) == 2
    assert seen == [] and not (d / integrity_events.NOTES_FILE).exists()
