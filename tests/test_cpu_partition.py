"""Bare metal gets the Proxmox host's CPU protection (sigmond.cpu_partition)."""
from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from sigmond import cpu_partition as cp  # noqa: E402

M5560U = "AMD Ryzen 5 5560U with Radeon Graphics"


class Box:
    """A KJ6MKI-shaped machine: 12 threads, radiod on 10-11, resctrl unmounted."""

    def __init__(self, tmp, model=M5560U, vendor="AuthenticAMD", flags="cat_l3 mba", virt="none",
                 schemata="    MB:0=2048\n    L3:0=ffff\n", gran="1", resctrl=True, driver="acpi_idle"):
        self.tmp, self.root, self.unit = tmp, tmp / "resctrl", tmp / "smd-cpu-partition.service"
        self.calls, self.virt, self.schemata, self.gran, self.resctrl = [], virt, schemata, gran, resctrl
        (tmp / "cpuinfo").write_text(f"vendor_id\t: {vendor}\nmodel name\t: {model}\nflags\t\t: fpu {flags} sse\n")
        (tmp / "ksm").write_text("1\n")
        (tmp / "huge").write_text("0\n")
        self.root.mkdir()
        (tmp / "cpu/cpuidle").mkdir(parents=True)
        (tmp / "cpu/cpuidle/current_driver").write_text(driver + "\n")
        for c in range(12):
            d = tmp / f"cpu/cpu{c}"
            (d / "topology").mkdir(parents=True)
            (d / "cache/index3").mkdir(parents=True)
            (d / "topology/thread_siblings_list").write_text(f"{c - c % 2}-{c - c % 2 + 1}\n")
            (d / "cache/index3/id").write_text(f"{c // 6}\n")
            for i, name in enumerate(("POLL", "C1", "C2", "C3")):
                (d / f"cpuidle/state{i}").mkdir(parents=True)
                (d / f"cpuidle/state{i}/name").write_text(name + "\n")
                (d / f"cpuidle/state{i}/disable").write_text("0\n")
        self.m = cp.Machine(self.root, tmp / "cpuinfo", tmp / "cpu", tmp / "ksm", tmp / "huge", self.run)

    def run(self, argv):
        self.calls.append(argv)
        if argv[0] == "mount" and self.resctrl:
            (self.root / "info/MB").mkdir(parents=True)
            (self.root / "info/L3").mkdir(parents=True)
            (self.root / "info/MB/bandwidth_gran").write_text(self.gran + "\n")
            (self.root / "info/L3/cbm_mask").write_text("ffff\n")
            (self.root / "schemata").write_text(self.schemata)
        if argv[0] == "rmdir":
            shutil.rmtree(argv[1])
        return SimpleNamespace(stdout=self.virt if "detect-virt" in argv[0] else "", stderr="", returncode=0)

    def ensure(self, radiod=frozenset({10, 11}), others=frozenset(range(10)), **config):
        return cp.ensure(set(radiod), set(others), config, m=self.m, unit=self.unit)

    def limits(self, group="."):
        return {k: v for k, v in cp._schemata(self.root / group).items()}

    def cpus(self, group):
        return (self.root / group / "cpus_list").read_text().strip()

    def sleep(self):
        return {(p.parent / "name").read_text().strip(): p.read_text().strip()
                for p in (self.tmp / "cpu/cpu10/cpuidle").glob("state*/disable")}


def text(lines):
    return " | ".join(f"{a}: {b}" for a, b in lines)


@pytest.fixture(autouse=True)
def not_proxmox(monkeypatch):
    monkeypatch.setattr(cp, "is_hypervisor_host", lambda: False)


