"""sdr-recover resets the RX-888's OWN port, found by the card's identity.

WB6CXC, 2026-12-13 19:30:57Z.  The card had dropped off the bus.  The helper
logged "port reset: switching hub 6-1 port 3 off", then "ALARM: the RX888
needs a hand replug ... a port reset did not clear it".  On 12-15 02:48Z the
same helper, with the card present, placed it correctly: "RX-888
0009072104C32A27 at 6-1.4 (5000 Mb/s) on hub 6-1 port 4", on a Lenovo
4X90X21427 dock (VIA VL817, 17ef:1039 SuperSpeed half, 17ef:103a USB2 half).
Port 3 was an empty neighbour.  It came from the "union with every
device-less port" that an absent card used to add to its learned path.  A
TS-1 sits on port 2 of that dock.

What a hand recovery then showed:
  * dropping VBUS on the VL817 needs BOTH halves off (USB2 5-1, SuperSpeed
    6-1), each addressed with uhubctl -e;
  * the card's SuperSpeed port had sysfs `disable` = 1 (cause unknown);
  * the power must stay off for at least 5 s.

The rules these tests hold:
  * an absent card's reset targets the port where THAT card (by serial) was
    last seen, both halves, each with -e;
  * a learned bus path is checked against the hub's identity (vid:pid), and
    a renumbered bus is followed only to a unique match;
  * a port the helper cannot tie to the card is never cycled: it alarms;
  * the timer never sweeps device-less ports for a card it never saw;
  * a set `disable` on the card's port is cleared, and said loudly;
  * the off lasts at least MIN_OFF_S.
"""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_sdr_recover import _load

sdr = _load()

SERIAL = "0009072104C32A27"
SS_ID, USB2_ID = "17ef:1039", "17ef:103a"


def _dev(root: Path, name: str, vid_pid: str, speed: str = "") -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    vid, pid = vid_pid.split(":")
    (d / "idVendor").write_text(vid + "\n")
    (d / "idProduct").write_text(pid + "\n")
    if speed:
        (d / "speed").write_text(speed + "\n")
    return d


def _port(root: Path, hub: str, port: str, peer: tuple | None = None,
          disable: str | None = None) -> Path:
    p = root / hub / f"{hub}:1.0" / f"{hub}-port{port}"
    p.mkdir(parents=True, exist_ok=True)
    if peer:
        target = root / peer[0] / f"{peer[0]}:1.0" / f"{peer[0]}-port{peer[1]}"
        target.mkdir(parents=True, exist_ok=True)
        if not (p / "peer").exists():
            os.symlink(target, p / "peer")
    if disable is not None:
        (p / "disable").write_text(disable + "\n")
    return p


def wb6cxc_dock(root: Path, ss: str = "6-1", usb2: str = "5-1") -> None:
    """The Lenovo dock: SuperSpeed half `ss`, USB2 half `usb2`, ports 1-4
    paired; a TS-1 on the USB2 half of port 2."""
    _dev(root, ss, SS_ID, "5000")
    _dev(root, usb2, USB2_ID, "480")
    for n in "1234":
        _port(root, ss, n, peer=(usb2, n))
        _port(root, usb2, n, peer=(ss, n))
    _dev(root, f"{usb2}.2", "1d50:6150")          # the TS-1


