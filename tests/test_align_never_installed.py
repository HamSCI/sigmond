"""`smd align` starts no unit of a component whose installer never ran.

W0WWV, 2026-12-14: after `smd align`, meteor-scatter@W0WWV ran and failed
217/USER: the user meteorscat did not exist, because meteor-scatter's
installer had never run there.  `smd install meteor-scatter --yes
--no-pull`, then `smd config init meteor-scatter`, fixed it by hand.

align does not install a component whose checkout already stands (only a
missing checkout gets its installer, `_align_install_missing`), and its
declared-units step already enables nothing whose user or executable is
missing (`installer.unit_not_ready`).  Two align paths turned units on
without that check: the routing step, whose `systemctl restart` starts an
instance that was not running, and the device step's `enable --now`.  Both
now refuse such a unit and name the fix.

The fixture: topology enables meteor-scatter, an instance unit exists, and
its unit names User=meteorscat, a user this host does not have.
"""

import subprocess
from unittest import mock

import pytest

from sigmond import installer
from sigmond import uniform_routing as R
from tests.test_uniform_routing import Rig

UNIT = "meteor-scatter@W0WWV.service"
UNIT_TEXT = ("[Service]\nUser=meteorscat\nGroup=meteorscat\n"
             "ExecStart=/opt/git/sigmond/meteor-scatter/venv/bin/python3 -m x\n")


def never_installed(unit):
    """installer.unit_not_ready for the W0WWV fixture."""
    return (["user meteorscat does not exist yet"]
            if unit.startswith("meteor-scatter@") else [])


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    r.env("meteor-scatter", "W0WWV", METEOR_SCATTER_USE_HS_UPLOADER="1")
    return r


def run(rig, **kw):
    return R.migrate_routing(
        type("T", (), {"enabled_components": lambda self, only=None:
                       ["wspr-recorder", "meteor-scatter"]})(),
        lowered=frozenset(), apply=True, etc=rig.etc,
        instance_units=rig.instance_units, show=rig.show,
        restart=rig.restart, **kw)


def test_routing_never_starts_a_never_installed_instance(rig):
    res = run(rig, not_ready=never_installed)
    assert all(UNIT not in batch for batch in rig.restarts)
    assert res.not_ready == [(UNIT, "user meteorscat does not exist yet")]
    assert not res.ok                      # align's routing step reads failed
    text = "\n".join(res.lines())
    assert "ERROR" in text and UNIT in text
    assert "smd install meteor-scatter --yes" in text


def test_routing_still_restarts_an_installed_instance(rig):
    res = run(rig, not_ready=lambda unit: [])
    assert rig.restarts == [[UNIT]] and res.ok


def test_the_routing_command_passes_the_readiness_check(monkeypatch):
    from sigmond.commands import uploader
    seen = {}

    def fake(topology, **kw):
        seen.update(kw)
        return R.RoutingResult(applied=True)
    monkeypatch.setattr(R, "migrate_routing", fake)
    monkeypatch.setattr(uploader, "_step_roots",
                        lambda: type("Roots", (), {"topology": "/nonexistent",
                                                   "etc": "/nonexistent"})())
    monkeypatch.setattr("sigmond.topology.load_topology", lambda p: None)
    uploader._migrate(frozenset(), apply=True)
    assert callable(seen.get("not_ready"))
    with mock.patch.object(installer, "_user_exists", return_value=False):
        def fake_run(argv, **kw):
            return subprocess.CompletedProcess(argv, 0, UNIT_TEXT, "")
        monkeypatch.setattr(uploader, "_lever_systemctl", fake_run)
        uploader._migrate(frozenset(), apply=True)
        assert "user meteorscat does not exist yet" in seen["not_ready"](UNIT)


def test_align_device_step_enables_no_never_installed_unit():
    """The device step's `enable --now`, with a unit whose user is missing."""
    from tests import test_align_device_gate as g
    sysd = g.FakeSystemd(enabled=(), active=())
    real = sysd.__call__

    def with_cat(argv, **kw):
        argv = list(argv)
        if argv[:2] == ["systemctl", "cat"] and argv[-1] == "mag-recorder.service":
            sysd.calls.append(argv)
            return subprocess.CompletedProcess(
                argv, 0, "[Service]\nUser=magrec\nExecStart=/bin/true\n", "")
        return real(argv, **kw)
    lines = []
    with mock.patch.object(installer, "_user_exists",
                           side_effect=lambda u: u != "magrec"), \
         mock.patch("sigmond.hardware.hardware_ready", return_value=True), \
         mock.patch("sigmond.drift.devices.gated_components",
                    return_value={"mag-recorder": g.MAG}), \
         mock.patch("sigmond.drift.devices.record_sighting"), \
         mock.patch("sigmond.drift.build_report.topology_enabled",
                    return_value={"mag-recorder": True}), \
         mock.patch("sigmond.drift.units.excepted_units",
                    return_value=(set(), None)), \
         mock.patch("sigmond.catalog.load_catalog", return_value={}), \
         mock.patch("sigmond.lifecycle.resolve_units", return_value=[
             type("U", (), {"unit": "mag-recorder.service", "orphaned": False})()]):
        g.smd._align_follow_devices(True, say=lines.append, start=True, run=with_cat)
    assert ["systemctl", "enable", "--now", "mag-recorder.service"] not in sysd.calls
    text = "\n".join(lines)
    assert "user magrec does not exist yet" in text
    assert "smd install mag-recorder --yes" in text


def test_the_refusal_holds_on_the_next_run_until_installed(rig):
    """Review of 96ff95b, #7: the first run routes the env; the next finds
    the unit already routed and must still read failed."""
    run(rig, not_ready=never_installed)
    again = run(rig, not_ready=never_installed,
                unit_state=lambda unit: ("inactive", None))
    assert UNIT in again.already
    assert again.not_ready == [(UNIT, "user meteorscat does not exist yet")]
    assert not again.ok
    assert all(UNIT not in batch for batch in rig.restarts)


def test_an_already_routed_running_unit_is_not_judged(rig):
    run(rig, not_ready=lambda u: [])
    again = run(rig, not_ready=never_installed,
                unit_state=lambda unit: ("active", None))
    assert again.not_ready == [] and again.ok


def test_once_installed_the_next_run_reads_ok(rig):
    run(rig, not_ready=never_installed)
    again = run(rig, not_ready=lambda u: [],
                unit_state=lambda unit: ("inactive", None))
    assert again.ok and again.not_ready == []