def test_kj6mki_gets_all_of_it_now_and_at_boot(tmp_path):
    b = Box(tmp_path)
    said = text(b.ensure())
    assert "10 of 16 parts reserved for radiod's CPUs 10-11" in said and "0-9 capped at 8 GB/s" in said
    assert b.limits("radiod") == {"L3": {0: "3ff"}, "MB": {0: "2048"}} and b.cpus("radiod") == "10-11"
    assert b.limits("decoders") == {"L3": {0: "fc00"}, "MB": {0: "64"}} and b.cpus("decoders") == "0-9"
    assert b.limits()["L3"] == {0: "fc00"}
    assert b.sleep() == {"POLL": "0", "C1": "0", "C2": "1", "C3": "1"}
    assert (tmp_path / "ksm").read_text() == "0\n"
    assert "-m sigmond.cpu_partition --radiod 10-11 --others 0-9\n" in b.unit.read_text()
    assert ["systemctl", "enable", b.unit.name] in b.calls


def test_huge_pages_are_only_ever_raised(tmp_path):
    b = Box(tmp_path)
    assert "64 huge pages" in text(b.ensure()) and (tmp_path / "huge").read_text() == "64\n"
    (tmp_path / "huge").write_text("200\n")
    assert "huge" not in text(b.ensure()) and (tmp_path / "huge").read_text() == "200\n"


def test_the_split_is_the_proxmox_scripts_split(tmp_path):
    root = tmp_path / "pve"
    (root / "info/L3").mkdir(parents=True)
    (root / "info/MB").mkdir()
    (root / "info/L3/cbm_mask").write_text("ffff\n")
    (root / "info/MB/bandwidth_gran").write_text("1\n")
    (root / "schemata").write_text("    MB:0=2048\n    L3:0=ffff\n")
    (tmp_path / "b").mkdir()
    b = Box(tmp_path / "b")
    subprocess.run(["bash", str(REPO / "scripts/proxmox/sigmond-host-resctrl.sh"), "10,11",
                    "0,1,2,3,4,5,6,7,8,9", "0.62", "0,1,2,3,4,5,6,7,8,9", "8"], check=True,
                   capture_output=True, env={"PATH": "/usr/bin:/bin", "SIGMOND_RESCTRL_ROOT": str(root),
                                             "SIGMOND_CPUINFO": str(tmp_path / "b/cpuinfo")})
    b.ensure()
    for group in ("radiod", "decoders"):
        theirs = cp._schemata(root / group)
        assert all(b.limits(group)[k] == v for k, v in theirs.items())


def test_a_second_apply_writes_nothing(tmp_path):
    b = Box(tmp_path)
    b.ensure()
    files = [p for p in b.root.rglob("*") if p.is_file()]
    before = [(p, p.read_text()) for p in files]
    b.ensure()
    assert before == [(p, p.read_text()) for p in files]


def test_off_puts_everything_back(tmp_path):
    b = Box(tmp_path)
    b.ensure()
    assert "partition = false" in text(b.ensure(partition=False))
    assert not b.unit.exists() and not (b.root / "radiod").exists() and not (b.root / "decoders").exists()
    assert b.limits()["L3"] == {0: "ffff"} and b.sleep()["C3"] == "0"


def test_each_part_turns_off_alone(tmp_path):
    b = Box(tmp_path)
    b.ensure()
    assert "cache not divided: turned off" in text(b.ensure(radiod_l3_fraction="none"))
    assert not (b.root / "radiod").exists() and b.limits()["L3"] == {0: "ffff"}
    assert b.limits("decoders") == {"L3": {0: "ffff"}, "MB": {0: "64"}}
    assert "not capped: turned off" in text(b.ensure(decoder_mem_gbps="none"))
    assert b.limits("radiod")["L3"] == {0: "3ff"} and b.limits("decoders")["MB"] == {0: "2048"}
    assert "--gbps none" in b.unit.read_text()


def test_the_operators_numbers_win(tmp_path):
    b = Box(tmp_path)
    b.ensure(decoder_mem_gbps=12, radiod_l3_fraction=0.8125)
    assert b.limits("decoders") == {"L3": {0: "e000"}, "MB": {0: "96"}}
    assert b.limits("radiod")["L3"] == {0: "1fff"}


def test_an_unlisted_amd_cpu_gets_2_gbps_per_core(tmp_path):
    b = Box(tmp_path, model="AMD Ryzen 9 Something")
    b.ensure()
    assert b.limits("decoders")["MB"] == {0: "80"}           # 5 cores, 10 GB/s