class CardPortHarness(unittest.TestCase):
    CFG = {"unit": "radiod@wb6cxc.service", "consumers": []}

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.sys = self.tmp / "sys"
        self.sys.mkdir()
        wb6cxc_dock(self.sys)
        self.log, self.events, self.cycles, self.cycle_kw = [], [], [], []
        self.present = True
        self.empty_ports = [("6-1", "3", True)]   # what bootstrap would sweep
        self.card = sdr.Located("6-1.4", "6-1", "4", SERIAL, "5000",
                                peer_hub="5-1", peer_port="4", product="00f1")
        self.t = 1_765_800_000.0
        self._saved = {}
        stand_ins = {
            "STATE_PATH": self.tmp / "sdr-recover.json",
            "SYSFS_USB": self.sys,
            "read_config": lambda: dict(self.CFG),
            "device_present": lambda: self.present,
            "bootstrap_locations": lambda: list(self.empty_ports),
            "cycle_port": self._cycle,
            "wait_for_device": lambda timeout_s=90: self.present,
            "installed_units": lambda: [],
            "restart_station": lambda unit, consumers, **kw: True,
            "_with_lifecycle_lock": contextlib.nullcontext,
            "_log": self.log.append,
            "note_event": lambda kind, detail: self.events.append((kind, detail)),
            "radiod_is_wedged": lambda unit, state, now, **k: "",
            "sample_nrestarts": lambda unit, state, now: 0,
            "locate_rx888": lambda *a, **k: self.card if self.present else None,
            "all_rx888": lambda *a, **k: [self.card] if self.present else [],
            "kernel_latch_errors": lambda since, prefixes=None: [],
            "hub_switchable": lambda loc: (True, [("6-1", "4", False)]),
            "port_halves": lambda loc, ctl, speed_of=None: {"ss": True, "usb2": None},
            "known_hub_note": lambda loc, root=None: None,
            "switch_pairing": lambda cfg, state, present: None,
            "live_targets": lambda targets: (list(targets), []),
            "try_whole_dock": lambda state, cfg, now, targets=(): None,
        }
        for name, value in stand_ins.items():
            self._saved[name] = getattr(sdr, name, None)
            setattr(sdr, name, value)

    def tearDown(self):
        for name, value in self._saved.items():
            setattr(sdr, name, value)

    def _cycle(self, targets, off, **kw):
        self.cycles.append(list(targets))
        self.cycle_kw.append(kw)
        self.present = True            # the card comes back
        return True

    def tick(self, *argv, dt=60):
        with mock.patch.object(sdr.time, "time", return_value=self.t), \
             mock.patch.object(sdr.time, "sleep", lambda s: None):
            rc = sdr.main(list(argv))
        self.t += dt
        return rc

    def learn_then_lose(self):
        self.tick()                    # present: the port is learned
        self.present = False
        self.tick()                    # absence opens the grace window
        self.tick()                    # past the grace window: recover

    def state(self):
        return json.loads((self.tmp / "sdr-recover.json").read_text())


class AbsentCardTargetsItsOwnPortTests(CardPortHarness):

    def test_absent_card_cycles_its_own_port_not_an_empty_neighbour(self):
        self.learn_then_lose()
        self.assertEqual(len(self.cycles), 1, self.log)
        hubs_ports = {(h, p) for h, p, _ in self.cycles[0]}
        self.assertNotIn(("6-1", "3"), hubs_ports,
                         "WB6CXC 12-13: an empty neighbour is not the card's port")
        self.assertIn(("6-1", "4"), hubs_ports)

    def test_both_companion_halves_are_switched_each_exact(self):
        self.learn_then_lose()
        self.assertEqual(sorted(self.cycles[0]),
                         [("5-1", "4", True), ("6-1", "4", True)])
        kw = self.cycle_kw[0]
        self.assertEqual(sorted(kw["required"]), sorted(self.cycles[0]))
        self.assertEqual(list(kw["alternates"]), [("6-1", "4", False)])

    def test_the_learned_port_is_recorded_by_serial_and_hub_identity(self):
        self.tick()
        cp = self.state()["card_port"]
        self.assertEqual(cp["serial"], SERIAL)
        self.assertEqual((cp["hub"], cp["port"], cp["hub_id"]), ("6-1", "4", SS_ID))
        self.assertEqual((cp["peer_hub"], cp["peer_port"], cp["peer_hub_id"]),
                         ("5-1", "4", USB2_ID))

    def test_a_renumbered_bus_is_followed_to_the_same_hubs(self):
        self.tick()
        # reboot: the buses renumber, the dock is now 8-1 / 7-1
        import shutil
        shutil.rmtree(self.sys)
        self.sys.mkdir()
        wb6cxc_dock(self.sys, ss="8-1", usb2="7-1")
        _dev(self.sys, "6-1", "2109:2817", "480")     # something else now at 6-1
        self.present = False
        self.tick()
        self.tick()
        self.assertEqual(len(self.cycles), 1, self.log)
        self.assertEqual(sorted(self.cycles[0]),
                         [("7-1", "4", True), ("8-1", "4", True)])

    def test_a_port_it_cannot_tie_to_the_card_is_not_cycled_and_alarms(self):
        self.tick()
        import shutil
        shutil.rmtree(self.sys)
        self.sys.mkdir()
        _dev(self.sys, "6-1", "2109:0817", "5000")    # a different hub at the path
        _dev(self.sys, "5-1", "2109:2817", "480")
        self.present = False
        self.tick()
        self.tick()
        self.assertEqual(self.cycles, [])
        self.assertIn("needs-replug", [k for k, _ in self.events])
        self.assertTrue(any("cannot tie" in m for m in self.log), self.log)

    def test_the_timer_never_sweeps_empty_ports_for_a_card_it_never_saw(self):
        self.present = False
        self.tick()
        self.tick()
        self.tick()
        self.assertEqual(self.cycles, [])

    def test_ensure_present_still_bootstraps_a_card_never_seen(self):
        """The installer's gate (AI6VN v3.40) keeps its bootstrap."""
        self.present = False
        self.tick("--ensure-present", "--wait-seconds", "5")
        self.assertEqual(self.cycles, [[("6-1", "3", True)]])

    def test_a_set_disable_flag_on_the_cards_port_is_cleared_loudly(self):
        self.tick()
        flag = _port(self.sys, "6-1", "4", disable="1") / "disable"
        self.present = False
        self.tick()
        self.tick()
        self.assertEqual(flag.read_text().strip(), "0")
        self.assertTrue(any("ANOMALY" in m and "disable" in m and "6-1-port4" in m
                            for m in self.log), self.log)
        self.assertEqual(len(self.cycles), 1)

    def test_a_clear_disable_flag_says_nothing(self):
        self.tick()
        _port(self.sys, "6-1", "4", disable="0")
        self.present = False
        self.tick()
        self.tick()
        self.assertFalse(any("ANOMALY" in m for m in self.log), self.log)


