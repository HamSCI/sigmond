"""sigmond-host-vhost-cpu.sh against a made-up host tree.

/proc, /sys, /etc and /run are files under tmp_path; systemctl and taskset are
stubs that keep their state there, so "a second run finds nothing to do" tests
what the first run really wrote.  The layout is the 5560U's: VM on 0-9, host
on 10-11.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts/proxmox/sigmond-host-vhost-cpu.sh"

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="a Proxmox host script; GNU tools")

SYSTEMCTL = r'''#!/bin/bash
echo "systemctl $*" >> "$T/calls"
case "$1" in
show) case "$3" in
      ExecStart) cat "$T/fence" ;;
      AllowedCPUs) cat "$T/slice-${@: -1}" 2>/dev/null ;;
      esac ;;
set-property) echo "${4#AllowedCPUs=}" > "$T/slice-$3" ;;
is-enabled) [ -e "$T/etc/systemd/system/sigmond-host-vhost-cpu.timer" ] ;;
esac
'''
# taskset -pc LIST TID: rewrite the fake status; a "fixed" thread refuses.
TASKSET = r'''#!/bin/bash
echo "taskset $*" >> "$T/calls"
for f in "$T/proc/$3/status" "$T"/proc/*/task/"$3"/status; do
    [ -e "$f" ] || continue
    [ -e "$(dirname "$f")/fixed" ] && exit 1
    sed -i "s/^Cpus_allowed_list:.*/Cpus_allowed_list:\t$2/" "$f"
done
'''


class Host:
    def __init__(self, tmp, herd="10-11", affinity="0-9", isolated="0-9"):
        self.t = tmp
        for d in ("bin", "etc/pve/qemu-server", "run/qemu-server", "proc/irq",
                  "sys/devices/system/cpu", "sys/devices/virtual/workqueue"):
            (tmp / d).mkdir(parents=True)
        for name, text in (("systemctl", SYSTEMCTL), ("taskset", TASKSET)):
            (tmp / "bin" / name).write_text(text)
            (tmp / "bin" / name).chmod(0o755)
        (tmp / "calls").write_text("")
        (tmp / "fence").write_text(
            "{ path=/usr/local/sbin/radiod-vm-fence.sh ; argv[]=/usr/local/sbin/radiod-vm-fence.sh "
            f"101 {herd} 30 ; ignore_errors=no ; start_time=[n/a] ; pid=0 }}\n")
        (tmp / "sys/devices/system/cpu/isolated").write_text(isolated + "\n")
        (tmp / "sys/devices/virtual/workqueue/cpumask").write_text("c00\n")
        (tmp / "proc/irq/default_smp_affinity").write_text("c00\n")
        self.irq(67, "10-11")
        self.irq(43, "3")
        self.vm(101, 500, affinity)
        self.thread("500/task/500", "kvm", 1, "10-11")
        self.thread("500/task/501", "CPU 0/KVM", 1, "0")
        self.thread("500/task/502", "vhost-500", 1, "10-11")
        self.thread("500/task/503", "iou-wrk-500", 1, "10-11")
        self.thread("2", "kthreadd", 0, "0-11")
        self.thread("20", "ksoftirqd/11", 2, "11")
        self.thread("21", "oom_reaper", 2, "10-11")
        self.thread("22", "rcu_tasks_kthread", 2, "0-11")
        self.thread("23", "kswapd0", 2, "0-11", fixed=True)
        self.thread("24", "ksoftirqd/3", 2, "3")
        self.thread("900", "sshd", 1, "0-11")

    def irq(self, n, cpus):
        (self.t / f"proc/irq/{n}").mkdir()
        (self.t / f"proc/irq/{n}/smp_affinity_list").write_text(cpus + "\n")

    def vm(self, vmid, pid, affinity):
        line = f"affinity: {affinity}\n" if affinity else ""
        # a snapshot's affinity must not be read as the live one
        (self.t / f"etc/pve/qemu-server/{vmid}.conf").write_text(
            f"cores: 5\n{line}[before]\naffinity: 0-3\n")
        (self.t / f"run/qemu-server/{vmid}.pid").write_text(f"{pid}\n")

    def thread(self, path, name, ppid, cpus, fixed=False):
        d = self.t / "proc" / path
        d.mkdir(parents=True, exist_ok=True)
        (d / "status").write_text(
            f"Name:\t{name}\nUmask:\t0000\nPPid:\t{ppid}\nCpus_allowed:\tfff\nCpus_allowed_list:\t{cpus}\n")
        if fixed:
            (d / "fixed").touch()

    def cpus(self, path):
        text = (self.t / "proc" / path / "status").read_text()
        return text.rsplit("\t", 1)[1].strip()

    def run(self, mode, ok=True):
        (self.t / "calls").write_text("")
        p = subprocess.run(["bash", str(SCRIPT), mode], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "T": str(self.t), "SIGMOND_TEST_ROOT": str(self.t),
                                "PATH": f"{self.t}/bin:{os.environ['PATH']}"})
        assert (p.returncode == 0) is ok, p.stdout + p.stderr
        return p.stdout + p.stderr

    def calls(self):
        return (self.t / "calls").read_text()

    def read(self, path):
        return (self.t / path).read_text().strip()


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_apply_gives_the_last_cpu_to_vhost_alone(host):
    host.run("apply")
    assert host.cpus("500/task/502") == "11"
    for other in ("500/task/500", "500/task/503", "21", "22"):
        assert host.cpus(other) == "10", other
    assert host.read("proc/irq/67/smp_affinity_list") == "10"
    assert host.read("proc/irq/default_smp_affinity") == "400"
    assert host.read("sys/devices/virtual/workqueue/cpumask") == "400"
    for s in ("system.slice", "user.slice", "init.scope"):
        assert host.read(f"slice-{s}") == "10"


def test_apply_leaves_vcpus_per_cpu_threads_and_programs_alone(host):
    host.run("apply")
    assert host.cpus("500/task/501") == "0"
    assert host.cpus("20") == "11"
    assert host.cpus("24") == "3"
    assert host.cpus("900") == "0-11"
    assert host.read("proc/irq/43/smp_affinity_list") == "3"
    assert "qemu.slice" not in host.calls()


def test_a_second_apply_moves_nothing_and_says_nothing(host):
    assert "vhost:1" in host.run("apply")
    assert host.run("apply") == ""
    assert "set-property" not in host.calls()


def test_a_restarted_vms_new_threads_are_moved(host):
    host.run("apply")
    host.thread("500/task/510", "vhost-500", 1, "10-11")
    assert host.run("apply").strip() == "moved: vhost:1"
    assert host.cpus("500/task/510") == "11"


def test_vhost_as_a_kernel_thread_before_6_4(host):
    host.thread("30", "vhost-500", 2, "10-11")
    host.run("apply")
    assert host.cpus("30") == "11"


def test_placement_stays_inside_the_fence_target(tmp_path):
    # Anything outside it radiod-vm-fence would move back every 30 s.
    host = Host(tmp_path, herd="12-15", affinity="0-11", isolated="0-11")
    for t in ("500/task/500", "500/task/502", "500/task/503"):
        host.thread(t, "vhost-500" if t.endswith("502") else "kvm", 1, "12-15")
    host.irq(70, "12-15")
    host.run("apply")
    assert host.cpus("500/task/502") == "15"
    assert host.cpus("500/task/503") == "12,13,14"
    assert host.read("proc/irq/70/smp_affinity_list") == "12,13,14"
    assert host.read("proc/irq/default_smp_affinity") == "7000"


def test_status_changes_nothing(host):
    out = host.run("status")
    assert "not installed" in out and "vhost:1" in out
    assert "taskset" not in host.calls() and "set-property" not in host.calls()
    assert host.read("proc/irq/67/smp_affinity_list") == "10-11"


@pytest.mark.parametrize("kw, why", [
    (dict(herd="11-11"), "needs two"),
    (dict(herd="0-2,6-8", affinity="0-11", isolated="3-5,9-11"), "runs on the host's CPUs"),
    (dict(herd="8-9"), "isolated for the VM"),
    (dict(affinity=""), "no CPU affinity"),
])
def test_refuses_a_host_it_cannot_split(tmp_path, kw, why):
    host = Host(tmp_path, **kw)
    assert why in host.run("install", ok=False)
    assert "taskset" not in host.calls() and "enable" not in host.calls()
    assert not (tmp_path / "etc/systemd/system").exists()


def test_refuses_without_the_fence(host):
    (host.t / "fence").write_text("")
    assert "host setup first" in host.run("install", ok=False)


def test_a_stopped_vm_without_affinity_does_not_matter(host):
    (host.t / "etc/pve/qemu-server/900.conf").write_text("cores: 2\n")
    host.run("apply")


def test_install_then_remove(host):
    host.run("install")
    units = host.t / "etc/systemd/system"
    installed = host.t / "usr/local/sbin/sigmond-host-vhost-cpu.sh"
    assert installed.read_bytes() == SCRIPT.read_bytes()
    assert "sigmond-host-vhost-cpu.sh apply" in (units / "sigmond-host-vhost-cpu.service").read_text()
    assert "enable --now sigmond-host-vhost-cpu.timer" in host.calls()
    assert "out of place: kthreads:1 " in host.run("status")    # kswapd0, which refuses

    host.run("remove")
    assert not installed.exists() and not list(units.glob("sigmond-host-vhost-cpu*"))
    assert "disable --now sigmond-host-vhost-cpu.timer" in host.calls()
    assert host.read("slice-system.slice") == ""
    assert host.read("sys/devices/virtual/workqueue/cpumask") == "c00"
    assert host.cpus("500/task/502") == "10,11" and host.cpus("500/task/503") == "10,11"
    assert host.cpus("500/task/501") == "0"
    assert "restart sigmond-host-irq-affinity.service" in host.calls()


def test_remove_stops_the_timer_even_where_the_layout_is_refused(host):
    host.run("install")
    (host.t / "fence").write_text("")
    host.run("remove", ok=False)
    assert "disable --now sigmond-host-vhost-cpu.timer" in host.calls()
    assert not list((host.t / "etc/systemd/system").glob("sigmond-host-vhost-cpu*"))
