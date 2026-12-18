"""Tests for the harmonize rules.

These build SystemView objects by hand so they're independent of any
real /etc state on the host.
"""

import collections
import json
import sys
import shutil
import tempfile
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'lib'))

from sigmond.clients.base import ClientView, InstanceView
from sigmond.coordination import (
    ClientInstance, Coordination, Cpu, DiskBudget, Host, Radiod,
)
from sigmond import harmonize
from sigmond.harmonize import (
    ALL_RULES, ALL_RUNTIME_RULES, _parse_cores,
    rule_cpu_isolation, rule_cpu_isolation_runtime,
    rule_data_path_upstream,
    rule_frequency_coverage, rule_gpsdo_governor_coverage,
    rule_ka9q_web_target, rule_kernel_rcvbuf_adequate,
    rule_radiod_resolution, rule_radiod_status_configured, rule_timing_chain,
    run_all, worst_severity,
)
from sigmond.sysview import SystemView
from sigmond.topology import Topology


def _tmpdir(test):
    """A mkdtemp dir that `test` removes when it ends (no leak into TMPDIR)."""
    import pathlib, shutil, tempfile
    d = pathlib.Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, True)
    return d


def _make_view(coord: Coordination, client_views: dict | None = None) -> SystemView:
    topology = Topology(
        client_dir=None,        # not used by rules
        smd_bin=None,
        components={},
    )
    return SystemView(
        coordination=coord,
        topology=topology,
        client_views=client_views or {},
    )


class TestParseCores(unittest.TestCase):

    def test_single(self):
        self.assertEqual(_parse_cores("3"), {3})

    def test_range(self):
        self.assertEqual(_parse_cores("0-3"), {0, 1, 2, 3})

    def test_mixed(self):
        self.assertEqual(_parse_cores("0-1,5,7-8"), {0, 1, 5, 7, 8})

    def test_empty(self):
        self.assertEqual(_parse_cores(""), set())
        self.assertEqual(_parse_cores(None), set())


class TestRadiodResolution(unittest.TestCase):

    def test_passes_when_no_clients(self):
        r = rule_radiod_resolution(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")

    def test_fails_on_missing_reference(self):
        coord = Coordination(
            clients=[ClientInstance("hf-timestd", "default", radiod_id="no-such")],
        )
        r = rule_radiod_resolution(_make_view(coord))
        self.assertEqual(r.severity, "fail")
        self.assertIn("no-such", r.message)

    def test_passes_when_referenced(self):
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr")},
            clients=[ClientInstance("hf-timestd", "default", radiod_id="k3lr")],
        )
        r = rule_radiod_resolution(_make_view(coord))
        self.assertEqual(r.severity, "pass")


class TestCpuIsolation(unittest.TestCase):

    def test_no_overlap(self):
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="localhost", cores="0-1")},
            cpu=Cpu(worker_cores="2-11"),
        )
        r = rule_cpu_isolation(_make_view(coord))
        self.assertEqual(r.severity, "pass")

    def test_overlap_is_fail(self):
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="localhost", cores="0-3")},
            cpu=Cpu(worker_cores="2-11"),
        )
        r = rule_cpu_isolation(_make_view(coord))
        self.assertEqual(r.severity, "fail")
        self.assertIn("overlap", r.message)

    def test_remote_radiod_skipped(self):
        coord = Coordination(
            radiods={"shack": Radiod(id="shack", host="remote.local", cores="0-3")},
            cpu=Cpu(worker_cores="2-11"),
        )
        r = rule_cpu_isolation(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)


class TestFrequencyCoverage(unittest.TestCase):

    def test_within_samprate(self):
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="localhost", samprate_hz=64_800_000)},
        )
        cv = ClientView(client_type="hf-timestd", installed=True)
        cv.instances.append(InstanceView(
            instance="default",
            radiod_id="k3lr",
            frequencies_hz=[2_500_000, 5_000_000, 10_000_000],
        ))
        r = rule_frequency_coverage(_make_view(coord, {"grape": cv}))
        self.assertEqual(r.severity, "pass")

    def test_over_samprate(self):
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="localhost", samprate_hz=10_000_000)},
        )
        cv = ClientView(client_type="hf-timestd", installed=True)
        cv.instances.append(InstanceView(
            instance="default",
            radiod_id="k3lr",
            frequencies_hz=[25_000_000],
        ))
        r = rule_frequency_coverage(_make_view(coord, {"grape": cv}))
        self.assertEqual(r.severity, "fail")

    def test_no_samprate_skipped(self):
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="localhost", samprate_hz=0)},
        )
        cv = ClientView(client_type="hf-timestd", installed=True)
        cv.instances.append(InstanceView(
            instance="default",
            radiod_id="k3lr",
            frequencies_hz=[25_000_000],
        ))
        r = rule_frequency_coverage(_make_view(coord, {"grape": cv}))
        self.assertEqual(r.severity, "pass")
        self.assertIn("unknown, not checked", r.message)
        self.assertIn("k3lr", r.message)

    def test_no_local_radiod_skipped(self):
        # Only a remote radiod declared → distinct skip message.
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="remote.example.com",
                                    samprate_hz=64_800_000)},
        )
        r = rule_frequency_coverage(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertIn("no local radiod declared", r.message)

    def test_no_consumers_bound_skipped(self):
        # Local radiod with samprate, but no client bound to it.
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="localhost",
                                    samprate_hz=64_800_000)},
        )
        r = rule_frequency_coverage(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertIn("no client instances bound", r.message)

    def test_consumers_without_frequencies_skipped(self):
        # Local radiod + samprate + a bound client, but the client's
        # inventory doesn't publish frequencies_hz (the CLIENT-CONTRACT
        # inventory gap).  Distinct skip message so operators know to
        # look at the client's inventory, not coordination.toml.
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr", host="localhost",
                                    samprate_hz=64_800_000)},
        )
        cv = ClientView(client_type="psk-recorder", installed=True)
        cv.instances.append(InstanceView(
            instance="AC0G-B1",
            radiod_id="k3lr",
            frequencies_hz=[],  # no frequencies published
        ))
        r = rule_frequency_coverage(_make_view(coord, {"psk-recorder": cv}))
        self.assertEqual(r.severity, "pass")
        self.assertIn("inventory", r.message)
        self.assertIn("CLIENT-CONTRACT", r.message)


