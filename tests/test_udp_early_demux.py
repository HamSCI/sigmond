"""`smd align --apply` and `smd apply` turn UDP early demux off.

⛔ The trap: several recorders share port 5004, each joined to its own
multicast group, with SO_REUSEPORT set (ka9q-python).  With
net.ipv4.udp_early_demux on and at most 10 sockets on the port, kernel 6.12.122
hands whole streams to the wrong recorder, and no counter moves.  KFS-MAIN made
no FT8 or WSPR spots for 82 minutes (2026-12-26).
"""
import types
from unittest import mock

import pytest

from sigmond import sysctl_rmem

KEY = "net.ipv4.udp_early_demux"


class _Host:
    """A tmp sysctl.d tree and fake live values.  `sysctl --system` applies
    the files in name order, the last value winning, as the real one does."""

    def __init__(self, tmp, demux):
        self.d = tmp / "sysctl.d"
        self.d.mkdir()
        self.conf = tmp / "sysctl.conf"
        self.rmem = tmp / "rmem_max"
        self.rmem.write_text(f"{sysctl_rmem.CEILING}\n")
        self.demux = tmp / "udp_early_demux"
        if demux is not None:
            self.demux.write_text(f"{demux}\n")
        self.calls = []

    def ours(self, text=sysctl_rmem.SIGMOND_CONF_TEXT):
        (self.d / sysctl_rmem.SIGMOND_CONF_NAME).write_text(text)
        return self

    def run(self, cmd, **kw):
        self.calls.append(list(cmd))
        assert list(cmd) == ["sysctl", "--system"]
        for p in sysctl_rmem.ordered_files((self.d,), self.conf):
            v = sysctl_rmem.parse(p.read_text()).get(KEY)
            if v is not None:
                self.demux.write_text(f"{v}\n")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def patched(self):
        return mock.patch.multiple(
            sysctl_rmem, SYSCTL_D=self.d, SYSCTL_DIRS=(self.d,), SYSCTL_CONF=self.conf,
            RMEM_PROC=self.rmem, DEMUX_PROC=self.demux)

    def repair(self, apply=True):
        with self.patched():
            return sysctl_rmem.repair(apply=apply, run=self.run)


def _smd():
    from tests.test_align_cli import smd
    return smd


def test_sigmonds_file_turns_early_demux_off():
    assert sysctl_rmem.parse(sysctl_rmem.SIGMOND_CONF_TEXT)[KEY] == "0"


def test_a_station_with_the_older_file_gets_the_setting_live(tmp_path):
    h = _Host(tmp_path, 1).ours("net.core.rmem_max = 67108864\n")
    r = h.repair()
    assert r.changed and not r.errors
    assert h.demux.read_text() == "0\n"
    assert "udp_early_demux 1 -> 0" in r.line()
    h.calls.clear()
    again = h.repair()
    assert not again.changed and h.calls == []


def test_a_current_file_that_is_not_loaded_is_reloaded(tmp_path):
    h = _Host(tmp_path, 1).ours()
    assert h.repair().changed
    assert h.calls == [["sysctl", "--system"]] and h.demux.read_text() == "0\n"


def test_dry_run_reports_and_changes_nothing(tmp_path):
    h = _Host(tmp_path, 1).ours()
    r = h.repair(apply=False)
    assert r.pending and "udp_early_demux now 1" in r.line()
    assert h.calls == [] and h.demux.read_text() == "1\n"


def test_a_later_file_turning_it_on_is_warned_about_and_left(tmp_path):
    h = _Host(tmp_path, 1).ours()
    later = h.d / "99-zz-site.conf"
    later.write_text(f"{KEY} = 1\n")
    r = h.repair()
    assert any("99-zz-site.conf" in w and KEY in w for w in r.warnings)
    assert h.calls == [] and later.read_text() == f"{KEY} = 1\n"   # no reload every run


def test_a_later_demux_file_does_not_stop_the_rmem_repair(tmp_path):
    h = _Host(tmp_path, 0).ours()
    (h.d / "99-zz-site.conf").write_text(f"{KEY} = 1\n")
    h.rmem.write_text("212992\n")
    assert h.repair().changed and h.calls


def test_kfs_own_earlier_file_is_no_conflict(tmp_path):
    h = _Host(tmp_path, 0).ours()
    (h.d / "90-udp-early-demux.conf").write_text(f"{KEY} = 0\n")
    r = h.repair()
    assert r.warnings == [] and not r.changed


def test_a_kernel_without_the_setting_is_left_alone(tmp_path):
    h = _Host(tmp_path, None).ours()
    r = h.repair()
    assert not r.changed and h.calls == []
    with h.patched():
        assert _smd()._rmem_findings() == []


@pytest.mark.parametrize("later, fix", [(False, "smd align --apply"), (True, "99-zz-site.conf")])
def test_doctor_reports_early_demux_left_on(tmp_path, later, fix):
    h = _Host(tmp_path, 1).ours()
    if later:
        (h.d / "99-zz-site.conf").write_text(f"{KEY} = 1\n")
    with h.patched():
        found = _smd()._rmem_findings()
    assert [f.kind for f in found] == ["udp-early-demux"]
    assert fix in found[0].detail
    h.demux.write_text("0\n")
    with h.patched():
        assert _smd()._rmem_findings() == []
