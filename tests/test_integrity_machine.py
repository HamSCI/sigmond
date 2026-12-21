"""The machine row: every machine names its role each minute."""
from pathlib import Path

from sigmond import integrity_machine as im
from sigmond import integrity_sources as src
from test_integrity_sampler import NOW, Fake

REPO = Path(__file__).resolve().parent.parent


class Sources(Fake):
    def __init__(self, radiods=(), clients=(), station=None):
        super().__init__(radiods=list(radiods))
        self._clients = list(clients)
        self._station = station

    def client_lines(self, now, since):
        return list(self._clients)

    def station_name(self):
        return self._station


def test_role_from_what_runs():
    assert im.role([], []) == "none"
    assert im.role([("b4", "b4-status.local", True)], []) == "receiver"
    assert im.role([], [{"client": "wspr-recorder@x.service", "active": True}]) == "client"
    assert im.role([("b4", "a", True)], [{"client": "c", "active": True}]) == "both"
    assert im.role([], [{"client": "c", "active": False}]) == "none"


def test_stages_by_role():
    assert im.STAGES_BY_ROLE["receiver"] == ("usb", "fft", "sending")
    assert im.STAGES_BY_ROLE["client"] == ("wire", "receive_queue", "client")
    assert im.STAGES_BY_ROLE["both"] == (im.STAGES_BY_ROLE["receiver"]
                                         + im.STAGES_BY_ROLE["client"])
    assert im.STAGES_BY_ROLE["none"] == ()


def test_machine_row_names_station_or_hostname(monkeypatch):
    monkeypatch.setattr(im.socket, "gethostname", lambda: "ac0g-b2.local")
    row = im.machine_row(NOW, "client", [], [{"client": "c.service", "active": True}],
                         {}, [])
    assert row["machine"] == "AC0G-B2"
    assert row["kind"] == "machine" and row["role"] == "client"
    assert row["clients"] == ["c.service"] and row["radiods"] == []
    assert row["stages"] == {} and row["not_counted"] == []
    assert row["utc"] == "2026-12-12T18:01:30Z"
    named = im.machine_row(NOW, "none", [], [], {}, [], name="KFS-B4")
    assert named["machine"] == "KFS-B4"


def test_sample_once_writes_a_machine_row_with_no_radiod(tmp_path):
    lines = src.sample_once(NOW, {"integrity_dir": str(tmp_path)},
                            Sources(radiods=[], clients=[]))
    m = [l for l in lines if l["kind"] == "machine"]
    assert len(m) == 1 and m[0]["role"] == "none" and m[0]["not_counted"] == []
    assert lines.index(m[0]) < [l["kind"] for l in lines].index("sampler")


def test_sample_once_uses_station_name_and_radiods(tmp_path):
    s = Sources(radiods=[("b4", "b4-status.local")], station="AC0G-B4",
                clients=[{"kind": "client", "client": "c.service", "active": True}])
    lines = src.sample_once(NOW, {"integrity_dir": str(tmp_path)}, s)
    m = [l for l in lines if l["kind"] == "machine"][0]
    assert m["machine"] == "AC0G-B4" and m["role"] == "both"
    assert m["radiods"] == ["b4"]


def test_service_runs_without_a_radiod_conf():
    text = (REPO / "systemd/sigmond-integrity.service").read_text()
    assert "ConditionPathExistsGlob" not in text


# ---------------------------------------------------------------------------
# stage counters (Task 2)
# ---------------------------------------------------------------------------

FIX = REPO / "tests" / "fixtures" / "integrity"
T0 = 1_700_000_000.0
UIDS = {1003: "wspr-recorder"}
HEADER = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops"


def fx(name):
    return (FIX / name).read_text()


def sock(uid, drops, inode=1234):
    return (f"  1: 00000000:1F90 00000000:0000 07 00000000:00000000 00:00000000 "
            f"00000000  {uid}        0 {inode} 2 0000000000000000 {drops}")


