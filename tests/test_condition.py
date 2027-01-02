"""The station's condition in one word (sigmond.condition).

For a week the fleet's heartbeats all read INVALID, for file owners and old
component lists, while UACNJ had no receiver at all."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import pytest

from sigmond import condition
from sigmond.condition import judge
from sigmond.heartbeat_schema import BLOCK_NAMES

UP = {"radiod@A.service": {"state": "active"}}


def _dev(kind, state, **detail):
    return {"type": kind, "state": state, "detail": detail}


RX = _dev("rx888", "ok")


def _env(**verdicts):
    return {"blocks": {n: {"verdict": verdicts.get(n, "VALID"), "reason": "x"}
                       for n in BLOCK_NAMES}}


def _run(env=None, devices=(RX,), clients=None, services=UP, role="full"):
    return judge(env or _env(), devices=list(devices), clients=clients or {},
                 services=services, role=role)


def _doctor(*kinds):
    env = _env(doctor="INVALID")
    env["blocks"]["doctor"]["data"] = {"findings": [{"kind": k} for k in kinds]}
    return env


def _units(**ev):
    env = _env()
    env["blocks"]["resources"]["data"] = {"services": {"units": {
        "chirp-recorder@A.service": ev}}}
    return env


def test_a_healthy_station_works():
    r = _run()
    assert (r["verdict"], r["reason"], r["housekeeping"]) == ("WORKING", "no fault seen", [])


def test_housekeeping_never_changes_the_word():
    env = _doctor("ownership", "untracked", "drift", "detached", "sdr-recovered", "drift-unassessed")
    env["blocks"]["manifest"]["verdict"] = "INVALID"
    r = _run(env)
    assert r["verdict"] == "WORKING"
    assert r["housekeeping"] == ["detached", "drift", "drift-unassessed", "ownership",
                                 "sdr-recovered", "untracked", "release"]


def test_an_unknown_doctor_finding_is_not_housekeeping():
    r = _run(_doctor("ownership", "brand-new"))
    assert r["verdict"] == "ATTENTION" and r["reason"] == "doctor: brand-new"
    assert r["housekeeping"] == ["ownership"]


@pytest.mark.parametrize("devices,services,reason", [
    ([_dev("rx888", "absent")], UP, "RX888 missing"),
    ([_dev("rx888", "bootloader")], UP, "RX888 stuck before it starts"),
    ([RX], {"radiod@A.service": {"state": "inactive"}}, "radiod not running"),
])
def test_no_receiver_or_no_radiod_is_not_recording(devices, services, reason):
    r = _run(_env(integrity="INVALID"), devices, services=services)
    assert (r["verdict"], r["reason"]) == ("NOT_RECORDING", reason)


def test_a_spare_configured_card_that_is_absent_does_not_stop_a_station():
    assert _run(devices=[RX, _dev("rx888", "absent")])["verdict"] == "WORKING"


def test_one_radiod_of_two_keeps_it_recording():
    s = dict(UP, **{"radiod@B.service": {"state": "inactive"}})
    assert _run(services=s)["verdict"] == "WORKING"


@pytest.mark.parametrize("dev,reason", [
    (_dev("magnetometer", "fault"), "magnetometer not working"),
    (_dev("magnetometer", "absent", seen_before=True), "magnetometer missing"),
    (_dev("gpsdo", "unlocked"), "GPS clock not locked"),
    (_dev("ts1", "unlocked"), "TS-1 not locked"),
])
def test_a_lost_instrument_needs_attention(dev, reason):
    r = _run(devices=[RX, dev])
    assert (r["verdict"], r["reason"]) == ("ATTENTION", reason)


@pytest.mark.parametrize("dev", [
    _dev("magnetometer", "absent"), _dev("magnetometer", "absent", seen_before=False),
    _dev("magnetometer", "unknown"), _dev("gpsdo", "unknown"), _dev("kiwisdr", "unknown")])
def test_one_never_fitted_or_not_known_does_not(dev):
    assert _run(devices=[RX, dev])["verdict"] == "WORKING"


def test_a_slow_receiver_records_and_needs_attention():
    assert _run(devices=[_dev("rx888", "fault")])["verdict"] == "ATTENTION"


@pytest.mark.parametrize("block,reason", [
    ("gaps", "lost samples in the last hour"), ("integrity", "lost samples in the last hour"),
    ("timing", "sources of time disagree"), ("uploads", "uploads given up"),
    ("resources", "out of disk or memory")])
def test_each_block_that_found_a_fault_needs_attention(block, reason):
    r = _run(_env(**{block: "INVALID"}))
    assert (r["verdict"], r["reason"]) == ("ATTENTION", reason)


@pytest.mark.parametrize("ev,reason", [
    ({"memcg_oom": 1}, "chirp-recorder killed for memory"),
    ({"auto_restarts": 4}, "chirp-recorder keeps restarting")])
def test_a_service_that_keeps_dying_needs_attention(ev, reason):
    assert _run(_units(**ev))["reason"] == reason
    assert _run(_units(auto_restarts=3, peak_pct=99.0))["verdict"] == "WORKING"


def test_a_login_prompt_may_restart():
    env = _units()
    env["blocks"]["resources"]["data"]["services"]["units"] = {
        "serial-getty@ttyS0.service": {"auto_restarts": 90}}
    assert _run(env)["verdict"] == "WORKING"


def test_a_failed_client_needs_attention():
    assert _run(clients={"hfdl-recorder": "failed", "x": "inactive"})["reason"] == "hfdl-recorder failed"


def test_what_could_not_be_checked_is_named():
    r = _run(_env(uploads="INDETERMINATE", versions="INDETERMINATE"))
    assert (r["verdict"], r["reason"]) == ("WORKING", "no fault seen; not checked: uploads")


def test_no_sign_of_a_receiver_or_radiod_is_unknown():
    assert _run(devices=[], services={})["verdict"] == "UNKNOWN"
    assert _run(devices=[_dev("rx888", "unknown")], services={})["verdict"] == "UNKNOWN"
    assert _run(devices=[])["verdict"] == "WORKING"      # radiod runs


@pytest.mark.parametrize("env", [{}, {"blocks": None}, {"blocks": {"doctor": 3, "resources": {"data": []}}}])
def test_a_broken_envelope_never_raises(env):
    assert judge(env, devices=[None, 3, {}], clients=None, services=None)["verdict"] == "UNKNOWN"


def test_the_reason_is_one_the_public_board_prints():
    # wsprdaemon-server sigmondb/status_shape.py
    clients = {f"client-{i}.é/x": "failed" for i in range(20)}
    r = _run(_env(timing="INVALID", uploads="INDETERMINATE"), clients=clients)
    assert re.fullmatch(r"[A-Za-z0-9 ,:;()_+-]{1,120}", r["reason"])
    assert r["reason"].startswith("sources of time disagree") and "more)" in r["reason"]
    assert all(re.fullmatch(r"[A-Z_]{1,16}", c) for c in condition.CONDITIONS)
