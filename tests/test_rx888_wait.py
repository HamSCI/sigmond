"""sigmond-rx888-wait: radiod waits for its RX888 before it starts (v3.98).

AC0G-B4, two boots on 2026-12-15 (14:50Z and 15:16Z): radiod@AC0G-B4 started
before the RX888 had enumerated, logged "rx888_usb_init() failed / device
setup returned -1" and exited 78.  sigmond-sdr-event logged an RX888-loss
episode for it, and systemd's restart 10 s later ran cleanly.  Every boot
logged a false loss.  The drop-in 20-sigmond-rx888-wait.conf runs this helper
as ExecStartPre; it waits a bounded time for the instance's own card and
never fails the unit.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from sigmond import rx888_wait as w

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "bin" / "sigmond-rx888-wait"
DROPIN = REPO / "systemd" / "radiod-rx888-wait.conf"

RX888_CONF = """\
[global]
hardware = rx888 # use built-in rx888 driver, configured in [rx888]
status = ac0g-b4-status.local

[rx888]
device = "rx888" # required so it won't be seen as a demod section
samprate = 64800000
{serial}

[WSPR]
freq = "14m0956"
"""


def _conf(tmp_path, instance="AC0G-B4", serial=""):
    d = tmp_path / "etc-radio"
    d.mkdir(exist_ok=True)
    p = d / f"radiod@{instance}.conf"
    p.write_text(RX888_CONF.format(serial=serial))
    return d


def _usb(tmp_path, name, vid="04b4", pid="00f1", serial=None):
    root = tmp_path / "sys-usb"
    dev = root / name
    dev.mkdir(parents=True, exist_ok=True)
    (dev / "idVendor").write_text(vid + "\n")
    (dev / "idProduct").write_text(pid + "\n")
    if serial is not None:
        (dev / "serial").write_text(serial + "\n")
    return root


class Clock:
    """A fake monotonic clock; sleep() advances it and can run a hook."""

    def __init__(self, on_sleep=None):
        self.t = 1000.0
        self.slept = []
        self.on_sleep = on_sleep

    def now(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s
        if self.on_sleep:
            self.on_sleep(self)


def _wait(tmp_path, conf_dir, clock, instance="AC0G-B4", timeout=30.0):
    said = []
    rc = w.wait_for_rx888(instance, conf_dir=conf_dir,
                          usb_root=tmp_path / "sys-usb", timeout=timeout,
                          now=clock.now, sleep=clock.sleep, say=said.append)
    return rc, said


# -- what the config asks for -------------------------------------------------

def test_an_rx888_config_with_no_serial_wants_any_rx888(tmp_path):
    want = w.wanted_rx888(_conf(tmp_path), "AC0G-B4")
    assert want == w.Want(serial=None)


def test_the_serial_reads_as_hex_the_way_rx888_c_reads_it(tmp_path):
    d = _conf(tmp_path, serial='serial = "0x8a3c7f1e00001234" # the B4 card')
    assert w.wanted_rx888(d, "AC0G-B4") == w.Want(serial=0x8A3C7F1E00001234)
    d2 = _conf(tmp_path, instance="x", serial="serial = 1D2E")
    assert w.wanted_rx888(d2, "x") == w.Want(serial=0x1D2E)


def test_serial_zero_means_any_card(tmp_path):
    d = _conf(tmp_path, serial="serial = 0")
    assert w.wanted_rx888(d, "AC0G-B4") == w.Want(serial=None)


def test_an_airspy_instance_wants_no_rx888(tmp_path):
    d = tmp_path / "etc-radio"
    d.mkdir()
    (d / "radiod@airspy.conf").write_text(
        "[global]\nhardware = airspy\n\n[airspy]\ndevice = airspy\nserial = 91d064dc27839fcf\n")
    assert w.wanted_rx888(d, "airspy") is None


def test_the_device_key_decides_not_the_section_name(tmp_path):
    d = tmp_path / "etc-radio"
    d.mkdir()
    (d / "radiod@a.conf").write_text("[global]\nhardware = front\n[front]\ndevice = rx888\n")
    (d / "radiod@b.conf").write_text("[global]\nhardware = rx888\n[rx888]\ndevice = sdrplay\n")
    assert w.wanted_rx888(d, "a") == w.Want(serial=None)
    assert w.wanted_rx888(d, "b") is None


def test_a_conf_d_directory_is_read_in_name_order(tmp_path):
    d = tmp_path / "etc-radio"
    cd = d / "radiod@kfs.conf.d"
    cd.mkdir(parents=True)
    (cd / "00-global.conf").write_text("[global]\nhardware = rx888\n")
    (cd / "01-rx888.conf").write_text("[RX888]\ndevice = \"rx888\"\nserial = abc\n")
    (cd / "02-wspr.conf-disabled").write_text("[rx888]\nserial = def\n")
    assert w.wanted_rx888(d, "kfs") == w.Want(serial=0xABC)


def test_no_config_or_no_hardware_wants_nothing(tmp_path):
    d = tmp_path / "etc-radio"
    d.mkdir()
    assert w.wanted_rx888(d, "missing") is None
    (d / "radiod@x.conf").write_text("[global]\nstatus = x.local\n")
    assert w.wanted_rx888(d, "x") is None


# -- what sysfs shows ----------------------------------------------------------

def test_a_running_card_matches_and_the_bootloader_does_not(tmp_path):
    root = _usb(tmp_path, "2-1", pid="00f3")
    assert not w.rx888_present(w.Want(serial=None), root)
    _usb(tmp_path, "2-2", pid="00f1", serial="8A3C7F1E00001234")
    assert w.rx888_present(w.Want(serial=None), root)


def test_the_serial_match(tmp_path):
    root = _usb(tmp_path, "2-1", serial="000000000000BEEF")
    assert w.rx888_present(w.Want(serial=0xBEEF), root)
    assert not w.rx888_present(w.Want(serial=0xCAFE), root)
    _usb(tmp_path, "3-1", serial="cafe")
    assert w.rx888_present(w.Want(serial=0xCAFE), root)


def test_other_usb_devices_never_match(tmp_path):
    root = _usb(tmp_path, "1-1", vid="1d50", pid="60a1", serial="beef")
    _usb(tmp_path, "usb1", vid="1d6b", pid="0002")
    assert not w.rx888_present(w.Want(serial=None), root)


# -- the wait ------------------------------------------------------------------

def test_returns_at_once_when_the_card_is_there(tmp_path):
    _usb(tmp_path, "2-1", serial="1234")
    clock = Clock()
    rc, said = _wait(tmp_path, _conf(tmp_path), clock)
    assert rc == 0
    assert clock.slept == []
    assert said == []


def test_waits_then_returns_when_the_card_appears(tmp_path):
    (tmp_path / "sys-usb").mkdir()

    def plug(c):
        if len(c.slept) == 6:   # 3 s in
            _usb(tmp_path, "2-1", serial="1234")
    clock = Clock(on_sleep=plug)
    rc, said = _wait(tmp_path, _conf(tmp_path), clock)
    assert rc == 0
    assert len(clock.slept) == 6
    assert len(said) == 1 and "appeared after 3 s" in said[0]


def test_times_out_and_returns_success_when_the_card_never_comes(tmp_path):
    (tmp_path / "sys-usb").mkdir()
    clock = Clock()
    rc, said = _wait(tmp_path, _conf(tmp_path), clock, timeout=30.0)
    assert rc == 0
    assert 30.0 <= sum(clock.slept) <= 31.0
    assert len(said) == 1
    assert "no RX888" in said[0] and "30 s" in said[0] and "starting radiod anyway" in said[0]


def test_a_card_with_another_serial_does_not_end_the_wait(tmp_path):
    _usb(tmp_path, "2-1", serial="1111")
    clock = Clock()
    rc, said = _wait(tmp_path, _conf(tmp_path, serial="serial = 2222"), clock, timeout=5)
    assert rc == 0 and sum(clock.slept) >= 5
    assert "serial 0000000000002222" in said[0]


def test_skips_an_instance_with_no_rx888(tmp_path):
    (tmp_path / "sys-usb").mkdir()
    d = tmp_path / "etc-radio"
    d.mkdir()
    (d / "radiod@airspy.conf").write_text("[global]\nhardware = airspy\n[airspy]\ndevice = airspy\n")
    clock = Clock()
    rc, said = _wait(tmp_path, d, clock, instance="airspy")
    assert rc == 0 and clock.slept == [] and said == []


def test_an_unreadable_sysfs_never_fails_the_unit(tmp_path):
    clock = Clock()
    rc, _ = _wait(tmp_path, _conf(tmp_path), clock, timeout=2)   # no sys-usb dir
    assert rc == 0


def test_the_default_timeout_is_30_s():
    assert w.DEFAULT_TIMEOUT_S == 30.0


# -- the program, as systemd runs it ------------------------------------------

def _cli(tmp_path, *args, **env):
    e = dict(os.environ)
    e.update(env)
    return subprocess.run([sys.executable, str(CLI), *args], capture_output=True,
                          text=True, env=e, timeout=30)


def test_the_program_skips_a_non_rx888_instance_and_exits_0(tmp_path):
    d = tmp_path / "etc-radio"
    d.mkdir()
    (d / "radiod@airspy.conf").write_text("[global]\nhardware = airspy\n[airspy]\ndevice = airspy\n")
    r = _cli(tmp_path, "airspy", SIGMOND_RX888_WAIT_CONF_DIR=str(d),
             SIGMOND_RX888_WAIT_USB_ROOT=str(tmp_path / "none"))
    assert r.returncode == 0 and r.stdout == ""


def test_the_program_times_out_with_one_line_and_exits_0(tmp_path):
    (tmp_path / "usb").mkdir()
    r = _cli(tmp_path, "AC0G-B4", "--timeout", "0.3",
             SIGMOND_RX888_WAIT_CONF_DIR=str(_conf(tmp_path)),
             SIGMOND_RX888_WAIT_USB_ROOT=str(tmp_path / "usb"))
    assert r.returncode == 0
    assert len(r.stdout.strip().splitlines()) == 1
    assert "starting radiod anyway" in r.stdout


def test_the_program_exits_0_even_on_bad_arguments(tmp_path):
    assert _cli(tmp_path).returncode == 0
    assert _cli(tmp_path, "x", "--timeout", "soon").returncode == 0


def test_the_program_is_executable():
    assert os.access(CLI, os.X_OK)


# -- the drop-in ---------------------------------------------------------------

def test_the_dropin_waits_before_radiod_and_never_fails_it():
    text = DROPIN.read_text()
    text.encode("ascii")
    body = [l.strip() for l in text.splitlines()
            if l.strip() and not l.lstrip().startswith("#")]
    assert body == ["[Service]",
                    "ExecStartPre=-+/usr/local/sbin/sigmond-rx888-wait %i"]


def test_the_dropin_has_no_unescaped_specifiers_or_dollars():
    import re
    for line in DROPIN.read_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        # Every % is a known specifier or an escaped %%; no bare $ at all.
        assert not re.search(r"%(?![i%])", line), line
        assert "$" not in line, line


def test_the_wait_fits_inside_systemds_start_timeout():
    # radiod's unit keeps systemd's default TimeoutStartSec (90 s); the wait
    # plus radiod's own fork must stay well inside it.
    assert w.DEFAULT_TIMEOUT_S + 10 < 90


@pytest.mark.skipif(subprocess.run(["which", "systemd-analyze"],
                                   capture_output=True).returncode != 0,
                    reason="no systemd-analyze")
def test_systemd_analyze_accepts_the_dropin(tmp_path):
    unit = tmp_path / "radiod@t.service"
    helper = tmp_path / "helper"
    helper.write_text("#!/bin/sh\n")
    helper.chmod(0o755)
    unit.write_text("[Unit]\nDescription=t\n[Service]\nType=simple\n"
                    "ExecStart=/bin/true\n"
                    + DROPIN.read_text().split("[Service]", 1)[1]
                    .replace("/usr/local/sbin/sigmond-rx888-wait", str(helper)))
    r = subprocess.run(["systemd-analyze", "verify", str(unit)],
                       capture_output=True, text=True)
    bad = [l for l in (r.stderr or "").splitlines()
           if "radiod@t" in l and "ExecStartPre" in l]
    assert not bad, r.stderr