def snmp(reasm_fails=0, reasm_timeout=0, in_errors=0, rcvbuf=0):
    return ("Ip: Forwarding DefaultTTL ReasmTimeout ReasmReqds ReasmOKs ReasmFails\n"
            f"Ip: 2 64 {reasm_timeout} 0 0 {reasm_fails}\n"
            "Udp: InDatagrams NoPorts InErrors OutDatagrams RcvbufErrors SndbufErrors\n"
            f"Udp: 5 0 {in_errors} 5 {rcvbuf} 0\n")


def texts(drops=0, reasm_fails=0, socks=None):
    body = socks if socks is not None else [sock(1003, drops)]
    return {"snmp": snmp(reasm_fails), "netdev": "", "vmstat": fx("vmstat"),
            "udp_sockets": "\n".join([HEADER] + body), "udp6_sockets": HEADER}


def test_ip_reasm_from_real_snmp():
    r = im.ip_reasm(fx("snmp"))
    assert isinstance(r, tuple) and len(r) == 2 and all(isinstance(x, int) for x in r)
    assert im.ip_reasm("") is None


def test_vmstat_from_real_text():
    v = im.vmstat(fx("vmstat"))
    assert set(v) == {"compact_stall", "pgscan_direct", "thp_fault_fallback"}
    assert all(isinstance(x, int) for x in v.values())
    assert im.vmstat("")["compact_stall"] is None


def test_real_udp_files_parse():
    d = im.socket_table([fx("udp"), fx("udp6")])
    assert d and all(isinstance(uid, int) and isinstance(n, int) for uid, n in d.values())


def test_psi_avg10_from_real_text():
    assert isinstance(im.psi_cpu_avg10(fx("pressure_cpu")), float)


def test_socket_drops_by_client_uid():
    """The per-socket table sums by uid in stage_counters (socket_drops left
    with no production caller, C3)."""
    assert not hasattr(im, "socket_drops")
    body = [sock(1003, 7, inode=1), sock(1003, 5, inode=2), sock(999, 1, inode=3)]
    _, st, _ = im.stage_counters(texts(socks=body), {}, T0, UIDS, [], None)
    body = [sock(1003, 9, inode=1), sock(1003, 8, inode=2), sock(999, 2, inode=3)]
    s, _, _ = im.stage_counters(texts(socks=body), st, T0 + 60, UIDS, [], None)
    assert s["receive_queue"]["wspr-recorder"] == 5 and s["receive_queue"]["uid:999"] == 1


def test_wire_in_errors_leave_out_the_receive_queue_drops():
    """Linux bumps Udp InErrors with every RcvbufErrors; the receive queue
    already counts those, so the wire keeps only the rest (B1)."""
    t = lambda i, r: dict(texts(), snmp=snmp(in_errors=i, rcvbuf=r))
    _, st, _ = im.stage_counters(t(100, 40), {}, T0, UIDS, [], None)
    s, st, _ = im.stage_counters(t(107, 47), st, T0 + 60, UIDS, [], None)
    assert s["wire"]["udp_in_errors"] == 0
    assert s["receive_queue"]["rcvbuf_errors"] == 7
    s, st, _ = im.stage_counters(t(110, 47), st, T0 + 120, UIDS, [], None)
    assert s["wire"]["udp_in_errors"] == 3
    s, _, _ = im.stage_counters(t(110, 49), st, T0 + 180, UIDS, [], None)
    assert s["wire"]["udp_in_errors"] == 0              # clamped, never negative
    no_rb = dict(texts(), snmp=snmp().replace("RcvbufErrors", "Other"))
    _, st, _ = im.stage_counters(no_rb, {}, T0, UIDS, [], None)
    s, _, _ = im.stage_counters(no_rb, st, T0 + 60, UIDS, [], None)
    assert s["wire"]["udp_in_errors"] is None