def test_the_memory_rule_is_host_applys_rule(tmp_path):
    b = Box(tmp_path)
    fn = re.search(r"^decoder_cap_default\(\) \{\n.*?^\}\n",
                   (REPO / "scripts/proxmox/host-apply.sh").read_text(), re.S | re.M).group(0)
    for cpus in ("0,1", "0,1,2,3,4,5,6,7", "0,1,2,3,4,5,6,7,8,9"):
        out = subprocess.run(["bash", "-c", fn + f"decoder_cap_default {cpus}"], text=True, capture_output=True,
                             env={"PATH": "/usr/bin:/bin", "CPUINFO": str(tmp_path / "cpuinfo"),
                                  "SYS_CPU": str(tmp_path / "cpu")}).stdout
        assert float(out) == cp.default_gbps({int(c) for c in cpus.split(",")}, "", tmp_path / "cpu")


def test_two_l3s_split_only_the_one_radiod_shares(tmp_path):
    b = Box(tmp_path, schemata="    MB:0=2048;1=2048\n    L3:0=ffff;1=ffff\n")
    b.ensure()
    assert b.limits("radiod")["L3"] == {0: "ffff", 1: "3ff"}
    assert b.limits("decoders") == {"L3": {0: "ffff", 1: "fc00"}, "MB": {0: "64", 1: "64"}}


def test_radiod_with_its_own_l3_keeps_it(tmp_path):
    b = Box(tmp_path, schemata="    MB:0=2048;1=2048\n    L3:0=ffff;1=ffff\n")
    assert "own already" in text(b.ensure(radiod=range(6, 12), others=range(6)))


def test_intel_with_cache_division_gets_that_alone(tmp_path):
    b = Box(tmp_path, vendor="GenuineIntel", model="Xeon", schemata="    MB:0=100\n    L3:0=ffff\n",
            gran="10", driver="intel_idle")
    said = text(b.ensure())
    assert b.limits("radiod")["L3"] == {0: "3ff"} and b.limits("decoders")["MB"] == {0: "100"}
    assert "not capped" in said and "deep sleep left alone" in said and b.sleep()["C3"] == "0"


def test_a_machine_that_can_do_neither_still_gets_the_rest(tmp_path):
    b = Box(tmp_path, resctrl=False, flags="")
    said = text(b.ensure())
    assert "cannot divide" in said and "kept out of deep sleep" in said and "warn" not in said


@pytest.mark.parametrize("virt, pve, why", [("kvm", False, "kvm guest"), ("none", True, "Proxmox")])
def test_guests_and_proxmox_hosts_are_left_alone(tmp_path, monkeypatch, virt, pve, why):
    monkeypatch.setattr(cp, "is_hypervisor_host", lambda: pve)
    b = Box(tmp_path, virt=virt)
    assert why in text(b.ensure())
    assert not b.unit.exists() and b.sleep()["C3"] == "0" and not (b.root / "radiod").exists()


def test_another_tools_partition_is_left_alone(tmp_path):
    b = Box(tmp_path)
    b.run(["mount"])
    (b.root / "radiod").mkdir()
    (b.root / "radiod/cpus_list").write_text("2-3\n")
    assert "another tool" in text(b.ensure()) and not (b.root / "decoders").exists()


def test_radiod_moving_cores_moves_the_partition(tmp_path):
    b = Box(tmp_path)
    b.ensure()
    b.ensure(radiod={8, 9}, others={0, 1, 2, 3, 4, 5, 6, 7, 10, 11})
    assert b.cpus("radiod") == "8-9" and b.cpus("decoders") == "0-7,10-11"


def test_no_radiod_nothing_to_do(tmp_path):
    assert "no radiod" in text(Box(tmp_path).ensure(radiod=()))


def test_both_apply_commands_do_it():
    assert (REPO / "bin" / "smd").read_text().count("_ensure_cpu_partition(topology") == 3
