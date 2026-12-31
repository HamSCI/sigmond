"""`smd watch <client> --json` and the feed that keeps its rows for a page."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_chirp_catalog as tcc  # noqa: E402
from sigmond import chirp_watch, watch_feed as wf, watch_json as wj  # noqa: E402
from test_chirp_watch import arrival, capture  # noqa: E402

smd = tcc.smd

FT8 = "2026/12/27 23:48:45 -9 0.85 14,074,511.0 ~ KJ5LCB W6MKL -01"
JT9 = "261227 234845 14074000 0 -12 0.2 511 ~ CQ N1NRA FN34 FT8"
MSK = "2026/12/27 23:48:45 3 0.1 50,260,900.0 & CQ K1JT FN20"


@pytest.fixture
def blocks(monkeypatch, tmp_path):
    f = open(tmp_path / "out", "w+")
    monkeypatch.setattr(wj, "_out", f)

    def read():
        f.seek(0)
        return [json.loads(ln) for ln in f.read().splitlines()]
    return read


def test_only_json_reaches_stdout(capsys):
    wj.begin()
    try:
        print("a heading")
        wj.emit("psk", "23:48:45", {"FT8": 1}, rows=[{"text": "é"}])
        print("a summary line")
    finally:
        wj.end()
    got = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
    assert len(got) == 1 and got[0]["summary"] == {"FT8": 1} and got[0]["rows"] == [{"text": "é"}]


def test_without_json_emit_is_silent(capsys):
    wj.emit("psk", "x", {})
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("line,mode,cal,want", [
    (FT8, "FT8", 0.65, {"time": "23:48:45", "mode": "FT8", "band": "20m", "mhz": 14.074511,
                        "snr_db": -9, "dt_s": 0.2, "text": "KJ5LCB W6MKL -01"}),
    (JT9, "FT8", 0.65, {"time": "23:48:45", "mode": "FT8", "band": "20m", "mhz": 14.074511,
                        "snr_db": -12, "dt_s": 0.2, "text": "CQ N1NRA FN34"}),
    (MSK, "MSK144", 0.0, {"time": "23:48:45", "mode": "MSK144", "band": "6m", "mhz": 50.2609,
                          "snr_db": 3, "dt_s": 0.1, "text": "CQ K1JT FN20"}),
    ("nonsense", "FT8", 0.0, {"mode": "FT8", "text": "nonsense"}),
])
def test_a_spot_row_matches_the_text(line, mode, cal, want):
    row = smd._psk_spot_row(line, mode, cal)
    assert row == want
    if mode == "FT8" and "mhz" in row:
        said = smd._psk_format_spot(line, cal, row["band"])
        for part in (f"{row['mhz']:.6f}", f"SNR {row['snr_db']:>3}", f"DT {row['dt_s']:+.2f}", row["text"]):
            assert part in said


def test_psk_loop_says_the_same_in_both(monkeypatch, tmp_path, blocks):
    f8, f4 = tmp_path / "rx-ft8.log", tmp_path / "rx-ft4.log"
    f8.write_text(""), f4.write_text("")
    calls = []

    def sleep(_s):
        calls.append(1)
        if len(calls) == 1:
            f8.write_text("\n".join([FT8, FT8.replace("14,074", "7,074")]) + "\n")
        else:
            raise KeyboardInterrupt
    monkeypatch.setattr(smd.time, "sleep", sleep)
    smd._psk_watch_cycle_loop([("rx", f8, f4)], max_lines_per_mode=1)
    b, = blocks()
    assert (b["time"], b["receiver"], b["summary"]) == ("23:48:45", "rx", {"FT8": 2, "FT4": 0})
    assert b["bands"] == {"40m": 1, "20m": 1} and list(b["bands"]) == ["40m", "20m"]
    assert len(b["rows"]) == 1 and b["more"] == 1


def test_wspr_row_survives_missing_values():
    assert smd._wspr_spot_row(("20", "K1JT", "FN20qi", -21.0, 0.3, 0, 14097100, 23)) == {
        "band": "20m", "mhz": 14.0971, "call": "K1JT", "grid": "FN20qi", "snr_db": -21.0,
        "dt_s": 0.3, "power_dbm": 23.0}
    assert smd._wspr_spot_row((None,) * 8)["call"] == "?"


def test_hfdl_rows_name_both_ends():
    gs, ac = {"type": "Ground station", "name": "Riverhead"}, {"type": "Aircraft", "id": 7}
    up = {"t": {"sec": 60}, "freq": 8927000, "lpdu": {"src": ac, "dst": gs, "type": {"name": "Data"},
          "ac_info": {"icao": "A1B2C3"}, "hfnpdu": {"flight_id": "UA12"}}}
    r = smd._hfdl_frame_row(up, "lpdu")
    assert (r["from"], r["to"], r["mhz"]) == ("aircraft A1B2C3 UA12", "Riverhead", 8.927)
    up["lpdu"] = {"src": gs, "dst": ac, "type": {"name": "Data"}}
    assert smd._hfdl_frame_row(up, "lpdu")["to"] == "aircraft no. 7"
    assert smd._hfdl_frame_row({"spdu": {"src": gs}}, "spdu")["from"] == "Riverhead"


def test_chirp_window_as_data(blocks):
    sweeps = chirp_watch.rollup([capture(), arrival(delay=1), arrival(delay=2)])
    chirp_watch.json_window(sweeps, "22:19:00", 1, 0, "AC0G/ND")
    b, = blocks()
    assert b["summary"] == {"Echoes": 2, "Sweeps heard": 1, "Sweeps": 1}
    assert len(b["rows"]) == 1 and b["more"] == 1 and b["rows"][0]["one_of"] == "COP1, SCI1"


@pytest.mark.parametrize("empty,alert", [(1, False), (2, True)])
def test_chirp_silence_alerts_only_after_two_windows(blocks, empty, alert):
    chirp_watch.json_window({}, "22:19:00", None, empty)
    assert ("alert" in blocks()[0]) is alert


@pytest.mark.parametrize("name", wf.WATCHES)
def test_every_feed_command_parses(name):
    r = subprocess.run([sys.executable, str(Path(smd.__file__) if getattr(smd, "__file__", None)
                        else Path("bin/smd")), "watch", name, "--help"],
                       capture_output=True, text=True, env={**os.environ, "PYTHONPATH": "lib"})
    assert r.returncode == 0 and "--json" in r.stdout and "--verbose" in r.stdout


def test_readable_files_need_no_sudo(tmp_path, monkeypatch):
    monkeypatch.setattr(smd.os, "geteuid", lambda: 1000)
    f = tmp_path / "log"
    f.write_text("x")
    assert smd._watch_sudo(f, tmp_path / "absent") == []
    assert smd._watch_sudo(tmp_path / "absent") == ["sudo", "-n"]
    monkeypatch.setattr(smd.os, "access", lambda p, m: False)
    assert smd._watch_sudo(f) == ["sudo", "-n"]


# ── the feed ──

FAKE = '''import json, subprocess, sys, time
name = sys.argv[2]
assert sys.argv[3:] == ["-v", "--json"], sys.argv
if name == "mag":
    print("\\x1b[31mno active service\\x1b[0m", file=sys.stderr); sys.exit(1)
kid = subprocess.Popen(["sleep", "300"])
print(json.dumps({"watch": name, "rows": [{"kid": kid.pid}]}), flush=True)
time.sleep(300)
'''


def gone(pid):
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z"
    except OSError:
        return True


@pytest.fixture
def feed(tmp_path):
    req, out = tmp_path / "req", tmp_path / "out"
    req.mkdir(), out.mkdir()
    fake = tmp_path / "fake.py"
    fake.write_text(FAKE)
    return req, out, fake


def wait_for(fn, s=8.0):
    end = time.time() + s
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError("timed out")


def test_a_request_runs_one_watch_and_silence_ends_it(feed, monkeypatch):
    req, out, cmd = feed
    monkeypatch.setattr(wf, "IDLE_S", 1.0)
    (req / "psk").touch()
    (req / "psk; rm -rf x").touch()
    t = threading.Thread(target=wf.serve, args=(req, out, cmd), kwargs={"tick": 0.05})
    t.start()
    doc = wait_for(lambda: (out / "psk.json").exists()
                   and json.loads((out / "psk.json").read_text())["blocks"]
                   and json.loads((out / "psk.json").read_text()))
    kid = doc["blocks"][0]["rows"][0]["kid"]
    assert not gone(kid)
    t.join(8)
    assert not t.is_alive()                 # nobody asked again, so it ended
    assert wait_for(lambda: gone(kid))      # and so did what the watch had started
    assert list(out.iterdir()) == []
    assert not (req / "psk").exists() and (req / "psk; rm -rf x").exists()


def test_a_quiet_watch_still_shows_the_feed_alive(feed, monkeypatch):
    req, out, cmd = feed
    monkeypatch.setattr(wf, "ALIVE_S", 0.2)
    (req / "psk").touch()
    t = threading.Thread(target=wf.serve, args=(req, out, cmd), kwargs={"tick": 0.05, "rounds": 60})
    t.start()
    f = out / "psk.json"
    wait_for(lambda: f.exists() and json.loads(f.read_text())["blocks"])
    was, said = f.stat().st_mtime, json.loads(f.read_text())["written_at"]
    wait_for(lambda: f.exists() and f.stat().st_mtime > was)
    assert not f.exists() or json.loads(f.read_text())["written_at"] == said
    t.join(10)


def test_a_watch_that_fails_says_why(feed):
    req, out, cmd = feed
    (req / "mag").touch()
    wf_done = threading.Thread(target=wf.serve, args=(req, out, cmd),
                               kwargs={"tick": 0.05, "rounds": 40})
    wf_done.start()
    doc = wait_for(lambda: (out / "mag.json").exists()
                   and json.loads((out / "mag.json").read_text()).get("error")
                   and json.loads((out / "mag.json").read_text()))
    assert doc["error"] == "no active service" and doc["blocks"] == []
    wf_done.join(10)


def test_each_receiver_gets_its_own_watch_and_one_failing_leaves_the_other(tmp_path):
    """Two CODAR receivers on one station: both show, on one page."""
    import selectors
    cmd = tmp_path / "smd"
    cmd.write_text("import json, sys, time\n"
                   "r = sys.argv[sys.argv.index('--instance') + 1]\n"
                   "if r == 'B': sys.exit('no data for B')\n"
                   "print(json.dumps({'receiver': r, 'rows': []}), flush=True)\n"
                   "time.sleep(30)\n")
    sel = selectors.DefaultSelector()
    f = wf.Feed("chirp", wf.Smd(cmd, tmp_path), tmp_path, sel, time.time(),
                each=lambda name: ["A", "B"])
    try:
        def both():
            for key, _ in sel.select(0.1):
                key.data.read(time.time())
            doc = json.loads((tmp_path / "chirp.json").read_text())
            return doc if doc["blocks"] and doc["error"] else None
        doc = wait_for(both)
        assert [b["receiver"] for b in doc["blocks"]] == ["A"]
        assert doc["error"] == "B: no data for B"
        a, b = f.runs
        assert a.proc is not None and b.proc is None
        f.revive(b.retry_at - 1)
        assert b.proc is None
        f.revive(b.retry_at)
        assert b.proc is not None
    finally:
        f.stop()
    assert not (tmp_path / "chirp.json").exists() and not sel.get_map()


@pytest.mark.parametrize("units, want", [
    ("", []), ("chirp-recorder@A.service loaded active running x\n", []),
    ("chirp-recorder@B.service loaded active\nchirp-recorder@AC0G\\x3dB4.service loaded active\n",
     ["AC0G\\x3dB4", "B"])])
def test_receivers_beyond_the_first(units, want):
    asked = []
    def run(argv, **kw):
        asked.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0, units, "")
    assert wf.receivers("chirp", run) == want
    assert asked == ["chirp-recorder@*.service"]
    assert wf.receivers("psk", run) == [] and len(asked) == 1


def test_the_path_unit_names_every_watch_and_runs_without_root():
    root = Path(__file__).resolve().parents[1]
    path = (root / "systemd/sigmond-watch-feed.path").read_text()
    assert {ln.rsplit("/", 1)[1] for ln in path.splitlines()
            if ln.startswith("PathExists=")} == set(wf.WATCHES)
    unit = (root / "systemd/sigmond-watch-feed.service").read_text()
    assert "User=sigmond\n" in unit and "NoNewPrivileges=yes" in unit and "MemoryMax=" in unit
    assert "--stay" not in unit


def test_smd_is_compiled_once_and_again_when_it_changes(tmp_path):
    f = tmp_path / "prog"
    f.write_text("import sys\nif __name__ == '__main__': print(1, __file__, sys.argv)")
    smd = wf.Smd(f, tmp_path)
    run = lambda: subprocess.run(smd.argv("watch", "psk"), capture_output=True, text=True).stdout
    assert run() == f"1 {f} {[str(f), 'watch', 'psk']}\n"
    was = smd.pyc.stat().st_mtime_ns
    run()
    assert smd.pyc.stat().st_mtime_ns == was
    f.write_text("print('second')")
    assert run() == "second\n"
    f.write_text("this is no python")                 # then Python's own message shows
    assert smd.argv("x") == [sys.executable, str(f), "x"]


def test_the_real_smd_runs_compiled(tmp_path):
    root = Path(__file__).resolve().parents[1]
    r = subprocess.run(wf.Smd(root / "bin/smd", tmp_path).argv("watch", "psk", "--help"),
                       capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(root / "lib")})
    assert r.returncode == 0 and "--json" in r.stdout and (tmp_path / "smd.pyc").exists()


def test_trim_keeps_the_newest_rows_and_counts_the_rest():
    b = [{"n": i, "rows": [1, 2, 3], "more": 0} for i in range(3)]
    got = wf.trim(b, rows=4)
    assert [(x["n"], len(x["rows"]), x["more"]) for x in got] == [(2, 3, 0), (1, 1, 2), (0, 0, 3)]
    assert b[0]["rows"] == [1, 2, 3]


def test_every_watch_with_json_is_offered():
    src = Path(__file__).resolve().parents[1].joinpath("bin/smd").read_text()
    for name in wf.WATCHES:
        assert f"_add_watch_json_arg(p_w_{name})" in src


def test_a_watch_starts_in_the_scripts_own_venv(tmp_path):
    """Started elsewhere, bin/smd restarts itself there and drops the compiled copy."""
    script = tmp_path / "bin" / "smd"
    script.parent.mkdir()
    script.write_text("import sys; print(sys.prefix, __file__)\n")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / "venv")], check=True)
    argv = wf.Smd(script, tmp_path).argv("watch")
    assert argv[0] == str(tmp_path / "venv/bin/python") and argv[1] == "-c"
    out = subprocess.run(argv, capture_output=True, text=True, check=True).stdout.split()
    assert out == [str(tmp_path / "venv"), str(script)]