def test_rcvbuf_rise_alone_makes_no_wire_event():
    from sigmond import integrity_events
    t = lambda i, r: dict(texts(), snmp=snmp(in_errors=i, rcvbuf=r))
    _, st, _ = im.stage_counters(t(100, 40), {}, T0, UIDS, [], None)
    s, _, _ = im.stage_counters(t(112, 52), st, T0 + 60, UIDS, [], None)
    row = im.machine_row(T0 + 60, "client", [], [], s, [], name="AC0G-B2")
    stages = {e["stage"] for e in integrity_events.minute_events(row, [], [], 1)}
    assert "wire" not in stages and "receive_queue" in stages


# --- one "not counted" rule (B7) ---------------------------------------------

def test_stage_blind_ignores_levels_and_build_only_counters():
    assert im.stage_blind("fft", {"garbled_blocks": 0, "worst_lag": None}) is False
    assert im.stage_blind("usb", {"failed_samples": None, "short_xfers": 0,
                                  "zero_blocks": 0, "stepped_lost_samples": 0}) is False
    assert im.stage_blind("usb", {"failed_samples": 0, "short_xfers": 0,
                                  "zero_blocks": None, "stepped_lost_samples": 0}) is True
    assert im.stage_blind("wire", {"reasm_fails": None, "reasm_timeout": 0}) is True
    assert im.stage_blind("sending", None) is True
    assert im.NOT_DECIDING == {"worst_lag", "failed_samples"}


def test_blind_stages_reads_the_roles_stages_absent_ones_included():
    row = {"role": "both", "stages": {}, "not_counted": []}
    assert im.blind_stages(row) == list(im.STAGES_BY_ROLE["both"])
    row = {"role": "client", "not_counted": ["client:psk"], "stages": {
        "wire": {"reasm_fails": 0}, "receive_queue": {"x": 0}, "client": {}}}
    assert im.blind_stages(row) == ["client"]
    assert im.blind_stages({"role": "none", "stages": {}}) == []


def test_a_falling_socket_count_restarts_from_zero_not_negative():
    s1, st, _ = im.stage_counters(texts(drops=500), {}, T0, UIDS, [], None)
    s2, st, _ = im.stage_counters(texts(drops=500), st, T0 + 60, UIDS, [], None)
    s3, _, _ = im.stage_counters(texts(drops=20), st, T0 + 120, UIDS, [], None)
    assert s2["receive_queue"]["wspr-recorder"] == 0
    assert s3["receive_queue"]["wspr-recorder"] == 20


def test_first_run_has_no_deltas():
    stages, _, _ = im.stage_counters(texts(reasm_fails=40), {}, T0, UIDS, [], None)
    assert stages["wire"]["reasm_fails"] is None


def test_a_gap_gives_no_delta():
    _, st, _ = im.stage_counters(texts(reasm_fails=40), {}, T0, UIDS, [], None)
    s, _, _ = im.stage_counters(texts(reasm_fails=90), st, T0 + 3600, UIDS, [], None)
    assert s["wire"]["reasm_fails"] is None


def test_wire_delta_between_runs():
    _, st, _ = im.stage_counters(texts(reasm_fails=40), {}, T0, UIDS, [], None)
    s, _, _ = im.stage_counters(texts(reasm_fails=45), st, T0 + 60, UIDS, [], None)
    assert s["wire"]["reasm_fails"] == 5


def test_client_stage_not_counted_except_hf_timestd():
    _, _, nc = im.stage_counters(texts(), {}, T0, {1: "wspr-recorder", 2: "hf-timestd"}, [], 0)
    assert "client:wspr-recorder" in nc and "client:hf-timestd" not in nc


def test_client_fill_lands_on_hf_timestd():
    s, _, _ = im.stage_counters(texts(), {}, T0, {2: "hf-timestd"}, [], 12)
    assert s["client"] == {"hf-timestd": 12}


