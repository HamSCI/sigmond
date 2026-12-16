"""Load beside each minute (12-14): what the box was doing when it lost samples.

Every reading comes from /proc or the radiod cgroup, costs microseconds, and
reads null where the file is absent (containers, kernels without PSI)."""
import json
from datetime import datetime, timezone

from sigmond import integrity_sources as src
from sigmond.heartbeat import _map_integrity

STAT_A = ("cpu  1000 0 1000 8000 0 0 0 0 0 0\n"
          "cpu0 500 0 500 4000 0 0 0 0 0 0\n"
          "cpu1 500 0 500 4000 0 0 0 0 0 0\n"
          "intr 1 2 3\nctxt 5\n")
# One minute later: cpu0 ran 900 of 1000 ticks (90 %), cpu1 100 of 1000 (10 %),
# and cpu1 lost 100 ticks to the hypervisor (steal).
STAT_B = ("cpu  2000 0 2000 9800 0 0 0 100 0 0\n"
          "cpu0 950 0 950 4100 0 0 0 0 0 0\n"
          "cpu1 550 0 550 4800 0 0 0 100 0 0\n"
          "intr 1 2 3\nctxt 9\n")
MEMINFO = "MemTotal:       16000000 kB\nMemFree:  1000 kB\nMemAvailable:    8192000 kB\n"
PSI_A = ("some avg10=0.00 avg60=1.50 avg300=0.27 total=1000000\n"
         "full avg10=0.00 avg60=0.00 avg300=0.00 total=0\n")
PSI_B = PSI_A.replace("avg60=1.50", "avg60=2.50").replace("total=1000000", "total=4000000")
SNMP_A = ("Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors InCsumErrors\n"
          "Udp: 100 0 7 50 7 0 0\n"
          "UdpLite: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors InCsumErrors\n"
          "UdpLite: 0 0 0 0 0 0 0\n")
SNMP_B = SNMP_A.replace("Udp: 100 0 7 50 7 0 0", "Udp: 900 0 19 50 12 4 0")
NETDEV_A = ("Inter-|   Receive                                                |  Transmit\n"
            " face |bytes    packets errs drop fifo frame compressed multicast|bytes\n"
            "    lo: 5000 10 0 0 0 0 0 0 5000 10 0 0 0 0 0 0\n"
            "  eth0: 1000000 900 0 3 0 0 0 0 10 1 0 0 0 0 0 0\n"
            "  eth1: 2000 9 0 0 0 0 0 0 10 1 0 0 0 0 0 0\n")
NETDEV_B = NETDEV_A.replace("1000000 900 0 3", "7000000 1900 0 5").replace("eth1: 2000", "eth1: 8000")


def texts(stat, psi, snmp, netdev):
    return {"stat": stat, "meminfo": MEMINFO, "pressure_cpu": psi, "pressure_memory": psi,
            "pressure_io": psi, "snmp": snmp, "netdev": netdev}


A = texts(STAT_A, PSI_A, SNMP_A, NETDEV_A)
B = texts(STAT_B, PSI_B, SNMP_B, NETDEV_B)


def test_first_minute_has_levels_but_no_deltas():
    s, prev = src.load_minute(A, None, 1000.0, iface="eth0", clients=["a.service"])
    assert s["kind"] == "load" and s["cores"] == 2
    assert s["mem_available_mb"] == 8000
    assert s["psi_cpu_some_avg60"] == 1.5
    assert s["cpu_busy_mean_pct"] is None and s["udp_in_errors"] is None
    assert s["psi_cpu_some_stall_ms"] is None and s["net_rx_Bps"] is None
    assert s["clients"] == ["a.service"]
    assert prev["t"] == 1000.0