class CyclePortHoldsAndAddressesTests(unittest.TestCase):

    def _cycle(self, locations, off_seconds, fail=()):
        calls, sleeps = [], []

        class R:
            def __init__(self, rc, err=""):
                self.returncode, self.stdout, self.stderr = rc, "", err

        def fake_run(cmd, *a, **k):
            hub = cmd[cmd.index("-l") + 1]
            action = cmd[cmd.index("-a") + 1]
            exact = "-e" in cmd
            calls.append((hub, action, exact))
            return R(1, "error") if (hub, action, exact) in fail else R(0)

        saved = (sdr._run, sdr.time.sleep, sdr._log)
        sdr._run, sdr.time.sleep, sdr._log = fake_run, sleeps.append, (lambda m: None)
        try:
            ok = sdr.cycle_port(locations, off_seconds=off_seconds)
        finally:
            sdr._run, sdr.time.sleep, sdr._log = saved
        return ok, calls, sleeps

    def test_power_stays_off_at_least_five_seconds(self):
        _, _, sleeps = self._cycle([("6-1", "4", True)], off_seconds=1)
        self.assertGreaterEqual(sum(sleeps), 5)
        self.assertGreaterEqual(sdr.MIN_OFF_S, 5)

    def test_a_failed_exact_off_retries_the_plain_form(self):
        ok, calls, _ = self._cycle([("6-1", "4", True)], off_seconds=6,
                                   fail={("6-1", "off", True)})
        self.assertIn(("6-1", "off", False), calls)
        self.assertTrue(ok)
        self.assertIn(("6-1", "on", False), calls,
                      "switch back on the way it was switched off")


if __name__ == "__main__":
    unittest.main()


# --- second review of 2d8d826 ------------------------------------------------

class UpgradeAndPairingTests(CardPortHarness):

    def _learn_without_card_port(self, **extra):
        """A state file from before card_port: the learned location only."""
        self.tick()
        st = self.state()
        st.pop("card_port")
        st.update(extra)
        (self.tmp / "sdr-recover.json").write_text(json.dumps(st))

    def test_no_card_port_yet_uses_the_location_learned_for_this_serial(self):
        self._learn_without_card_port()
        self.present = False
        self.tick()
        self.tick()
        self.assertEqual(len(self.cycles), 1, self.log)
        self.assertIn(("6-1", "4"), {(h, p) for h, p, _ in self.cycles[0]})
        self.assertNotIn("needs-replug", [k for k, _ in self.events])

    def test_no_card_port_and_no_learned_serial_still_alarms(self):
        self._learn_without_card_port(serial=None)
        self.present = False
        self.tick()
        self.tick()
        self.assertEqual(self.cycles, [])
        self.assertIn("needs-replug", [k for k, _ in self.events])

    def test_unreadable_hub_identity_falls_back_to_the_learned_location(self):
        self.tick()
        st = self.state()
        st["card_port"]["hub_id"] = None
        (self.tmp / "sdr-recover.json").write_text(json.dumps(st))
        self.present = False
        self.tick()
        self.tick()
        self.assertEqual(len(self.cycles), 1, self.log)

    def test_a_renumbered_match_must_be_one_physical_hub(self):
        """Two docks of the same model: the halves found must be companions."""
        self.tick()
        import shutil
        shutil.rmtree(self.sys)
        self.sys.mkdir()
        # dock A's SuperSpeed half and dock B's USB2 half survive as the only
        # matches, so each half alone matches uniquely, but they do not pair
        _dev(self.sys, "8-1", SS_ID, "5000")
        _dev(self.sys, "7-1", USB2_ID, "480")
        _dev(self.sys, "9-1", USB2_ID, "480")
        _dev(self.sys, "10-1", SS_ID, "5000")
        for n in "1234":
            _port(self.sys, "8-1", n, peer=("9-1", n))
            _port(self.sys, "7-1", n, peer=("10-1", n))
        shutil.rmtree(self.sys / "10-1")   # dock B's SS half gone from sysfs
        shutil.rmtree(self.sys / "9-1")    # dock A's USB2 half gone too
        self.present = False
        self.tick()
        self.tick()
        self.assertEqual(self.cycles, [])
        self.assertTrue(any("cannot tie" in m for m in self.log), self.log)


