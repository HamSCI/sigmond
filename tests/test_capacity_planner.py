"""Tests for docs/capacity/planner.py: the capacity planner of HOST-CAPACITY-PLANNING section 6."""
import importlib.util
import math
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CAP = ROOT / "docs" / "capacity"
_spec = importlib.util.spec_from_file_location("planner", CAP / "planner.py")
planner = importlib.util.module_from_spec(_spec)
sys.modules["planner"] = planner
_spec.loader.exec_module(planner)
Iv = planner.Iv


CARDS = """
[card.small]
threads = 4
memory_gb = 16
nic_mbps = 1000
client_clock_ghz = 2.75
ref_fs = 129.6e6
fft_ref_avg = 70
fft_ref_p95 = 79
ref_client_gbps = 0
contention_per_gbps = "not measured"
burst_factor = "not measured"
price_usd = [170, 230]

[card.big]
threads = 16
memory_gb = 32
nic_mbps = 1000
client_clock_ghz = 2.75
ref_fs = 129.6e6
fft_ref_avg = 40
fft_ref_p95 = 50
ref_client_gbps = 0
contention_per_gbps = 2.0
burst_factor = [1.0, 1.2]
price_usd = [400, 500]

[card.slow]
like = "big"
client_clock_ghz = 1.375
price_usd = [100, 120]
"""

CLIENTS = """
[client.steady]
kind = "steady"
cores_avg = 1.0
busy_cores = 1.0
memory_gb = 1.0
measured_clock_ghz = 2.75
streams = { channels = 2, ksps = 256, bytes_per_sample = 8 }
scale = "rate"

[client.decoder]
kind = "cycle"
cycle_s = 15
cores_avg = 2.0
busy_cores = 4.0
work_per_cycle = 20
memory_gb = 1.0
measured_clock_ghz = 2.75
streams = { channels = 19, ksps = 228, bytes_per_sample = 4 }
scale = "channels"
"""


def write(tmp_path, name, text):
    p = tmp_path / name
    p.write_text(text)
    return p


@pytest.fixture
def lib(tmp_path):
    return (planner.load_cards(write(tmp_path, "cards.toml", CARDS)),
            planner.load_clients(write(tmp_path, "clients.toml", CLIENTS)))


def site(lib, text, tmp_path):
    cards, clients = lib
    return planner.load_site(write(tmp_path, "site.toml", text), cards, clients)


def by(checks, where, what):
    found = [c for c in checks if c.where == where and c.what == what]
    assert found, f"no check {what!r} at {where!r}: {[(c.where, c.what) for c in checks]}"
    return found[0]


# --- intervals -------------------------------------------------------------------------

def test_interval_arithmetic_keeps_both_ends():
    assert Iv(1, 2) + Iv(3) == Iv(4, 5)
    assert Iv(1, 2) * Iv(-1, 3) == Iv(-2, 6)
    assert Iv(2, 4) / Iv(1, 2) == Iv(1, 4)
    assert Iv(5, 6) - Iv(1, 2) == Iv(3, 5)


def test_verdict_reads_the_interval_against_the_limit():
    mk = lambda v: planner.Check("m", "x", v, 80, "%")
    assert mk(Iv(70, 79)).verdict == "ok"
    assert mk(Iv(81, 90)).verdict == "over"
    assert mk(Iv(70, 90)).verdict == "uncertain"
    assert mk(None).verdict == "not measured"


# --- the arithmetic of section 2.3 ---------------------------------------------------

def test_stream_packets_follow_radiods_packing():
    wspr_band = planner.stream_demand({"channels": 1, "ksps": 12, "bytes_per_sample": 4})
    assert wspr_band["pkts"] == 50                      # 960 bytes a block, one packet
    chirp = planner.stream_demand({"channels": 2, "ksps": 256, "bytes_per_sample": 8})
    assert chirp["pkts"] == 1500                        # section 2.3's chirp row
    assert math.isclose(chirp["payload"], 2.048e6)


# --- one machine -----------------------------------------------------------------------

def test_radiod_alone_reads_the_cards_own_p95(lib, tmp_path):
    s = site(lib, """
[[machine]]
name = "R"
card = "small"
[[radiod]]
name = "r1"
machine = "R"
""", tmp_path)
    c = by(planner.evaluate(s), "R", "FFT p95, r1")
    assert c.value == Iv(79) and c.verdict == "ok"