def test_second_minute_gives_deltas():
    _, prev = src.load_minute(A, None, 1000.0, iface="eth0")
    s, _ = src.load_minute(B, prev, 1060.0, iface="eth0")
    assert s["cpu_core_busy_pct"] == [90.0, 10.0]
    assert s["cpu_busy_mean_pct"] == 50.0 and s["cpu_busy_max_pct"] == 90.0
    assert s["cpu_busiest_core"] == 0
    assert s["cpu_steal_pct"] == 5.0                # 100 of 2000 ticks
    assert s["psi_cpu_some_stall_ms"] == 3000.0
    assert s["udp_in_errors"] == 12 and s["udp_rcvbuf_errors"] == 5
    assert s["udp_sndbuf_errors"] == 4              # what this host dropped on send
    assert s["net_iface"] == "eth0"
    assert s["net_rx_Bps"] == 100000.0 and s["net_rx_drops"] == 2


def test_state_saved_before_the_send_counter_still_gives_the_other_deltas():
    """The first minute after an update reads a state file with two counters."""
    _, prev = src.load_minute(A, None, 1000.0)
    prev["udp"] = prev["udp"][:2]
    s, nxt = src.load_minute(B, prev, 1060.0)
    assert s["udp_in_errors"] == 12 and s["udp_rcvbuf_errors"] == 5
    assert s["udp_sndbuf_errors"] is None
    s, _ = src.load_minute(B, nxt, 1120.0)
    assert s["udp_sndbuf_errors"] == 0


def test_kernel_without_the_send_counter_keeps_the_receive_side():
    bare = [dict(t, snmp=t["snmp"].replace("SndbufErrors", "Other")) for t in (A, B)]
    _, prev = src.load_minute(bare[0], None, 1000.0)
    s, _ = src.load_minute(bare[1], prev, 1060.0)
    assert s["udp_rcvbuf_errors"] == 5 and s["udp_sndbuf_errors"] is None


def test_unknown_iface_sums_every_interface_but_loopback():
    _, prev = src.load_minute(A, None, 1000.0, iface=None)
    s, _ = src.load_minute(B, prev, 1060.0, iface=None)
    assert s["net_iface"] == "total" and s["net_rx_Bps"] == 100100.0


def test_missing_files_read_null_not_fail():
    empty = {k: None for k in A}
    s, prev = src.load_minute(empty, None, 1000.0)
    s, _ = src.load_minute(empty, prev, 1060.0)
    for k in ("cores", "cpu_busy_mean_pct", "mem_available_mb", "psi_io_some_avg60",
              "psi_memory_some_stall_ms", "udp_in_errors", "net_rx_Bps"):
        assert s[k] is None, k
    junk = {k: "garbage\n" for k in A}
    s, _ = src.load_minute(junk, prev, 1120.0)
    assert s["cpu_busy_mean_pct"] is None and s["mem_available_mb"] is None


def test_counter_reset_or_long_gap_gives_no_delta():
    _, prev = src.load_minute(B, None, 1000.0)
    s, _ = src.load_minute(A, prev, 1060.0)          # counters went down
    assert s["udp_in_errors"] is None and s["cpu_busy_mean_pct"] is None
    _, prev = src.load_minute(A, None, 1000.0)
    s, _ = src.load_minute(B, prev, 1000.0 + 3600)   # sampler away an hour
    assert s["cpu_busy_mean_pct"] is None


def test_cgroup_and_proc_cpu_readings():
    assert src.usec_from_cpu_stat("usage_usec 123456\nuser_usec 1\n") == 123456
    assert src.usec_from_cpu_stat("") is None
    stat = "812 (radiod) S 1 812 812 0 -1 4194560 1 0 0 0 250 50 0 0 20 0 9 0 5 0 0"
    assert src.usec_from_proc_stat(stat, ticks=100) == 3_000_000
    assert src.usec_from_proc_stat("junk", ticks=100) is None


def test_radiod_cpu_percent_of_one_core():
    pct, st = src.radiod_cpu_pct(None, {"usec": 30_000_000, "key": "/system.slice/radiod@b4.service"}, 1000.0)
    assert pct is None and st["t"] == 1000.0
    pct, st = src.radiod_cpu_pct(st, {"usec": 60_000_000, "key": "/system.slice/radiod@b4.service"}, 1060.0)
    assert pct == 50.0
    pct, _ = src.radiod_cpu_pct(st, {"usec": 5, "key": "/system.slice/radiod@b4.service"}, 1120.0)
    assert pct is None                                # cgroup recreated: no delta
    assert src.radiod_cpu_pct(st, None, 1120.0) == (None, None)