def test_usb_and_fft_sum_the_radiod_rows():
    rows = [{"usb_failed_samples": 10, "rob_xfers_short": 1, "fork_xfers_short": 2,
             "zero_blocks": 3, "steps": [{"samples": 400, "missing": True},
                                         {"samples": 9, "missing": False}],
             "fft_garbled_blocks": 4, "fft_worst_lag": 7},
            {"usb_failed_samples": 5, "rob_xfers_short": None, "fork_xfers_short": 1,
             "zero_blocks": None, "steps": [], "fft_garbled_blocks": 1, "fft_worst_lag": 9}]
    s, _, _ = im.stage_counters(texts(), {}, T0, {}, rows, None)
    assert s["usb"] == {"failed_samples": 15, "short_xfers": 4, "zero_blocks": 3,
                        "stepped_lost_samples": 400}
    assert s["fft"] == {"garbled_blocks": 5, "worst_lag": 9}


def test_only_the_roles_stages_appear():
    s, _, nc = im.stage_counters(texts(), {}, T0, {1: "wspr-recorder"}, [], None)
    k, knc = im.for_role("receiver", s, nc)
    assert set(k) == {"usb", "fft", "sending"} and knc == []
    k, knc = im.for_role("client", s, nc)
    assert set(k) == {"wire", "receive_queue", "client"} and knc == ["client:wspr-recorder"]


def test_cause_evidence_guest_has_no_clock():
    ev, st = im.cause_evidence({"vmstat": fx("vmstat"), "pressure_cpu": fx("pressure_cpu"),
                                "thp": "always [madvise] never\n"}, {}, T0, [41.0], None)
    assert ev["cpu_at_cap"] is None and ev["freq_cap_mhz"] is None
    assert ev["clock"] == "not visible in a guest"
    assert ev["thp"] == "madvise" and ev["cpu_busy_max_pct"] == 41.0
    assert ev["compact_stall"] is None            # first run
    ev2, _ = im.cause_evidence({"vmstat": fx("vmstat").replace("compact_stall ", "compact_stall 1")},
                               st, T0 + 60, None, None)
    assert ev2["compact_stall"] is not None and ev2["compact_stall"] > 0


def freqs(*pairs):
    return {i: {"cur_khz": c, "max_khz": m} for i, (c, m) in enumerate(pairs)}


def test_cause_evidence_at_cap_where_cpufreq_exists():
    ev, _ = im.cause_evidence({}, {}, T0, None, freqs((3190000, 3200000)))
    assert ev["cpu_at_cap"] is True and ev["freq_cap_mhz"] == 3200
    ev, _ = im.cause_evidence({}, {}, T0, None, freqs((1400000, 3200000)))
    assert ev["cpu_at_cap"] is False


# --- B3: cpu_at_cap judges the client (worker) cores, not radiod's fence -------

def _cpu_causes(ev_):
    from sigmond import integrity_events
    row = {"stages": {"receive_queue": {"x": 3}}, "cause_evidence": ev_}
    return integrity_events.causes_for("receive_queue", row, [], [])


def test_radiod_core_at_full_with_idle_workers_is_not_cpu_at_cap():
    f = freqs((3200000, 3200000), (3200000, 3200000), (1400000, 3200000), (1400000, 3200000))
    ev_, _ = im.cause_evidence({}, {}, T0, [100.0, 100.0, 10.0, 12.0], f, radiod_cpus={0, 1})
    assert ev_["cpu_busy_max_pct"] == 12.0 and ev_["radiod_cpus"] == [0, 1]
    assert ev_["cpu_at_cap"] is False
    assert "cpu_at_cap" not in _cpu_causes(ev_)


def test_busy_workers_at_their_own_cap_are_cpu_at_cap():
    # radiod's cores run faster (their own cap); the workers sit at theirs.
    f = freqs((4500000, 4500000), (4500000, 4500000), (1390000, 1400000), (1400000, 1400000))
    ev_, _ = im.cause_evidence({}, {}, T0, [20.0, 30.0, 97.0, 95.0], f, radiod_cpus={0, 1})
    assert ev_["cpu_busy_max_pct"] == 97.0
    assert ev_["cpu_at_cap"] is True and ev_["freq_cap_mhz"] == 1400
    assert "cpu_at_cap" in _cpu_causes(ev_)


