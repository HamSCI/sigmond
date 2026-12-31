"""The ka9q-web 2.91 writer: sockets, workers, env files and the nginx site,
the move off the old resident units, and the rollback when nginx or a page
fails (spec: Migration; plan Review Focus 1, 3, 4).

Every path is redirected to a tmp dir and ``_run`` is a fake that records
argv, emulates the file commands and answers systemctl queries.
"""
import importlib.util
import os
import shutil
import types
from pathlib import Path

import pytest

from sigmond import ka9q_web_units as kw


def _smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    spec = importlib.util.spec_from_loader("smd_mod_writer", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__dict__["__file__"] = "bin/smd"
    exec(compile(open("bin/smd").read(), "bin/smd", "exec"), mod.__dict__)
    return mod


@pytest.fixture(scope="module")
def smd_mod():
    return _smd()


class Host:
    """A fake host: files under ``root``, systemd state in sets."""

    def __init__(self, smd, monkeypatch, root: Path, targets, *,
                 enabled=(), active=(), instances=(), rc=None):
        self.smd, self.root = smd, root
        self.calls = []
        self.enabled, self.active = set(enabled), set(active)
        self.instances = list(instances)      # legacy ka9q-web@<id>.service
        self.rc = dict(rc or {})              # tuple(argv) -> returncode
        self.targets = list(targets)
        self.systemd = root / "systemd"
        self.env = root / "env"
        self.avail = root / "sites-available"
        self.sites = root / "sites-enabled"
        for d in (self.systemd, self.sites, self.avail):
            d.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(smd, "_run", self.run)
        monkeypatch.setattr(smd, "_ka9q_web_targets", lambda **k: list(self.targets))
        # The native-build-failed marker the writer sets for its commit stage.
        self.markers = set()
        monkeypatch.setattr(smd, "_mark_native_build_failed",
                            lambda b, why: self.markers.add(b))
        monkeypatch.setattr(smd, "_clear_native_build_failed",
                            lambda b: self.markers.discard(b))
        monkeypatch.setattr(smd, "_native_failed_markers",
                            lambda: sorted(self.markers))
        monkeypatch.setattr(smd, "_SYSTEMD_DIR", self.systemd)
        monkeypatch.setattr(smd, "_KJ6MKI_SITE_LINK", self.sites / "ka9q-web-ws")
        monkeypatch.setattr(smd, "_KA9Q_WEB_MAKE_SITE_LINK",
                            self.sites / "nginx-ka9q-web.conf", raising=False)
        monkeypatch.setattr(kw, "ENV_DIR", str(self.env))
        monkeypatch.setattr(kw, "SITE_PATH", str(self.avail / "sigmond-ka9q-web.conf"))
        monkeypatch.setattr(kw, "SITE_LINK", str(self.sites / "sigmond-ka9q-web.conf"))

    @property
    def site(self):
        return self.avail / "sigmond-ka9q-web.conf"

    @property
    def link(self):
        return self.sites / "sigmond-ka9q-web.conf"

    def _r(self, rc=0, out=""):
        return types.SimpleNamespace(returncode=rc, stdout=out, stderr="")

    def run(self, cmd, **k):
        cmd = list(cmd)
        self.calls.append(cmd)
        rc = self.rc.get(tuple(cmd), 0)
        if cmd[:2] == ["mkdir", "-p"]:
            Path(cmd[2]).mkdir(parents=True, exist_ok=True)
        elif cmd[0] == "install":
            shutil.copyfile(cmd[-2], cmd[-1])
        elif cmd[:2] == ["rm", "-f"]:
            for p in cmd[2:]:
                if os.path.lexists(p):
                    os.unlink(p)
        elif cmd[:2] == ["ln", "-sfn"]:
            if os.path.lexists(cmd[3]):
                os.unlink(cmd[3])
            os.symlink(cmd[2], cmd[3])
        elif cmd[:2] == ["systemctl", "is-enabled"]:
            on = cmd[2] in self.enabled
            return self._r(0 if on else 1, "enabled\n" if on else "disabled\n")
        elif cmd[:2] == ["systemctl", "is-active"]:
            on = cmd[2] in self.active
            return self._r(0 if on else 3, "active\n" if on else "inactive\n")
        elif cmd[:2] in (["systemctl", "list-units"], ["systemctl", "list-unit-files"]):
            return self._r(0, "".join(f"{u} loaded active running x\n"
                                      for u in self.instances))
        elif cmd[:3] == ["systemctl", "enable", "--now"] and rc == 0:
            self.enabled.add(cmd[3]); self.active.add(cmd[3])
        elif cmd[:3] == ["systemctl", "disable", "--now"] and rc == 0:
            self.enabled.discard(cmd[3]); self.active.discard(cmd[3])
        elif cmd[:2] == ["systemctl", "start"] and rc == 0:
            self.active.add(cmd[2])
        return self._r(rc)

    def index(self, argv):
        return self.calls.index(argv)

    def sysctl(self, *verbs):
        return [c for c in self.calls if c[0] == "systemctl" and c[1] in verbs]


A = [("ka9q-web-a.socket", "a-status.local", 8081)]


def _ok(port):
    return True


def test_fresh_install_writes_and_starts_sockets(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A)
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert (h.env / "a.env").read_text() == kw.env_text("a", "a-status.local", 8081)
    assert (h.systemd / "ka9q-web-a.socket").read_text() == kw.socket_text("a")
    assert (h.systemd / "ka9q-web-a@.service").read_text() == \
        kw.worker_text("a", "a-status.local")
    assert h.site.read_text() == kw.site_text([("a", 8081)])
    assert os.readlink(h.link) == str(h.site)
    t = h.index(["nginx", "-t"])
    e = h.index(["systemctl", "enable", "--now", "ka9q-web-a.socket"])
    n = h.index(["systemctl", "reload-or-restart", "nginx"])
    assert t < e < n
    assert h.index(["systemctl", "daemon-reload"]) < e
    # Nothing but nginx and ka9q-web units is ever started or stopped.
    for c in h.sysctl("start", "restart", "stop", "enable", "disable",
                      "reload", "reload-or-restart"):
        assert c[-1] == "nginx" or c[-1].startswith("ka9q-web"), c


def test_upgrade_stops_the_resident_unit_first(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web.service"}, active={"ka9q-web.service"})
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    stop = h.index(["systemctl", "disable", "--now", "ka9q-web.service"])
    assert stop > h.index(["nginx", "-t"])
    assert stop < h.index(["systemctl", "enable", "--now", "ka9q-web-a.socket"])
    assert "ka9q-web.service" not in h.enabled | h.active


def test_upgrade_stops_legacy_templated_instances(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path,
             A + [("ka9q-web-b.socket", "b-status.local", 8083)],
             enabled={"ka9q-web.service", "ka9q-web@b.service"},
             active={"ka9q-web.service", "ka9q-web@b.service"},
             instances=["ka9q-web@b.service"])
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert ["systemctl", "disable", "--now", "ka9q-web@b.service"] in h.calls
    # The template itself is no instance.
    assert not any(c[-1] == "ka9q-web@.service" for c in h.sysctl("disable"))


def test_kj6mki_hand_install_is_removed(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web-ws.socket"}, active={"ka9q-web-ws.socket"})
    ws_site = h.avail / "ka9q-web-ws"
    ws_site.write_text("server { listen 8081; }\n")
    (h.sites / "ka9q-web-ws").symlink_to(ws_site)
    (h.systemd / "ka9q-web-ws.socket").write_text("[Socket]\nListenStream=/run/x\n")
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert ["systemctl", "disable", "--now", "ka9q-web-ws.socket"] in h.calls
    assert not os.path.lexists(h.sites / "ka9q-web-ws")
    assert ws_site.exists()                       # only the link goes
    # The hand-made socket is not ours: never retired as radiod "ws".
    assert (h.systemd / "ka9q-web-ws.socket").exists()


def _make_install_site(h):
    """What ka9q-web's own `make install` leaves (2.95+): its site, linked."""
    site = h.avail / "nginx-ka9q-web.conf"
    site.write_text("server { listen 8081; }  # /ws -> 127.0.0.1:8082\n")
    (h.sites / "nginx-ka9q-web.conf").symlink_to(site)
    return site


def test_the_site_make_install_enables_is_removed(smd_mod, monkeypatch, tmp_path):
    """K9TRV, 2026-12-28: both sites listened on 8081, nginx picked ka9q-web's
    own, whose socket sigmond never enables, and every /ws answered 502."""
    h = Host(smd_mod, monkeypatch, tmp_path, A)
    site = _make_install_site(h)
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert not os.path.lexists(h.sites / "nginx-ka9q-web.conf")
    assert os.path.lexists(h.link)
    assert site.exists()                          # only the link goes
    assert (h.index(["rm", "-f", str(h.sites / "nginx-ka9q-web.conf")])
            < h.index(["nginx", "-t"]))


def test_a_rebuild_that_brings_the_site_back_is_put_right(smd_mod, monkeypatch, tmp_path):
    """Every `make install` links the site again.  A station that is otherwise
    current must still drop it and reload nginx."""
    h = Host(smd_mod, monkeypatch, tmp_path, A)
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    _make_install_site(h)
    h.calls.clear()
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert not os.path.lexists(h.sites / "nginx-ka9q-web.conf")
    assert ["systemctl", "reload-or-restart", "nginx"] in h.calls


def test_a_failure_puts_the_make_install_link_back(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A, rc={("nginx", "-t"): 1})
    site = _make_install_site(h)
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is False
    assert os.readlink(h.sites / "nginx-ka9q-web.conf") == str(site)


def test_nginx_t_failure_writes_back_and_keeps_legacy(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web.service", "ka9q-web-ws.socket"},
             active={"ka9q-web.service", "ka9q-web-ws.socket"},
             rc={("nginx", "-t"): 1})
    ws_site = h.avail / "ka9q-web-ws"
    ws_site.write_text("x\n")
    (h.sites / "ka9q-web-ws").symlink_to(ws_site)
    h.env.mkdir()
    (h.env / "a.env").write_text("KA9Q_WEB_STATUS=old\n")
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is False
    assert not h.sysctl("disable", "stop", "enable", "start", "daemon-reload",
                        "reload", "reload-or-restart")
    assert {"ka9q-web.service", "ka9q-web-ws.socket"} <= h.active & h.enabled
    for p in (h.systemd / "ka9q-web-a.socket", h.systemd / "ka9q-web-a@.service",
              h.site, h.link):
        assert not os.path.lexists(p), p
    assert (h.env / "a.env").read_text() == "KA9Q_WEB_STATUS=old\n"
    assert os.readlink(h.sites / "ka9q-web-ws") == str(ws_site)


def _assert_rolled_back(h):
    assert ["systemctl", "disable", "--now", "ka9q-web-a.socket"] in h.calls
    assert "ka9q-web-a.socket" not in h.enabled | h.active
    assert not os.path.lexists(h.link)
    back = h.index(["systemctl", "enable", "--now", "ka9q-web.service"])
    assert h.index(["systemctl", "reload", "nginx"]) < back
    assert h.calls.index(["systemctl", "disable", "--now", "ka9q-web-a.socket"]) < back
    assert {"ka9q-web.service"} <= h.enabled & h.active


def test_nginx_start_failure_rolls_back(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web.service"}, active={"ka9q-web.service"},
             rc={("systemctl", "reload-or-restart", "nginx"): 1})
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is False
    _assert_rolled_back(h)


def test_page_check_failure_rolls_back(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web.service"}, active={"ka9q-web.service"})
    seen = []
    assert smd_mod._write_ka9q_web_units(
        http_get=lambda p: seen.append(p) or False) is False
    assert seen == [8081]
    _assert_rolled_back(h)


def test_rollback_restores_the_kj6mki_site(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web-ws.socket"}, active={"ka9q-web-ws.socket"})
    ws_site = h.avail / "ka9q-web-ws"
    ws_site.write_text("x\n")
    (h.sites / "ka9q-web-ws").symlink_to(ws_site)
    assert smd_mod._write_ka9q_web_units(http_get=lambda p: False) is False
    assert os.readlink(h.sites / "ka9q-web-ws") == str(ws_site)
    assert {"ka9q-web-ws.socket"} <= h.enabled & h.active


def test_two_radiods_get_two_sockets_and_two_servers(smd_mod, monkeypatch, tmp_path):
    two = A + [("ka9q-web-b.socket", "b-status.local", 8083)]
    h = Host(smd_mod, monkeypatch, tmp_path, two)
    ports = []
    assert smd_mod._write_ka9q_web_units(
        http_get=lambda p: ports.append(p) or True) is True
    site = h.site.read_text()
    assert site.count("server {") == 2
    assert "listen 8081;" in site and "listen 8083;" in site
    assert sorted(p.name for p in h.env.glob("*.env")) == ["a.env", "b.env"]
    assert (h.env / "b.env").read_text() == kw.env_text("b", "b-status.local", 8083)
    for s in ("ka9q-web-a.socket", "ka9q-web-b.socket"):
        assert ["systemctl", "enable", "--now", s] in h.calls
    assert ports == [8081, 8083]


def test_writer_retires_units_for_dropped_ids(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web-old.socket"}, active={"ka9q-web-old.socket"})
    h.env.mkdir()
    (h.env / "old.env").write_text(kw.env_text("old", "old-status.local", 8083))
    (h.systemd / "ka9q-web-old.socket").write_text(kw.socket_text("old"))
    (h.systemd / "ka9q-web-old@.service").write_text(kw.worker_text("old", "o"))
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert ["systemctl", "disable", "--now", "ka9q-web-old.socket"] in h.calls
    for p in ("env/old.env", "systemd/ka9q-web-old.socket",
              "systemd/ka9q-web-old@.service"):
        assert not (tmp_path / p).exists(), p
    assert (h.env / "a.env").exists()


def test_dropped_id_comes_back_on_rollback(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web-old.socket"}, active={"ka9q-web-old.socket"})
    h.env.mkdir()
    (h.env / "old.env").write_text(kw.env_text("old", "old-status.local", 8083))
    (h.systemd / "ka9q-web-old.socket").write_text(kw.socket_text("old"))
    assert smd_mod._write_ka9q_web_units(http_get=lambda p: False) is False
    assert (h.env / "old.env").exists()
    assert (h.systemd / "ka9q-web-old.socket").read_text() == kw.socket_text("old")
    assert {"ka9q-web-old.socket"} <= h.enabled & h.active


def test_rerun_writes_and_reloads_nothing(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web.service"}, active={"ka9q-web.service"})
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    h.calls.clear()
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert not any(c[0] in ("install", "rm", "ln", "nginx") for c in h.calls)
    assert ["systemctl", "daemon-reload"] not in h.calls
    assert not any(c[:2] in (["systemctl", "enable"], ["systemctl", "disable"],
                             ["systemctl", "reload-or-restart"],
                             ["systemctl", "reload"], ["systemctl", "restart"])
                   for c in h.calls)


def test_rerun_with_a_stopped_socket_starts_it(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A)
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    h.active.discard("ka9q-web-a.socket")
    h.calls.clear()
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    assert ["systemctl", "enable", "--now", "ka9q-web-a.socket"] in h.calls


def test_no_targets_writes_nothing(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, [])
    # Not configured yet is its own outcome, not a failure (bring-up's
    # Stage 1 installs ka9q-web before `configure radiod`).
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is smd_mod.KA9Q_WEB_NO_TARGETS
    assert h.calls == []
    assert not h.site.exists()


def test_page_ok_needs_both_paths(smd_mod, monkeypatch):
    seen = []

    class _Resp:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(codes):
        class _O:
            def open(self, url, timeout=None):
                seen.append((url, timeout))
                return _Resp(codes[url.rsplit(":", 1)[1].split("/", 1)[1]])
        return lambda *a, **k: _O()

    import urllib.request
    monkeypatch.setattr(urllib.request, "build_opener",
                        opener({"": 200, "version.json": 200}))
    # The /ws probe has its own tests (test_ka9q_web_final_review.py).
    monkeypatch.setattr(smd_mod, "_ka9q_web_ws_ok", lambda port: True)
    assert smd_mod._page_ok(8081) is True
    assert ("http://127.0.0.1:8081/", 5) in seen
    assert ("http://127.0.0.1:8081/version.json", 5) in seen
    import time
    monkeypatch.setattr(time, "sleep", lambda s: None)
    monkeypatch.setattr(urllib.request, "build_opener",
                        opener({"": 200, "version.json": 404}))
    assert smd_mod._page_ok(8081) is False


def test_missing_nginx_withdraws_the_new_files(smd_mod, monkeypatch, tmp_path):
    # As root _run adds no sudo, so a missing nginx raises instead of rc 1.
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web.service"}, active={"ka9q-web.service"})
    real = h.run

    def run(cmd, **k):
        if cmd[0] == "nginx":
            raise FileNotFoundError("nginx")
        return real(cmd, **k)
    monkeypatch.setattr(smd_mod, "_run", run)
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is False
    assert not h.site.exists() and not os.path.lexists(h.link)
    assert {"ka9q-web.service"} <= h.enabled & h.active


def test_interrupt_after_socket_enable_rolls_back(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web.service"}, active={"ka9q-web.service"})
    real = h.run

    def run(cmd, **k):
        if cmd == ["systemctl", "reload-or-restart", "nginx"]:
            h.calls.append(cmd)
            raise KeyboardInterrupt
        return real(cmd, **k)
    monkeypatch.setattr(smd_mod, "_run", run)
    with pytest.raises(KeyboardInterrupt):
        smd_mod._write_ka9q_web_units(http_get=_ok)
    assert ["systemctl", "enable", "--now", "ka9q-web-a.socket"] in h.calls
    _assert_rolled_back(h)


def test_rerun_with_page_down_repairs(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A)
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    h.calls.clear()
    answers = iter([False, True])
    assert smd_mod._write_ka9q_web_units(http_get=lambda p: next(answers)) is True
    assert ["nginx", "-t"] in h.calls
    assert ["systemctl", "reload-or-restart", "nginx"] in h.calls


def test_retire_stops_running_workers(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web-old.socket"}, active={"ka9q-web-old.socket"})
    (h.systemd / "ka9q-web-old.socket").write_text(kw.socket_text("old"))
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    stop = h.index(["systemctl", "stop", "ka9q-web-old@*.service"])
    assert h.index(["systemctl", "disable", "--now", "ka9q-web-old.socket"]) < stop


def test_kj6mki_workers_are_stopped(smd_mod, monkeypatch, tmp_path):
    h = Host(smd_mod, monkeypatch, tmp_path, A,
             enabled={"ka9q-web-ws.socket"}, active={"ka9q-web-ws.socket"})
    assert smd_mod._write_ka9q_web_units(http_get=_ok) is True
    stop = h.index(["systemctl", "stop", "ka9q-web-ws@*.service"])
    assert h.index(["systemctl", "disable", "--now", "ka9q-web-ws.socket"]) < stop


# ── Task 4: build without onion; nginx package ──────────────────────────

class _NginxHost:
    """_run fake for `_ensure_nginx`: apt-cache policy, apt, file commands."""

    def __init__(self, smd, monkeypatch, root: Path, *, present, light=True,
                 apt_rc=0):
        self.calls = []
        self.apt_rc = apt_rc
        self.light = light
        self.present = present
        self.marker = root / "state" / "nginx-installed-by-smd"
        self.default = root / "sites-enabled" / "default"
        self.default.parent.mkdir(parents=True)
        self.default.write_text("default site\n")
        monkeypatch.setattr(smd, "_NGINX_MARKER", self.marker)
        monkeypatch.setattr(smd, "_NGINX_DEFAULT_SITE", self.default)
        # The retries stay; only their waits (40 s a package) go.
        monkeypatch.setattr(smd, "_APT_INSTALL_WAITS",
                            tuple(0 for _ in smd._APT_INSTALL_WAITS))
        monkeypatch.setattr(smd, "_run", self.run)
        monkeypatch.setattr(smd.shutil, "which",
                            lambda name, *a, **k:
                            (("/usr/sbin/nginx" if self.present else None)
                             if name == "nginx" else "/usr/bin/" + name))

    def run(self, cmd, **kw):
        argv = [str(c) for c in cmd]
        self.calls.append((argv, bool(kw.get("sudo"))))
        out = ""
        if argv[:2] == ["apt-cache", "policy"]:
            out = ("nginx-light:\n  Candidate: 1.26\n" if self.light
                   else "nginx-light:\n  Candidate: (none)\n")
        elif "install" in argv and argv[0].endswith("apt-get"):
            return types.SimpleNamespace(returncode=self.apt_rc, stdout="",
                                         stderr="e")
        elif argv[:2] == ["mkdir", "-p"]:
            Path(argv[2]).mkdir(parents=True, exist_ok=True)
        elif argv[0] == "touch":
            Path(argv[1]).touch()
        elif argv[:2] == ["rm", "-f"]:
            Path(argv[2]).unlink(missing_ok=True)
        return types.SimpleNamespace(returncode=0, stdout=out, stderr="")

    def apt_install(self):
        return [a for a, _ in self.calls
                if a[0].endswith("apt-get") and "install" in a]


def test_ensure_nginx_installs_and_drops_default_site(smd_mod, monkeypatch, tmp_path):
    h = _NginxHost(smd_mod, monkeypatch, tmp_path, present=False)
    assert smd_mod._ensure_nginx() is True
    (argv,) = h.apt_install()
    assert "nginx-light" in argv and "nginx" not in argv
    assert any("DPkg::Lock::Timeout" in a for a in argv)
    assert h.marker.exists()
    assert not h.default.exists()
    assert (["systemctl", "enable", "nginx"], True) in h.calls


def test_ensure_nginx_falls_back_to_nginx(smd_mod, monkeypatch, tmp_path):
    h = _NginxHost(smd_mod, monkeypatch, tmp_path, present=False, light=False)
    assert smd_mod._ensure_nginx() is True
    (argv,) = h.apt_install()
    assert "nginx" in argv and "nginx-light" not in argv


def test_preinstalled_nginx_keeps_default_site(smd_mod, monkeypatch, tmp_path):
    h = _NginxHost(smd_mod, monkeypatch, tmp_path, present=True)
    assert smd_mod._ensure_nginx() is True
    assert h.apt_install() == []
    assert h.default.exists()
    assert not h.marker.exists()


def test_ensure_nginx_apt_failure_returns_false(smd_mod, monkeypatch, tmp_path):
    h = _NginxHost(smd_mod, monkeypatch, tmp_path, present=False, apt_rc=100)
    assert smd_mod._ensure_nginx() is False
    assert not h.marker.exists()
    assert h.default.exists()


def test_native_deps_gate_ignores_gnutls_and_gcrypt(smd_mod, monkeypatch):
    seen = []

    def fake_run(argv, **kw):
        seen.append(list(argv))
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(smd_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(smd_mod.shutil, "which", lambda n, *a, **k: "/usr/bin/" + n)
    assert smd_mod._ensure_native_build_deps() is True
    pc = [a for a in seen if a[:1] == ["pkg-config"]]
    assert pc and all(a[-1] == "libbsd" for a in pc)
    assert "libgnutls28-dev" not in smd_mod._NATIVE_BUILD_DEPS
    assert "libgcrypt20-dev" not in smd_mod._NATIVE_BUILD_DEPS
    assert "libssl-dev" in smd_mod._NATIVE_BUILD_DEPS


_KA9Q_WEB_HEADER_PKGS = [
    ("/usr/include/iniparser/iniparser.h", "libiniparser-dev"),
    ("/usr/include/fftw3.h", "libfftw3-dev"),
    ("/usr/include/opus/opus.h", "libopus-dev"),
    # ka9q-web 2.94.1 and later: v4.0 bare metal, 2026-12-31.
    ("/usr/include/zlib.h", "zlib1g-dev"),
]


@pytest.mark.parametrize("header,pkg", _KA9Q_WEB_HEADER_PKGS)
def test_native_deps_carry_each_ka9q_web_header_package(smd_mod, header, pkg):
    # ka9q-web 2.91 includes iniparser, fftw3 and opus headers.  On a fresh
    # host with no SDR, radiod's build (and its dep pass) is deferred, so
    # ka9q-web cannot borrow them from it: v3.99 bare metal, 2026-12-18.
    assert pkg in smd_mod._NATIVE_BUILD_DEPS
    assert smd_mod.Path(header) in smd_mod._KA9Q_WEB_HEADERS


def _gate(smd_mod, monkeypatch, present):
    monkeypatch.setattr(smd_mod.subprocess, "run", lambda argv, **kw:
                        types.SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(smd_mod.shutil, "which", lambda n, *a, **k: "/usr/bin/" + n)
    monkeypatch.setattr(smd_mod.Path, "exists",
                        lambda self: str(self) in present)
    installs = []
    monkeypatch.setattr(smd_mod, "_apt",
                        lambda *a, **k: installs.append(a) or
                        types.SimpleNamespace(returncode=0, stderr=""))
    assert smd_mod._ensure_native_build_deps() is True
    return [a for a in installs if a[:1] == ("install",)]


@pytest.mark.parametrize("missing,pkg", _KA9Q_WEB_HEADER_PKGS)
def test_native_deps_gate_installs_when_a_ka9q_web_header_is_missing(
        smd_mod, monkeypatch, missing, pkg):
    present = {h for h, _ in _KA9Q_WEB_HEADER_PKGS} - {missing}
    installs = _gate(smd_mod, monkeypatch, present)
    assert installs and pkg in installs[0]


def test_native_deps_gate_runs_no_apt_when_every_header_is_present(
        smd_mod, monkeypatch):
    present = {h for h, _ in _KA9Q_WEB_HEADER_PKGS}
    assert _gate(smd_mod, monkeypatch, present) == []


def test_install_native_orders_build_nginx_units(smd_mod, monkeypatch):
    order = []
    monkeypatch.setattr(smd_mod, "get_entry", lambda *a, **k: object())
    monkeypatch.setattr(smd_mod, "_clone_repo", lambda *a, **k: Path("/x"))
    monkeypatch.setattr(smd_mod, "_build_ka9q_web",
                        lambda *a, **k: order.append("build") or True)
    monkeypatch.setattr(smd_mod, "_ka9q_web_291_installed", lambda: True)
    monkeypatch.setattr(smd_mod, "_ensure_nginx",
                        lambda: order.append("nginx") or True)
    monkeypatch.setattr(smd_mod, "_write_ka9q_web_units",
                        lambda: order.append("units") or True)
    assert smd_mod._install_ka9q_web_native({}) is True
    assert order == ["build", "nginx", "units"]
    order.clear()
    monkeypatch.setattr(smd_mod, "_ensure_nginx",
                        lambda: order.append("nginx") or False)
    assert smd_mod._install_ka9q_web_native({}) is False
    assert order == ["build", "nginx"]