def test_identity_from_show():
    d = src.unit_identity("ActiveState=active\nControlGroup=/system.slice/radiod@b4.service\n"
                          "MainPID=812\n")
    assert d == {"active": True, "cgroup": "/system.slice/radiod@b4.service", "main_pid": 812}
    assert src.unit_identity("ActiveState=inactive\nMainPID=0\nControlGroup=\n") == \
        {"active": False, "cgroup": None, "main_pid": None}


def test_radiod_iface_from_conf(tmp_path):
    (tmp_path / "radiod@b4.conf").write_text("[global]\niface = enp1s0 # data\nstatus = x\n")
    assert src.radiod_iface("b4", conf_dir=str(tmp_path)) == "enp1s0"
    assert src.radiod_iface("zz", conf_dir=str(tmp_path)) is None


# --- the sampler writes a load line, and radiod CPU and channels on each row ------

from tests.test_integrity_sampler import Fake, NOW, lines, paths  # noqa: E402


class LoadFake(Fake):
    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.calls = 0
        self.usec = 0

    def load_texts(self):
        self.calls += 1
        return A if self.calls == 1 else B

    def unit_downtime(self, unit, since, now):
        return {"radiod_down_s": 0.0, "nrestarts": 0, "active": True,
                "cgroup": "/system.slice/" + unit, "main_pid": 812}

    def cpu_usec(self, cgroup, pid):
        self.usec += 15_000_000
        return {"usec": self.usec, "key": cgroup}

    def radiod_iface(self, rid):
        return "eth0"

    def client_lines(self, now, since):
        return [{"kind": "client", "utc": "x", "client": "wspr-recorder@B4.service",
                 "down_s": 0.0, "nrestarts": 0, "active": True},
                {"kind": "client", "utc": "x", "client": "psk-recorder@B4.service",
                 "down_s": 60.0, "nrestarts": 0, "active": False}]


def test_sampler_writes_load_and_radiod_cpu(tmp_path):
    fake = LoadFake(radiods=(("b4", "b4-status.local"),))
    src.sample_once(NOW, paths(tmp_path), fake)
    src.sample_once(NOW + 60, paths(tmp_path), fake)
    got = lines(tmp_path)
    load = [l for l in got if l["kind"] == "load"]
    rows = [l for l in got if l["kind"] == "radiod"]
    assert len(load) == 2 and load[-1]["cpu_busy_mean_pct"] == 50.0
    assert load[-1]["clients"] == ["wspr-recorder@B4.service"]
    assert load[-1]["net_iface"] == "eth0"
    assert rows[0]["radiod_cpu_pct"] is None and rows[-1]["radiod_cpu_pct"] == 25.0
    assert rows[-1]["channels"] == 2                 # Fake reports two channels
    assert got[-1]["kind"] == "sampler"


def test_sampler_without_load_sources_writes_nulls(tmp_path):
    src.sample_once(NOW, paths(tmp_path), Fake(radiods=(("b4", "b4-status.local"),)))
    got = lines(tmp_path)
    load = [l for l in got if l["kind"] == "load"][0]
    assert load["cpu_busy_mean_pct"] is None and load["mem_available_mb"] is None
    row = [l for l in got if l["kind"] == "radiod"][0]
    assert row["radiod_cpu_pct"] is None


def test_a_failing_load_source_costs_only_the_load(tmp_path):
    fake = LoadFake(radiods=(("b4", "b4-status.local"),))
    def boom():
        raise OSError("proc gone")
    fake.load_texts = boom
    src.sample_once(NOW, paths(tmp_path), fake)
    got = lines(tmp_path)
    assert any(l["kind"] == "radiod" for l in got)
    assert "proc gone" in got[-1]["error"]


# --- the hour: a load object beside the verdict ----------------------------------

from tests.test_heartbeat_integrity import NOW as HNOW, hour, utc  # noqa: E402


