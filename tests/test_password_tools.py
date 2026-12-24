"""The station password's two host commands, written by the wizard and carried
by pm-align: sigmond-password-recorded (the type-back) and
sigmond-password-reset (spec:
docs/superpowers/specs/2026-12-24-station-password-recorded-and-reset-design.md).
Every outside effect comes through an argument the test fills."""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROXMOX = REPO / "scripts" / "proxmox"
WIZARD_TEXT = (PROXMOX / "sigmond-wizard.sh").read_text()
FIRSTBOOT = REPO.parent / "sigmond-appliance" / "firstboot-v3.sh"
_pa_spec = importlib.util.spec_from_file_location("pm_align_for_pw", PROXMOX / "pm-align.py")
pm_align = importlib.util.module_from_spec(_pa_spec)
sys.modules[_pa_spec.name] = pm_align
_pa_spec.loader.exec_module(pm_align)
DOCS = pm_align.extract_heredocs(WIZARD_TEXT)
RECORDED = "/usr/local/sbin/sigmond-password-recorded"
RESET = "/usr/local/sbin/sigmond-password-reset"


@pytest.mark.skipif(not FIRSTBOOT.exists(), reason="no sigmond-appliance checkout beside this one")
def test_the_two_copies_of_password_recorded_match():
    fb = pm_align.extract_heredocs(FIRSTBOOT.read_text())
    assert RECORDED in DOCS, "the wizard writes no sigmond-password-recorded"
    assert DOCS[RECORDED] == fb[RECORDED], "firstboot's and the wizard's copies differ"


# -- sigmond-password-reset ----------------------------------------------------

import base64
import io
import json
import subprocess

PW = "abcd-efgh-jkmn-pqrs-tuvw"
HASH = "$y$j9T$saltsaltsalt$hashhashhashhashhashhashhashhashhashhashhas"


@pytest.fixture(scope="module")
def rs(tmp_path_factory):
    assert RESET in DOCS, "the wizard writes no sigmond-password-reset"
    p = tmp_path_factory.mktemp("rs") / "pw_reset.py"
    p.write_text(DOCS[RESET])
    spec = importlib.util.spec_from_file_location("sigmond_password_reset", p)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class Host:
    """Plays chpasswd, getent, qm and systemctl; records the order and every argv."""
    def __init__(self, chpasswd_rc=0, vm_rc=0, dead=False):
        self.chpasswd_rc, self.vm_rc, self.dead = chpasswd_rc, vm_rc, dead
        self.calls, self.order, self.chpasswd_input = [], [], None

    def __call__(self, argv, input=None, **kw):
        self.calls.append(list(argv))
        name = argv[0]
        if name == "chpasswd":
            self.order.append("host")
            self.chpasswd_input = input
            return subprocess.CompletedProcess(argv, self.chpasswd_rc, "", "")
        if name == "getent":
            return subprocess.CompletedProcess(argv, 0, f"root:{HASH}:20000:0:99999:7:::\n", "")
        if name == "qm" and argv[1] == "list":
            return subprocess.CompletedProcess(argv, 0, "      VMID NAME\n       100 sig running\n", "")
        if name == "qm":
            self.order.append("vm")
            if self.dead:
                return subprocess.CompletedProcess(argv, 255, "", "QEMU guest agent is not running\n")
            return subprocess.CompletedProcess(argv, 0, json.dumps({"exitcode": self.vm_rc, "out-data": ""}), "")
        if name == "systemctl":
            self.order.append("repaint")
            return subprocess.CompletedProcess(argv, 0, "", "")
        raise AssertionError(argv)

    def vm_command(self):
        argv = next(c for c in self.calls if c[:3] == ["qm", "guest", "exec"])
        return base64.b64decode(argv[-1]).decode()


def reset(rs, tmp_path, argv=(), stdin="", host=None, euid=0):
    host = host or Host()
    pw_file = tmp_path / "station-password"
    out = io.StringIO()
    rc = rs.main(list(argv), stdin=io.StringIO(stdin), out=out, run=host, euid=lambda: euid,
                 env={"SIGMOND_VMID": "100"}, pw_file=str(pw_file))
    return rc, out.getvalue(), host, pw_file


def test_check_password_rules(rs):
    assert rs.check_password("a" * 14) is None
    assert rs.check_password(PW) is None
    for bad in ("a" * 13, "a" * 129, "abcdefghijklm:n", "abcdefg hijklmn", "abcdefghijklm\u00e9"):
        assert rs.check_password(bad), bad


def test_make_password_shape(rs):
    import re
    p = rs.make_password()
    assert re.fullmatch(r"[a-hj-km-np-z2-9]{4}(-[a-hj-km-np-z2-9]{4}){4}", p)


def test_reset_sets_host_then_file_then_vm_then_repaints(rs, tmp_path):
    rc, out, host, f = reset(rs, tmp_path)
    assert rc == 0, out
    assert host.order == ["host", "vm", "repaint"]
    pw = f.read_text().strip()
    assert host.chpasswd_input == f"root:{pw}\n"
    assert oct(f.stat().st_mode & 0o777) == "0o600"
    cmd = host.vm_command()
    assert "usermod -p" in cmd and all(u in cmd for u in ("sigmond", "hamsci", "root"))
    assert base64.b64encode(HASH.encode()).decode() in cmd


def test_reset_reads_stdin_and_strips_crlf(rs, tmp_path):
    rc, _, host, f = reset(rs, tmp_path, ["--stdin"], stdin=PW + "\r\n")
    assert rc == 0 and host.chpasswd_input == f"root:{PW}\n" and f.read_text() == PW + "\n"


def test_reset_refuses_a_weak_stdin_password(rs, tmp_path):
    rc, out, host, f = reset(rs, tmp_path, ["--stdin"], stdin="short\n")
    assert rc == 2 and host.calls == [] and not f.exists()


def test_reset_prints_no_password(rs, tmp_path):
    rc, out, host, f = reset(rs, tmp_path, ["--stdin"], stdin=PW + "\n")
    assert PW not in out and "console" in out


def test_a_failed_chpasswd_changes_nothing_else(rs, tmp_path):
    rc, out, host, f = reset(rs, tmp_path, host=Host(chpasswd_rc=1))
    assert rc == 1 and host.order == ["host"] and not f.exists()


def test_a_dead_agent_leaves_exit_6_and_the_file_written(rs, tmp_path):
    rc, out, host, f = reset(rs, tmp_path, host=Host(dead=True))
    assert rc == 6 and f.exists() and "--sync-vm" in out
    assert host.order[-1] == "repaint"


def test_a_vm_that_refuses_is_exit_6(rs, tmp_path):
    rc, out, _, _ = reset(rs, tmp_path, host=Host(vm_rc=1))
    assert rc == 6


def test_sync_vm_copies_the_hash_only(rs, tmp_path):
    rc, out, host, f = reset(rs, tmp_path, ["--sync-vm"])
    assert rc == 0 and host.order == ["vm"] and not f.exists() and host.chpasswd_input is None


def test_every_request_is_ascii(rs, tmp_path):
    _, _, host, _ = reset(rs, tmp_path)
    for argv in host.calls:
        assert all(a.isascii() for a in argv), argv


def test_non_root_refused(rs, tmp_path):
    rc, out, host, _ = reset(rs, tmp_path, euid=1000)
    assert rc == 2 and host.calls == []


def test_usage_errors_exit_2(rs, tmp_path):
    for argv in (["--bogus"], ["--stdin", "--sync-vm"], ["x"]):
        assert reset(rs, tmp_path, argv)[0] == 2
