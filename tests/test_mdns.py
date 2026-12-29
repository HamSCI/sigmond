"""Tests for sigmond-mdns — the guard that keeps radiod's .local names
resolvable.  Ported from wsprdaemon's wd-mdns.sh after N8GA's two stations
sat silent for days (2026-09-06) behind an avahi stuck in REGISTERING."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _load():
    p = str(REPO / "bin" / "sigmond-mdns")
    loader = importlib.machinery.SourceFileLoader("mdns_under_test", p)
    spec = importlib.util.spec_from_file_location("mdns_under_test", p, loader=loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    loader.exec_module(mod)
    return mod


m = _load()


class TestParsing(unittest.TestCase):
    def test_avahi_state_from_busctl(self):
        self.assertEqual(m.parse_avahi_state("i 2\n"), 2)
        self.assertEqual(m.parse_avahi_state("i 1"), 1)
        self.assertIsNone(m.parse_avahi_state(""))

    def test_status_names_from_coordination_toml(self):
        text = '[host]\ncall = "AI6VN"\n[radiod."AI6VN-status.local"]\nx = 1\n' \
               '[radiod."remote-status.local"]\n[radiod."notlocal"]\n'
        self.assertEqual(m.status_names_from_toml(text),
                         ["AI6VN-status.local", "remote-status.local"])

    def test_status_names_from_radiod_conf_ignores_commented_examples(self):
        """wsprdaemon 6d0101f: an unanchored match on a commented example
        line corrupted K6FOD's FT8 stream name."""
        text = "[global]\n# status = example-status.local\nstatus = AI6VN-status.local\n" \
               "  status   =  \"quoted-status.local\"\n"
        self.assertEqual(m.status_names_from_radiod_conf(text),
                         ["AI6VN-status.local", "quoted-status.local"])


class TestDecision(unittest.TestCase):
    def test_healthy(self):
        d = m.decide(True, 2, [], True, True, None)
        self.assertTrue(d.healthy); self.assertFalse(d.repair)

    def test_avahi_stuck_registering_repairs(self):
        d = m.decide(True, 1, ["a-status.local"], True, True, None)
        self.assertFalse(d.healthy); self.assertTrue(d.repair)
        self.assertIn("REGISTERING", d.reason)

    def test_records_lost_after_avahi_restart_repairs(self):
        """avahi says RUNNING, radiod runs, but its names are gone."""
        d = m.decide(True, 2, ["a-status.local"], True, True, None)
        self.assertTrue(d.repair); self.assertIn("lost", d.reason)

    def test_no_radiod_means_nothing_to_repair(self):
        d = m.decide(True, 2, ["a-status.local"], False, True, None)
        self.assertTrue(d.healthy); self.assertFalse(d.repair)

    def test_report_mode_never_repairs(self):
        d = m.decide(True, 1, ["a-status.local"], True, False, None)
        self.assertFalse(d.repair); self.assertFalse(d.healthy)

    def test_cooldown_holds_a_second_repair(self):
        d = m.decide(True, 1, ["a-status.local"], True, True, 120)
        self.assertFalse(d.repair)
        d = m.decide(True, 1, ["a-status.local"], True, True, 1000)
        self.assertTrue(d.repair)

    def test_avahi_down(self):
        d = m.decide(False, None, ["a-status.local"], True, True, None)
        self.assertTrue(d.repair); self.assertIn("not running", d.reason)


class TestExpectedNames(unittest.TestCase):
    """AI6VN-PM 2026-10-31: a second RX888 registered to a stopped instance
    (`omni`, later `se`) made every tick expect `omni-status.local` to resolve
    while only radiod@AI6VN ran, so the watchdog restarted the running radiod
    every 20 minutes.  Only names a *running* radiod publishes may count."""

    CONFS = {"AI6VN": "[global]\nstatus = AI6VN-status.local\n",
             "se": "[global]\nstatus = se-status.local\n"}

    def test_unit_instance(self):
        self.assertEqual(m.unit_instance("radiod@AI6VN.service"), "AI6VN")
        self.assertEqual(m.unit_instance("ka9q-radio@se.service"), "se")

    def test_only_names_of_active_units_are_expected(self):
        names = m.expected_names(["radiod@AI6VN.service"], self.CONFS.get)
        self.assertEqual(names, ["AI6VN-status.local"])

    def test_two_active_units_expect_both_names(self):
        names = m.expected_names(["radiod@AI6VN.service", "radiod@se.service"], self.CONFS.get)
        self.assertEqual(names, ["AI6VN-status.local", "se-status.local"])

    def test_unreadable_conf_falls_back_to_id_status_local(self):
        names = m.expected_names(["radiod@omni.service"], lambda _inst: None)
        self.assertEqual(names, ["omni-status.local"])

    def test_no_active_units_expects_nothing(self):
        self.assertEqual(m.expected_names([], self.CONFS.get), [])


