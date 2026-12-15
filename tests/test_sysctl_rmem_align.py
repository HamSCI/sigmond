"""`smd align --apply` and `smd apply` repair a stale socket-buffer ceiling.

⛔ The trap: older hf-timestd installs wrote /etc/sysctl.d/99-timestd.conf
(rmem_max 16 MiB).  It sorts after sigmond's 99-sigmond-multicast.conf
(64 MiB), and sysctl.d applies files in name order with the last value
winning, so every socket on the station was capped at 16 MiB.  hf-timestd
f6872a80 renamed its file 60-timestd.conf, but only in install.sh, and updates
never rerun install.sh: seven stations still read 16 MiB (W0WWV 4.6M
UdpRcvbufErrors, 2026-12-15).  align and apply now make the installer's move
themselves, and doctor names the file that wins.
"""
import types
from pathlib import Path
from unittest import mock

from sigmond import sysctl_rmem

MIB = 1024 * 1024

# What hf-timestd's scripts/install.sh writes (before f6872a80 as 99-, since
# as 60-timestd.conf): the heredoc, byte for byte.
INSTALLER_TEXT = ("# HF-TimeStd: Increase UDP receive buffers to prevent packet loss\n"
                  "net.core.rmem_max = 16777216\n"
                  "net.core.rmem_default = 8388608\n")


class _Host:
    """A tmp sysctl.d tree and a fake /proc/sys/net/core/rmem_max.  The fake
    `sysctl --system` sets the proc value to the last rmem_max in name order,
    as the real one does."""

    def __init__(self, tmp: Path, live: int):
        self.d = tmp / "etc-sysctl.d"
        self.d.mkdir()
        self.conf = tmp / "sysctl.conf"
        self.proc = tmp / "rmem_max"
        self.proc.write_text(f"{live}\n")
        self.calls = []

    def write(self, name, text):
        (self.d / name).write_text(text)

    def run(self, cmd, **kw):
        self.calls.append(list(cmd))
        if list(cmd) == ["sysctl", "--system"]:
            value = None
            for p in sorted(self.d.iterdir(), key=lambda p: p.name):
                value = sysctl_rmem.parse(p.read_text()).get("net.core.rmem_max", value)
            if value is not None:
                self.proc.write_text(f"{value}\n")
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")

    def repair(self, apply=True):
        return sysctl_rmem.repair(apply=apply, sysctl_d=self.d, dirs=(self.d,),
                                  sysctl_conf=self.conf, proc_path=self.proc,
                                  run=self.run)


def _stale(tmp_path):
    """A station installed before f6872a80: both files, 16 MiB live."""
    h = _Host(tmp_path, 16 * MIB)
    h.write(sysctl_rmem.SIGMOND_CONF_NAME, sysctl_rmem.SIGMOND_CONF_TEXT)
    h.write("99-timestd.conf", INSTALLER_TEXT)
    return h


def test_apply_moves_99_timestd_to_60(tmp_path):
    h = _stale(tmp_path)
    r = h.repair()
    assert not (h.d / "99-timestd.conf").exists()
    assert (h.d / "60-timestd.conf").exists()
    assert r.changed
    assert (r.before, r.after) == (16 * MIB, 64 * MIB)
    line = r.line()
    assert "99-timestd.conf" in line and "60-timestd.conf" in line
    assert "16777216" in line and "67108864" in line


def test_apply_runs_sysctl_system(tmp_path):
    h = _stale(tmp_path)
    h.repair()
    assert ["sysctl", "--system"] in h.calls
    assert not any(c[:1] == ["systemctl"] for c in h.calls)   # restarts nothing


def test_dry_run_reports_and_changes_nothing(tmp_path):
    h = _stale(tmp_path)
    r = h.repair(apply=False)
    assert (h.d / "99-timestd.conf").read_text() == INSTALLER_TEXT
    assert not (h.d / "60-timestd.conf").exists()
    assert h.calls == []
    assert not r.changed
    assert r.pending
    assert any("99-timestd.conf" in a and "60-timestd.conf" in a for a in r.actions)
    assert "would" in r.line()


def test_noop_when_60_exists_and_99_absent(tmp_path):
    h = _Host(tmp_path, 64 * MIB)
    h.write(sysctl_rmem.SIGMOND_CONF_NAME, sysctl_rmem.SIGMOND_CONF_TEXT)
    h.write("60-timestd.conf", "# operator edit\n")
    r = h.repair()
    assert (h.d / "60-timestd.conf").read_text() == "# operator edit\n"
    assert h.calls == [] and r.actions == [] and r.warnings == []
    assert not r.changed and not r.pending


