"""sigmond knows chirp-recorder (Task 19)."""
import argparse
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from sigmond import bringup, cpu, instance, instance_rekey, lifecycle  # noqa: E402
from sigmond.catalog import load_catalog, load_profiles  # noqa: E402


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader(
        "smd_under_test_chirp", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


smd = _load_smd()


def test_catalog_entry():
    c = load_catalog()["chirp-recorder"]
    assert c.contract == "0.8" and "hamsci-dsp" in c.requires
    assert c.repo == "https://github.com/HamSCI/chirp-recorder"
    assert list(c.uses) == ["ka9q-python", "hamsci-dsp"]
    assert c.install_script == "/opt/git/sigmond/chirp-recorder/scripts/install.sh"
    assert c.start_priority == 200


def test_it_replaces_codar_sounder_in_every_profile():
    # v3.100 (Michael, 2026-12-21): codar-sounder deprecated; chirp-recorder
    # takes its place in the dasi2 and client profiles.
    profiles = load_profiles()
    for name in ("dasi2", "client"):
        assert "chirp-recorder" in profiles[name].clients, name
    for name, prof in profiles.items():
        assert "codar-sounder" not in prof.clients, name
        assert "codar-sounder" not in prof.optional, name


def test_bringup_configures_it_once_per_receiver():
    # chirp-recorder's `config init` refuses without an instance, so bring-up
    # never runs the bare per-client init for it; each reporter gets one,
    # and a refusal (no CODAR transmitter in range) does not fail bring-up.
    prof = load_profiles()["dasi2"]
    plan = bringup.build_plan(prof, local_radiod=True, reporter="AC0G/B4")
    chirp = [s for s in plan.steps if "chirp-recorder" in " ".join(s.argv)
             and s.kind == "config"]
    assert [list(s.argv) for s in chirp] == [
        ["smd", "config", "init", "chirp-recorder", "AC0G-B4",
         "--non-interactive"]]
    assert chirp[0].may_fail
    assert not any(s.check == "configured:chirp-recorder" for s in plan.steps)


def test_affinity_keeps_it_off_radiod_cores():
    assert cpu.AFFINITY_UNITS["chirp-recorder@.service"] == "other"


def test_reporter_keyed_where_it_matters():
    assert "chirp-recorder" in instance_rekey.CLIENTS
    assert "chirp-recorder" not in lifecycle.CONFIG_RADIOD_DEFAULTS
    assert "chirp-recorder" not in instance._TEMPLATED_RECORDER_CLIENTS
    assert "chirp-recorder" not in bringup._REPORTER_KEYED


def test_watch_has_a_chirp_target():
    p = smd._build_parser()
    ns = p.parse_args(["watch", "chirp"])
    assert ns.watch_target == "chirp"


def test_watch_chirp_dispatches_to_the_codar_view():
    argv = ["smd", "watch", "chirp"]
    with mock.patch.object(sys, "argv", argv), \
         mock.patch.object(smd, "cmd_codar_watch", return_value=7) as view:
        assert smd.main() == 7
    assert view.call_count == 1


# One record with the keys chirp-recorder's physics JsonlWriter writes
# (src/chirp_recorder/physics/output.py).
REAL_RECORD = {
    "timestamp": "2026-11-19T12:00:00+00:00", "client": "chirp-recorder",
    "radiod_id": "b4-rx888", "radiod_status_dns": "b4-status.local",
    "station_id": "DUCK", "oblique_freq_hz": 4463000,
    "sweep_rate_hz_per_s": -25730.0, "coherent_seconds": 30.0,
    "peak_index": 0, "peak_count": 1, "mode_layer": "F2", "snr_db": 12.5,
    "group_range_km": 812.4, "ground_distance_km": 600.1,
    "virtual_height_km": 310.2,
}


def _run_view(watch_target, tree, instance="AC0G-B4", config=None, extra=()):
    """Run cmd_codar_watch against a fixture tree; tree maps a path under
    the fake root to the day-file directory.  Returns (rc, text)."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        d = time.gmtime()
        day = (root / tree.lstrip("/") / "DUCK" / f"{d.tm_year:04d}"
               / f"{d.tm_mon:02d}" / f"{d.tm_mday:02d}.jsonl")
        day.parent.mkdir(parents=True)
        day.write_text("")
        for e in extra:
            (root / e.lstrip("/")).mkdir(parents=True, exist_ok=True)
        if config:
            cfg = root / "etc/chirp-recorder/AC0G-B4.toml"
            cfg.parent.mkdir(parents=True)
            cfg.write_text(config.replace("@ROOT@", str(root)))

        class P(type(Path())):
            def __new__(cls, *a, **k):
                return super().__new__(cls, *[
                    str(root) + x if str(x).startswith(
                        ("/var/lib/", "/etc/chirp-recorder")) else x
                    for x in a], **k)

        ticks = []

        def fake_sleep(_s):
            if not ticks:
                ticks.append(1)
                day.write_text(json.dumps(REAL_RECORD) + "\n")
            else:
                raise KeyboardInterrupt

        out = io.StringIO()
        ns = argparse.Namespace(instance=instance, recent=0, verbose=False,
                                watch_target=watch_target)
        with mock.patch.object(smd, "Path", P), \
             mock.patch.object(smd.time, "sleep", fake_sleep), \
             mock.patch.object(smd.os, "geteuid", lambda: 0), \
             contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = smd.cmd_codar_watch(ns)
        return rc, out.getvalue()


def _assert_sees_record(rc, text):
    assert rc == 130, text
    assert "chirp-recorder" in text
    assert "DUCK" in text and "peaks=  1" in text and "F2" in text


def test_view_reads_a_chirp_physics_jsonl_fixture():
    _assert_sees_record(*_run_view(
        "chirp", "/var/lib/chirp-recorder/AC0G-B4/physics"))


def test_codar_view_falls_back_to_chirp_when_codar_root_is_gone():
    # codar-sounder retired: no /var/lib/codar-sounder, chirp tree present.
    _assert_sees_record(*_run_view(
        "codar", "/var/lib/chirp-recorder/AC0G-B4/physics", instance=None))


def test_codar_view_stays_on_codar_while_its_root_exists():
    rc, text = _run_view(
        "codar", "/var/lib/chirp-recorder/AC0G-B4/physics",
        extra=("/var/lib/codar-sounder",))
    assert rc == 1 and "codar-sounder" in text


def test_view_honours_a_configured_output_dir():
    _assert_sees_record(*_run_view(
        "chirp", "/var/lib/elsewhere/physics",
        config='[paths]\noutput_dir = "@ROOT@/var/lib/elsewhere"\n'))


# -- v3.100: codar-sounder deprecated ---------------------------------------

def test_codar_sounder_is_deprecated_and_keeps_its_data():
    from sigmond.catalog import load_deprecated
    dep = load_deprecated()["codar-sounder"]
    assert dep.replaced_by == ("chirp-recorder",)
    assert dep.purge_on_remove is False
    assert dep.install_replacement is True
    assert "codar-sounder" not in load_catalog()
    # The older blocks keep their full purge and install nothing.
    for name in ("ka9q-update", "wsprdaemon-client"):
        assert load_deprecated()[name].purge_on_remove is True
        assert load_deprecated()[name].install_replacement is False


def test_replacements_due_only_where_topology_enables_the_old_name():
    from sigmond.catalog import load_deprecated, replacements_due
    dep = load_deprecated()
    assert replacements_due({"codar-sounder", "hf-timestd"}, dep) == {
        "chirp-recorder": "codar-sounder"}
    assert replacements_due({"hf-timestd"}, dep) == {}
    # wsprdaemon-client does not ask for its replacement.
    assert replacements_due({"wsprdaemon-client"}, dep) == {}


def test_align_installs_chirp_recorder_where_codar_runs():
    from sigmond import align
    install, why = align.missing_decision(
        "chirp-recorder", enabled={"codar-sounder"}, install_missing=False,
        replacing={"chirp-recorder": "codar-sounder"})
    assert install and "replaces codar-sounder" in why
    install, _ = align.missing_decision(
        "chirp-recorder", enabled=set(), install_missing=False, replacing={})
    assert not install


def test_align_missing_notes_reads_the_deprecation(monkeypatch):
    from sigmond import align
    monkeypatch.setattr(smd, "_load_topology", lambda p: {"components": {
        "codar-sounder": {"enabled": True}}})
    monkeypatch.setattr(smd, "_station_participates", lambda: True)
    plan = [align.Item("chirp-recorder", "missing", None, "a" * 40, "no checkout")]
    out, skip = smd._align_missing_notes(plan, argparse.Namespace(install_missing=False))
    assert skip == set()
    assert "replaces codar-sounder" in out[0].note


def test_smd_remove_codar_sounder_does_not_purge(monkeypatch):
    from sigmond import purge, topology
    purged, stopped = [], []
    monkeypatch.setattr(smd, "_need_root", lambda name: False)
    monkeypatch.setattr(purge, "plan_purge", lambda *a, **k: purged.append(a) or {})
    monkeypatch.setattr(purge, "execute_purge", lambda plan: purged.append(plan) or 0)
    monkeypatch.setattr(smd, "_stop_component_units", stopped.append)
    monkeypatch.setattr(topology, "remove_component", lambda name, path: True)
    args = argparse.Namespace(names=["codar-sounder"], purge=False, force=False,
                              yes=True, dry_run=False)
    assert smd.cmd_remove(args) == 0
    assert stopped == ["codar-sounder"] and purged == []
