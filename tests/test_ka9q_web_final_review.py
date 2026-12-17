"""ka9q-web 2.91 final whole-branch review fixes (C1, I1-I4, M1-M4).

C1: a page keeps the port it is installed on.  KFS-OMNI-SW serves
ka9q-web@KFS-SW on 8084 from its env file; the numbering gives 8083, where
Phil's web-monitor listens.  The writer, the port maps, the rename hook and
`smd admin viewers` read one function.
"""
import argparse
import contextlib
import importlib.util
import io
import json
import os
import signal
import subprocess
import types
from pathlib import Path
from unittest import mock

import pytest

from sigmond import align_apply, component_state
from sigmond import ka9q_web_units as kw
from sigmond.coordination import Radiod
from tests.test_ka9q_web_writer import Host


def _smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    spec = importlib.util.spec_from_loader("smd_mod_final", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__dict__["__file__"] = "bin/smd"
    exec(compile(open("bin/smd").read(), "bin/smd", "exec"), mod.__dict__)
    return mod


@pytest.fixture(scope="module")
def smd():
    return _smd()


def _ok(port):
    return True


def _loc(rid):
    return Radiod(id=rid, host="localhost", status_dns=f"{rid}-status.local")


def _real_targets(smd, monkeypatch, h, radiods):
    """Undo Host's fake targets: the writer reads coordination (``radiods``)
    and the installed ports under ``h``."""
    real = smd.__dict__["_ka9q_web_targets_real"]
    monkeypatch.setattr(smd, "_ka9q_web_targets", real)
    monkeypatch.setattr(smd, "_ka9q_web_local_radiods", lambda: list(radiods))


@pytest.fixture(autouse=True)
def _keep_real_targets(smd):
    smd.__dict__.setdefault("_ka9q_web_targets_real", smd._ka9q_web_targets)


def _env(h, rid, port):
    h.env.mkdir(parents=True, exist_ok=True)
    (h.env / f"{rid}.env").write_text(kw.env_text(rid, f"{rid}-status.local", port))


# ------------------------------------------------------------------ C1

def test_writer_keeps_installed_port_8084(smd, monkeypatch, tmp_path):
    radiods = [_loc("KFS-OMNI"), _loc("KFS-SW")]
    # The numbering alone says 8083 (web-monitor's port on KFS-OMNI-SW).
    assert smd._ka9q_web_targets_for(radiods)[1][2] == 8083
    h = Host(smd, monkeypatch, tmp_path, [])
    _real_targets(smd, monkeypatch, h, radiods)
    _env(h, "KFS-OMNI", 8081)
    _env(h, "KFS-SW", 8084)
    assert smd._write_ka9q_web_units(http_get=_ok) is True
    assert (h.env / "KFS-SW.env").read_text() == \
        kw.env_text("KFS-SW", "KFS-SW-status.local", 8084)
    assert h.site.read_text() == kw.site_text([("KFS-OMNI", 8081), ("KFS-SW", 8084)])
    # One source: the targets, `smd admin viewers` and the rename map agree.
    want = [("ka9q-web-KFS-OMNI.socket", "KFS-OMNI-status.local", 8081),
            ("ka9q-web-KFS-SW.socket", "KFS-SW-status.local", 8084)]
    assert smd._ka9q_web_targets() == want
    out = io.StringIO()
    with mock.patch("sigmond.component_state.compute_state",
                    return_value=mock.Mock(installed=False)), \
            mock.patch("sigmond.viewers.systemctl_is_active", return_value="active"), \
            mock.patch("sigmond.coordination.load_coordination",
                       side_effect=RuntimeError("none")), \
            contextlib.redirect_stdout(out):
        assert smd.cmd_admin_viewers(argparse.Namespace(json=True)) == 0
    assert [v["port"] for v in json.loads(out.getvalue())["viewers"]] == [8081, 8084]
    monkeypatch.setattr(smd, "_radiod_conf_status", lambda i: f"{i}-status.local")
    before, after = smd._ka9q_web_port_map_for_rename("KFS-SW", "KFS-W")
    assert before[1].endswith(":8084")
    assert after == ["ka9q-web: ka9q-web-KFS-OMNI.socket  KFS-OMNI-status.local  :8081",
                     "ka9q-web: ka9q-web-KFS-W.socket  KFS-W-status.local  :8084"]


def test_legacy_plain_unit_port_kept_on_migration(smd, monkeypatch, tmp_path):
    radiods = [_loc("a"), _loc("b")]
    h = Host(smd, monkeypatch, tmp_path, [],
             enabled={"ka9q-web.service", "ka9q-web@b.service"},
             active={"ka9q-web.service", "ka9q-web@b.service"},
             instances=["ka9q-web@b.service"])
    _real_targets(smd, monkeypatch, h, radiods)
    (h.systemd / "ka9q-web.service").write_text(
        "[Service]\nExecStart=/usr/local/sbin/ka9q-web -m a-status.local -p 8091\n")
    # The old writer's env file for ka9q-web@b (same directory, same key).
    h.env.mkdir()
    (h.env / "b.env").write_text("KA9Q_WEB_STATUS=b-status.local\nKA9Q_WEB_PORT=8084\n")
    assert smd._write_ka9q_web_units(http_get=_ok) is True
    assert (h.env / "a.env").read_text() == kw.env_text("a", "a-status.local", 8091)
    assert (h.env / "b.env").read_text() == kw.env_text("b", "b-status.local", 8084)
    assert h.site.read_text() == kw.site_text([("a", 8091), ("b", 8084)])


def test_new_rid_skips_installed_ports(smd):
    # b is new; c is installed on 8083, the port numbering would give b.
    t = smd._ka9q_web_targets_for([_loc("a"), _loc("b"), _loc("c")],
                                  {"a": 8081, "c": 8083})
    assert [p for _u, _s, p in t] == [8081, 8084, 8083]
    # The first radiod is new and another page holds 8081: it does not take it.
    t = smd._ka9q_web_targets_for([_loc("a"), _loc("b")], {"b": 8081})
    assert [p for _u, _s, p in t] == [8083, 8081]
    # The first radiod's installed port wins over 8081.
    t = smd._ka9q_web_targets_for([_loc("a"), _loc("b")], {"a": 8085})
    assert [p for _u, _s, p in t] == [8085, 8083]


def test_rename_keeps_each_page_on_its_port(smd, monkeypatch, tmp_path):
    """AI6VN -> zz beside omni (8084): zz keeps AI6VN's 8081, omni stays on
    8084, in the plan and in what the writer writes."""
    h = Host(smd, monkeypatch, tmp_path, [])
    _real_targets(smd, monkeypatch, h, [_loc("AI6VN"), _loc("omni")])
    _env(h, "AI6VN", 8081)
    _env(h, "omni", 8084)
    monkeypatch.setattr(smd, "_radiod_conf_status", lambda i: f"{i}-status.local")
    before, after = smd._ka9q_web_port_map_for_rename("AI6VN", "zz")
    assert before == ["ka9q-web: ka9q-web-AI6VN.socket  AI6VN-status.local  :8081",
                      "ka9q-web: ka9q-web-omni.socket  omni-status.local  :8084"]
    assert after == ["ka9q-web: ka9q-web-omni.socket  omni-status.local  :8084",
                     "ka9q-web: ka9q-web-zz.socket  zz-status.local  :8081"]
    # After the handler's writes coordination names zz; the hook carries.
    monkeypatch.setattr(smd, "_ka9q_web_local_radiods",
                        lambda: [_loc("zz"), _loc("omni")])
    assert smd._write_ka9q_web_units(http_get=_ok, carry={"zz": "AI6VN"}) is True
    assert (h.env / "zz.env").read_text() == kw.env_text("zz", "zz-status.local", 8081)
    assert (h.env / "omni.env").read_text() == \
        kw.env_text("omni", "omni-status.local", 8084)
    assert not (h.env / "AI6VN.env").exists()


# ------------------------------------------------------------------ I1

def test_radiod_only_host_builds_but_never_installs_nginx(smd, tmp_path):
    built = []
    entry = types.SimpleNamespace(install_script=None, repo="x", kind="client")

    def never(*a, **k):
        raise AssertionError("a radiod-only host got nginx or a page")
    with mock.patch.multiple(
            smd, _build_ka9q_web=lambda *a, **k: built.append(1) or True,
            _station_enables_ka9q_web=lambda: False,
            _SYSTEMD_DIR=tmp_path, _ensure_nginx=never,
            _write_ka9q_web_units=never, _apt=never,
            _native_failed_markers=lambda: [],
            _locally_managed=lambda: set()), \
            mock.patch("sigmond.component_state.ka9q_web_not_migrated",
                       return_value=False), \
            contextlib.redirect_stdout(io.StringIO()):
        assert smd._align_native_build("ka9q-web", tmp_path) == 0
        assert smd._align_native_build("ka9q-web", tmp_path, migrate=False) == 0
        assert smd._rebuild_component("ka9q-web", entry, tmp_path, {}) is True
    assert len(built) == 3
    # A host that already serves a page (a ka9q-web socket here) migrates.
    (tmp_path / "ka9q-web-a.socket").write_text(kw.socket_text("a"))
    order = []
    with mock.patch.multiple(
            smd, _build_ka9q_web=lambda *a, **k: True,
            _station_enables_ka9q_web=lambda: False, _SYSTEMD_DIR=tmp_path,
            _ensure_nginx=lambda: order.append("nginx") or True,
            _write_ka9q_web_units=lambda **k: order.append("writer") or True), \
            mock.patch("sigmond.component_state.ka9q_web_not_migrated",
                       return_value=False), \
            contextlib.redirect_stdout(io.StringIO()):
        assert smd._align_native_build("ka9q-web", tmp_path) == 0
    assert order == ["nginx", "writer"]


# ------------------------------------------------------------------ I2

HELD = ("ka9q-web: build + migration to 2.91 due (held: --no-restart) - run "
        "smd align --apply without --no-restart")


def test_no_restart_holds_build_when_unmigrated(smd, tmp_path):
    built = []

    def run(*, legacy, markers=(), socket=False):
        if socket:
            (tmp_path / "ka9q-web-a.socket").write_text(kw.socket_text("a"))
        out = io.StringIO()
        with mock.patch.multiple(
                smd, _build_ka9q_web=lambda *a, **k: built.append(1) or True,
                _station_enables_ka9q_web=lambda: True, _SYSTEMD_DIR=tmp_path,
                _native_failed_markers=lambda: list(markers),
                _ensure_nginx=lambda: pytest.fail("migrated under --no-restart"),
                _write_ka9q_web_units=lambda **k: pytest.fail("migrated")), \
                mock.patch("sigmond.component_state.ka9q_web_not_migrated",
                           return_value=legacy), \
                contextlib.redirect_stdout(out):
            rc = smd._align_native_build("ka9q-web", tmp_path, migrate=False)
        return rc, out.getvalue()

    rc, out = run(legacy=True)
    assert built == [] and rc == align_apply.NATIVE_HELD
    assert out.count(HELD) == 1, out
    rc, out = run(legacy=False, markers=["ka9q-web"], socket=True)   # due
    assert built == [] and rc == align_apply.NATIVE_HELD
    # Migrated: the build goes ahead, nothing restarts or migrates.
    rc, out = run(legacy=False, socket=True)
    assert built == [1] and rc == 0 and HELD not in out
    # align_apply reads the held build as neither built nor failed.
    ctx = types.SimpleNamespace(native_stale=lambda n, r: "trails HEAD",
                                native_build=lambda n, r: align_apply.NATIVE_HELD,
                                base=tmp_path, say=lambda m: None)
    st = align_apply._native_rebuild(align_apply.Step("ka9q-web", "current"), ctx)
    assert st.build_held and not st.built and not st.build_failed
    assert "held" in st.detail


def test_failure_messages_say_page_down(smd, monkeypatch, tmp_path, capsys):
    A = [("ka9q-web-a.socket", "a-status.local", 8081)]
    legacy = {"ka9q-web.service"}
    # The writer's nginx -t failure, on a station still on the legacy unit.
    h = Host(smd, monkeypatch, tmp_path / "1", A, enabled=legacy, active=legacy,
             rc={("nginx", "-t"): 1})
    assert smd._write_ka9q_web_units(http_get=_ok) is False
    out = capsys.readouterr()
    text = out.out + out.err
    assert "page is DOWN until `smd align --apply`" in text, text
    assert "left as it was" not in text
    # Its rollback.
    h = Host(smd, monkeypatch, tmp_path / "2", A, enabled=legacy, active=legacy)
    assert smd._write_ka9q_web_units(http_get=lambda p: False) is False
    text = "".join(capsys.readouterr())
    assert "page is DOWN until `smd align --apply`" in text, text
    assert "previous ka9q-web back" not in text
    # align's migration retry.
    marked = []
    with mock.patch.multiple(
            smd, _ka9q_web_migration_due=lambda: "x",
            _ka9q_web_migrate=lambda: False,
            _mark_native_build_failed=lambda b, why: marked.append(why)):
        assert smd._align_ka9q_web_migration([]) is False
    text = "".join(capsys.readouterr())
    assert "page is DOWN until `smd align --apply`" in text, text
    assert "legacy unit stays" not in text
    # align_apply's failed-rebuild detail.
    ctx = types.SimpleNamespace(native_stale=lambda n, r: "trails HEAD",
                                native_build=lambda n, r: 1,
                                base=tmp_path, say=lambda m: None)
    st = align_apply._native_rebuild(align_apply.Step("ka9q-web", "current"), ctx)
    assert "page is DOWN until `smd align --apply`" in st.detail, st.detail
    assert "binary stays" not in st.detail


def test_status_not_running_while_marker_stands(smd, monkeypatch, tmp_path):
    monkeypatch.setattr(component_state, "ka9q_web_not_migrated",
                        lambda run=None: True)
    monkeypatch.setattr(component_state, "ka9q_web_legacy_units",
                        lambda: ["ka9q-web.service"])
    marker_dir = tmp_path / "native-build-failed"
    marker_dir.mkdir()
    monkeypatch.setattr(component_state, "NATIVE_BUILD_FAILED_DIR", marker_dir)

    def run(cmd, *a, **k):          # every unit enabled and active
        return subprocess.CompletedProcess(cmd, 0, "", "")
    assert component_state.ka9q_web_activity(run=run).active
    (marker_dir / "ka9q-web").write_text('component = "ka9q-web"\n')
    kwa = component_state.ka9q_web_activity(run=run)
    assert not kwa.active and kwa.failed
    assert "smd align --apply" in kwa.hint
    monkeypatch.setattr(subprocess, "run", run)
    entry = types.SimpleNamespace(name="ka9q-web", kind="server", repo="",
                                  topology_alias=None)
    label, _c, _p = smd._component_lifecycle(
        "ka9q-web", entry, types.SimpleNamespace(components={}),
        component_state.compute_state)
    assert "failed" in label and "smd align --apply" in label, label
    assert "running" not in label


# ------------------------------------------------------------------ I3

@pytest.mark.parametrize("sig", [signal.SIGHUP, signal.SIGTERM])
def test_sighup_during_commit_rolls_back(smd, monkeypatch, tmp_path, sig):
    A = [("ka9q-web-a.socket", "a-status.local", 8081)]
    legacy = {"ka9q-web.service"}
    h = Host(smd, monkeypatch, tmp_path, A, enabled=legacy, active=legacy)
    real = h.run

    def run(cmd, **k):
        r = real(cmd, **k)
        if cmd == ["systemctl", "enable", "--now", "ka9q-web-a.socket"]:
            os.kill(os.getpid(), sig)       # ssh dropped mid-commit
        return r
    monkeypatch.setattr(smd, "_run", run)
    caught = []
    # Our own handler first, so a writer that does not trap the signal
    # cannot take pytest down with it.
    old = signal.signal(sig, lambda s, f: caught.append(s))
    try:
        with pytest.raises(SystemExit):
            smd._write_ka9q_web_units(http_get=_ok)
        assert signal.getsignal(sig) is not None
        assert caught == []
        assert signal.getsignal(sig).__name__ == "<lambda>"
    finally:
        signal.signal(sig, old)
    assert legacy <= h.enabled & h.active           # rolled back
    assert "ka9q-web-a.socket" not in h.enabled | h.active
    assert not os.path.lexists(h.link)
    assert "ka9q-web" in h.markers                  # align retries it


def test_killed_migration_leaves_marker_for_retry(smd, monkeypatch, tmp_path):
    A = [("ka9q-web-a.socket", "a-status.local", 8081)]
    legacy = {"ka9q-web.service"}
    h = Host(smd, monkeypatch, tmp_path, A, enabled=legacy, active=legacy)
    real = h.run
    at_commit = []

    def run(cmd, **k):
        if cmd[:3] == ["systemctl", "disable", "--now"] or cmd == [
                "systemctl", "enable", "--now", "ka9q-web-a.socket"]:
            at_commit.append(set(h.markers))
        return real(cmd, **k)
    monkeypatch.setattr(smd, "_run", run)
    assert smd._write_ka9q_web_units(http_get=_ok) is True
    # A SIGKILL anywhere in the commit stage leaves the marker standing...
    assert at_commit and all("ka9q-web" in m for m in at_commit)
    assert "ka9q-web" not in h.markers              # ...cleared on success.
    # ...and align's retry reads it: legacy unit gone, marker stands.
    with mock.patch.multiple(smd, _KA9Q_WEB_BIN=tmp_path,
                             _station_enables_ka9q_web=lambda: True,
                             _native_failed_markers=lambda: ["ka9q-web"]), \
            mock.patch("sigmond.component_state.ka9q_web_not_migrated",
                       return_value=False):
        assert smd._ka9q_web_migration_due()


# ------------------------------------------------------------------ I4

def test_ensure_nginx_updates_lists_and_retries(smd):
    def go(results):
        calls, res = [], list(results)

        def apt(*args, **k):
            calls.append(args[0])
            rc = 0 if args[0] == "update" else res.pop(0)
            return types.SimpleNamespace(returncode=rc, stdout="", stderr="404")
        with mock.patch.multiple(
                smd, _apt=apt,
                _run=lambda *a, **k: types.SimpleNamespace(
                    returncode=0, stdout="  Candidate: (none)\n", stderr="")), \
                mock.patch.object(smd.shutil, "which", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()):
            return smd._ensure_nginx(), calls
    ok, calls = go([100, 0])
    assert ok is True and calls == ["install", "update", "install"]
    ok, calls = go([100, 100])
    assert ok is False and calls == ["install", "update", "install"]
    ok, calls = go([0])
    assert ok is True and calls == ["install"]


# ------------------------------------------------------------- M1 - M4

def test_site_map_variable_is_sigmond_scoped():
    t = kw.site_text([("a", 8081)])
    assert "map $http_upgrade $sigmond_ka9q_web_connection {" in t
    assert "proxy_set_header Connection $sigmond_ka9q_web_connection;" in t
    assert "$connection_upgrade" not in t


def test_kj6mki_hand_install_is_not_migrated(monkeypatch, tmp_path):
    link = tmp_path / "ka9q-web-ws"
    monkeypatch.setattr(component_state, "KJ6MKI_SITE_LINK", link)

    def fake(on):
        def run(cmd, *a, **k):
            return subprocess.CompletedProcess(cmd, 0 if cmd[-1] in on else 1)
        return run
    assert not component_state.ka9q_web_not_migrated(fake(set()))
    assert component_state.ka9q_web_not_migrated(fake({"ka9q-web-ws.socket"}))
    assert component_state.ka9q_web_not_migrated(fake({"ka9q-web.service"}))
    link.symlink_to(tmp_path / "site")
    assert component_state.ka9q_web_not_migrated(fake(set()))


def test_commit_enables_nginx_before_reload(smd, monkeypatch, tmp_path):
    h = Host(smd, monkeypatch, tmp_path, [("ka9q-web-a.socket", "a-status.local", 8081)])
    assert smd._write_ka9q_web_units(http_get=_ok) is True
    assert h.index(["systemctl", "enable", "nginx"]) < \
        h.index(["systemctl", "reload-or-restart", "nginx"])


def test_rollback_skips_reload_when_nginx_t_fails(smd, monkeypatch, tmp_path):
    h = Host(smd, monkeypatch, tmp_path, [("ka9q-web-a.socket", "a-status.local", 8081)],
             enabled={"ka9q-web.service"}, active={"ka9q-web.service"})
    real, tests = h.run, []

    def run(cmd, **k):
        if cmd == ["nginx", "-t"]:
            tests.append(1)
            return types.SimpleNamespace(returncode=0 if len(tests) == 1 else 1,
                                         stdout="", stderr="bad")
        return real(cmd, **k)
    monkeypatch.setattr(smd, "_run", run)
    assert smd._write_ka9q_web_units(http_get=lambda p: False) is False
    assert len(tests) == 2
    assert ["systemctl", "reload", "nginx"] not in h.calls
    assert {"ka9q-web.service"} <= h.enabled & h.active