def test_the_moved_file_keeps_the_installers_content(tmp_path):
    h = _stale(tmp_path)
    h.repair()
    assert (h.d / "60-timestd.conf").read_text() == INSTALLER_TEXT


def test_both_names_present_keeps_60_and_drops_99_as_the_installer_does(tmp_path):
    h = _stale(tmp_path)
    h.write("60-timestd.conf", "# operator edit\n")
    h.repair()
    assert not (h.d / "99-timestd.conf").exists()
    assert (h.d / "60-timestd.conf").read_text() == "# operator edit\n"


def test_writes_sigmonds_file_when_absent_or_stale(tmp_path):
    h = _Host(tmp_path, 16 * MIB)
    h.write("99-timestd.conf", INSTALLER_TEXT)
    r = h.repair()
    assert (h.d / sysctl_rmem.SIGMOND_CONF_NAME).read_text() == sysctl_rmem.SIGMOND_CONF_TEXT
    assert r.after == 64 * MIB
    h.write(sysctl_rmem.SIGMOND_CONF_NAME, "net.core.rmem_max = 1\n")
    h.repair()
    assert (h.d / sysctl_rmem.SIGMOND_CONF_NAME).read_text() == sysctl_rmem.SIGMOND_CONF_TEXT


def test_an_unknown_overriding_file_draws_a_warning_not_a_rewrite(tmp_path):
    h = _Host(tmp_path, 16 * MIB)
    h.write(sysctl_rmem.SIGMOND_CONF_NAME, sysctl_rmem.SIGMOND_CONF_TEXT)
    h.write("99-zz-local.conf", "net.core.rmem_max=16777216\n")
    r = h.repair()
    assert (h.d / "99-zz-local.conf").read_text() == "net.core.rmem_max=16777216\n"
    assert any("99-zz-local.conf" in w for w in r.warnings)
    # A file that sorts before sigmond's lowers nothing and draws nothing.
    (tmp_path / "x").mkdir()
    h2 = _Host(tmp_path / "x", 64 * MIB)
    h2.write(sysctl_rmem.SIGMOND_CONF_NAME, sysctl_rmem.SIGMOND_CONF_TEXT)
    h2.write("50-local.conf", "net.core.rmem_max = 4096\n")
    assert h2.repair().warnings == []


def test_sysctl_conf_counts_as_sorting_last(tmp_path):
    h = _Host(tmp_path, 16 * MIB)
    h.write(sysctl_rmem.SIGMOND_CONF_NAME, sysctl_rmem.SIGMOND_CONF_TEXT)
    h.conf.write_text("net.core.rmem_max = 16777216\n")
    assert any(str(h.conf) in w for w in h.repair(apply=False).warnings)


def test_parse_reads_sysctl_d_syntax():
    got = sysctl_rmem.parse("# c\n; c\n-net/core/rmem_max=5\n net.core.rmem_default = 7 \n")
    assert got == {"net.core.rmem_max": "5", "net.core.rmem_default": "7"}


# -- doctor ----------------------------------------------------------------------

def _smd():
    from tests.test_align_cli import smd
    return smd


def _patch_host(h):
    return mock.patch.multiple(sysctl_rmem, SYSCTL_D=h.d, SYSCTL_DIRS=(h.d,),
                               SYSCTL_CONF=h.conf, RMEM_PROC=h.proc)


def test_doctor_flags_a_low_effective_rmem_max_and_names_the_winner(tmp_path):
    smd = _smd()
    h = _stale(tmp_path)
    with _patch_host(h):
        found = smd._rmem_findings()
    assert [f.kind for f in found] == ["rmem-low"]
    assert "99-timestd.conf" in found[0].detail
    assert "16777216" in found[0].detail
    assert "smd align --apply" in found[0].detail


def test_doctor_is_quiet_at_sigmonds_value(tmp_path):
    smd = _smd()
    h = _Host(tmp_path, 64 * MIB)
    h.write(sysctl_rmem.SIGMOND_CONF_NAME, sysctl_rmem.SIGMOND_CONF_TEXT)
    with _patch_host(h):
        assert smd._rmem_findings() == []


def test_doctor_runs_the_rmem_family():
    smd = _smd()
    import inspect
    assert "_rmem_findings()" in inspect.getsource(smd.collect_findings)


# -- wiring ----------------------------------------------------------------------

def test_apply_and_align_call_the_repair():
    smd = _smd()
    import inspect
    assert "_align_sysctl_rmem(" in inspect.getsource(smd.cmd_apply)
    assert "_align_sysctl_rmem(" in inspect.getsource(smd._align_apply)
    assert "_align_sysctl_rmem(" in inspect.getsource(smd.cmd_align)


