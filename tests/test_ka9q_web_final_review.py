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