class _Fixture:
    """Stub every system-touching call main() and repair() make, so a test
    reads what sigmond-mdns decided to do, not what it did to the host."""

    def __init__(self, misses, avahi_state=2, units=("radiod@KPH2.service",)):
        self.misses = list(misses)          # each unresolved() call pops one answer
        self.sleeps = []
        self.repairs = []
        self.restarted = []
        self.saved = {}
        self._patches = {
            "declared_names": lambda: ["KPH2-status.local"],
            "active_radiod_units": lambda: list(units),
            "_conf_text": lambda inst: f"[global]\nstatus = {inst}-status.local\n",
            "avahi_active": lambda: True,
            "avahi_state": lambda: avahi_state,
            "unresolved": self._unresolved,
            "load_state": lambda: {},
            "save_state": lambda st: self.saved.update(st),
            "_sleep": self.sleeps.append,
            "_run": lambda cmd, timeout=60: m.subprocess.CompletedProcess(cmd, 0, "", ""),
            "_sdr_recover": lambda: self,
        }
        self._old = {}

    def _unresolved(self, names):
        return self.misses.pop(0) if self.misses else []

    # the sigmond-sdr-recover surface repair() uses
    def read_config(self):
        return {"consumers": ["psk-recorder@*"]}

    def installed_units(self):
        return []

    def expand_consumers_checked(self, patterns, installed):
        return [], []

    def restart_station(self, unit, consumers):
        self.restarted.append(unit)
        return True

    def __enter__(self):
        for k, v in self._patches.items():
            self._old[k] = getattr(m, k)
            setattr(m, k, v)
        return self

    def __exit__(self, *exc):
        for k, v in self._old.items():
            setattr(m, k, v)


class TestConfirmBeforeRestart(unittest.TestCase):
    """KPH2, 2026-12-25 07:44Z: one getent miss restarted a healthy radiod,
    and the repair was called failed 28 s later while the names resolved."""

    def test_a_miss_that_resolves_on_the_recheck_restarts_nothing(self):
        with _Fixture(misses=[["KPH2-status.local"], []]) as f:
            rc = m.main([])
        self.assertEqual(rc, 0)
        self.assertEqual(f.restarted, [])
        self.assertIn(m.CONFIRM_WAIT_S, f.sleeps)
        self.assertGreaterEqual(m.CONFIRM_WAIT_S, 60)

    def test_a_miss_seen_again_after_the_wait_restarts_radiod(self):
        miss = ["KPH2-status.local"]
        with _Fixture(misses=[miss, miss, miss]) as f:
            m.main([])
        self.assertEqual(f.restarted, ["radiod@KPH2.service"])
        self.assertIn(m.CONFIRM_WAIT_S, f.sleeps)

    def test_avahi_stuck_repairs_without_the_confirm_wait(self):
        miss = ["KPH2-status.local"]
        with _Fixture(misses=[miss, miss], avahi_state=1) as f:
            m.main([])
        self.assertNotIn(m.CONFIRM_WAIT_S, f.sleeps)


class TestRepairSteps(unittest.TestCase):
    def test_avahi_restart_alone_that_brings_names_back_leaves_radiod_running(self):
        with _Fixture(misses=[[]]) as f:
            ok = m.repair(["radiod@KPH2.service"], False, ["KPH2-status.local"])
        self.assertTrue(ok)
        self.assertEqual(f.restarted, [])

    def test_names_still_missing_after_the_avahi_restart_restart_radiod(self):
        with _Fixture(misses=[["KPH2-status.local"]]) as f:
            m.repair(["radiod@KPH2.service"], False, ["KPH2-status.local"])
        self.assertEqual(f.restarted, ["radiod@KPH2.service"])

    def test_waits_for_the_republish_before_calling_it_failed(self):
        miss = ["KPH2-status.local"]
        with _Fixture(misses=[miss, miss, miss, []]) as f:
            still = m.wait_resolved(["KPH2-status.local"])
        self.assertEqual(still, [])
        self.assertLessEqual(sum(f.sleeps), m.REPUBLISH_WAIT_S)

    def test_gives_up_only_after_the_whole_republish_wait(self):
        with _Fixture(misses=[["KPH2-status.local"]] * 100) as f:
            still = m.wait_resolved(["KPH2-status.local"])
        self.assertEqual(still, ["KPH2-status.local"])
        self.assertGreaterEqual(sum(f.sleeps), m.REPUBLISH_WAIT_S)
        self.assertGreaterEqual(m.REPUBLISH_WAIT_S, 90)