class TestFrequencyCoverageNyquist(unittest.TestCase):
    """An RX888 hears up to samprate/2.  At 64.8 Msps that ends at
    32.4 MHz, so a 6 m channel there receives nothing; the rule says so."""

    def _psk(self, radiod_id, *freqs):
        cv = ClientView(client_type="psk-recorder", installed=True)
        cv.instances.append(InstanceView(
            instance="AC0G-B1", radiod_id=radiod_id,
            frequencies_hz=list(freqs)))
        return {"psk-recorder": cv}

    def test_6m_on_64_8_flagged(self):
        coord = Coordination(radiods={
            "rx2": Radiod(id="rx2", host="localhost", samprate_hz=64_800_000)})
        r = rule_frequency_coverage(_make_view(coord, self._psk("rx2", 50_293_000)))
        self.assertEqual(r.severity, "fail")
        self.assertIn("radiod rx2 samples at 64.8 Msps", r.message)
        self.assertIn("hears nothing above 32.4 MHz", r.message)
        self.assertIn("psk-recorder@AC0G-B1 asks it for 50.293 MHz", r.message)
        self.assertIn("Fix:", r.message)
        self.assertEqual(r.affected, ["psk-recorder"])

    def test_fix_names_the_129_6_radiod(self):
        coord = Coordination(radiods={
            "rx1": Radiod(id="rx1", host="localhost", samprate_hz=129_600_000),
            "rx2": Radiod(id="rx2", host="localhost", samprate_hz=64_800_000)})
        r = rule_frequency_coverage(_make_view(coord, self._psk("rx2", 50_293_000)))
        self.assertEqual(r.severity, "fail")
        self.assertIn("Fix: move that channel to radiod rx1 (129.6 Msps)",
                      r.message)

    def test_6m_on_129_6_passes(self):
        coord = Coordination(radiods={
            "rx1": Radiod(id="rx1", host="localhost", samprate_hz=129_600_000)})
        r = rule_frequency_coverage(_make_view(coord, self._psk("rx1", 50_293_000)))
        self.assertEqual(r.severity, "pass")

    def test_10m_on_64_8_passes(self):
        coord = Coordination(radiods={
            "rx2": Radiod(id="rx2", host="localhost", samprate_hz=64_800_000)})
        r = rule_frequency_coverage(_make_view(coord, self._psk("rx2", 28_074_000)))
        self.assertEqual(r.severity, "pass")

    def test_between_nyquist_and_samprate_flagged(self):
        # 40 MHz < 64.8 MHz but > 32.4 MHz: the old samprate test let it by.
        coord = Coordination(radiods={
            "rx2": Radiod(id="rx2", host="localhost", samprate_hz=64_800_000)})
        r = rule_frequency_coverage(_make_view(coord, self._psk("rx2", 40_000_000)))
        self.assertEqual(r.severity, "fail")

    def test_unknown_samprate_reports_unchecked(self):
        coord = Coordination(radiods={
            "rx2": Radiod(id="rx2", host="localhost", samprate_hz=0)})
        r = rule_frequency_coverage(_make_view(coord, self._psk("rx2", 50_293_000)))
        self.assertEqual(r.severity, "pass")
        self.assertIn("radiod rx2", r.message)
        self.assertIn("unknown, not checked", r.message)

    def test_unknown_reported_alongside_a_pass(self):
        coord = Coordination(radiods={
            "rx1": Radiod(id="rx1", host="localhost", samprate_hz=129_600_000),
            "rx2": Radiod(id="rx2", host="localhost", samprate_hz=0)})
        views = self._psk("rx1", 50_293_000)
        cv = ClientView(client_type="wspr-recorder", installed=True)
        cv.instances.append(InstanceView(instance="x", radiod_id="rx2",
                                         frequencies_hz=[14_095_600]))
        views["wspr-recorder"] = cv
        r = rule_frequency_coverage(_make_view(coord, views))
        self.assertEqual(r.severity, "pass")
        self.assertIn("unknown, not checked", r.message)
        self.assertIn("rx2", r.message)

    def test_client_bound_by_status_dns(self):
        # psk-recorder's inventory names its radiod by status DNS, while
        # coordination may key the radiod by a short id.
        coord = Coordination(radiods={
            "rx2": Radiod(id="rx2", host="localhost", samprate_hz=64_800_000,
                          status_dns="b4-rx2-status.local")})
        r = rule_frequency_coverage(_make_view(
            coord, self._psk("b4-rx2-status.local", 50_293_000)))
        self.assertEqual(r.severity, "fail")
        self.assertIn("radiod rx2", r.message)


class TestTimingChain(unittest.TestCase):

    def test_skipped_when_no_hftimestd(self):
        r = rule_timing_chain(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_solo_hftimestd_is_pass(self):
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr")},
            clients=[ClientInstance("hf-timestd", "default", radiod_id="k3lr")],
        )
        r = rule_timing_chain(_make_view(coord))
        self.assertEqual(r.severity, "pass")


class TestDataPathUpstream(unittest.TestCase):
    """CONTRACT-v0.5 §16.3.1: meta-clients must name a known sibling."""

    def _view_with_meta_client(self, upstream: str | None) -> SystemView:
        cv = ClientView(client_type="wsprdaemon", installed=True)
        details = {"spool": "/var/spool/wsprdaemon/recording/X"}
        if upstream is not None:
            details["upstream_client"] = upstream
        cv.instances.append(InstanceView(
            instance="ka9q_0-20",
            data_path={"kind": "file", "details": details},
        ))
        return _make_view(Coordination(), {"wsprdaemon-client": cv})

    def test_skipped_when_no_meta_client(self):
        cv = ClientView(client_type="psk-recorder", installed=True)
        cv.instances.append(InstanceView(
            instance="default",
            data_path={"kind": "radiod-ka9q-python", "radiod_id": "k3lr"},
        ))
        view = _make_view(Coordination(), {"psk-recorder": cv})
        r = rule_data_path_upstream(view)
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_skipped_when_file_without_upstream(self):
        """Replay/test data: kind=file with no upstream_client is fine."""
        view = self._view_with_meta_client(upstream=None)
        r = rule_data_path_upstream(view)
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_warns_when_upstream_unknown(self):
        view = self._view_with_meta_client(upstream="not-a-real-client")
        r = rule_data_path_upstream(view)
        self.assertEqual(r.severity, "warn")
        self.assertIn("not-a-real-client", r.message)
        self.assertIn("wsprdaemon", r.affected)

    def test_passes_when_upstream_in_catalog(self):
        # wspr-recorder is a real catalog entry shipped by sigmond.
        view = self._view_with_meta_client(upstream="wspr-recorder")
        r = rule_data_path_upstream(view)
        self.assertEqual(r.severity, "pass")
        self.assertNotIn("skipped", r.message)

    def test_handles_missing_data_path(self):
        cv = ClientView(client_type="legacy", installed=True)
        cv.instances.append(InstanceView(instance="default"))   # no data_path
        view = _make_view(Coordination(), {"legacy": cv})
        r = rule_data_path_upstream(view)
        self.assertEqual(r.severity, "pass")


