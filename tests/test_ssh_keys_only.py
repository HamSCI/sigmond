"""sigmond-ssh-keys-only, judged by the real sshd's own reading of the files (sshd -T -C)."""
import importlib.machinery
import importlib.util
import pwd
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "sigmond-ssh-keys-only"
pytestmark = pytest.mark.skipif(not (Path("/usr/sbin/sshd").exists() and shutil.which("ssh-keygen")),
                                reason="needs OpenSSH's sshd and ssh-keygen")


class Machine:
    def __init__(self, tmp, monkeypatch, *, root_login="yes", proxmox=False, extra=""):
        self.root = tmp
        self.calls, self.log, self.fail = [], "", ()
        self.bridge = "    inet 10.99.0.1/30 scope global vmbr1\n" if proxmox else ""
        for d in ("etc/ssh/sshd_config.d", "etc/systemd/system", "home/op/.ssh"):
            (tmp / d).mkdir(parents=True)
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", tmp / "hk"], check=True)
        (tmp / "etc/ssh/sshd_config").write_text(
            f"HostKey {tmp}/hk\nInclude {tmp}/etc/ssh/sshd_config.d/*.conf\n"
            f"PermitRootLogin {root_login}\nUsePAM yes\n{extra}")
        self.write("10-sigmond-operator.conf", "PasswordAuthentication yes\n")
        loader = importlib.machinery.SourceFileLoader("keys_only", str(SCRIPT))
        self.m = importlib.util.module_from_spec(importlib.util.spec_from_loader("keys_only", loader))
        loader.exec_module(self.m)
        self.m.ROOT = tmp
        self.m.DROPIN = tmp / "etc/ssh/sshd_config.d/05-hamsci-keys-only.conf"
        self.m.CONFIG = tmp / "etc/ssh/sshd_config"
        self.m.UNITS = tmp / "etc/systemd/system"
        self.timer = self.m.UNITS / f"{self.m.UNDO}.timer"
        people = [pwd.struct_passwd(("root", "x", 0, 0, "", "/root", "/bin/bash")),
                  pwd.struct_passwd(("op", "x", 1000, 1000, "", "/home/op", "/bin/bash")),
                  pwd.struct_passwd(("daemon", "x", 1, 1, "", "/", "/usr/sbin/nologin"))]
        monkeypatch.setattr(self.m.pwd, "getpwall", lambda: people)
        real = self.m.run

        def run(*cmd):
            self.calls.append(cmd)
            if cmd[0] == "/usr/sbin/sshd":
                return real(*cmd)
            if self.fail and cmd[:len(self.fail)] == self.fail:
                return subprocess.CompletedProcess(cmd, 1, "", "no")
            out = {"journalctl": self.log, "ip": self.bridge}.get(cmd[0], "")
            return subprocess.CompletedProcess(cmd, 0, out, "")
        monkeypatch.setattr(self.m, "run", run)

    def write(self, name, text):
        (self.root / "etc/ssh/sshd_config.d" / name).write_text(text)

    def key(self):
        (self.root / "home/op/.ssh/authorized_keys").write_text("# mine\nssh-ed25519 AAAA op\n")

    def takes(self, user="op", addr="192.0.2.1", laddr="192.0.2.2"):
        return self.m.takes_password(self.m.effective(user, addr, laddr))


@pytest.fixture
def machine(tmp_path, monkeypatch):
    return lambda **kw: Machine(tmp_path, monkeypatch, **kw)


def test_looking_changes_nothing(machine, capsys):
    m = machine()
    m.key()
    before = sorted(p.name for p in m.root.rglob("*"))
    assert m.m.main([]) == 0
    assert sorted(p.name for p in m.root.rglob("*")) == before
    assert not any(c[0] == "systemctl" for c in m.calls)
    out = capsys.readouterr().out
    assert "op: takes a password over ssh, 1 usable key(s)" in out and "daemon" not in out


def test_apply_then_confirm(machine):
    m = machine()
    m.key()
    assert m.takes() and m.m.main(["--apply"]) == 0
    assert not m.takes() and not m.takes("root")
    assert m.m.effective("root", "192.0.2.1")["permitrootlogin"] in ("without-password",
                                                                     "prohibit-password")
    assert "OnActiveSec=10min" in m.timer.read_text()
    armed = m.calls.index(("systemctl", "restart", m.timer.name))
    assert armed < m.calls.index(("systemctl", "reload", "ssh"))
    assert m.m.main(["--confirm"]) == 1 and m.timer.exists()       # nobody has logged in by key yet
    m.log = "Accepted publickey for op from 192.0.2.9 port 5 ssh2: ED25519 SHA256:x\n"
    assert m.m.main(["--confirm"]) == 0
    assert not m.timer.exists() and not m.takes()


