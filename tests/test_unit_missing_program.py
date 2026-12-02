"""A sigmond unit must never outlive the program it runs.

AC0G-B2, 2026-12-01: main's align retired sigmond-t6-stuck-watchdog (its
units and its /usr/local/sbin link).  The checkout then went back to
v3.95.3, whose align copied the two unit files in again and enabled the
timer, but only install.sh makes the helper link.  The service failed
every five minutes with 203/EXEC, and the drift report said nothing.

Two guards here:

* the drift report faults an enabled sigmond unit whose ExecStart program
  is missing, and names the fix;
* every sigmond unit a commit deleted from systemd/ sits in RETIRED_OWN, so
  align retires it on the stations that still carry it.
"""

import subprocess
from pathlib import Path

import pytest

from sigmond import unit_moves as um
from sigmond.drift import units
from tests.test_unit_moves import NOW, FakeSystemd

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def env(tmp_path):
    base = tmp_path / "git"
    base.mkdir()
    repo = tmp_path / "sigmond"
    (repo / "systemd").mkdir(parents=True)
    (repo / "bin").mkdir()
    ud = tmp_path / "units"
    ud.mkdir()
    sbin = tmp_path / "sbin"
    sbin.mkdir()
    return base, repo, ud, sbin


def _pair(repo, ud, sbin, stem, *, ship=True, install=True, program=None):
    """A timer and its oneshot service, shipped and installed alike."""
    prog = program or str(sbin / stem)
    timer = "[Unit]\n[Timer]\nOnUnitActiveSec=300\n[Install]\nWantedBy=timers.target\n"
    service = f"[Unit]\n[Service]\nType=oneshot\nExecStart={prog} --tick\n"
    for d, on in ((repo / "systemd", ship), (ud, install)):
        if on:
            (d / f"{stem}.timer").write_text(timer)
            (d / f"{stem}.service").write_text(service)


def _items(env, enabled=lambda n: True, **kw):
    base, repo, ud, _ = env
    return units.unit_items(base, {}, sigmond_repo=repo, unit_dir=ud,
                            is_enabled=enabled, service_active=lambda s: False,
                            template_instances=lambda t: 0, **kw)


def _missing(items):
    return [i for i in items if "program" in i.detail]


def test_an_enabled_timer_whose_service_program_is_missing_faults(env):
    # mutation check: drop the missing-program pass, and B2 reads clean
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y")
    (repo / "bin" / "sigmond-y").write_text("#!/bin/sh\n")
    got = _missing(_items(env, enabled=lambda n: n == "sigmond-y.timer"))
    assert [(i.kind, i.severity, i.subject) for i in got] == [
        ("unit", "fault", "sigmond-y.timer")]
    assert str(sbin / "sigmond-y") in got[0].detail
    assert "sigmond-y.service" in got[0].detail
    # install.sh links bin/<name>; the fix names that exact link.
    assert got[0].fix == f"ln -sf {repo}/bin/sigmond-y {sbin}/sigmond-y"


def test_a_present_program_raises_nothing(env):
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y")
    (repo / "bin" / "sigmond-y").write_text("#!/bin/sh\n")
    (sbin / "sigmond-y").symlink_to(repo / "bin" / "sigmond-y")
    assert _missing(_items(env)) == []


def test_a_dangling_program_link_faults(env):
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y")
    (sbin / "sigmond-y").symlink_to(repo / "bin" / "gone")
    got = _missing(_items(env, enabled=lambda n: n.endswith(".timer")))
    assert [i.subject for i in got] == ["sigmond-y.timer"]
    # Nothing in the checkout to link: install.sh is the fix.
    assert got[0].fix == f"bash {repo}/install.sh"


def test_a_disabled_unit_raises_nothing(env):
    # A unit installed but off runs nothing, so a missing program costs nothing.
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y")
    assert _missing(_items(env, enabled=lambda n: False)) == []


def test_an_enabled_service_is_checked_itself(env):
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y")
    (ud / "sigmond-y.timer").unlink()
    (repo / "systemd" / "sigmond-y.timer").unlink()
    got = _missing(_items(env, enabled=lambda n: n == "sigmond-y.service"))
    assert [i.subject for i in got] == ["sigmond-y.service"]


def test_a_timer_names_its_service_with_unit(env):
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-z")
    (ud / "sigmond-y.timer").write_text("[Timer]\nUnit=sigmond-z.service\n")
    (repo / "systemd" / "sigmond-y.timer").write_text("[Timer]\nUnit=sigmond-z.service\n")
    got = _missing(_items(env, enabled=lambda n: n == "sigmond-y.timer"))
    assert [i.subject for i in got] == ["sigmond-y.timer"]
    assert "sigmond-z.service" in got[0].detail


def test_an_exec_prefix_does_not_hide_the_path(env):
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y", program=f"-!{sbin}/sigmond-y")
    got = _missing(_items(env, enabled=lambda n: n.endswith(".timer")))
    assert [i.subject for i in got] == ["sigmond-y.timer"]


def test_a_unit_this_sigmond_no_longer_ships_names_disable(env):
    # The B2 shape had RETIRED_OWN not listed it: nobody ships the unit, so
    # the fix is to switch it off, never to link a program that is gone.
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y", ship=False)
    got = _missing(_items(env, enabled=lambda n: n == "sigmond-y.timer", retired=()))
    assert [i.subject for i in got] == ["sigmond-y.timer"]
    assert got[0].fix == "systemctl disable --now sigmond-y.timer"
    assert "no longer ships" in got[0].detail