def test_busy_workers_below_their_cap_are_not_cpu_at_cap():
    f = freqs((4500000, 4500000), (4500000, 4500000), (900000, 3200000), (900000, 3200000))
    ev_, _ = im.cause_evidence({}, {}, T0, [10.0, 10.0, 97.0, 95.0], f, radiod_cpus={0, 1})
    assert ev_["cpu_at_cap"] is False
    assert "cpu_at_cap" not in _cpu_causes(ev_)


def test_in_a_guest_busy_workers_alone_suffice():
    ev_, _ = im.cause_evidence({}, {}, T0, [100.0, 100.0, 96.0], None, radiod_cpus={0, 1})
    assert ev_["cpu_busy_max_pct"] == 96.0 and ev_["cpu_at_cap"] is None
    assert "cpu_at_cap" in _cpu_causes(ev_)
    ev_, _ = im.cause_evidence({}, {}, T0, [100.0, 100.0, 15.0], None, radiod_cpus={0, 1})
    assert "cpu_at_cap" not in _cpu_causes(ev_)


def test_the_sampler_passes_core_busy_and_radiod_cpus(tmp_path, monkeypatch):
    seen = {}
    real = im.cause_evidence

    def spy(texts, prev, now, core_busy, cpu_freq, radiod_cpus=()):
        seen.update(core_busy=core_busy, radiod_cpus=set(radiod_cpus))
        return real(texts, prev, now, core_busy, cpu_freq, radiod_cpus)

    monkeypatch.setattr(im, "cause_evidence", spy)
    fake = Sources(radiods=[("b4", "b4-status.local")])
    fake.radiod_cpus = lambda rids: {"b4": [0, 1]}
    ticks = {"n": 0}

    def stat():
        ticks["n"] += 1
        n = ticks["n"]
        # cpu0, cpu1 radiod's (busy); cpu2 a worker at half load
        return {"stat": "cpu  0 0 0 0 0 0 0 0\n"
                        f"cpu0 {100 * n} 0 0 0 0 0 0 0\n"
                        f"cpu1 {100 * n} 0 0 0 0 0 0 0\n"
                        f"cpu2 {50 * n} 0 0 {50 * n} 0 0 0 0\n"}

    fake.load_texts = stat
    src.sample_once(T0, {"integrity_dir": str(tmp_path)}, fake)
    assert seen["radiod_cpus"] == {0, 1}
    src.sample_once(T0 + 60, {"integrity_dir": str(tmp_path)}, fake)
    assert seen["core_busy"] == [100.0, 100.0, 50.0]
    assert seen["radiod_cpus"] == {0, 1}


def test_the_radiod_cpu_reads_stop_at_the_run_deadline(tmp_path, monkeypatch):
    """The per-minute systemd reads keep the run inside its deadline; with
    the fence unknown, no busy figure can name cpu_at_cap."""
    seen, calls = {}, []
    clock = {"t": 1000.0}
    monkeypatch.setattr(src.time, "monotonic", lambda: clock["t"])
    real = im.cause_evidence

    def spy(texts, prev, now, core_busy, cpu_freq, radiod_cpus=()):
        seen.update(core_busy=core_busy)
        return real(texts, prev, now, core_busy, cpu_freq, radiod_cpus)

    monkeypatch.setattr(im, "cause_evidence", spy)
    fake = Sources(radiods=[("b4", "b4-status.local"), ("b5", "b5-status.local")])

    def slow(rids):
        calls.append(list(rids))
        clock["t"] += 30.0
        return {r: [0] for r in rids}

    fake.radiod_cpus = slow
    lines = src.sample_once(T0, {"integrity_dir": str(tmp_path)}, fake)
    assert calls == [["b4"]]
    assert seen["core_busy"] is None
    assert "radiod-cpus: run deadline" in next(l for l in lines if l["kind"] == "sampler")["error"]


