"""sdr-recover: the "whole dock" rung, after the per-port reset fails.

WX3G (DASI, Lenovo dock 17ef:1039 USB3 half + 17ef:103a USB2 half), 2026-12-08
and 12-09: the RX888 came up stuck on the USB2 half after a reboot.  The
never-seen path ran correctly and cut ports 1-3 on BOTH halves for ~2 min, but
spared port 4 (the Pololu I2C adapter for the magnetometer), and the card stayed
gone.  Cutting ports 1-4 on both halves brought it back as 00f1 at 5 Gbps in
~25 s, both times: this dock keeps VBUS on its ports while ANY user port is on.
KC4AAA-1/-2 (South Pole) show the same symptom on the same dock.

Michael approved (bus 20261210T021051Z): a last rung after the per-port reset
fails and before the hand-replug alarm.  All user ports on both halves of the
card's hub pair off, 15 s, on (SS half first); then the usual return
classification and radiod-then-consumers restart, plus a restart of whatever
the cut dropped.  Gated: opt-in `[radiod] recover_whole_hub = true`, or
automatic only when every device it drops is on the allow-list (the Pololu
1ffb:2503); never a GPSDO unless declared.  Never on a present card; once per
episode, then at most hourly.  Never a sysfs port disable.
"""
from __future__ import annotations

import os
from pathlib import Path

from tests.test_sdr_recover import PortResetHarness, sdr


def _dock(root: Path, devices: dict, billboard: bool = True) -> None:
    """A Lenovo-dock-shaped sysfs: 8-1 (USB3, 4 ports, 5000) peered with 6-1
    (USB2, 5 ports, 480); port 5 of 6-1 is the internal Billboard."""
    for hub, n, speed in (("8-1", 4, "5000"), ("6-1", 5, "480")):
        d = root / hub
        (d / f"{hub}:1.0").mkdir(parents=True, exist_ok=True)
        (d / "maxchild").write_text(f"{n}\n")
        (d / "speed").write_text(speed + "\n")
        (d / "idVendor").write_text("17ef\n")
        (d / "idProduct").write_text(("1039" if hub == "8-1" else "103a") + "\n")
        for p in range(1, n + 1):
            (d / f"{hub}:1.0" / f"{hub}-port{p}").mkdir(exist_ok=True)
    for p in range(1, 5):
        os.symlink(f"../../../6-1/6-1:1.0/6-1-port{p}",
                   root / "8-1" / "8-1:1.0" / f"8-1-port{p}" / "peer")
        os.symlink(f"../../../8-1/8-1:1.0/8-1-port{p}",
                   root / "6-1" / "6-1:1.0" / f"6-1-port{p}" / "peer")
    if billboard:
        devices = dict(devices, **{"6-1.5": ("17ef", "103b", "11")})
    for name, spec in devices.items():
        vid, pid = spec[0], spec[1]
        d = root / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "idVendor").write_text(vid + "\n")
        (d / "idProduct").write_text(pid + "\n")
        (d / "bDeviceClass").write_text((spec[2] if len(spec) > 2 else "00") + "\n")


POLOLU = {"6-1.4": ("1ffb", "2503")}
GPSDO = {"6-1.3": ("1dd2", "2443")}


# ── the plan: which ports, which devices drop, allowed or not ───────────────

def test_plan_covers_every_user_port_on_both_halves(tmp_path):
    _dock(tmp_path, POLOLU)
    plan = sdr.dock_cut_plan("8-1", {}, root=tmp_path)
    assert plan.allowed, plan.reason
    assert sorted(plan.locations) == sorted(
        [("8-1", str(p), True) for p in range(1, 5)]
        + [("6-1", str(p), False) for p in range(1, 5)])
    assert plan.dropped == [("6-1.4", "1ffb:2503")]


def test_plan_starts_from_either_half(tmp_path):
    _dock(tmp_path, POLOLU)
    a = sdr.dock_cut_plan("8-1", {}, root=tmp_path)
    b = sdr.dock_cut_plan("6-1", {}, root=tmp_path)
    assert sorted(a.locations) == sorted(b.locations)


def test_the_billboard_port_is_never_cut(tmp_path):
    _dock(tmp_path, POLOLU)
    plan = sdr.dock_cut_plan("8-1", {}, root=tmp_path)
    assert ("6-1", "5", False) not in plan.locations


def test_a_gpsdo_on_the_dock_refuses_without_opt_in(tmp_path):
    _dock(tmp_path, dict(POLOLU, **GPSDO))
    plan = sdr.dock_cut_plan("8-1", {}, root=tmp_path)
    assert not plan.allowed
    assert "1dd2:2443" in plan.reason


def test_the_opt_in_allows_a_gpsdo(tmp_path):
    _dock(tmp_path, dict(POLOLU, **GPSDO))
    plan = sdr.dock_cut_plan("8-1", {"recover_whole_hub": True}, root=tmp_path)
    assert plan.allowed
    assert ("6-1.3", "1dd2:2443") in plan.dropped