class TestStandaloneSafe(unittest.TestCase):
    """The multi-radiod standalone-safe shape from the plan: two radiods
    (one local, one remote), two hf-timestd instances bound to
    different radiods.  All rules must run without failure."""

    def test_multi_radiod_fixture(self):
        coord = Coordination(
            radiods={
                "k3lr-rx888":  Radiod(id="k3lr-rx888", host="localhost",
                                      samprate_hz=64_800_000, cores="0-1"),
                "shack-airspy": Radiod(id="shack-airspy", host="shack.local",
                                       samprate_hz=10_000_000),
            },
            cpu=Cpu(worker_cores="2-11"),
            clients=[
                ClientInstance("hf-timestd", "rx888-a", radiod_id="k3lr-rx888"),
                ClientInstance("hf-timestd", "airspy-b", radiod_id="shack-airspy"),
            ],
        )
        view = _make_view(coord)
        # rule_disk_budget shutil.disk_usage()'s the REAL disk — pin it
        # so the verdict doesn't depend on how full the host running the
        # tests happens to be.
        Roomy = collections.namedtuple("usage", "total used free")
        with mock.patch.object(harmonize.shutil, "disk_usage",
                               return_value=Roomy(100, 10, 90)):
            results = run_all(view)
        self.assertEqual(worst_severity(results), "pass",
                         msg=f"unexpected severity; results={results}")


class TestRuleCpuIsolationRuntime(unittest.TestCase):
    """rule_cpu_isolation_runtime is listed in ALL_RUNTIME_RULES, not
    ALL_RULES, so hand-built unit tests don't pick up live host state.
    These tests cover the skip paths and the dispatch wiring."""

    def test_no_radiods_skipped(self):
        view = _make_view(Coordination())
        result = rule_cpu_isolation_runtime(view)
        self.assertEqual(result.severity, "pass")
        self.assertIn("no local radiod", result.message)

    def test_remote_only_skipped(self):
        coord = Coordination(radiods={
            "remote": Radiod(id="remote", host="other.local"),
        })
        view = _make_view(coord)
        result = rule_cpu_isolation_runtime(view)
        self.assertEqual(result.severity, "pass")
        self.assertIn("no local radiod", result.message)

    def test_build_affinity_report_failure_tolerated(self):
        from unittest.mock import patch

        coord = Coordination(radiods={
            "k3lr-rx888": Radiod(id="k3lr-rx888", host="localhost"),
        })
        view = _make_view(coord)

        with patch("sigmond.cpu.build_affinity_report",
                   side_effect=RuntimeError("no systemctl on this host")):
            result = rule_cpu_isolation_runtime(view)
        self.assertEqual(result.severity, "pass")
        self.assertIn("runtime check unavailable", result.message)

    def test_run_all_default_excludes_runtime(self):
        coord = Coordination()
        view = _make_view(coord)
        names = {r.rule for r in run_all(view)}
        self.assertNotIn("cpu_isolation_runtime", names)

    def test_run_all_include_runtime_adds_runtime_rules(self):
        coord = Coordination()
        view = _make_view(coord)
        names = {r.rule for r in run_all(view, include_runtime=True)}
        self.assertIn("cpu_isolation_runtime", names)
        for r in ALL_RULES:
            # Every declared rule is still present.
            expected_name = r(view).rule
            self.assertIn(expected_name, names)

    def test_runtime_rule_catalog_stable(self):
        # Catches accidental addition/removal of runtime rules — update
        # this test along with ALL_RUNTIME_RULES if you change the set.
        self.assertEqual(
            [r.__name__ for r in ALL_RUNTIME_RULES],
            [
                "rule_cpu_isolation_runtime",
                "rule_gpsdo_governor_coverage",
                "rule_kernel_rcvbuf_adequate",
                "rule_ka9q_web_target",
                "rule_timing_reference",
                "rule_wspr_decode_enabled",
                "rule_hardware_gated_core",
                "rule_secrets",
                "rule_upload_enabled",
                "rule_upload_credentials",
                "rule_uploader_inprocess_drift",
                "rule_client_outside_topology",
                "rule_client_identity",
            ],
        )


class TestRuleHardwareGatedCore(unittest.TestCase):
    """A hardware-gated core component (mag-recorder) that is enabled in
    topology but whose hardware is absent should read as core-but-gated
    (pass, visible), not vanish; present-but-not-running is an actionable warn."""

    def _view(self, enabled: bool, comp: str = "mag-recorder") -> SystemView:
        from sigmond.topology import Component
        comps = {}
        if enabled:
            comps[comp] = Component(comp, enabled=True)
        topo = Topology(client_dir=None, smd_bin=None, components=comps)
        return SystemView(coordination=Coordination(), topology=topo,
                          client_views={})

    def _patch(self, *, ready, running: bool, registry=None) -> None:
        """Swap the gated registry + readiness self-probe + unit probe for
        hermetic ones (no catalog / host access).  ``ready`` is the tri-state
        _hardware_ready returns; ``registry`` defaults to mag/gpsdo labels."""
        if registry is None:
            registry = {"mag-recorder": "magnetometer (test)",
                        "gpsdo-monitor": "GPSDO (test)"}
        orig_reg = harmonize._hardware_gated_registry
        orig_ready = harmonize._hardware_ready
        orig_active = harmonize._unit_active
        harmonize._hardware_gated_registry = lambda: registry
        harmonize._hardware_ready = lambda comp: ready
        harmonize._unit_active = lambda pattern: running
        self.addCleanup(lambda: setattr(harmonize, "_hardware_gated_registry", orig_reg))
        self.addCleanup(lambda: setattr(harmonize, "_hardware_ready", orig_ready))
        self.addCleanup(lambda: setattr(harmonize, "_unit_active", orig_active))

    def test_not_enabled_is_skipped(self):
        self._patch(ready=False, running=False)
        r = harmonize.rule_hardware_gated_core(self._view(enabled=False))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_enabled_hardware_absent_is_dormant_pass(self):
        self._patch(ready=False, running=False)
        r = harmonize.rule_hardware_gated_core(self._view(enabled=True))
        self.assertEqual(r.severity, "pass")
        self.assertIn("core-but-gated", r.message)
        self.assertIn("mag-recorder", r.message)

    def test_enabled_hardware_present_not_running_warns(self):
        self._patch(ready=True, running=False)
        r = harmonize.rule_hardware_gated_core(self._view(enabled=True))
        self.assertEqual(r.severity, "warn")
        self.assertIn("mag-recorder", r.affected)

    def test_enabled_hardware_present_running_passes(self):
        self._patch(ready=True, running=True)
        r = harmonize.rule_hardware_gated_core(self._view(enabled=True))
        self.assertEqual(r.severity, "pass")
        self.assertNotIn("core-but-gated", r.message)

    def test_enabled_readiness_unknown_is_not_guessed(self):
        # _hardware_ready None (client doesn't report, no fallback) -> the
        # component is neither claimed dormant nor warned about.
        self._patch(ready=None, running=False)
        r = harmonize.rule_hardware_gated_core(self._view(enabled=True))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)
        self.assertNotIn("core-but-gated", r.message)

    def test_dormant_reason_for_component_status(self):
        # The TUI/CLI per-component overlay: enabled + gated + hardware absent
        # -> the hardware label; everything else -> None.  Registry is patched
        # so the test doesn't depend on the real catalog.
        reg = {"mag-recorder": "magnetometer (test)"}
        orig_reg = harmonize._hardware_gated_registry
        orig_ready = harmonize._hardware_ready
        self.addCleanup(lambda: setattr(harmonize, "_hardware_gated_registry", orig_reg))
        self.addCleanup(lambda: setattr(harmonize, "_hardware_ready", orig_ready))
        harmonize._hardware_gated_registry = lambda: reg

        harmonize._hardware_ready = lambda comp: False   # hardware absent
        self.assertIsNotNone(harmonize.dormant_reason("mag-recorder", enabled=True))
        self.assertIsNone(harmonize.dormant_reason("mag-recorder", enabled=False))

        harmonize._hardware_ready = lambda comp: True    # hardware present
        self.assertIsNone(harmonize.dormant_reason("mag-recorder", enabled=True))

        harmonize._hardware_ready = lambda comp: None    # unknown
        self.assertIsNone(harmonize.dormant_reason("mag-recorder", enabled=True))

        harmonize._hardware_ready = lambda comp: False
        self.assertIsNone(harmonize.dormant_reason("ka9q-radio", enabled=True))  # not gated

    def test_gpsdo_monitor_gated_via_registry(self):
        # gpsdo-monitor is hardware-gated (Leo Bodnar GPSDO).  Enabled with
        # hardware absent -> core-but-gated dormant, like mag-recorder.
        self._patch(ready=False, running=True)   # daemon runs but no device
        r = harmonize.rule_hardware_gated_core(
            self._view(enabled=True, comp="gpsdo-monitor"))
        self.assertEqual(r.severity, "pass")
        self.assertIn("core-but-gated", r.message)
        self.assertIn("gpsdo-monitor", r.message)

    def test_registry_is_loaded_from_catalog(self):
        # Integration: the gated set is DECLARED in etc/catalog.toml
        # (hardware_gated field), not hard-coded.  Reset the cache so the real
        # loader runs against the repo catalog.
        harmonize._HW_GATED_CACHE = None
        self.addCleanup(lambda: setattr(harmonize, "_HW_GATED_CACHE", None))
        reg = harmonize._hardware_gated_registry()
        self.assertIn("mag-recorder", reg)
        self.assertIn("gpsdo-monitor", reg)
        self.assertTrue(reg["mag-recorder"] and reg["gpsdo-monitor"])