def test_clients_beside_radiod_need_a_measured_contention(lib, tmp_path):
    s = site(lib, """
[[machine]]
name = "R"
card = "small"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "steady"
machine = "R"
radiod = "r1"
""", tmp_path)
    c = by(planner.evaluate(s), "R", "FFT p95, r1")
    assert c.verdict == "not measured"
    assert any("contention" in m for m in c.missing)


def test_burst_check_appears_only_with_a_cycle_client_beside_radiod(lib, tmp_path):
    base = """
[[machine]]
name = "R"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "%s"
machine = "R"
radiod = "r1"
"""
    steady = planner.evaluate(site(lib, base % "steady", tmp_path))
    assert not [c for c in steady if c.what.startswith("FFT minute burst")]
    cyc = planner.evaluate(site(lib, base % "decoder", tmp_path))
    c = by(cyc, "R", "FFT minute burst, r1")
    assert c.value == Iv(40, 48) and c.limit == 100


def test_client_cpus_leave_two_for_each_radiod_and_two_for_the_system(lib, tmp_path):
    s = site(lib, """
[[machine]]
name = "R"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "decoder"
machine = "R"
radiod = "r1"
""", tmp_path)
    c = by(planner.evaluate(s), "R", "client CPU, average")
    assert c.value == pytest.approx(Iv(100 * 2.0 / 12))                 # 16 threads - 2 - 2


def test_a_slower_client_clock_needs_more_cores(lib, tmp_path):
    s = site(lib, """
[[machine]]
name = "C"
card = "slow"
[[client]]
kind = "steady"
machine = "C"
radiod = "r1"
[[machine]]
name = "R"
card = "small"
[[radiod]]
name = "r1"
machine = "R"
[[segment]]
name = "lan"
mtu = 1500
multicast = "igmp"
machines = ["R", "C"]
""", tmp_path)
    c = by(planner.evaluate(s), "C", "client CPU, average")
    assert c.value == pytest.approx(Iv(100 * 2.0 / 14))                 # 1 core at 2.75 GHz = 2 at 1.375


# --- the wire --------------------------------------------------------------------------

SPLIT = """
[[machine]]
name = "R"
card = "small"
[[machine]]
name = "C"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "steady"
machine = "C"
radiod = "r1"
[[segment]]
name = "lan"
mtu = %d
multicast = "igmp"
machines = ["R", "C"]
"""


def test_a_path_that_splits_radiods_packets_fails(lib, tmp_path):
    c = by(planner.evaluate(site(lib, SPLIT % 1450, tmp_path)), "lan", "packet fits the MTU")
    assert c.verdict == "over"
    c = by(planner.evaluate(site(lib, SPLIT % 1500, tmp_path)), "lan", "packet fits the MTU")
    assert c.verdict == "ok"


def test_streams_count_out_of_the_sender_and_into_the_client_machine(lib, tmp_path):
    checks = planner.evaluate(site(lib, SPLIT % 1500, tmp_path))
    out = by(checks, "R", "packets/s out")
    inn = by(checks, "C", "packets/s in")
    assert out.value == inn.value == Iv(1500)


def test_a_client_with_no_path_to_its_radiod_fails(lib, tmp_path):
    text = (SPLIT % 1500).replace('machines = ["R", "C"]', 'machines = ["R"]')
    checks = planner.evaluate(site(lib, text, tmp_path))
    assert by(checks, "C", "path to r1").verdict == "over"


# --- the searches ----------------------------------------------------------------------

def test_place_moves_clients_off_a_full_radiod_machine(lib, tmp_path):
    s = site(lib, """
[[machine]]
name = "R"
card = "small"
[[machine]]
name = "C"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "decoder"
machine = "R"
radiod = "r1"
[[segment]]
name = "lan"
mtu = 1500
multicast = "igmp"
machines = ["R", "C"]
""", tmp_path)
    assert planner.overall(planner.evaluate(s)) != "pass"
    results = planner.place(s, machines=["R", "C"])
    best_verdict, best = results[0]
    assert best_verdict == "pass"
    assert best == {"decoder@r1": "C"}


def test_fit_lists_the_largest_sets_that_pass(lib, tmp_path):
    s = site(lib, """
[[machine]]
name = "R"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
""", tmp_path)
    sets = planner.fit(s, machine="R", radiod="r1", candidates=["steady", "decoder"])
    assert ("decoder", "steady") in [tuple(sorted(x)) for v, x in sets if v != "fail"]