def test_align_step_reports_installed_with_one_line(tmp_path):
    smd = _smd()
    h = _stale(tmp_path)
    with _patch_host(h):
        steps = smd._align_sysctl_rmem(True, run=h.run)
    assert [s.outcome for s in steps] == ["installed"]
    assert "60-timestd.conf" in steps[0].detail and "67108864" in steps[0].detail


def test_align_dry_run_says_what_it_would_do(tmp_path, capsys):
    smd = _smd()
    h = _stale(tmp_path)
    with _patch_host(h):
        due = smd._align_sysctl_rmem(False, run=h.run)
    assert due
    assert "would" in capsys.readouterr().out
    assert (h.d / "99-timestd.conf").exists() and h.calls == []


# -- rmem_default: ka9q-radio's 98-sockbuf.conf ----------------------------------
#
# ka9q-radio's `make install` (aux/Makefile) writes 98-sockbuf.conf with
# rmem_max and rmem_default at 5 MiB.  While 99-timestd.conf won, rmem_default
# read 8 MiB.  Once it moved to 60-, 98-sockbuf.conf won rmem_default: 5 MiB on
# AC0G-B4 (Rob, bus 20261215T1747Z).  sigmond's own file now sets it too.

KA9Q_SOCKBUF = ("# helpful for high speed SDR streams\n"
                "net.core.rmem_max = 5242880\n"
                "net.core.rmem_default = 5242880\n\n"
                "net.core.wmem_max = 5242880\n"
                "net.core.wmem_default = 5242880\n")


def test_sigmonds_file_sets_rmem_default_to_what_99_timestd_gave():
    got = sysctl_rmem.parse(sysctl_rmem.SIGMOND_CONF_TEXT)
    assert got["net.core.rmem_default"] == "8388608"
    assert got["net.core.rmem_max"] == "67108864"


def test_migration_on_a_station_with_98_sockbuf_keeps_rmem_default_at_8_mib(tmp_path):
    h = _Host(tmp_path, 16 * MIB)
    # A station before v3.98: sigmond's older file set rmem_max alone.
    h.write(sysctl_rmem.SIGMOND_CONF_NAME,
            "# Managed by sigmond (smd apply).\nnet.core.rmem_max = 67108864\n")
    h.write("98-sockbuf.conf", KA9Q_SOCKBUF)
    h.write("99-timestd.conf", INSTALLER_TEXT)
    r = h.repair()
    files = sysctl_rmem.ordered_files((h.d,), h.conf)
    effective = {}
    for p in files:
        effective.update(sysctl_rmem.parse(p.read_text()))
    assert effective["net.core.rmem_default"] == "8388608"
    assert effective["net.core.rmem_max"] == "67108864"
    assert any("write" in a or "wrote" in a for a in r.actions)
    assert r.warnings == []       # 98 sorts before sigmond's file: no override


def test_a_later_file_lowering_rmem_default_draws_a_warning(tmp_path):
    h = _Host(tmp_path, 64 * MIB)
    h.write(sysctl_rmem.SIGMOND_CONF_NAME, sysctl_rmem.SIGMOND_CONF_TEXT)
    h.write("99-zz-sockbuf.conf", "net.core.rmem_default = 5242880\n")
    r = h.repair(apply=False)
    assert any("99-zz-sockbuf.conf" in w and "rmem_default" in w for w in r.warnings)
    assert (h.d / "99-zz-sockbuf.conf").read_text() == "net.core.rmem_default = 5242880\n"


def test_doctor_flags_a_low_effective_rmem_default_and_names_the_winner(tmp_path):
    smd = _smd()
    h = _Host(tmp_path, 64 * MIB)
    h.write(sysctl_rmem.SIGMOND_CONF_NAME,
            "# older sigmond file\nnet.core.rmem_max = 67108864\n")
    h.write("98-sockbuf.conf", KA9Q_SOCKBUF)
    dflt = tmp_path / "rmem_default"
    dflt.write_text("5242880\n")
    with _patch_host(h), mock.patch.object(sysctl_rmem, "RMEM_DEFAULT_PROC", dflt):
        found = smd._rmem_findings()
    assert [f.kind for f in found] == ["rmem-default-low"]
    assert "98-sockbuf.conf" in found[0].detail and "5242880" in found[0].detail
    dflt.write_text("8388608\n")
    with _patch_host(h), mock.patch.object(sysctl_rmem, "RMEM_DEFAULT_PROC", dflt):
        assert smd._rmem_findings() == []