class TestRuleGpsdoGovernorCoverage(unittest.TestCase):
    """gpsdo-monitor declares `governs = ["radiod:<id>"]` in each
    /run/gpsdo/<serial>.json it writes. The rule enforces that every
    local radiod has exactly one device claiming to govern it."""

    def _redirect_run_dir(self, tmp: Path) -> None:
        """Point the module-level GPSDO_RUN_DIR at a tmp path for this
        test. unittest.addCleanup restores the original afterwards."""
        original = harmonize.GPSDO_RUN_DIR
        harmonize.GPSDO_RUN_DIR = tmp
        self.addCleanup(lambda: setattr(harmonize, "GPSDO_RUN_DIR", original))

    def _write_report(self, tmp: Path, serial: str, governs: list) -> None:
        (tmp / f"{serial}.json").write_text(
            json.dumps({
                "schema": "v1",
                "device": {"model": "lbe-1421", "serial": serial},
                "governs": governs,
                "a_level_hint": "A1",
            })
        )

    def _tmp(self) -> Path:
        import shutil
        import tempfile
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        return d

    def test_missing_dir_is_skipped(self) -> None:
        tmp = self._tmp()
        self._redirect_run_dir(tmp / "does-not-exist")
        r = rule_gpsdo_governor_coverage(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_empty_dir_is_skipped(self) -> None:
        tmp = self._tmp()
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertIn("no gpsdo-monitor reports", r.message)

    def test_index_json_alone_is_skipped(self) -> None:
        tmp = self._tmp()
        (tmp / "index.json").write_text('{"schema": "v1"}')
        self._redirect_run_dir(tmp)
        r = rule_gpsdo_governor_coverage(_make_view(Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
        })))
        self.assertEqual(r.severity, "pass")

    def test_single_governor_passes(self) -> None:
        tmp = self._tmp()
        self._write_report(tmp, "LBE-A", ["radiod:main"])
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertIn("one governor", r.message)

    def test_missing_governor_warns(self) -> None:
        tmp = self._tmp()
        # Report exists but doesn't govern this radiod.
        self._write_report(tmp, "LBE-A", ["radiod:other"])
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        self.assertEqual(r.severity, "warn")
        self.assertIn("main", r.message)
        self.assertIn("main", r.affected)

    def test_multiple_governors_fail(self) -> None:
        tmp = self._tmp()
        self._write_report(tmp, "LBE-A", ["radiod:main"])
        self._write_report(tmp, "LBE-B", ["radiod:main"])
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        self.assertEqual(r.severity, "fail")
        self.assertIn("2 governors", r.message)
        self.assertIn("LBE-A", r.message)
        self.assertIn("LBE-B", r.message)

    def test_multi_radiod_mixed_verdict_is_worst_severity(self) -> None:
        tmp = self._tmp()
        # main has two governors (fail), aux has none (warn) — fail wins.
        self._write_report(tmp, "A", ["radiod:main"])
        self._write_report(tmp, "B", ["radiod:main"])
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
            "aux":  Radiod(id="aux",  host="localhost"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        self.assertEqual(r.severity, "fail")
        self.assertIn("main", r.affected)
        self.assertIn("aux", r.affected)

    def test_remote_radiod_is_ignored(self) -> None:
        tmp = self._tmp()
        # gpsdo-monitor on THIS host has nothing to do with a remote radiod.
        self._redirect_run_dir(tmp)
        self._write_report(tmp, "A", ["radiod:main"])
        coord = Coordination(radiods={
            "main":   Radiod(id="main",   host="localhost"),
            "remote": Radiod(id="remote", host="other.local"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        # "main" covered, "remote" outside our scope → pass.
        self.assertEqual(r.severity, "pass")

    def test_no_local_radiod_is_skipped(self) -> None:
        tmp = self._tmp()
        self._write_report(tmp, "A", ["radiod:somewhere"])
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "remote": Radiod(id="remote", host="other.local"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertIn("no local radiod", r.message)

    def test_malformed_json_is_tolerated(self) -> None:
        tmp = self._tmp()
        (tmp / "bad.json").write_text("{ not valid json")
        self._write_report(tmp, "good", ["radiod:main"])
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        # Malformed file ignored; the good report still counts.
        self.assertEqual(r.severity, "pass")

    def test_wrong_schema_is_ignored(self) -> None:
        tmp = self._tmp()
        (tmp / "v2.json").write_text(json.dumps({
            "schema": "v2", "governs": ["radiod:main"],
        }))
        self._redirect_run_dir(tmp)
        coord = Coordination(radiods={
            "main": Radiod(id="main", host="localhost"),
        })
        r = rule_gpsdo_governor_coverage(_make_view(coord))
        # Treated as no governor → warn.
        self.assertEqual(r.severity, "warn")


class TestRuleKernelRcvbufAdequate(unittest.TestCase):
    """Cross-client kernel net.core.rmem_max sizing rule.

    Tests build a tmp file standing in for /proc/sys/net/core/rmem_max
    with controlled byte counts so the rule's verdict is deterministic
    regardless of host kernel state.
    """

    def _redirect_proc_path(self, tmp_file: Path) -> None:
        original = harmonize.RCVBUF_PROC_PATH
        harmonize.RCVBUF_PROC_PATH = tmp_file
        self.addCleanup(
            lambda: setattr(harmonize, "RCVBUF_PROC_PATH", original)
        )

    def _tmp_file_with(self, contents: str) -> Path:
        import shutil
        import tempfile
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        f = d / "rmem_max"
        f.write_text(contents)
        return f

    def _coord_with_clients(self, *types: str):
        return Coordination(
            clients=[
                ClientInstance(client_type=t, instance="main", radiod_id="rx")
                for t in types
            ],
        )

    def test_pass_at_recommended_value(self):
        f = self._tmp_file_with(str(harmonize.RCVBUF_RECOMMENDED_BYTES))
        self._redirect_proc_path(f)
        r = rule_kernel_rcvbuf_adequate(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("MiB", r.message)

    def test_warn_below_recommended_above_floor(self):
        # Exactly at the floor (16 MiB): adequate for one client but
        # multi-client stations should raise. → warn.
        f = self._tmp_file_with(str(harmonize.RCVBUF_FLOOR_BYTES))
        self._redirect_proc_path(f)
        coord = self._coord_with_clients("psk-recorder", "hfdl-recorder")
        r = rule_kernel_rcvbuf_adequate(_make_view(coord))
        self.assertEqual(r.severity, "warn")
        # Affected list surfaces the clients so the operator sees who's at risk.
        self.assertIn("psk-recorder", r.affected)
        self.assertIn("hfdl-recorder", r.affected)
        # Remediation command appears in the message.
        self.assertIn("/etc/sysctl.d/99-sigmond-multicast.conf", r.message)

    def test_fail_below_floor(self):
        # Debian default ~212 KB — every multicast subscriber drops.
        f = self._tmp_file_with("212992")
        self._redirect_proc_path(f)
        r = rule_kernel_rcvbuf_adequate(_make_view(Coordination()))
        self.assertEqual(r.severity, "fail")
        self.assertIn("212992", r.message)
        self.assertIn("/etc/sysctl.d/99-sigmond-multicast.conf", r.message)

    def test_skipped_when_proc_unreadable(self):
        # Point at a path that doesn't exist; rule should pass-skip.
        self._redirect_proc_path(Path("/nonexistent/rmem_max"))
        r = rule_kernel_rcvbuf_adequate(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_skipped_when_proc_contents_garbage(self):
        f = self._tmp_file_with("not-a-number\n")
        self._redirect_proc_path(f)
        r = rule_kernel_rcvbuf_adequate(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_strips_whitespace_from_proc_value(self):
        # /proc files usually trail with a newline.
        f = self._tmp_file_with(f"  {harmonize.RCVBUF_RECOMMENDED_BYTES}\n")
        self._redirect_proc_path(f)
        r = rule_kernel_rcvbuf_adequate(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")


class TestRuleKa9qPythonCompat(unittest.TestCase):
    """rule_ka9q_python_compat compares ka9q-python's pinned ka9q-radio
    SHA against the local ka9q-radio source checkout's HEAD."""

    PIN = "d39fea8edbcb6214a2d5c63776f80134c679b24e"
    OTHER = "1234567890abcdef1234567890abcdef12345678"

    @staticmethod
    def _view(coord, ka9q_radio=True):
        from sigmond.topology import Component
        comps = {'ka9q-radio': Component(name='ka9q-radio', enabled=True)} if ka9q_radio else {}
        return SystemView(coordination=coord,
                          topology=Topology(client_dir=None, smd_bin=None, components=comps),
                          client_views={})

    def test_ka9q_python_compat_is_silent_when_ka9q_radio_is_not_enabled(self):
        # AC0G-B2, 2026-11-05: a client host warned about a checkout it never builds.
        from sigmond.harmonize import rule_ka9q_python_compat
        import sigmond.harmonize as harm_mod
        import tempfile
        self._install_compat(self.PIN)
        with tempfile.TemporaryDirectory() as td:
            repo = self._fake_repo(Path(td), self.OTHER)
            original = harm_mod._ka9q_radio_source_dir
            harm_mod._ka9q_radio_source_dir = lambda: repo
            try:
                r = rule_ka9q_python_compat(self._view(Coordination(), ka9q_radio=False))
            finally:
                harm_mod._ka9q_radio_source_dir = original
        self.assertEqual(r.severity, "pass")
        self.assertIn("builds no ka9q-radio", r.message)

    def setUp(self):
        # Save and restore sys.modules so each test starts clean.
        self._saved = {k: sys.modules.get(k) for k in ('ka9q', 'ka9q.compat')}

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v

    def _install_compat(self, sha):
        import types
        ka9q_pkg = types.ModuleType("ka9q")
        compat_mod = types.ModuleType("ka9q.compat")
        compat_mod.KA9Q_RADIO_COMMIT = sha
        sys.modules['ka9q'] = ka9q_pkg
        sys.modules['ka9q.compat'] = compat_mod

    def _uninstall_compat(self):
        sys.modules.pop('ka9q.compat', None)
        sys.modules.pop('ka9q', None)

    def _fake_repo(self, tmp_path, sha):
        """Lay out a minimal .git tree resolving HEAD → sha."""
        repo = tmp_path / 'ka9q-radio'
        (repo / '.git' / 'refs' / 'heads').mkdir(parents=True)
        (repo / '.git' / 'HEAD').write_text("ref: refs/heads/main\n")
        (repo / '.git' / 'refs' / 'heads' / 'main').write_text(sha + "\n")
        return repo

    def test_a_locally_managed_ka9q_radio_off_the_pin_is_no_warning(self):
        # KFS, 2026-11-07: Phil keeps ka9q-radio himself (site-profile
        # [components] locally_managed), so off the pin is his call.
        from sigmond.harmonize import rule_ka9q_python_compat
        import sigmond.harmonize as harm_mod
        import sigmond.site_profile as sp
        import tempfile
        sp.SITE_PROFILE_PATH.write_text(
            '[components]\nlocally_managed = ["ka9q-radio"]\n'
            'locally_managed_by = "Phil"\n')
        self._install_compat(self.PIN)
        with tempfile.TemporaryDirectory() as td:
            repo = self._fake_repo(Path(td), self.OTHER)
            original = harm_mod._ka9q_radio_source_dir
            harm_mod._ka9q_radio_source_dir = lambda: repo
            try:
                r = rule_ka9q_python_compat(self._view(Coordination()))
            finally:
                harm_mod._ka9q_radio_source_dir = original
        self.assertEqual(r.severity, "pass")
        self.assertIn("locally managed (Phil)", r.message)
        self.assertIn(self.OTHER[:12], r.message)
        self.assertIn(self.PIN[:12], r.message)

    def test_skipped_when_ka9q_python_not_importable(self):
        from sigmond.harmonize import rule_ka9q_python_compat
        self._uninstall_compat()
        # Make sure no real ka9q is on the path either by ensuring the
        # import attempt fails cleanly.  In dev envs ka9q may actually
        # be importable — patch sys.modules to mask it.
        sys.modules['ka9q.compat'] = None  # forces ImportError on import
        try:
            r = rule_ka9q_python_compat(self._view(Coordination()))
        finally:
            sys.modules.pop('ka9q.compat', None)
        self.assertEqual(r.severity, "pass")
        self.assertIn("not importable", r.message)

    def test_skipped_when_pin_empty(self):
        from sigmond.harmonize import rule_ka9q_python_compat
        self._install_compat("")
        r = rule_ka9q_python_compat(self._view(Coordination()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("empty", r.message)

    def test_skipped_when_pin_unknown(self):
        from sigmond.harmonize import rule_ka9q_python_compat
        self._install_compat("unknown")
        r = rule_ka9q_python_compat(self._view(Coordination()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("empty", r.message)

    def test_skipped_when_no_source_dir(self):
        from sigmond.harmonize import rule_ka9q_python_compat
        import sigmond.harmonize as harm_mod
        self._install_compat(self.PIN)
        original = harm_mod._ka9q_radio_source_dir
        harm_mod._ka9q_radio_source_dir = lambda: None
        try:
            r = rule_ka9q_python_compat(self._view(Coordination()))
        finally:
            harm_mod._ka9q_radio_source_dir = original
        self.assertEqual(r.severity, "pass")
        self.assertIn("no ka9q-radio source checkout", r.message)

    def test_pass_when_pin_matches_head(self):
        from sigmond.harmonize import rule_ka9q_python_compat
        import sigmond.harmonize as harm_mod
        import tempfile
        self._install_compat(self.PIN)
        with tempfile.TemporaryDirectory() as td:
            repo = self._fake_repo(Path(td), self.PIN)
            original = harm_mod._ka9q_radio_source_dir
            harm_mod._ka9q_radio_source_dir = lambda: repo
            try:
                r = rule_ka9q_python_compat(self._view(Coordination()))
            finally:
                harm_mod._ka9q_radio_source_dir = original
        self.assertEqual(r.severity, "pass")
        self.assertIn(self.PIN[:12], r.message)

    def test_warn_when_pin_drifts_from_head(self):
        from sigmond.harmonize import rule_ka9q_python_compat
        import sigmond.harmonize as harm_mod
        import tempfile
        self._install_compat(self.PIN)
        coord = Coordination(
            radiods={"k3lr": Radiod(id="k3lr")},
            clients=[ClientInstance("hf-timestd", "default", radiod_id="k3lr"),
                     ClientInstance("psk-recorder", "default", radiod_id="k3lr")],
        )
        with tempfile.TemporaryDirectory() as td:
            repo = self._fake_repo(Path(td), self.OTHER)
            original = harm_mod._ka9q_radio_source_dir
            harm_mod._ka9q_radio_source_dir = lambda: repo
            try:
                r = rule_ka9q_python_compat(self._view(coord))
            finally:
                harm_mod._ka9q_radio_source_dir = original
        self.assertEqual(r.severity, "warn")
        # Both SHAs (12-char prefixes) appear in the message.
        self.assertIn(self.PIN[:12], r.message)
        self.assertIn(self.OTHER[:12], r.message)
        # Affected clients carry through to the rule result.
        self.assertEqual(set(r.affected), {"hf-timestd", "psk-recorder"})

    def test_git_head_handles_packed_refs(self):
        """If refs/heads/<branch> isn't a loose file, fall back to packed-refs."""
        from sigmond.harmonize import _git_head
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / 'r'
            (repo / '.git').mkdir(parents=True)
            (repo / '.git' / 'HEAD').write_text("ref: refs/heads/main\n")
            (repo / '.git' / 'packed-refs').write_text(
                f"# pack-refs with: peeled fully-peeled sorted\n"
                f"{self.PIN} refs/heads/main\n"
            )
            self.assertEqual(_git_head(repo), self.PIN)

    def test_git_head_handles_detached(self):
        from sigmond.harmonize import _git_head
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / 'r'
            (repo / '.git').mkdir(parents=True)
            (repo / '.git' / 'HEAD').write_text(self.PIN + "\n")
            self.assertEqual(_git_head(repo), self.PIN)


class TestRadiodStatusConfigured(unittest.TestCase):
    """A recorder config still carrying the <configure-via-config-init>
    placeholder is unconfigured — validate must FAIL on it, not mask it."""

    def _view(self, addr):
        cv = ClientView(client_type="wspr-recorder",
                        instances=[InstanceView(instance="AC0G-S",
                                                radiod_id=addr)])
        return _make_view(Coordination(), {"wspr-recorder": cv})

    def test_fails_on_placeholder(self):
        r = rule_radiod_status_configured(
            self._view("<configure-via-config-init>"))
        self.assertEqual(r.severity, "fail")
        self.assertIn("wspr-recorder", r.message)

    def test_passes_on_real_address(self):
        r = rule_radiod_status_configured(
            self._view("sigma-rx888mk2-status.local"))
        self.assertEqual(r.severity, "pass")

    def test_passes_when_no_instances(self):
        r = rule_radiod_status_configured(_make_view(Coordination()))
        self.assertEqual(r.severity, "pass")


if __name__ == "__main__":
    unittest.main()


class TestUploadEnabled(unittest.TestCase):
    """rule_upload_enabled: per-instance upload-enable visibility.  Monkeypatch
    the host probes so it's hermetic (the same pattern the other runtime rules
    use).  Identity/credentials are owned elsewhere and not checked here."""

    def _run(self, *, installed, instances, envs, coord=None, below=None):
        import sigmond.harmonize as H
        saved = (H._client_installed, H._active_instances,
                 H._resolve_instance_env, H._read_env_file,
                 H._sink_below_upload)
        try:
            H._client_installed = lambda c: c in installed
            H._active_instances = lambda c: instances.get(c, [])
            H._resolve_instance_env = lambda c, i: envs.get((c, i), {})
            H._read_env_file = lambda p: (coord or {})
            # None: no marker (or no reading), so part 1's rule
            H._sink_below_upload = lambda: below
            return H.rule_upload_enabled(None)
        finally:
            (H._client_installed, H._active_instances,
             H._resolve_instance_env, H._read_env_file,
             H._sink_below_upload) = saved

    # -- spec §7.5, test 21: quiet for a client the sink switches lower ------

    def test_quiet_for_an_instance_whose_client_reads_below_upload(self):
        kw = dict(installed={"wspr-recorder", "psk-recorder"},
                  instances={"wspr-recorder": ["W1AW"], "psk-recorder": ["W1AW"]},
                  envs={("wspr-recorder", "W1AW"): {"WSPR_USE_HS_UPLOADER": "0"},
                        ("psk-recorder", "W1AW"): {}})
        r = self._run(below={"wspr-recorder", "psk-recorder"}, **kw)
        self.assertEqual(r.severity, "pass", r.message)
        # Positive control: the same instances, their clients at upload,
        # with uploads off, still warn.
        r = self._run(below=set(), **kw)
        self.assertEqual(r.severity, "warn")
        self.assertIn("wspr-recorder@W1AW", r.message)
        self.assertIn("psk-recorder@W1AW", r.message)

    def test_only_the_lowered_client_goes_quiet(self):
        r = self._run(
            installed={"wspr-recorder", "psk-recorder"},
            instances={"wspr-recorder": ["W1AW"], "psk-recorder": ["W1AW"]},
            envs={}, below={"psk-recorder"})
        self.assertEqual(r.severity, "warn")
        self.assertIn("wspr-recorder@W1AW", r.message)
        self.assertNotIn("psk-recorder", r.message)
        self.assertEqual(r.affected, ["wspr-recorder"])

    def test_the_switches_are_asked_once_per_run(self):
        import sigmond.harmonize as H
        asks = []
        saved = H._sink_below_upload
        try:
            def counted():
                asks.append(1)
                return {"wspr-recorder", "psk-recorder"}
            with mock.patch.object(H, "_client_installed",
                                   side_effect=lambda c: True), \
                    mock.patch.object(H, "_active_instances",
                                      side_effect=lambda c: ["a", "b", "c"]), \
                    mock.patch.object(H, "_resolve_instance_env",
                                      side_effect=lambda c, i: {}), \
                    mock.patch.object(H, "_read_env_file",
                                      side_effect=lambda p: {}), \
                    mock.patch.object(H, "_sink_below_upload",
                                      side_effect=counted):
                r = H.rule_upload_enabled(None)
        finally:
            H._sink_below_upload = saved
        self.assertEqual(len(asks), 1)
        self.assertIn("meteor-scatter@a", r.message)    # still warns there

    def test_without_a_reading_part_1_rule_stands(self):
        r = self._run(installed={"wspr-recorder"},
                      instances={"wspr-recorder": ["W1AW"]}, envs={}, below=None)
        self.assertEqual(r.severity, "warn")


    def test_all_enabled_passes(self):
        r = self._run(
            installed={"wspr-recorder"},
            instances={"wspr-recorder": ["AC0G\\x3dS"]},
            envs={("wspr-recorder", "AC0G\\x3dS"): {"WSPR_USE_HS_UPLOADER": "1"}})
        self.assertEqual(r.severity, "pass")

    def test_off_instance_warns_with_remediation(self):
        r = self._run(
            installed={"wspr-recorder"},
            instances={"wspr-recorder": ["AC0G\\x3dS"]},
            envs={("wspr-recorder", "AC0G\\x3dS"): {}})  # flag unset
        self.assertEqual(r.severity, "warn")
        self.assertIn("wspr-recorder@AC0G/S", r.message)
        self.assertNotIn("\\x3d", r.message)
        self.assertIn("smd config render", r.message)      # identity deferral
        self.assertIn("smd admin secrets", r.message)       # credential deferral
        self.assertEqual(r.affected, ["wspr-recorder"])

    def test_coordination_env_flag_counts(self):
        # The enable flag may live in coordination.env, not the instance env.
        r = self._run(
            installed={"psk-recorder"},
            instances={"psk-recorder": ["x"]},
            envs={("psk-recorder", "x"): {}},
            coord={"PSK_USE_HS_UPLOADER": "1"})
        self.assertEqual(r.severity, "pass")

    def test_not_installed_is_skipped(self):
        r = self._run(installed=set(), instances={}, envs={})
        self.assertEqual(r.severity, "pass")

    def test_mixed_instances_lists_only_the_off_one(self):
        r = self._run(
            installed={"wspr-recorder"},
            instances={"wspr-recorder": ["a", "b"]},
            envs={("wspr-recorder", "a"): {"WSPR_USE_HS_UPLOADER": "1"},
                  ("wspr-recorder", "b"): {}})
        self.assertEqual(r.severity, "warn")
        self.assertIn("wspr-recorder@b", r.message)
        self.assertNotIn("wspr-recorder@a", r.message)


class TestSecretsHsUploaderKey(unittest.TestCase):
    """rule_secrets: the hs-uploader SFTP key is flagged only when present
    with wrong perms (it self-generates 0600; absence is valid)."""

    def _run(self, hs_key_path):
        import sigmond.harmonize as H
        saved = (H._SECRET_EARTHDATA, H._SECRET_FRPC, H._SECRET_HS_UPLOADER_KEY)
        try:
            H._SECRET_EARTHDATA = Path("/nonexistent/earthdata")
            H._SECRET_FRPC = Path("/nonexistent/frpc")
            H._SECRET_HS_UPLOADER_KEY = hs_key_path
            return H.rule_secrets(_make_view(Coordination()))
        finally:
            (H._SECRET_EARTHDATA, H._SECRET_FRPC,
             H._SECRET_HS_UPLOADER_KEY) = saved

    def test_absent_key_passes(self):
        self.assertEqual(self._run(Path("/nonexistent/key")).severity, "pass")

    def test_present_0600_passes(self):
        import os
        d = _tmpdir(self); k = d / "id_ed25519"
        k.write_text("x"); os.chmod(k, 0o600)
        self.assertEqual(self._run(k).severity, "pass")

    def test_present_wrong_perms_warns(self):
        import os
        d = _tmpdir(self); k = d / "id_ed25519"
        k.write_text("x"); os.chmod(k, 0o644)
        r = self._run(k)
        self.assertEqual(r.severity, "warn")
        self.assertIn("hs-uploader key", r.message)


class TestRuleKa9qWebTarget(unittest.TestCase):
    """ka9q-web -m target must name a coordinated local radiod.

    Tests redirect KA9Q_WEB_UNIT_PATH at a tmp unit file so the verdict
    is deterministic regardless of host state.
    """

    def setUp(self):
        # Default: an empty env dir, so host state never leaks in.
        self._env_dir({})

    def _redirect_unit(self, contents: str | None) -> None:
        original = harmonize.KA9Q_WEB_UNIT_PATH
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        self.addCleanup(lambda: setattr(
            harmonize, "KA9Q_WEB_UNIT_PATH", original))
        unit = d / "ka9q-web.service"
        if contents is not None:
            unit.write_text(contents)
        harmonize.KA9Q_WEB_UNIT_PATH = unit

    def _coord(self) -> Coordination:
        return Coordination(radiods={
            "AC0G-B4-status.local": Radiod(id="AC0G-B4-status.local",
                                           host="localhost"),
        })

    def _env_dir(self, files: dict) -> Path:
        original = harmonize.KA9Q_WEB_ENV_DIR
        self.addCleanup(lambda: setattr(
            harmonize, "KA9Q_WEB_ENV_DIR", original))
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        for name, text in files.items():
            (d / name).write_text(text)
        harmonize.KA9Q_WEB_ENV_DIR = d
        return d

    def test_harmonize_flags_stale_env_status(self):
        self._redirect_unit(None)
        self._env_dir({"AC0G-B4.env":
                       "KA9Q_WEB_STATUS=old-status.local\nKA9Q_WEB_PORT=8081\n"})
        coord = Coordination(radiods={
            "AC0G-B4": Radiod(id="AC0G-B4", host="localhost",
                              status_dns="AC0G-B4-status.local")})
        r = rule_ka9q_web_target(_make_view(coord))
        self.assertEqual(r.severity, "fail")
        self.assertIn("old-status.local", r.message)
        self.assertIn("AC0G-B4-status.local", r.message)
        self.assertIn("smd install ka9q-web", r.message)
        self.assertNotIn("sed", r.message)

    def test_env_status_matching_coordination_passes(self):
        self._redirect_unit(None)
        self._env_dir({"AC0G-B4.env":
                       "KA9Q_WEB_STATUS=AC0G-B4-status.local\n"})
        coord = Coordination(radiods={
            "AC0G-B4": Radiod(id="AC0G-B4", host="localhost",
                              status_dns="AC0G-B4-status.local")})
        r = rule_ka9q_web_target(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertNotIn("skipped", r.message)

    def _b4(self):
        return Coordination(radiods={
            "AC0G-B4": Radiod(id="AC0G-B4", host="localhost",
                              status_dns="AC0G-B4-status.local")})

    def test_orphan_env_file_fails(self):
        self._redirect_unit(None)
        d = self._env_dir({"OLD.env": "KA9Q_WEB_STATUS=old-status.local\n"})
        r = rule_ka9q_web_target(_make_view(self._b4()))
        self.assertEqual(r.severity, "fail")
        self.assertIn(str(d / "OLD.env"), r.message)
        self.assertIn("OLD", r.message)
        self.assertIn("smd install ka9q-web", r.message)

    def test_orphan_alongside_valid_env_still_fails(self):
        self._redirect_unit(None)
        self._env_dir({
            "AC0G-B4.env": "KA9Q_WEB_STATUS=AC0G-B4-status.local\n",
            "OLD.env": "KA9Q_WEB_STATUS=old-status.local\n"})
        r = rule_ka9q_web_target(_make_view(self._b4()))
        self.assertEqual(r.severity, "fail")
        self.assertIn("OLD", r.message)

    def test_env_files_without_status_skip_with_distinct_message(self):
        self._redirect_unit(None)
        self._env_dir({"AC0G-B4.env": "KA9Q_WEB_PORT=8081\n"})
        r = rule_ka9q_web_target(_make_view(self._b4()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("env files present", r.message)

    def test_harmonize_skips_when_no_env_files(self):
        self._redirect_unit(None)
        self._env_dir({})
        r = rule_ka9q_web_target(_make_view(self._coord()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_legacy_execstart_checked_when_no_env_file_names_status(self):
        self._redirect_unit(self._unit("stale-status.local"))
        self._env_dir({})
        r = rule_ka9q_web_target(_make_view(self._coord()))
        self.assertEqual(r.severity, "fail")

    def _unit(self, target: str) -> str:
        return (
            "[Service]\n"
            f"ExecStart=/usr/local/sbin/ka9q-web -m {target} -p 8081\n"
        )

    def test_pass_when_target_matches(self):
        self._redirect_unit(self._unit("AC0G-B4-status.local"))
        r = rule_ka9q_web_target(_make_view(self._coord()))
        self.assertEqual(r.severity, "pass")

    def test_fail_on_stale_target(self):
        self._redirect_unit(self._unit("B4-100-rx888mk2-status.local"))
        r = rule_ka9q_web_target(_make_view(self._coord()))
        self.assertEqual(r.severity, "fail")
        self.assertIn("B4-100-rx888mk2-status.local", r.message)
        # Remediation names the correct radiod and is copy-paste-able.
        self.assertIn("-m AC0G-B4-status.local", r.message)
        self.assertIn("smd install ka9q-web", r.message)
        self.assertNotIn("sed", r.message)
        self.assertEqual(r.affected, ["ka9q-web"])

    def test_skipped_when_unit_absent(self):
        self._redirect_unit(None)
        r = rule_ka9q_web_target(_make_view(self._coord()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_skipped_when_no_m_argument(self):
        self._redirect_unit(
            "[Service]\nExecStart=/usr/local/sbin/ka9q-web -p 8081\n")
        r = rule_ka9q_web_target(_make_view(self._coord()))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)

    def test_skipped_when_no_local_radiod(self):
        self._redirect_unit(self._unit("somewhere-status.local"))
        coord = Coordination(radiods={
            "remote": Radiod(id="remote-status.local", host="bee1.local"),
        })
        r = rule_ka9q_web_target(_make_view(coord))
        self.assertEqual(r.severity, "pass")
        self.assertIn("skipped", r.message)


class TestSinkBelowUpload(unittest.TestCase):
    """harmonize._sink_below_upload: the clients the sink switches hold below
    upload, read through `hs-uploader sink status --json` (Ruling 12), and
    only once the carry-over marker stands."""

    FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sink_status"

    def _call(self, *, marker, case=None):
        import io
        from contextlib import redirect_stderr
        import sigmond.harmonize as H
        from sigmond import sink_state as ss
        reads = []

        def read():
            reads.append(1)
            if case is None:
                return None
            with redirect_stderr(io.StringIO()):
                return ss.parse_status((self.FIXTURES / f"{case}.json").read_text())
        out = H._sink_below_upload(marker_stands=lambda: marker, read=read)
        return out, reads

    def test_no_marker_reads_nothing(self):
        out, reads = self._call(marker=False, case="psk-fill")
        self.assertIsNone(out)
        self.assertEqual(reads, [])

    def test_marker_reads_the_switches(self):
        out, reads = self._call(marker=True, case="psk-fill")
        self.assertEqual(out, {"psk-recorder"})
        self.assertEqual(reads, [1])
        out, _ = self._call(marker=True, case="site-off")
        self.assertIn("wspr-recorder", out)

    def test_an_unreadable_status_falls_back_to_part_1(self):
        out, reads = self._call(marker=True, case=None)
        self.assertIsNone(out)
        self.assertEqual(reads, [1])
