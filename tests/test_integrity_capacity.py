"""Demand and supply: what the machine is asked to do, and what it has (Task 5)."""
import contextlib
import importlib.util
import io
import json
import re
from pathlib import Path

import pytest

from sigmond import capacity
from sigmond import integrity_capacity as ic
from sigmond import integrity_sources as src
from test_integrity_sampler import NOW, Fake, lines

REPO = Path(__file__).resolve().parent.parent
B4 = REPO / "docs" / "capacity" / "b4-channels-2026-12-19.json"
B4_LABELS = REPO / "docs" / "capacity" / "b4-labels-2026-12-19.json"


def _planner():
    spec = importlib.util.spec_from_file_location("cap_demand", REPO / "docs/capacity/demand.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def b4_channels():
    return json.loads(B4.read_text())


def test_constants_pinned_to_planner():
    d = _planner()
    assert (ic.BLOCKTIME, ic.BYTES_PER_PKT, ic.FS, ic.OVERLAP) == (
        d.BLOCKTIME, d.BYTES_PER_PKT, d.FS, d.OVERLAP)
    assert ic.fft_size() == d.N
    for preset in ("iq", "usb", "lsb", "fm"):
        assert ic.bytes_per_frame(preset) == d.bytes_per_frame({"preset": preset})


def test_b4_matches_planner_per_destination():
    d = _planner()
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        d.main(["demand.py", str(B4), str(B4_LABELS)])
    printed = {}
    for line in buf.getvalue().splitlines():
        m = re.match(r"(\S+)\s+(\d+)\s+(\d+)\s+([\d.]+)\s+(\d+)\s", line)
        if m:
            printed[m.group(1)] = (int(m.group(2)), float(m.group(4)), int(m.group(5)))
    labels = json.loads(B4_LABELS.read_text())
    groups = ic.by_group(b4_channels())
    assert set(groups) == set(labels)
    for group, name in labels.items():
        n, mbps, pkts = printed[name]
        g = groups[group]
        assert g["channels"] == n
        assert round(g["bytes_per_s"] / 1e6, 2) == mbps
        assert round(g["packets_per_s"]) == pkts
    # and from the planner's own functions, unrounded
    for group, g in groups.items():
        chs = [c for c in b4_channels() if c["dest"] == group]
        assert g["bytes_per_s"] == sum(c["rate"] * d.bytes_per_frame(c) for c in chs)


def _inv(dns, dest, instance="a", channels=3, cfg="/etc/x/x.toml"):
    return ({"config_path": cfg, "instances": [
        {"instance": instance, "radiod_status_dns": dns, "data_destination": dest,
         "ka9q_channels": channels}]}, None)


def test_demand_row_shape_and_unmeasured():
    chans = b4_channels()
    group = "239.246.80.65"
    row = ic.demand_row(NOW, {"b4": {"samprate": None, "channels": chans}},
                        {"psk-recorder": _inv("b4-status.local", group),
                         "newthing": _inv("b4-status.local", "239.1.1.1")}, {})
    assert row["kind"] == "demand" and row["utc"] == "2026-12-12T18:01:30Z"
    out = row["streams_out"]["b4"]
    assert out["channels"] == len(chans)
    assert out["samples_per_s"] == sum(c["rate"] for c in chans)
    sin = row["streams_in"]["psk-recorder@a"]
    assert sin["status"] == "b4-status.local" and sin["group"] == group
    assert sin["channels"] == ic.by_group(chans)[group]["channels"]
    assert row["work"]["psk-recorder@a"] == capacity.INSTANCE_COST_CORES["psk-recorder"]
    assert row["work"]["newthing@a"] == "cost unmeasured"
    assert row["fft"]["b4"] == {"input_rate": None, "fft_size": None}
    row = ic.demand_row(NOW, {"b4": {"samprate": 64.8e6, "channels": chans}}, {}, {})
    assert row["fft"]["b4"] == {"input_rate": 64.8e6, "fft_size": ic.fft_size(64.8e6)}
    assert ic.fft_size(64.8e6) != ic.fft_size()
    assert row["unknown"] == {}


def test_costs_toml_value_used_after_table_never_default():
    row = ic.demand_row(NOW, {}, {"newthing": _inv("s", "239.1.1.1")}, {"newthing": {"versions": {"1": {"rates": {"12000": {"cores": 0.1}}}}}})
    assert row["work"]["newthing@a"] == 0.3     # one row, 3 channels
    row = ic.demand_row(NOW, {}, {"psk-recorder": _inv("s", "g")}, {"psk-recorder": {"versions": {"1": {"rates": {"12000": {"cores": 9.0}}}}}})
    assert row["work"]["psk-recorder@a"] == capacity.INSTANCE_COST_CORES["psk-recorder"]


def test_failed_inventory_lands_in_unknown():
    row = ic.demand_row(NOW, {}, {"wspr-recorder": (None, "timed out after 10s")}, {})
    assert row["unknown"] == {"wspr-recorder": "timed out after 10s"}
    assert "wspr-recorder@a" not in row["work"]


def test_demand_map_shape():
    inv = {"hf-timestd": _inv("b4-status.local", "g1", instance="x"),
           "bad": (None, "nope")}
    assert ic.demand_map(inv) == {"clients": {"hf-timestd": {
        "status": "b4-status.local", "statuses": ["b4-status.local"]}}}


def test_due_hour_and_mtime_change():
    assert ic.due({}, NOW, {})
    st = {"_demand_at": NOW, "_demand_mtimes": {"/etc/radio/a": 5.0}}
    assert not ic.due(st, NOW + 3599, {"/etc/radio/a": 5.0})
    assert ic.due(st, NOW + 3600, {"/etc/radio/a": 5.0})
    assert ic.due(st, NOW + 60, {"/etc/radio/a": 6.0})
    assert ic.due(st, NOW + 60, {"/etc/radio/a": 5.0, "/etc/radio/b": 1.0})


TEXTS = {"stat": "cpu  1 1 1 1\ncpu0 1 1 1 1\ncpu1 1 1 1 1\ncpu2 1 1 1 1\ncpu3 1 1 1 1\nintr 0\n",
         "meminfo": "MemTotal:       16384000 kB\nMemAvailable:    8000000 kB\nSwapTotal:       2048000 kB\n",
         "thp": "always [madvise] never\n", "rmem_max": "26214400\n", "wmem_max": "212992\n",
         "freq_cap_khz": "3200000\n",
         "radiod_affinity": {"b4": "CPUAffinity=2-3 6\n"},
         "ifaces": {"eth0": {"speed": "1000\n", "mtu": "1500\n"}}}


def test_supply_row():
    loads = [{"mem_available_mb": 900, "psi_cpu_some_avg60": 1.5, "client_cpu_pct": 10.0,
              "fft_busy_pct": 40.0},
             {"mem_available_mb": 700, "psi_cpu_some_avg60": 4.0, "client_cpu_pct": 30.0,
              "fft_busy_pct": 60.0}]
    row = ic.supply_row(NOW, TEXTS, loads)
    assert row["kind"] == "supply"
    assert row["cpus"] == 4 and row["freq_cap_mhz"] == 3200
    assert row["radiod_cpus"] == {"b4": [2, 3, 6]}
    assert row["mem_total_mb"] == 16000 and row["swap_mb"] == 2000
    assert row["thp"] == "madvise"
    assert row["mem_available_low_mb"] == 700
    assert row["interfaces"] == {"eth0": {"speed_mbps": 1000, "mtu": 1500}}
    assert row["rmem_max"] == 26214400 and row["wmem_max"] == 212992
    assert row["client_cpu_avg"] == 20.0 and row["client_cpu_p95"] == 30.0
    assert row["fft_busy_p95"] == 60.0 and row["psi_cpu_avg60_max"] == 4.0


def test_supply_row_nulls():
    row = ic.supply_row(NOW, {}, [{"mem_available_mb": None}])
    assert row["cpus"] is None and row["freq_cap_mhz"] is None
    assert row["client_cpu_avg"] is None and row["fft_busy_p95"] is None
    assert row["mem_available_low_mb"] is None and row["radiod_cpus"] == {}


# -- sample_once -----------------------------------------------------------

class Demanding(Fake):
    def __init__(self, inventories=None, supply=None, mtimes=None, **kw):
        super().__init__(**kw)
        self.inventories = inventories or {}
        self.supply = TEXTS if supply is None else supply
        self.mtimes = mtimes or {}
        self.inventory_calls = []

    def client_lines(self, now, since):
        return [{"kind": "client", "utc": "x", "client": "timestd-core-recorder.service",
                 "down_s": 0.0, "nrestarts": 0, "active": True},
                {"kind": "client", "utc": "x", "client": "wspr-recorder@B4.service",
                 "down_s": 0.0, "nrestarts": 0, "active": True}]

    def radiod_channels(self, addr):
        return {"samprate": None, "channels": b4_channels()}

    def client_inventory(self, name):
        self.inventory_calls.append(name)
        v = self.inventories[name]
        if isinstance(v, Exception):
            raise v
        return v

    def client_costs(self, name):
        return None

    def supply_texts(self, deadline=None):
        self.supply_deadline = deadline
        if isinstance(self.supply, Exception):
            raise self.supply
        return self.supply

    def config_mtimes(self, extra):
        return dict(self.mtimes)


def p(tmp_path):
    return {"integrity_dir": str(tmp_path), "raw_buffer": str(tmp_path / "rb"),
            "sdr_events": str(tmp_path / "ev.jsonl")}


def kinds(rows):
    return [r["kind"] for r in rows]


def test_pass_writes_demand_supply_and_leaves_demand_map(tmp_path):
    s = Demanding(inventories={
        "hf-timestd": _inv("b4-status.local", "239.28.203.44"),
        "wspr-recorder": _inv("b4-status.local", "239.139.172.41", instance="B4")})
    out = src.sample_once(NOW, p(tmp_path), s)
    assert kinds(out).count("demand") == 1 and kinds(out).count("supply") == 1
    assert kinds(out).index("machine") < kinds(out).index("demand") < kinds(out).index("sampler")
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["_demand"] == {"clients": {
        "hf-timestd": {"status": "b4-status.local", "statuses": ["b4-status.local"]},
        "wspr-recorder": {"status": "b4-status.local", "statuses": ["b4-status.local"]}}}
    assert "demand" in {l["kind"] for l in lines(tmp_path)}
    # not due the next minute
    out2 = src.sample_once(NOW + 60, p(tmp_path), s)
    assert "demand" not in kinds(out2)
    # a changed config mtime makes it due
    s.mtimes = {"/etc/radio/x": 9.0}
    assert "demand" in kinds(src.sample_once(NOW + 120, p(tmp_path), s))


def test_timed_out_inventory_is_unknown_and_machine_row_survives(tmp_path):
    s = Demanding(inventories={"hf-timestd": (None, "timed out after 10s"),
                               "wspr-recorder": TimeoutError("boom")})
    out = src.sample_once(NOW, p(tmp_path), s)
    d = next(r for r in out if r["kind"] == "demand")
    assert d["unknown"]["hf-timestd"] == "timed out after 10s"
    assert "wspr-recorder" in d["unknown"]
    assert "machine" in kinds(out) and "sampler" in kinds(out)


def test_demand_failure_never_stops_machine_row(tmp_path, monkeypatch):
    s = Demanding(supply=RuntimeError("no supply"))
    def explode(*a, **k):
        raise RuntimeError("demand broke")
    monkeypatch.setattr(ic, "demand_row", explode)
    out = src.sample_once(NOW, p(tmp_path), s)
    assert "machine" in kinds(out) and "radiod" in kinds(out)
    assert "demand" not in kinds(out) and "supply" not in kinds(out)
    sampler = next(r for r in out if r["kind"] == "sampler")
    assert "demand" in sampler["error"]
    assert (tmp_path / "state.json").exists()


def test_chirp_costs_file_shape():
    import tomllib
    table = tomllib.loads((REPO / "tests/fixtures/integrity/chirp-costs.toml").read_text())
    assert ic.instance_cost(table, 128000, 2) == 0.9         # not the stale 192 kS/s row
    assert ic.instance_cost(table, 64000, 1) == 0.45
    assert ic.instance_cost(table, None, 2) is None          # several rows, rate unknown
    assert ic.instance_cost(table, 128000, 0) is None
    chans = [{"preset": "iq", "rate": 128000, "dest": "239.1.1.1"}] * 2
    row = ic.demand_row(NOW, {"b4": chans}, {"newthing": _inv("s", "239.1.1.1")},
                        {"newthing": table})
    assert row["work"]["newthing@a"] == 0.9
    row = ic.demand_row(NOW, {}, {"newthing": _inv("s", "239.9.9.9", channels=2)},
                        {"newthing": table})
    assert row["work"]["newthing@a"] == "cost unmeasured"


def test_samprate_from_radiod_conf(tmp_path, monkeypatch):
    monkeypatch.setattr(src, "RADIO_CONF_DIR", str(tmp_path))
    (tmp_path / "radiod@b4.conf").write_text("[global]\nhardware = rx888\n[rx888]\nsamprate = 129.6M\n")
    (tmp_path / "radiod@x.conf").write_text("[global]\nhardware = other\n[other]\n")
    s = src.Sources()
    assert s.radiod_samprate("b4") == 129_600_000
    assert s.radiod_samprate("x") is None and s.radiod_samprate("missing") is None


# -- B5: the hourly pass never loses clients to its deadline ------------------

class Clock:
    """A monotonic clock the fakes advance, so the deadline can be reached."""
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _three(**kw):
    s = Demanding(inventories={
        "hf-timestd": _inv("b4-status.local", "239.28.203.44"),
        "wspr-recorder": _inv("b4-status.local", "239.139.172.41", instance="B4"),
        "psk-recorder": _inv("b1a-status.local", "239.1.1.1", instance="B1")}, **kw)
    s.client_lines = lambda now, since: [
        {"kind": "client", "utc": "x", "client": f"{n}.service", "down_s": 0.0,
         "nrestarts": 0, "active": True}
        for n in ("timestd-core-recorder", "wspr-recorder@B4", "psk-recorder@B1")]
    return s


def test_a_deadline_hit_keeps_earlier_entries_and_leaves_the_pass_due(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(src.time, "monotonic", clock)
    s = _three()
    src.sample_once(NOW, p(tmp_path), s)                     # a full pass first
    st = json.loads((tmp_path / "state.json").read_text())
    assert set(st["_demand"]["clients"]) == {"hf-timestd", "wspr-recorder", "psk-recorder"}
    first_at = st["_demand_at"]
    # An hour on, the first inventory eats the run's time: the rest are skipped.
    calls = []
    real = s.client_inventory

    def slow(name):
        calls.append(name)
        clock.t += 30.0
        return real(name)

    s.client_inventory = slow
    s.inventories["psk-recorder"] = _inv("b1b-status.local", "239.1.1.2", instance="B1")
    s.inventories["wspr-recorder"] = _inv("b1b-status.local", "239.1.1.3", instance="B4")
    s.inventories["hf-timestd"] = _inv("b1b-status.local", "239.1.1.4")
    out = src.sample_once(NOW + 3600, p(tmp_path), s)
    assert len(calls) == 1
    st = json.loads((tmp_path / "state.json").read_text())
    assert set(st["_demand"]["clients"]) == {"hf-timestd", "wspr-recorder", "psk-recorder"}
    fresh = calls[0]
    for name, entry in st["_demand"]["clients"].items():
        want = "b1b-status.local" if name == fresh else ("b1a-status.local"
                                                         if name == "psk-recorder"
                                                         else "b4-status.local")
        assert entry["status"] == want, name
    assert st["_demand_at"] == first_at                      # still due
    assert "demand" not in kinds(out)                        # F1: rows wait for the round
    # The next run starts elsewhere in the list: no client always comes last.
    calls.clear()
    src.sample_once(NOW + 3660, p(tmp_path), s)
    assert calls and calls[0] != fresh


def test_every_instance_of_a_client_lands_in_the_demand_map():
    inv = {"instances": [{"instance": "B1", "radiod_status_dns": "b1a-status.local"},
                         {"instance": "B4", "radiod_status_dns": "b4-status.local"},
                         {"instance": "x", "radiod_status_dns": "b1a-status.local"}]}
    assert ic.demand_map({"wspr-recorder": (inv, None)}) == {"clients": {"wspr-recorder": {
        "status": "b1a-status.local", "statuses": ["b1a-status.local", "b4-status.local"]}}}


def test_the_channel_loop_stops_at_the_deadline(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(src.time, "monotonic", clock)
    s = Demanding(inventories={"hf-timestd": _inv("b4-status.local", "239.28.203.44"),
                               "wspr-recorder": _inv("b4-status.local", "239.1.1.1")})
    seen = []

    def chans(addr):
        seen.append(addr)
        clock.t += 31.0
        return {"samprate": None, "channels": b4_channels()}

    s.radiod_channels = chans
    out = src.sample_once(NOW, p(tmp_path), s)
    assert len(seen) == 1                                    # two radiods, one read
    st = json.loads((tmp_path / "state.json").read_text())
    assert "_demand_at" not in st                            # left due
    assert "run deadline" in next(r for r in out if r["kind"] == "sampler")["error"]


def test_the_supply_read_gets_the_deadline_and_is_skipped_past_it(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(src.time, "monotonic", clock)
    s = Demanding(inventories={"hf-timestd": _inv("b4-status.local", "239.28.203.44"),
                               "wspr-recorder": _inv("b4-status.local", "239.1.1.1")})
    out = src.sample_once(NOW, p(tmp_path), s)
    assert "supply" in kinds(out)
    assert s.supply_deadline == 1000.0 + src.RUN_DEADLINE_S - 5.0
    late = Demanding(inventories=s.inventories)

    def chans(addr):
        clock.t += 40.0
        return {"samprate": None, "channels": b4_channels()}

    late.radiod_channels = chans
    out = src.sample_once(NOW + 3600, p(tmp_path / "x"), late)
    assert "supply" not in kinds(out)
    assert "run deadline" in next(r for r in out if r["kind"] == "sampler")["error"]


def test_sources_supply_texts_stops_its_radiod_loop_at_the_deadline(monkeypatch):
    calls = []
    monkeypatch.setattr(src.Sources, "configured_radiods",
                        lambda self: [("a", "a-status", True), ("b", "b-status", True)])

    def fake_cpus(self, rids):
        calls.append(list(rids))
        return {r: [0] for r in rids}

    monkeypatch.setattr(src.Sources, "radiod_cpus", fake_cpus)
    texts = src.Sources().supply_texts(deadline=0.0)          # already past
    assert calls == [] and texts["radiod_affinity"] is None


# -- F1: completion accumulates across passes ---------------------------------

def _slow_three(clock, step=30.0):
    s = _three()
    calls = []
    real = s.client_inventory

    def slow(name):
        calls.append(name)
        clock.t += step
        return real(name)

    s.client_inventory = slow
    return s, calls


def test_inventories_needing_three_passes_complete_in_three_then_rest(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(src.time, "monotonic", clock)
    s, calls = _slow_three(clock)
    outs = [src.sample_once(NOW + 60 * i, p(tmp_path), s) for i in range(3)]
    assert len(calls) == 3 and len(set(calls)) == 3           # each client read once
    assert [kinds(o).count("demand") for o in outs] == [0, 0, 1]
    assert [kinds(o).count("supply") for o in outs] == [0, 0, 1]
    d = next(r for r in outs[2] if r["kind"] == "demand")
    assert d["unknown"] == {}                                 # every client read
    assert len(d["streams_in"]) == 3
    st = json.loads((tmp_path / "state.json").read_text())
    assert st["_demand_at"] == NOW + 120 and "_demand_round" not in st
    calls.clear()
    for i in range(3, 10):                                    # not due till the hour
        assert "demand" not in kinds(src.sample_once(NOW + 60 * i, p(tmp_path), s))
    assert calls == []


def test_an_incomplete_pass_writes_no_rows_and_keeps_the_hour_load(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(src.time, "monotonic", clock)
    s, calls = _slow_three(clock)
    src.sample_once(NOW, p(tmp_path), s)
    out = src.sample_once(NOW + 60, p(tmp_path), s)
    assert "demand" not in kinds(out) and "supply" not in kinds(out)
    st = json.loads((tmp_path / "state.json").read_text())
    assert len(st["_hour_load"]) == 2                         # never reset mid-round
    assert "_demand_at" not in st


def test_a_client_already_read_is_not_rerun_on_the_resumed_pass(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(src.time, "monotonic", clock)
    s = _three()
    calls = []
    real = s.client_inventory

    def timed(name):                    # hf-timestd answers fast, the rest slowly
        calls.append(name)
        clock.t += 5.0 if name == "hf-timestd" else 30.0
        return real(name)

    s.client_inventory = timed
    src.sample_once(NOW, p(tmp_path), s)
    assert calls == ["hf-timestd", "psk-recorder"]
    calls.clear()
    src.sample_once(NOW + 60, p(tmp_path), s)
    assert calls == ["wspr-recorder"]


def test_a_round_older_than_an_hour_starts_fresh(tmp_path, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(src.time, "monotonic", clock)
    s, calls = _slow_three(clock)
    src.sample_once(NOW, p(tmp_path), s)
    calls.clear()
    src.sample_once(NOW + 3700, p(tmp_path), s)
    st = json.loads((tmp_path / "state.json").read_text())
    assert st["_demand_round"]["started"] == NOW + 3700
    assert list(st["_demand_round"]["invs"]) == calls        # only this pass's read