def lrow(t, **kw):
    r = {"kind": "load", "utc": utc(t), "cores": 4, "cpu_busy_mean_pct": 20.0,
         "cpu_busy_max_pct": 60.0, "cpu_busiest_core": 2,
         "cpu_core_busy_pct": [10.0, 10.0, 50.0, 10.0], "cpu_steal_pct": 0.5,
         "mem_available_mb": 4000, "psi_cpu_some_avg60": 1.0, "psi_memory_some_avg60": 0.0,
         "psi_io_some_avg60": 2.0, "psi_cpu_some_stall_ms": 600.0,
         "psi_memory_some_stall_ms": 0.0, "psi_io_some_stall_ms": 1200.0,
         "udp_in_errors": 0, "udp_rcvbuf_errors": 0, "net_iface": "eth0",
         "net_rx_Bps": 1e6, "net_rx_drops": 0, "clients": ["wspr-recorder@B4.service"]}
    r.update(kw)
    return r


def test_hour_load_summary():
    load = [lrow(HNOW - 60 * i) for i in range(59, -1, -1)]
    load[10].update(cpu_busy_max_pct=99.0, mem_available_mb=1500, udp_rcvbuf_errors=7, udp_sndbuf_errors=3,
                    udp_in_errors=7, net_rx_Bps=3e6, clients=["psk-recorder@B4.service"])
    load[11].update(cpu_core_busy_pct=None, cpu_busy_mean_pct=None)     # a null minute
    rows = hour(radiod_cpu_pct=30.0, channels=12)
    rows[5]["radiod_cpu_pct"] = 80.0
    b = _map_integrity({"rows": rows, "load": load, "now": HNOW})
    ld = b["data"]["load"]
    assert ld["minutes"] == 60 and ld["cores"] == 4
    assert ld["cpu_busy_mean_pct"] == 20.0 and ld["cpu_busy_max_pct"] == 99.0
    assert ld["cpu_busiest_core"] == 2 and ld["cpu_busiest_core_mean_pct"] == 50.0
    assert ld["cpu_steal_mean_pct"] == 0.5
    assert ld["mem_available_min_mb"] == 1500
    assert ld["psi_io_some_avg60_mean"] == 2.0 and ld["psi_io_some_stall_s"] == 72.0
    assert ld["udp_in_errors"] == 7 and ld["udp_rcvbuf_errors"] == 7
    assert ld["udp_sndbuf_errors"] == 3
    assert ld["net_iface"] == "eth0" and ld["net_rx_Bps_max"] == 3e6
    assert ld["clients"] == ["psk-recorder@B4.service", "wspr-recorder@B4.service"]
    d = b["data"]["radiods"]["b4"]
    assert d["radiod_cpu_pct_max"] == 80.0 and round(d["radiod_cpu_pct_mean"], 2) == 30.83
    assert d["channels"] == 12 and d["channels_max"] == 12
    # load never changes the verdict
    assert b["verdict"] == _map_integrity({"rows": hour(), "now": HNOW})["verdict"]


def test_hour_without_load_rows_reads_null():
    b = _map_integrity({"rows": hour(), "now": HNOW})
    assert b["data"]["load"] is None
    d = b["data"]["radiods"]["b4"]
    assert d["radiod_cpu_pct_mean"] is None and d["channels"] is None


def test_hour_of_null_load_minutes_reads_null_fields():
    load = [{"kind": "load", "utc": utc(HNOW - 60 * i)} for i in range(5)]
    ld = _map_integrity({"rows": hour(), "load": load, "now": HNOW})["data"]["load"]
    assert ld["minutes"] == 5 and ld["cpu_busy_mean_pct"] is None
    assert ld["udp_in_errors"] is None and ld["clients"] == []


def test_reader_passes_load_rows(tmp_path):
    from sigmond.heartbeat import _read_integrity
    day = datetime.fromtimestamp(HNOW, tz=timezone.utc).strftime("%Y%m%d")
    rows = hour() + [lrow(HNOW - 30)]
    (tmp_path / f"{day}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    raw = _read_integrity(str(tmp_path), now=HNOW)
    assert len(raw["load"]) == 1 and raw["load"][0]["kind"] == "load"