def _cycle_with(results, locations, **kw):
    """cycle_port with uhubctl answering from ``results``:
    {(hub, action, exact, force): rc}; default 0."""
    calls, log = [], []

    class R:
        def __init__(self, rc):
            self.returncode, self.stdout = rc, ""
            self.stderr = "" if rc == 0 else "error"

    def fake_run(cmd, *a, **k):
        key = (cmd[cmd.index("-l") + 1], cmd[cmd.index("-a") + 1],
               "-e" in cmd, "-f" in cmd)
        calls.append(key)
        return R(results.get(key, 0))
    saved = (sdr._run, sdr.time.sleep, sdr._log)
    sdr._run, sdr.time.sleep, sdr._log = fake_run, (lambda s: None), log.append
    try:
        ok = sdr.cycle_port(locations, off_seconds=6, **kw)
    finally:
        sdr._run, sdr.time.sleep, sdr._log = saved
    return ok, calls, log


class HalfThatWillNotSwitchTests(unittest.TestCase):
    HALVES = [("6-1", "4", True), ("5-1", "4", True)]

    def test_a_half_that_no_form_switches_off_fails_the_reset(self):
        fail = {("6-1", "off", e, f): 1 for e in (True, False) for f in (True, False)}
        ok, _, log = _cycle_with(fail, self.HALVES, required=self.HALVES)
        self.assertFalse(ok)
        self.assertTrue(any("could not switch" in m and "6-1" in m for m in log), log)

    def test_a_learned_alternate_covers_a_half_the_exact_form_refuses(self):
        """The VL817 in a Lenovo dock: `-l 4-1` refused, the learned form works."""
        fail = {("6-1", "off", e, f): 1 for e in (True, False) for f in (True, False)}
        fail.pop(("6-1", "off", False, False))
        fail[("6-1", "off", False, False)] = 1
        alt = [("5-1", "4", False)]           # learned: the USB2 half, plain
        ok, calls, log = _cycle_with(fail, self.HALVES, required=self.HALVES,
                                     alternates=alt)
        self.assertIn(("5-1", "off", False, False), calls)
        self.assertTrue(ok, log)

    def test_a_plain_retry_on_the_same_hub_covers_the_half(self):
        fail = {("6-1", "off", True, False): 1}
        ok, _, log = _cycle_with(fail, self.HALVES, required=self.HALVES)
        # the plain retry of the same hub answers 0 by default: covered
        self.assertTrue(ok, log)


class DisableAfterOnTests(unittest.TestCase):

    def test_every_on_is_followed_by_a_disable_check_on_both_halves(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        wb6cxc_dock(root)
        ss = _port(root, "6-1", "4", disable="1") / "disable"
        u2 = _port(root, "5-1", "4", disable="0") / "disable"
        saved = sdr.SYSFS_USB
        sdr.SYSFS_USB = root
        try:
            ok, _, log = _cycle_with({}, [("6-1", "4", True), ("5-1", "4", True)])
        finally:
            sdr.SYSFS_USB = saved
        self.assertEqual(ss.read_text().strip(), "0")
        self.assertEqual(u2.read_text().strip(), "0")
        self.assertTrue(any("ANOMALY" in m and "off" in m and "on" in m
                            and "6-1-port4" in m for m in log), log)

    def test_the_anomaly_names_the_likely_source(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root, True)
        wb6cxc_dock(root)
        _port(root, "6-1", "4", disable="1")
        log = []
        saved = (sdr.SYSFS_USB, sdr._log)
        sdr.SYSFS_USB, sdr._log = root, log.append
        try:
            sdr.clear_port_disable([("6-1", "4", True)])
        finally:
            sdr.SYSFS_USB, sdr._log = saved
        self.assertTrue(any("uhubctl" in m and "without a completed on" in m
                            for m in log), log)
