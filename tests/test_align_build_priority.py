"""align's builds yield to radiod (KPH2, 2026-12-24 14:17:50Z: while align
built hamsci-physics, ka9q-radio and jt9-decode, the old radiod lost 15 FFT
blocks; Rob's report, bus 20261225T005135Z).  `smd align --apply` lowers its
own priority before any step, so every build it starts inherits it: nice 19,
best-effort I/O at its lowest level, and only the services' CPUs, never
radiod's."""
from __future__ import annotations

import io
import contextlib
from types import SimpleNamespace
from unittest import mock

from tests.test_align_cli import smd


def _run(status, detail=None, *, euid=0, setaff_raises=None):
    calls = SimpleNamespace(aff=[], prio=[], ionice=[])

    def setaff(pid, cpus):
        if setaff_raises:
            raise setaff_raises
        calls.aff.append((pid, set(cpus)))

    def run(cmd, **kw):
        calls.ionice.append(list(cmd))
        return mock.Mock(returncode=0, stdout="", stderr="")

    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        smd._align_yield_to_radiod(
            service_cpu_set=lambda: (status, detail),
            setaffinity=setaff, setpriority=lambda *a: calls.prio.append(a),
            run=run, euid=euid, pid=4242)
    return calls, out.getvalue()


def test_builds_run_on_the_services_cpus_niced_with_low_io():
    plan = SimpleNamespace(other_cpus={0, 1, 2, 3, 8, 9})
    calls, out = _run("ok", plan)
    assert calls.aff == [(0, {0, 1, 2, 3, 8, 9})]
    assert calls.prio and calls.prio[0][-1] == 19
    assert calls.ionice == [["ionice", "-c2", "-n7", "-p", "4242"]]
    assert "0-3,8-9" in out


def test_no_local_radiod_still_nices_but_pins_nothing():
    calls, out = _run("skip", "no local radiod on this host")
    assert calls.aff == []
    assert calls.prio and calls.ionice


def test_a_plan_error_pins_nothing_and_says_so():
    calls, out = _run("error", "the CPU plan gives the services no cores")
    assert calls.aff == []
    assert calls.prio
    assert "no cores" in out


def test_an_affinity_failure_never_stops_the_align():
    plan = SimpleNamespace(other_cpus={0, 1})
    calls, out = _run("ok", plan, setaff_raises=OSError("EINVAL"))
    assert calls.prio and calls.ionice


def test_not_root_changes_nothing():
    plan = SimpleNamespace(other_cpus={0, 1})
    calls, out = _run("ok", plan, euid=1000)
    assert calls.aff == [] and calls.prio == [] and calls.ionice == []


def test_apply_yields_before_any_step():
    order = []
    with mock.patch.object(smd, "_align_yield_to_radiod", lambda **kw: order.append("yield")), \
         mock.patch.object(smd, "_align_station_sink", lambda: order.append("sink")), \
         mock.patch.object(smd, "_align_apply", lambda args: order.append("apply") or 0), \
         mock.patch.object(smd, "_align_station_uploader", lambda: None), \
         mock.patch.object(smd, "_align_refresh_drift", lambda args: None):
        smd.cmd_align(SimpleNamespace(apply=True))
    assert order[0] == "yield" and "apply" in order