def test_size_offers_the_cheapest_card_that_passes(lib, tmp_path):
    cards, clients = lib
    work = {"radiods": [{"name": "r1", "fs": 129.6e6, "clients": ["steady"]}]}
    options = planner.size(work, cards, clients, shapes=["one"])
    passing = [o for o in options if o["verdict"] == "pass"]
    # "small" leaves no CPU for clients once radiod and the system take theirs; "slow" passes, cheapest
    assert [o["cards"] for o in passing][0] == ["slow"]
    small = [o for o in options if o["cards"] == ["small"]][0]
    assert small["verdict"] == "fail"
    assert any(c.what == "client CPUs" and c.verdict == "over" for c in small["checks"])


# --- the shipped data ----------------------------------------------------------------

@pytest.mark.parametrize("path", sorted((CAP / "sites").glob("*.toml")), ids=lambda p: p.stem)
def test_every_shipped_site_loads_and_evaluates(path):
    cards = planner.load_cards(CAP / "cards.toml")
    clients = planner.load_clients(CAP / "clients.toml")
    s = planner.load_site(path, cards, clients)
    checks = planner.evaluate(s)
    assert checks
    assert planner.overall(checks) in ("pass", "fail", "uncertain", "not measured")


def test_a_cycle_client_must_finish_its_work_in_two_thirds_of_its_cycle(lib, tmp_path):
    s = site(lib, """
[[machine]]
name = "C"
card = "big"
[[client]]
kind = "decoder"
machine = "C"
""", tmp_path)
    c = by(planner.evaluate(s), "C", "client CPU, deadlines")
    # 20 core-seconds every 15 s, done in 10 s: 2 cores of the 14 left for clients
    assert c.value == pytest.approx(Iv(100 * 2.0 / 14))


def test_sigmonds_own_timers_belong_to_the_cards_baseline(lib, tmp_path):
    cards, clients = lib
    clients["timers"] = {"name": "timers", "kind": "cycle", "baseline": True, "cycle_s": 60,
                         "cores_avg": 0.25, "busy_cores": 3.8, "work_per_cycle": 15,
                         "memory_gb": 0.2, "measured_clock_ghz": 2.75}
    s = site((cards, clients), """
[[machine]]
name = "R"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "timers"
machine = "R"
""", tmp_path)
    checks = planner.evaluate(s)
    assert by(checks, "R", "FFT p95, r1").value == Iv(50)      # no traffic added
    assert not [c for c in checks if c.what.startswith("FFT minute burst")]


def test_place_prefers_the_placement_that_leaves_fewer_doubts(lib, tmp_path):
    # radiod on "big" with a cycle client: the burst check reads 40-48 (ok) but the card's burst
    # factor is an interval, so give it one that straddles the limit and see the move win
    cards, clients = lib
    cards["edgy"] = dict(cards["big"], name="edgy", burst_factor=[1.0, 3.0])
    s = site((cards, clients), """
[[machine]]
name = "R"
card = "edgy"
[[machine]]
name = "C"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "decoder"
machine = "R"
radiod = "r1"
[[segment]]
name = "lan"
mtu = 1500
multicast = "igmp"
machines = ["R", "C"]
""", tmp_path)
    best_verdict, best = planner.place(s)[0]
    assert best_verdict == "pass" and best == {"decoder@r1": "C"}


def test_a_client_that_reads_anothers_files_must_share_its_machine(lib, tmp_path):
    cards, clients = lib
    clients["reader"] = dict(clients["decoder"], name="reader", needs_local="steady")
    s = site((cards, clients), """
[[machine]]
name = "C"
card = "big"
[[client]]
kind = "reader"
machine = "C"
""", tmp_path)
    assert by(planner.evaluate(s), "C", "reader beside steady").verdict == "over"


def test_fit_judges_the_machine_asked_about_not_doubts_elsewhere(lib, tmp_path):
    cards, clients = lib
    cards["edgy"] = dict(cards["big"], name="edgy", burst_factor=[1.0, 3.0])
    s = site((cards, clients), """
[[machine]]
name = "R"
card = "edgy"
[[machine]]
name = "C"
card = "big"
[[radiod]]
name = "r1"
machine = "R"
[[client]]
kind = "decoder"
machine = "R"
radiod = "r1"
[[segment]]
name = "lan"
mtu = 1500
multicast = "igmp"
machines = ["R", "C"]
""", tmp_path)
    assert planner.overall(planner.evaluate(s)) == "uncertain"        # R's burst
    sets = planner.fit(s, machine="C", radiod="r1", candidates=["steady"])
    assert sets == [("pass", ("steady",))]