def test_machine_row_carries_stages_and_evidence(tmp_path):
    fake = Sources(radiods=[], clients=[{"kind": "client", "client": "wspr-recorder@x.service",
                                         "active": True, "down_s": 0}])
    fake.client_uids = lambda: {1003: "wspr-recorder"}
    lines = src.sample_once(T0, {"integrity_dir": str(tmp_path)}, fake)
    row = [l for l in lines if l["kind"] == "machine"][0]
    assert row["role"] == "client"
    assert set(row["stages"]) == {"wire", "receive_queue", "client"}
    assert row["not_counted"] == ["client:wspr-recorder"]
    assert "cause_evidence" in row and "thp" in row["cause_evidence"]


def run3(uids, *sock_sets):
    st, out = {}, []
    for i, socks in enumerate(sock_sets):
        s, st, _ = im.stage_counters(texts(socks=socks), st, T0 + 60 * i, uids, [], None)
        out.append(s["receive_queue"])
    return out


def test_one_instance_restarting_does_not_invent_loss():
    two = [sock(1003, 500, 1), sock(1003, 500, 2)]
    one_fresh = [sock(1003, 500, 1), sock(1003, 0, 3)]
    _, q2, q3 = run3(UIDS, two, two, one_fresh)
    assert q2["wspr-recorder"] == 0
    assert q3["wspr-recorder"] == 0


def test_a_surviving_socket_still_counts_its_own_drops():
    two = [sock(1003, 500, 1), sock(1003, 500, 2)]
    more = [sock(1003, 505, 1), sock(1003, 0, 3)]
    assert run3(UIDS, two, two, more)[2]["wspr-recorder"] == 5


def test_unit_becoming_active_does_not_book_old_drops_as_loss():
    old = [sock(1003, 900, 1)]
    _, st, _ = im.stage_counters(texts(socks=old), {}, T0, {}, [], None)
    _, st, _ = im.stage_counters(texts(socks=old), st, T0 + 60, {}, [], None)
    s, _, _ = im.stage_counters(texts(socks=old), st, T0 + 120, UIDS, [], None)
    assert s["receive_queue"]["wspr-recorder"] == 0   # keyed by inode, not by name


def test_a_new_socket_after_a_recent_run_counts_its_whole_value():
    _, st, _ = im.stage_counters(texts(socks=[sock(1003, 5, 1)]), {}, T0, UIDS, [], None)
    s, _, _ = im.stage_counters(texts(socks=[sock(1003, 5, 1), sock(1003, 7, 9)]),
                                st, T0 + 60, UIDS, [], None)
    assert s["receive_queue"]["wspr-recorder"] == 7


def test_not_counted_comes_from_active_clients_not_the_uid_map():
    _, _, nc = im.stage_counters(texts(), {}, T0, {}, [], None,
                                 active_clients=["psk-recorder@a.service",
                                                 "wspr-recorder@b.service",
                                                 "timestd-core-recorder.service"])
    assert nc == ["client:psk-recorder", "client:wspr-recorder", "client:hf-timestd"] or \
        sorted(nc) == ["client:hf-timestd", "client:psk-recorder", "client:wspr-recorder"]


def test_timestd_core_recorder_reads_hf_timestd():
    s, _, nc = im.stage_counters(texts(), {}, T0, {2: "timestd-core-recorder"}, [], 7,
                                 active_clients=["timestd-core-recorder.service"])
    assert s["client"] == {"hf-timestd": 7} and nc == []
    assert im.client_name("timestd-core-recorder.service") == "hf-timestd"
    assert im.client_name("wspr-recorder@x.service") == "wspr-recorder"


def test_shared_uid_attributes_to_both_names():
    u = im.uid_names([(1003, "wspr-recorder"), (1003, "psk-recorder"), (5, "hfdl-recorder")])
    assert u == {1003: "psk-recorder+wspr-recorder", 5: "hfdl-recorder"}


def test_stepped_lost_samples_unknown_without_steps_lists():
    s, _, _ = im.stage_counters(texts(), {}, T0, {}, [{"usb_failed_samples": 1}], None)
    assert s["usb"]["stepped_lost_samples"] is None
    s, _, _ = im.stage_counters(texts(), {}, T0, {}, [{"steps": []}], None)
    assert s["usb"]["stepped_lost_samples"] == 0
