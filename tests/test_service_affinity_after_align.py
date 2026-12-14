"""AC0G-B4, 2026-12-13: `smd admin diag cpu-affinity` showed
timestd-authority-manager.service and hamsci-physics-vtec.service on CPUs
0-13 (radiod's pair included) while every other hf-timestd unit had 0-11.

Both units sit in AFFINITY_UNITS (since v3.96, 2026-11-26).  They came in
through `smd align` at v3.96: the authority manager as a new declared unit,
hamsci-physics-vtec as the move from timestd-vtec.  Align enables and starts
such units but never wrote the CPU drop-ins; only `smd apply` and
`smd admin diag cpu-affinity --apply` did, and nothing on B4 had run them
since.  Align's bring-up now runs
`smd admin diag cpu-affinity --apply --services` after the declared units,
which writes the non-radiod drop-ins and applies them to running units.
"""
import subprocess
import types
from pathlib import Path
from unittest import mock

import pytest

from tests.test_align_cli import smd


def test_both_units_are_in_the_map():
    from sigmond.cpu import AFFINITY_UNITS
    assert AFFINITY_UNITS["timestd-authority-manager.service"] == "other"
    assert AFFINITY_UNITS["hamsci-physics-vtec.service"] == "other"


def test_parser_takes_services_with_apply():
    a = smd._build_parser().parse_args(
        ["admin", "diag", "cpu-affinity", "--apply", "--services"])
    assert a.apply and a.services


def _bringup(tmp_path, *, child_rc=0):
    order = []

    def fake_align_run(argv, *, run, timeout, action, **kw):
        argv = list(argv)
        order.append(argv)
        rc = child_rc if "cpu-affinity" in argv else 0
        return subprocess.CompletedProcess(argv, rc, "drop-ins written\n", "")

    def declared(base, **kw):
        order.append("declared units")
        return []

    with mock.patch.object(smd, "_align_run", fake_align_run), \
            mock.patch.object(smd, "_align_device_steps", lambda **kw: []), \
            mock.patch.object(smd, "_align_declared_units_steps", declared), \
            mock.patch.object(smd, "_cpu_freq_policy_wanted",
                              lambda topo: (False, "")):
        steps = smd._align_bringup(run=None, say=lambda *_: None,
                                   base=str(tmp_path), host_uploads=False)
    return order, steps


AFF = ["admin", "diag", "cpu-affinity", "--apply", "--services"]


def test_align_bringup_pins_services_after_the_declared_units(tmp_path):
    order, steps = _bringup(tmp_path)
    at = [i for i, a in enumerate(order) if a != "declared units" and a[2:] == AFF]
    assert len(at) == 1
    assert order.index("declared units") < at[0]
    (step,) = [s for s in steps if s.component == "cpu affinity"]
    assert step.outcome == "ran" and "drop-ins written" in step.detail


def test_a_failed_pin_never_holds_the_bringup(tmp_path):
    order, steps = _bringup(tmp_path, child_rc=1)
    (step,) = [s for s in steps if s.component == "cpu affinity"]
    assert step.outcome == "ran" and "not applied" in step.detail
    assert steps[-1].component == "doctor --fix"


def _plan(radiod, other):
    from sigmond.cpu import AffinityPlan
    return AffinityPlan(radiod=radiod, other_cpus=set(other))


def _diag(monkeypatch, plan, *, wrote=True):
    calls = []
    monkeypatch.setattr(smd, "_need_root", lambda *a: False)
    monkeypatch.setattr(smd, "_load_topology", lambda p: {"cpu_affinity": {}})
    monkeypatch.setattr(smd, "_compute_affinity_plan", lambda ca=None: plan)
    monkeypatch.setattr(smd, "_ensure_other_affinity_drop_ins",
                        lambda ca=None: calls.append(ca) or wrote)
    monkeypatch.setattr(smd, "_write_affinity_drop_in",
                        lambda *a, **k: pytest.fail("touched a radiod drop-in"))
    monkeypatch.setattr("sigmond.cpu.build_affinity_report",
                        lambda *a, **k: pytest.fail("built the full report"))
    args = smd._build_parser().parse_args(
        ["admin", "diag", "cpu-affinity", "--apply", "--services"])
    return smd.cmd_diag_cpu_affinity(args), calls


def test_services_mode_writes_only_the_service_drop_ins(monkeypatch, capsys):
    rc, calls = _diag(monkeypatch, _plan({"radiod@b4.service": {12, 13}}, range(12)))
    assert rc == 0 and calls == [{}]
    assert "0-11" in capsys.readouterr().out


def test_services_mode_without_a_local_radiod_writes_nothing(monkeypatch):
    rc, calls = _diag(monkeypatch, _plan({}, range(14)))
    assert rc == 0 and calls == []


def test_services_mode_refuses_a_radiod_with_no_core(monkeypatch):
    rc, calls = _diag(monkeypatch, _plan({"radiod@b4.service": set()}, range(14)))
    assert rc == 1 and calls == []


def test_services_needs_apply(monkeypatch):
    monkeypatch.setattr(smd, "_load_topology", lambda p: {})
    args = smd._build_parser().parse_args(
        ["admin", "diag", "cpu-affinity", "--services"])
    assert smd.cmd_diag_cpu_affinity(args) == 1