def test_a_hub_without_a_twin_is_not_a_dock(tmp_path):
    d = tmp_path / "3-1"
    (d / "3-1:1.0" / "3-1-port1").mkdir(parents=True)
    (d / "maxchild").write_text("4\n")
    plan = sdr.dock_cut_plan("3-1", {"recover_whole_hub": True}, root=tmp_path)
    assert not plan.allowed


def test_dropped_devices_map_to_their_services():
    units = ["mag-recorder@WX3G.service", "gpsdo-monitor.service",
             "timestd-core-recorder.service", "radiod@WX3G.service"]
    assert sdr.units_for_dropped([("6-1.4", "1ffb:2503")], units) == [
        "mag-recorder@WX3G.service"]
    got = sdr.units_for_dropped([("6-1.3", "1dd2:2443")], units)
    assert "gpsdo-monitor.service" in got and "timestd-core-recorder.service" in got
    assert "radiod@WX3G.service" not in got


def test_the_cut_switches_ss_first_on_and_never_touches_sysfs(monkeypatch):
    calls = []
    monkeypatch.setattr(sdr, "_uhubctl_set",
                        lambda h, p, e, a: calls.append((h, p, a)) or True)
    monkeypatch.setattr(sdr, "hub_speed",
                        lambda h, root=None: "5000" if h == "8-1" else "480")
    monkeypatch.setattr(sdr.time, "sleep", lambda s: None)
    locs = [("6-1", "1", False), ("8-1", "1", True)]
    assert sdr.dock_cut(locs, off_seconds=15)
    offs = [c for c in calls if c[2] == "off"]
    ons = [c for c in calls if c[2] == "on"]
    assert len(offs) == 2 and len(ons) == 2
    assert ons[0][0] == "8-1", "the SuperSpeed half must come back first"


# ── the rung in the watchdog loop ───────────────────────────────────────────

class _Plan:
    def __init__(self, allowed=True, reason="", dropped=(("6-1.4", "1ffb:2503"),)):
        self.allowed, self.reason = allowed, reason
        self.locations = [("8-1", "1", True), ("6-1", "1", False)]
        self.dropped = list(dropped)


class WholeDockLoopTests(PortResetHarness):
    def setUp(self):
        super().setUp()
        self.present, self.wedged = False, False    # the card never came up
        self.returns = False                        # the per-port reset fails
        self.dock_cuts, self.restarted = [], []
        self.dock_brings_back = True
        self.plan = _Plan()
        sdr.wait_for_device = lambda timeout_s=90: self.present
        for name, value in {
            "dock_cut_plan": lambda hub, cfg, **k: self.plan,
            "dock_cut": self._dock_cut,
            "installed_units": lambda: ["mag-recorder@ac0g.service"],
            "_restart_units": lambda units: self.restarted.extend(units),
        }.items():
            self._saved.setdefault(name, getattr(sdr, name, None))
            setattr(sdr, name, value)

    def _dock_cut(self, locations, off_seconds=15):
        self.dock_cuts.append(list(locations))
        if self.dock_brings_back:
            self.present = True
        return True

    def _absent_long_enough(self):
        self.tick(dt=sdr.ABSENT_GRACE_S + 1)       # starts the grace window

    def test_a_failed_port_reset_falls_through_to_the_dock_cut(self):
        self._absent_long_enough()
        self.tick()
        self.assertEqual(len(self.cycles), 1, "the per-port reset still runs first")
        self.assertEqual(len(self.dock_cuts), 1)
        self.assertNotIn("needs-replug", self.kinds())
        self.assertIn("dock-cut", self.kinds())
        self.assertIn("mag-recorder@ac0g.service", self.restarted)
        self.assertTrue(any("whole dock" in m for m in self.log), self.log)

    def test_a_refused_plan_raises_the_replug_alarm_as_before(self):
        self.plan = _Plan(allowed=False, reason="a GPSDO (1dd2:2443) is on the dock")
        self._absent_long_enough()
        self.tick()
        self.assertEqual(self.dock_cuts, [])
        self.assertIn("needs-replug", self.kinds())

    def test_a_dock_cut_that_fails_alarms_then_retries_only_hourly(self):
        self.dock_brings_back = False
        self._absent_long_enough()
        self.tick()
        self.assertEqual(len(self.dock_cuts), 1)
        self.assertEqual(self.kinds().count("needs-replug"), 1)
        for _ in range(20):                         # 10 min of 30 s ticks
            self.tick()
        self.assertEqual(len(self.dock_cuts), 1, "at most one cut per hour")
        self.t += sdr.DOCK_CUT_BACKOFF_S
        self.tick()
        self.assertEqual(len(self.dock_cuts), 2, "the hourly retry")
        self.assertEqual(self.kinds().count("needs-replug"), 1, "one alarm per episode")

    def test_a_present_card_never_gets_a_dock_cut(self):
        self.present, self.wedged, self.returns = True, True, False
        for _ in range(3):
            self.t += sdr.WEDGE_RESET_COOLDOWN_S
            self.tick()
        self.assertEqual(self.dock_cuts, [])