def test_undo_restores_the_old_settings(machine):
    m = machine()
    m.key()
    before = m.m.effective("root", "192.0.2.1")
    m.m.main(["--apply"])
    assert m.m.main(["--undo"]) == 0
    assert m.m.effective("root", "192.0.2.1") == before
    assert not m.m.DROPIN.exists() and not m.timer.exists()


def test_the_undo_timer_removes_the_real_file(machine):
    m = machine()
    m.key()
    m.m.main(["--apply"])
    text = (m.m.UNITS / f"{m.m.UNDO}.service").read_text()
    assert f"ExecStart=/bin/rm -f {m.m.DROPIN}\n" in text and "reload ssh" in text


def test_a_proxmox_host_keeps_the_way_in_from_its_vm_alone(machine):
    m = machine(proxmox=True)
    m.key()
    assert m.m.main(["--apply"]) == 0
    bridge = m.m.effective("root", "10.99.0.2", "10.99.0.1")
    assert (bridge["passwordauthentication"], bridge["permitrootlogin"]) == ("yes", "yes")
    assert not m.takes("root") and not m.takes("root", "10.99.0.2", "192.168.1.5")


def test_the_exception_does_not_leak_into_later_settings(machine):
    m = machine(proxmox=True, extra="X11Forwarding yes\nMaxAuthTries 3\n")
    m.key()
    m.m.main(["--apply"])
    s = m.m.effective("op", "192.0.2.1")
    assert (s["x11forwarding"], s["maxauthtries"]) == ("yes", "3")


def test_a_machine_that_bars_root_still_does(machine):
    m = machine(root_login="no")
    m.key()
    m.m.main(["--apply"])
    assert m.m.effective("root", "192.0.2.1")["permitrootlogin"] == "no"


def test_refuses_when_no_key_could_log_in(machine, capsys):
    m = machine(root_login="no")
    (m.root / "root/.ssh").mkdir(parents=True)
    (m.root / "root/.ssh/authorized_keys").write_text("ssh-ed25519 AAAA r\n")   # root can't log in
    assert m.m.main(["--apply"]) == 1
    assert m.takes() and not m.m.DROPIN.exists() and not m.timer.exists()
    assert "no account here has a key" in capsys.readouterr().err


def test_someone_who_uses_a_password_stops_it_until_told(machine, capsys):
    m = machine()
    m.key()
    m.log = ("Accepted password for op from 192.168.1.50 port 4 ssh2\n"
             "Accepted password for root from 10.99.0.2 port 4 ssh2\n")
    assert m.m.main(["--apply"]) == 1 and m.takes()
    out = capsys.readouterr().out
    assert "op from 192.168.1.50: 1 password" in out and "10.99.0.2:" not in out
    assert m.m.main(["--apply", "--accept-password-users"]) == 0 and not m.takes()


def test_an_overriding_match_block_is_found_and_everything_put_back(machine, capsys):
    m = machine(extra="Match User op\n    PasswordAuthentication yes\n")
    m.key()
    assert m.m.main(["--apply"]) == 1
    assert not m.m.DROPIN.exists() and not m.timer.exists()
    err = capsys.readouterr().err
    assert "still lets op log in by password" in err and "Put back" in err


@pytest.mark.parametrize("fail", [("systemctl", "restart"), ("systemctl", "enable")])
def test_no_undo_timer_means_no_change(machine, fail):
    m = machine()
    m.key()
    m.fail = fail
    assert m.m.main(["--apply"]) == 1 and m.takes() and not m.m.DROPIN.exists()


def test_unreadable_log_stops_it(machine):
    m = machine()
    m.key()
    m.fail = ("journalctl",)
    assert m.m.main(["--apply"]) == 1 and m.takes()


def test_already_closed_does_nothing(machine, capsys):
    m = machine(root_login="no")
    m.write("10-sigmond-operator.conf", "PasswordAuthentication no\nKbdInteractiveAuthentication no\n")
    assert m.m.main(["--apply"]) == 0 and not m.m.DROPIN.exists()
    assert "Nothing to do" in capsys.readouterr().out
