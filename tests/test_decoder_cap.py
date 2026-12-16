"""The decoders' memory-traffic cap on bare metal (sigmond.decoder_cap)."""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from sigmond import decoder_cap as dc  # noqa: E402

M5560U = "AMD Ryzen 5 5560U with Radeon Graphics"


class Box:
    """A KJ6MKI-shaped machine: 12 threads, radiod on 10-11, resctrl unmounted."""

    def __init__(self, tmp, model=M5560U, vendor="AuthenticAMD", flags="cat_l3 mba", virt="none",
                 mb="MB:0=2048", gran="1", resctrl=True):
        self.root, self.unit, self.sys = tmp / "resctrl", tmp / "smd-decoder-cap.service", tmp / "cpu"
        self.cpuinfo, self.calls = tmp / "cpuinfo", []
        self.cpuinfo.write_text(f"vendor_id\t: {vendor}\nmodel name\t: {model}\nflags\t\t: fpu {flags} sse\n")
        self.virt, self.mb, self.gran, self.resctrl = virt, mb, gran, resctrl
        self.root.mkdir()
        for c in range(12):
            d = self.sys / f"cpu{c}"
            (d / "topology").mkdir(parents=True)
            (d / "cache/index3").mkdir(parents=True)
            (d / "topology/thread_siblings_list").write_text(f"{c - c % 2}-{c - c % 2 + 1}\n")
            (d / "cache/index3/id").write_text(f"{c // 6}\n")

    def run(self, argv):
        self.calls.append(argv)
        if argv[0] == "mount" and self.resctrl:
            (self.root / "info/MB").mkdir(parents=True)
            (self.root / "info/MB/bandwidth_gran").write_text(self.gran + "\n")
            (self.root / "schemata").write_text(f"    {self.mb}\n    L3:0=ffff\n")
        return SimpleNamespace(stdout=self.virt if "detect-virt" in argv[0] else "", stderr="", returncode=0)

    def ensure(self, setting=None, cpus=frozenset(range(10)), radiod=frozenset({10, 11})):
        return dc.ensure(set(cpus), set(radiod), setting, root=self.root, unit=self.unit,
                         run=self.run, cpuinfo=self.cpuinfo, sys_cpu=self.sys)

    def group(self, name):
        return (self.root / "decoders" / name).read_text().strip()


@pytest.fixture(autouse=True)
def not_proxmox(monkeypatch):
    monkeypatch.setattr(dc, "is_hypervisor_host", lambda: False)


def test_kj6mki_gets_its_measured_8_now_and_at_boot(tmp_path):
    b = Box(tmp_path)
    level, text = b.ensure()
    assert level == "ok" and "CPUs 0-9: 8 GB/s" in text
    assert (b.group("schemata"), b.group("cpus_list")) == ("MB:0=64", "0-9")
    assert "-m sigmond.decoder_cap 0-9\n" in b.unit.read_text()
    assert ["systemctl", "enable", "smd-decoder-cap.service"] in b.calls


def test_the_l3_split_and_radiods_cores_are_left_alone(tmp_path):
    b = Box(tmp_path)
    b.ensure(cpus=range(12))                        # even if handed radiod's cores
    assert "L3" not in b.group("schemata")
    assert b.group("cpus_list") == "0-9"
    assert "L3:0=ffff" in (b.root / "schemata").read_text()


def test_an_unlisted_amd_cpu_gets_2_per_core(tmp_path):
    b = Box(tmp_path, model="AMD Ryzen 9 Something")
    assert b.ensure()[0] == "ok"
    assert b.group("schemata") == "MB:0=80"          # 5 cores, 10 GB/s


def test_the_rule_is_host_applys_rule(tmp_path):
    b = Box(tmp_path)
    text = (REPO / "scripts/proxmox/host-apply.sh").read_text()
    fn = re.search(r"^decoder_cap_default\(\) \{\n.*?^\}\n", text, re.S | re.M).group(0)
    for cpus in ("0,1", "0,1,2,3,4,5,6,7", "0,1,2,3,4,5,6,7,8,9"):
        out = subprocess.run(["bash", "-c", fn + f"decoder_cap_default {cpus}"], text=True,
                             capture_output=True, env={"PATH": "/usr/bin:/bin", "CPUINFO": str(b.cpuinfo),
                                                       "SYS_CPU": str(b.sys)}).stdout
        assert float(out) == dc.default_gbps({int(c) for c in cpus.split(",")}, "", b.sys)


def test_two_l3_domains_are_capped_by_their_own_cores(tmp_path):
    b = Box(tmp_path, mb="MB:0=2048;1=2048")
    b.ensure()
    assert b.group("schemata") == "MB:0=64;1=64"


def test_the_operators_number_wins_and_none_takes_the_cap_off(tmp_path):
    b = Box(tmp_path)
    b.ensure(12)
    assert b.group("schemata") == "MB:0=96" and "decoder_cap 0-9 12" in b.unit.read_text()
    level, text = b.ensure("none")
    assert level == "info" and "turned off" in text and not b.unit.exists()


@pytest.mark.parametrize("kw, why", [
    ({"vendor": "GenuineIntel"}, "no AMD memory-bandwidth limit"),
    ({"flags": "cat_l3"}, "no AMD memory-bandwidth limit"),
    ({"virt": "kvm"}, "kvm guest"),
    ({"resctrl": False}, "kernel offers no resctrl"),
    ({"mb": "MB:0=100", "gran": "10"}, "percentage"),
])
def test_a_machine_that_cannot_says_why_and_is_not_touched(tmp_path, kw, why):
    b = Box(tmp_path, **kw)
    level, text = b.ensure()
    assert level == "info" and why in text
    assert not b.unit.exists() and not (b.root / "decoders").exists()


def test_a_proxmox_host_and_anothers_partition_are_left_alone(tmp_path, monkeypatch):
    b = Box(tmp_path)
    (b.root / "radiod").mkdir()
    assert "another tool" in b.ensure()[1]
    monkeypatch.setattr(dc, "is_hypervisor_host", lambda: True)
    assert "Proxmox" in b.ensure()[1]


def test_no_radiod_no_cap(tmp_path):
    assert "no radiod" in Box(tmp_path).ensure(radiod=())[1]


def test_both_apply_commands_set_it():
    smd = (REPO / "bin" / "smd").read_text()
    assert smd.count("_ensure_decoder_cap(topology") == 3      # the def, `smd apply`, cpu-affinity