def test_a_retired_unit_is_left_to_the_retire_fault(env):
    # unit_moves.drift_items already faults it, fixed by smd align --apply.
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-y", ship=False)
    retired = (um.UnitRetire("sigmond", ("sigmond-y.timer", "sigmond-y.service")),)
    assert _missing(_items(env, retired=retired)) == []


def test_another_components_unit_is_not_sigmonds(env):
    # sigmond-rac ships sigmond-rac-*: its own install governs them.
    base, repo, ud, sbin = env
    _pair(repo, ud, sbin, "sigmond-rac-x", ship=False)
    (base / "sigmond-rac").mkdir()
    (base / "sigmond-rac" / "deploy.toml").write_text(
        '[systemd]\nunits = ["sigmond-rac-x.service", "sigmond-rac-x.timer"]\n')
    assert _missing(_items(env, retired=())) == []


def test_b2_today_reads_as_a_fault(env):
    # The exact B2 state on v3.95: sigmond ships the pair, align copied the
    # unit files and enabled the timer, the sbin link is gone.
    base, repo, ud, sbin = env
    stem = "sigmond-t6-stuck-watchdog"
    _pair(repo, ud, sbin, stem)
    (repo / "bin" / stem).write_text("#!/usr/bin/env python3\n")
    got = _missing(_items(env, enabled=lambda n: n == f"{stem}.timer", retired=()))
    assert [(i.severity, i.subject, i.fix) for i in got] == [
        ("fault", f"{stem}.timer", f"ln -sf {repo}/bin/{stem} {sbin}/{stem}")]


# --- the retire itself, in the B2 shape ---------------------------------------

def _b2_units(tmp_path):
    """B2's /etc/systemd/system: both unit files as regular copies, the
    timer's wants-link, no helper link anywhere."""
    ud = tmp_path / "units"
    (ud / "timers.target.wants").mkdir(parents=True)
    for u in ("sigmond-t6-stuck-watchdog.timer", "sigmond-t6-stuck-watchdog.service"):
        (ud / u).write_text("[Unit]\n# copied by smd align (v3.95)\n")
    (ud / "timers.target.wants" / "sigmond-t6-stuck-watchdog.timer").symlink_to(
        ud / "sigmond-t6-stuck-watchdog.timer")
    return ud


def _own_t6():
    return next(r for r in um.RETIRED_OWN if "sigmond-t6-stuck-watchdog.timer" in r.units)


def test_v396_dry_run_names_the_t6_retire(tmp_path):
    ud = _b2_units(tmp_path)
    fake = FakeSystemd({"sigmond-t6-stuck-watchdog.timer": ("enabled", "active"),
                        "sigmond-t6-stuck-watchdog.service": ("static", "failed")})
    step = um.apply_retire(_own_t6(), apply=False, unit_dir=ud,
                           backup_dir=tmp_path / "bak", run=fake, now=NOW)
    assert step.outcome == "would retire"
    assert "stop and disable sigmond-t6-stuck-watchdog.timer" in step.detail
    assert "disable and clear sigmond-t6-stuck-watchdog.service" in step.detail
    assert not [c for c in fake.calls if c[1] in ("stop", "disable", "daemon-reload")]


def test_v396_apply_clears_b2s_t6_watchdog(tmp_path):
    ud = _b2_units(tmp_path)
    fake = FakeSystemd({"sigmond-t6-stuck-watchdog.timer": ("enabled", "active"),
                        "sigmond-t6-stuck-watchdog.service": ("static", "failed")})
    step = um.apply_retire(_own_t6(), apply=True, unit_dir=ud,
                           backup_dir=tmp_path / "bak", run=fake, now=NOW)
    assert step.outcome == "retired", step.detail
    flat = [" ".join(c) for c in fake.calls]
    assert flat.index("systemctl stop sigmond-t6-stuck-watchdog.timer") \
        < flat.index("systemctl reset-failed sigmond-t6-stuck-watchdog.service")
    assert "systemctl disable sigmond-t6-stuck-watchdog.timer" in flat
    assert flat[-1] == "systemctl daemon-reload"
    assert not list(ud.glob("sigmond-t6-stuck-watchdog.*"))
    assert not (ud / "timers.target.wants" / "sigmond-t6-stuck-watchdog.timer").is_symlink()
    assert sorted(p.name.split(".2026")[0] for p in (tmp_path / "bak").iterdir()) == [
        "sigmond-t6-stuck-watchdog.service", "sigmond-t6-stuck-watchdog.timer"]


# --- the list keeps up with the tree ------------------------------------------

def _deleted_own_units() -> set:
    """Every systemd/sigmond-*.{service,timer} a commit on this checkout's
    history deleted and the tree does not ship again."""
    try:
        cp = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "log", "--diff-filter=D", "--name-only",
             "--format=", "HEAD", "--", "systemd/sigmond-*.service",
             "systemd/sigmond-*.timer"],
            capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("git not available")
    if cp.returncode != 0:
        pytest.skip("not a git checkout")
    gone = {Path(p).name for p in cp.stdout.split() if p}
    return {u for u in gone if not (REPO_ROOT / "systemd" / u).exists()}


def test_every_unit_sigmond_dropped_is_retired():
    # mutation check: drop the t6 entry from RETIRED_OWN, and this fails.
    # A release that deletes a sigmond unit must also retire it, or every
    # station that ran it keeps it (or, as on B2, keeps it without its program).
    retired = {u for r in um.RETIRED_OWN for u in r.units}
    missing = sorted(_deleted_own_units() - retired)
    assert not missing, (f"{', '.join(missing)} left systemd/ but not RETIRED_OWN "
                         "(lib/sigmond/unit_moves.py)")
