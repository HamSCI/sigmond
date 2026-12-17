"""ka9q-web 2.91: lifecycle, status and CPU fencing see the per-radiod sockets.

Each radiod has a ka9q-web-<rid>.socket; systemd starts a
ka9q-web-<rid>@.service worker per connection, so no worker running is the
normal idle state.  nginx serves the pages but is not a ka9q-web lifecycle
unit: `smd stop ka9q-web` must never stop it (a pre-installed nginx may
serve other sites).  The component reads running only while every socket
AND nginx are active.
"""
import importlib.util
import os
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

from sigmond import component_state, cpu, ka9q_web_units
from sigmond.lifecycle import resolve_units

SHIM = Path(__file__).resolve().parents[1] / "etc" / "clients" / "ka9q-web.deploy.toml"


def _smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    spec = importlib.util.spec_from_loader("smd_kwl", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__dict__["__file__"] = "bin/smd"
    exec(compile(open("bin/smd").read(), "bin/smd", "exec"), mod.__dict__)
    return mod


def _env(tmp_path, *rids):
    d = tmp_path / "ka9q-web"
    d.mkdir(exist_ok=True)
    for rid in rids:
        (d / f"{rid}.env").write_text(f"KA9Q_WEB_STATUS={rid}-status.local\n")
    return d


def _shim_copy(tmp_path, env_dir):
    """The repo shim with env_dir pointed at a test directory."""
    text = SHIM.read_text().replace('"/etc/sigmond/ka9q-web"', f'"{env_dir}"')
    assert str(env_dir) in text
    p = tmp_path / "ka9q-web.deploy.toml"
    p.write_text(text)
    return p


def _resolve(monkeypatch, shim, reader):
    if reader == "deploy":
        monkeypatch.setattr("sigmond.lifecycle._find_deploy_toml",
                            lambda c: shim if c == "ka9q-web" else None)
    else:
        monkeypatch.setattr("sigmond.lifecycle._find_deploy_toml", lambda c: None)
        monkeypatch.setattr(component_state, "fallback_shim_path",
                            lambda name, **k: shim if name == "ka9q-web" else None)
    with mock.patch("sigmond.lifecycle.subprocess.run") as run:
        run.return_value = mock.Mock(returncode=1, stdout="")
        return resolve_units(["ka9q-web"], ["ka9q-web"])


# --------------------------------------------------------------- the shim

@pytest.mark.parametrize("reader", ["deploy", "fallback"])
def test_instance_units_expand_from_env_dir(tmp_path, monkeypatch, reader):
    env_dir = _env(tmp_path, "a", "b")
    units = _resolve(monkeypatch, _shim_copy(tmp_path, env_dir), reader)
    assert [u.unit for u in units] == ["ka9q-web-a.socket", "ka9q-web-b.socket"]
    assert [(u.template, u.instance, u.kind, u.orphaned) for u in units] == [
        (None, "a", "socket", False), (None, "b", "socket", False)]


@pytest.mark.parametrize("reader", ["deploy", "fallback"])
def test_stop_never_touches_nginx(tmp_path, monkeypatch, reader):
    """The units `smd stop|start|restart ka9q-web` act on: sockets only."""
    env_dir = _env(tmp_path, "a")
    units = _resolve(monkeypatch, _shim_copy(tmp_path, env_dir), reader)
    assert all("nginx" not in u.unit for u in units)
    assert [u.unit for u in units] == ["ka9q-web-a.socket"]
    systemd = tomllib.loads(SHIM.read_text())["systemd"]
    for key in ("units", "templated_units", "instance_units", "optional_units"):
        assert not any("nginx" in u for u in systemd.get(key, [])), key


# --------------------------------------------------------- running state

def _fake_systemctl(active=(), enabled=()):
    calls = []

    def run(cmd, *a, **k):
        calls.append(list(cmd))
        unit = cmd[-1]
        rc = 1
        if "is-active" in cmd:
            rc = 0 if unit in active else 3
        elif "is-enabled" in cmd:
            rc = 0 if unit in enabled else 1
        return subprocess.CompletedProcess(cmd, rc, stdout="", stderr="")
    run.calls = calls
    return run


def _point_shim(monkeypatch, tmp_path, env_dir):
    shim = _shim_copy(tmp_path, env_dir)
    monkeypatch.setattr(component_state, "_read_shim_deploy",
                        lambda name: tomllib.loads(shim.read_text())
                        if name == "ka9q-web" else None)


SOCKETS = ("ka9q-web-a.socket", "ka9q-web-b.socket")


def test_socket_component_running_without_workers(tmp_path, monkeypatch):
    _point_shim(monkeypatch, tmp_path, _env(tmp_path, "a", "b"))
    run = _fake_systemctl(active={"nginx.service", *SOCKETS}, enabled=set(SOCKETS))
    st = component_state.ka9q_web_activity(run=run)
    assert st.active and st.enabled
    assert st.units == list(SOCKETS)
    # no worker was asked about
    assert not any("@" in c[-1] for c in run.calls)


def test_not_running_when_nginx_inactive(tmp_path, monkeypatch):
    _point_shim(monkeypatch, tmp_path, _env(tmp_path, "a", "b"))
    run = _fake_systemctl(active=set(SOCKETS), enabled=set(SOCKETS))
    st = component_state.ka9q_web_activity(run=run)
    assert not st.active
    assert st.active_n < st.total_n


def test_not_running_when_one_socket_inactive(tmp_path, monkeypatch):
    _point_shim(monkeypatch, tmp_path, _env(tmp_path, "a", "b"))
    run = _fake_systemctl(active={"nginx.service", SOCKETS[0]}, enabled=set(SOCKETS))
    assert not component_state.ka9q_web_activity(run=run).active


def test_legacy_unit_still_reported_before_migration(tmp_path, monkeypatch):
    """An upgraded station before align: no env files yet, the resident
    ka9q-web.service still enabled and running."""
    _point_shim(monkeypatch, tmp_path, _env(tmp_path))
    run = _fake_systemctl(active={"ka9q-web.service"}, enabled={"ka9q-web.service"})
    st = component_state.ka9q_web_activity(run=run)
    assert st.active and st.enabled
    assert st.units == ["ka9q-web.service"]


def test_compute_state_uses_socket_activity(tmp_path, monkeypatch):
    git = tmp_path / "git"
    (git / "ka9q-web").mkdir(parents=True)
    monkeypatch.setattr(component_state, "GIT_BASE", git)
    _point_shim(monkeypatch, tmp_path, _env(tmp_path, "a", "b"))
    monkeypatch.setattr(subprocess, "run",
                        _fake_systemctl(active={"nginx.service", *SOCKETS},
                                        enabled=set(SOCKETS)))
    st = component_state.compute_state("ka9q-web")
    assert st.active and st.installed
    monkeypatch.setattr(subprocess, "run",
                        _fake_systemctl(active=set(SOCKETS), enabled=set(SOCKETS)))
    assert not component_state.compute_state("ka9q-web").active


# ------------------------------------------------------ smd component list

@pytest.fixture
def smd():
    return _smd()


def _label(smd):
    entry = SimpleNamespace(name="ka9q-web", kind="server", repo="",
                            topology_alias=None)
    topo = SimpleNamespace(components={})
    label, _colour, _policy = smd._component_lifecycle(
        "ka9q-web", entry, topo, component_state.compute_state)
    return label


def test_component_list_reads_sockets_for_ka9q_web(smd, tmp_path, monkeypatch):
    _point_shim(monkeypatch, tmp_path, _env(tmp_path, "a", "b"))
    monkeypatch.setattr(subprocess, "run",
                        _fake_systemctl(active={"nginx.service", *SOCKETS},
                                        enabled=set(SOCKETS)))
    assert _label(smd) == "enabled, running"


def test_component_list_not_running_when_nginx_inactive(smd, tmp_path, monkeypatch):
    _point_shim(monkeypatch, tmp_path, _env(tmp_path, "a", "b"))
    monkeypatch.setattr(subprocess, "run",
                        _fake_systemctl(active=set(SOCKETS), enabled=set(SOCKETS)))
    assert _label(smd) == "enabled, stopped"


def test_component_list_legacy_unit_before_migration(smd, tmp_path, monkeypatch):
    _point_shim(monkeypatch, tmp_path, _env(tmp_path))
    monkeypatch.setattr(subprocess, "run",
                        _fake_systemctl(active={"ka9q-web.service"},
                                        enabled={"ka9q-web.service"}))
    assert _label(smd) == "enabled, running"


# ------------------------------------------------------------- CPU fence

def test_worker_templates_are_fenced(tmp_path, monkeypatch):
    monkeypatch.setattr(ka9q_web_units, "ENV_DIR", str(_env(tmp_path, "a", "b")))
    units = cpu.affinity_units()
    assert units["ka9q-web-a@.service"] == "other"
    assert units["ka9q-web-b@.service"] == "other"
    # the static map is not mutated by the per-host keys
    assert "ka9q-web-a@.service" not in cpu.AFFINITY_UNITS


def test_fence_writes_drop_ins_for_each_worker_template(smd, tmp_path, monkeypatch):
    """`smd apply` lands /etc/systemd/system/ka9q-web-<rid>@.service.d/."""
    monkeypatch.setattr(ka9q_web_units, "ENV_DIR", str(_env(tmp_path, "a")))
    monkeypatch.setattr(cpu, "compute_affinity_plan",
                        lambda *a, **k: SimpleNamespace(other_cpus={2, 3}))
    wrote = []
    monkeypatch.setattr(smd, "_write_affinity_drop_in",
                        lambda unit, cpus, label, **k: wrote.append(unit) or "noop")
    monkeypatch.setattr(smd, "_remove_foreign_affinity_drop_ins", lambda: [])
    monkeypatch.setattr(smd, "_apply_cpu_affinity_runtime", lambda *a, **k: True)
    monkeypatch.setattr(smd, "_run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 0, stdout="[]", stderr=""))
    smd._ensure_other_affinity_drop_ins()
    assert "ka9q-web-a@.service" in wrote


def test_worker_instance_can_be_pinned(smd, tmp_path, monkeypatch):
    monkeypatch.setattr(ka9q_web_units, "ENV_DIR", str(_env(tmp_path, "a")))
    monkeypatch.setattr(smd, "_service_cpu_set",
                        lambda *a, **k: ("ok", SimpleNamespace(other_cpus={2, 3})))
    monkeypatch.setattr(smd, "_write_affinity_drop_in", lambda *a, **k: "wrote")
    status, detail = smd._pin_service_units(["ka9q-web-a@0-1.2.3.4:80.service"])
    assert status == "wrote", detail
    assert "ka9q-web-a@.service" in detail


# ------------------------------------------------------------------ drift

def _drift(tmp_path, env_dir, sockets_installed, instances=lambda t: 0):
    from sigmond.drift import units as drift_units
    base, repo, ud = tmp_path / "git", tmp_path / "sigmond", tmp_path / "units"
    (base / "ka9q-web").mkdir(parents=True)
    (repo / "systemd").mkdir(parents=True)
    ud.mkdir()
    (base / "ka9q-web" / "deploy.toml").write_text(
        _shim_copy(tmp_path, env_dir).read_text())
    for s in sockets_installed:
        (ud / s).write_text("x")
    return drift_units.unit_items(base, {"ka9q-web": True}, sigmond_repo=repo,
                                  unit_dir=ud, is_enabled=lambda n: True,
                                  service_active=lambda s: True,
                                  template_instances=instances)


def test_missing_socket_with_env_file_is_fault(tmp_path):
    got = _drift(tmp_path, _env(tmp_path, "a", "b"), ["ka9q-web-a.socket"])
    assert [(i.kind, i.severity, i.subject) for i in got] == [
        ("unit", "fault", "ka9q-web-b.socket")]


def test_idle_worker_template_is_no_drift(tmp_path):
    got = _drift(tmp_path, _env(tmp_path, "a"), ["ka9q-web-a.socket"])
    assert got == []


def test_stages_keep_enabled_and_running_before_any_env_file(tmp_path):
    shim = tomllib.loads(_shim_copy(tmp_path, _env(tmp_path)).read_text())
    stages = component_state.applicable_stages("ka9q-web", shim, "server")
    assert stages[-2:] == ["enabled", "running"]


# ------------------------------------- old shape still resident (fix round 1)
# The old writer already kept <id>.env for every further radiod in the same
# directory, so a multi-radiod station that has not migrated has env files
# but no sockets: AC0G-B1, AI6VN-PM, KFS-SE-NW, KFS-OMNI-SW.

def test_multi_radiod_before_migration_reads_running(smd, tmp_path, monkeypatch):
    _point_shim(monkeypatch, tmp_path, _env(tmp_path, "b"))
    legacy = {"ka9q-web.service", "ka9q-web@b.service"}
    run = _fake_systemctl(active=legacy, enabled={"ka9q-web.service"})
    st = component_state.ka9q_web_activity(run=run)
    assert st.active and st.enabled
    assert st.units == ["ka9q-web.service", "ka9q-web@b.service"]
    assert not any(c[-1].endswith(".socket") for c in run.calls)
    monkeypatch.setattr(subprocess, "run", run)
    assert _label(smd) == "enabled, running"
    # the second page down reads not running
    run = _fake_systemctl(active={"ka9q-web.service"}, enabled={"ka9q-web.service"})
    assert not component_state.ka9q_web_activity(run=run).active


def test_drift_says_not_migrated_instead_of_faults(tmp_path):
    from sigmond.drift import units as drift_units
    env_dir = _env(tmp_path, "b")
    base, repo, ud = tmp_path / "git", tmp_path / "sigmond", tmp_path / "units"
    (base / "ka9q-web").mkdir(parents=True)
    (repo / "systemd").mkdir(parents=True)
    ud.mkdir()
    (base / "ka9q-web" / "deploy.toml").write_text(
        _shim_copy(tmp_path, env_dir).read_text())
    (ud / "ka9q-web.service").write_text("x")
    (ud / "ka9q-web@.service").write_text("x")

    def items(enabled_units):
        return drift_units.unit_items(
            base, {"ka9q-web": True}, sigmond_repo=repo, unit_dir=ud,
            is_enabled=lambda n: n in enabled_units,
            service_active=lambda s: True, template_instances=lambda t: 0)
    got = items({"ka9q-web.service"})
    assert [(i.severity, i.subject, i.detail, i.fix) for i in got] == [
        ("drift", "ka9q-web.service",
         "ka9q-web not migrated to 2.91: run smd install ka9q-web",
         "smd install ka9q-web")]
    # migrated (legacy disabled): the missing socket is a fault again
    got = items(set())
    assert [(i.severity, i.subject) for i in got] == [("fault", "ka9q-web-b.socket")]


@pytest.mark.parametrize("reader", ["deploy", "fallback"])
def test_stop_reaches_legacy_unit_before_migration(tmp_path, monkeypatch, reader):
    shim = _shim_copy(tmp_path, _env(tmp_path, "b"))
    if reader == "deploy":
        monkeypatch.setattr("sigmond.lifecycle._find_deploy_toml",
                            lambda c: shim if c == "ka9q-web" else None)
    else:
        monkeypatch.setattr("sigmond.lifecycle._find_deploy_toml", lambda c: None)
        monkeypatch.setattr(component_state, "fallback_shim_path",
                            lambda name, **k: shim if name == "ka9q-web" else None)

    def run(cmd, *a, **k):
        ok = "is-enabled" in cmd and cmd[-1] == "ka9q-web.service"
        return mock.Mock(returncode=0 if ok else 1, stdout="")
    with mock.patch("sigmond.lifecycle.subprocess.run", side_effect=run):
        units = resolve_units(["ka9q-web"], ["ka9q-web"])
    names = [u.unit for u in units]
    assert "ka9q-web.service" in names
    assert not any("nginx" in n for n in names)
    # once migration disables it, it drops out
    with mock.patch("sigmond.lifecycle.subprocess.run") as r:
        r.return_value = mock.Mock(returncode=1, stdout="")
        assert "ka9q-web.service" not in [
            u.unit for u in resolve_units(["ka9q-web"], ["ka9q-web"])]
