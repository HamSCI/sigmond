"""One ka9q-web per LOCAL radiod.

AC0G-B1 (2026-09-30) runs two radiods, one per RX888.  SIGMOND_RADIOD_STATUS
is unset there by design (CLIENT-CONTRACT §14.2), so the old single-unit
writer installed no ka9q-web at all.  The first local radiod must keep
ka9q-web.service on 8081 (the RAC web proxy port) so single-radiod stations
see no change.
"""
import importlib.util
import os

import pytest

from sigmond import coordination
from sigmond.coordination import Radiod


def _smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    spec = importlib.util.spec_from_loader("smd_mod", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__dict__["__file__"] = "bin/smd"
    exec(compile(open("bin/smd").read(), "bin/smd", "exec"), mod.__dict__)
    return mod


class _Coord:
    def __init__(self, radiods):
        self.radiods = {r.id: r for r in radiods}

    def local_radiods(self):
        return [r for r in self.radiods.values() if r.is_local]


@pytest.fixture
def smd():
    return _smd()


def _with(monkeypatch, radiods):
    monkeypatch.setattr(coordination, "load_coordination",
                        lambda *a, **k: _Coord(radiods))


def test_single_local_radiod_is_unchanged(smd, monkeypatch):
    _with(monkeypatch, [Radiod(id="b4", host="localhost", status_dns="AC0G-B4-status.local")])
    assert smd._ka9q_web_targets() == [("ka9q-web-b4.socket", "AC0G-B4-status.local", 8081)]


def test_two_local_radiods_get_two_units(smd, monkeypatch):
    _with(monkeypatch, [
        Radiod(id="ac0g-b1-b", host="localhost", status_dns="ac0g-b1-b-status.local"),
        Radiod(id="ac0g-b1-a", host="localhost", status_dns="ac0g-b1-a-status.local"),
    ])
    assert smd._ka9q_web_targets() == [
        ("ka9q-web-ac0g-b1-a.socket", "ac0g-b1-a-status.local", 8081),
        ("ka9q-web-ac0g-b1-b.socket", "ac0g-b1-b-status.local", 8083),
    ]


def test_second_radiod_skips_gmag_webui_port(smd, monkeypatch):
    _with(monkeypatch, [Radiod(id="a", host="localhost", status_dns="a-status.local"),
                        Radiod(id="b", host="localhost", status_dns="b-status.local")])
    assert smd._ka9q_web_targets() == [("ka9q-web-a.socket", "a-status.local", 8081),
                                      ("ka9q-web-b.socket", "b-status.local", 8083)]


def test_first_radiod_always_8081(smd):
    assert smd._ka9q_web_port(0, frozenset({8081})) == 8081


def test_ports_skip_reserved_and_count_up(smd):
    assert smd._ka9q_web_port(1, frozenset({8082, 8000})) == 8083
    assert smd._ka9q_web_port(2, frozenset({8082, 8000})) == 8084


def test_remote_radiods_get_units_after_the_local_ones(smd, monkeypatch):
    """The decoder host serves every page, including one for a radiod on
    another host (AI6VN-PM VM 101, 2026-11-01); the first LOCAL radiod keeps
    8081 even when a remote id sorts before it."""
    _with(monkeypatch, [
        Radiod(id="zz-here", host="localhost", status_dns="zz-here-status.local"),
        Radiod(id="aa-there", host="AI6VN-R1", status_dns="aa-there-status.local"),
    ])
    assert smd._ka9q_web_targets() == [
        ("ka9q-web-zz-here.socket", "zz-here-status.local", 8081),
        ("ka9q-web-aa-there.socket", "aa-there-status.local", 8083),
    ]


def test_workers_need_no_radiod_runtime():
    """A client host serves pages for a remote radiod (AC0G-B2): no `radio`
    user, no radiod ReadWritePaths."""
    from sigmond.ka9q_web_units import worker_text
    t = worker_text("a", "a-status.local")
    assert "DynamicUser=yes" in t
    assert "User=radio" not in t
    assert "ReadWritePaths" not in t


def test_template_is_cpu_fenced():
    from sigmond.cpu import AFFINITY_UNITS
    assert "ka9q-web@.service" in AFFINITY_UNITS


# ---------------------------------------------------- radiod rename (spec §10.2)

def _loc(rid):
    return Radiod(id=rid, host="localhost", status_dns=f"{rid}-status.local")


def test_targets_for_is_pure_and_sorted(smd, monkeypatch):
    monkeypatch.setattr(coordination, "load_coordination",
                        lambda *a, **k: pytest.fail("targets_for must not load"))
    before = smd._ka9q_web_targets_for([_loc("omni"), _loc("AI6VN")])
    assert before == [("ka9q-web-AI6VN.socket", "AI6VN-status.local", 8081),
                      ("ka9q-web-omni.socket", "omni-status.local", 8083)]
    after = smd._ka9q_web_targets_for([_loc("se"), _loc("omni")])
    assert after == [("ka9q-web-omni.socket", "omni-status.local", 8081),
                     ("ka9q-web-se.socket", "se-status.local", 8083)]


def test_targets_still_reads_coordination(smd, monkeypatch):
    _with(monkeypatch, [_loc("omni"), _loc("AI6VN")])
    assert smd._ka9q_web_targets() == smd._ka9q_web_targets_for(
        [_loc("AI6VN"), _loc("omni")])


def test_port_map_lines(smd):
    assert smd._ka9q_web_port_map([("ka9q-web-a.socket", "a-status.local", 8081)]) \
        == ["ka9q-web: ka9q-web-a.socket  a-status.local  :8081"]


def test_port_map_marks_a_changed_8081_holder(smd, monkeypatch):
    # AI6VN renamed to zz: omni now sorts first and takes 8081.
    _with(monkeypatch, [_loc("AI6VN"), _loc("omni")])
    before, after = smd._ka9q_web_port_map_for_rename("AI6VN", "zz")
    assert before == ["ka9q-web: ka9q-web-AI6VN.socket  AI6VN-status.local  :8081",
                      "ka9q-web: ka9q-web-omni.socket  omni-status.local  :8083"]
    assert after == ["ka9q-web: ka9q-web-omni.socket  omni-status.local  :8081"
                     "  <- 8081 holder changes",
                     "ka9q-web: ka9q-web-zz.socket  zz-status.local  :8083"]


def test_port_map_keeps_8081_holder_unmarked(smd, monkeypatch):
    # omni -> se: AI6VN still sorts first; only the templated unit moves.
    _with(monkeypatch, [_loc("AI6VN"), _loc("omni")])
    _, after = smd._ka9q_web_port_map_for_rename("omni", "se")
    assert after == ["ka9q-web: ka9q-web-AI6VN.socket  AI6VN-status.local  :8081",
                     "ka9q-web: ka9q-web-se.socket  se-status.local  :8083"]
    # Renaming the 8081 holder itself, keeping it first, is no holder change.
    _, after = smd._ka9q_web_port_map_for_rename("AI6VN", "AA")
    assert "holder" not in after[0]


class _Host:
    """Fakes _run / the writer / is_active for the rename hook."""

    class _R:
        returncode = 0
        stdout = stderr = ""

    def __init__(self, smd, monkeypatch, active=()):
        self.calls, self.active = [], set(active)
        monkeypatch.setattr(smd, "_run", self.run)
        monkeypatch.setattr(smd, "_write_ka9q_web_units",
                            lambda: self.calls.append(["WRITER"]) or True)
        monkeypatch.setattr(smd, "_KA9Q_WEB_UNIT", _Exists())
        import os as _os
        from pathlib import Path as _P
        monkeypatch.setattr(_P, "unlink", lambda *a, **k: pytest.fail("no direct unlink"))
        monkeypatch.setattr(_os, "remove", lambda *a, **k: pytest.fail("no direct remove"))

    def run(self, cmd, **k):
        assert k.get("sudo")
        self.calls.append(cmd)
        if cmd[:2] == ["systemctl", "stop"]:
            self.active.discard(cmd[2])
        if cmd[:2] == ["systemctl", "restart"]:
            self.active.add(cmd[2])
        return self._R()

    def is_active(self, unit):
        return unit in self.active

    def did(self, verb):
        return [c[2] for c in self.calls if c[:2] == ["systemctl", verb]]


class _Exists:
    def exists(self):
        return True


def _rename(smd, monkeypatch, host, old, new, before_ids, after_ids, active,
            handler_web=None):
    """Run the hook as the dispatch would: before taken first, then the
    handler stops the ka9q-web units it owns (web_units_for: the plain unit
    when the planner edited it, plus ka9q-web@<old>), then the hook."""
    before = smd._ka9q_web_targets_for([_loc(i) for i in before_ids])
    was = {u: u in active for u, _s, _p in before}
    if handler_web is None:
        handler_web = [u for u, s, _p in before
                       if u == "ka9q-web.service" and s == f"{old}-status.local"]
        handler_web.append(f"ka9q-web@{old}.service")
    for u in handler_web:                # radiod_rename stops these first
        host.active.discard(u)
    _with(monkeypatch, [_loc(i) for i in after_ids])
    allowed = set()
    lines = smd._ka9q_web_rewrite_for_rename(
        old, new, before=before, was_active=was,
        old_status=f"{old}-status.local", allowed=allowed,
        handler_web=handler_web, is_active=host.is_active)
    return lines, allowed


def test_rewrite_reloads_before_any_restart(smd, monkeypatch):
    # Rob's AI6VN -> omni (beside se): AI6VN's plain unit keeps 8081 as
    # omni.  The handler rewrote the plain unit file already, so the writer
    # sees no change and would not reload on its own.
    host = _Host(smd, monkeypatch, active={"ka9q-web.service", "ka9q-web@se.service"})
    lines, allowed = _rename(smd, monkeypatch, host, "AI6VN", "omni",
                             ["AI6VN", "se"], ["omni", "se"],
                             active={"ka9q-web.service", "ka9q-web@se.service"})
    reload_at = host.calls.index(["systemctl", "daemon-reload"])
    assert host.calls.index(["WRITER"]) < reload_at
    restarts = [i for i, c in enumerate(host.calls) if c[:2] == ["systemctl", "restart"]]
    assert all(i > reload_at for i in restarts)
    # The plain unit served the old radiod: the handler starts it after
    # radiod@omni; the bystander @se is untouched.
    assert allowed == {"ka9q-web.service"}
    assert host.did("restart") == [] and host.did("stop") == []


def test_rewrite_restart_of_changed_bystander_follows_reload(smd, monkeypatch):
    host = _Host(smd, monkeypatch, active={"ka9q-web.service", "ka9q-web@omni.service"})
    _rename(smd, monkeypatch, host, "AI6VN", "zz", ["AI6VN", "omni"], ["zz", "omni"],
            active={"ka9q-web.service", "ka9q-web@omni.service"})
    reload_at = host.calls.index(["systemctl", "daemon-reload"])
    first_restart = next(i for i, c in enumerate(host.calls)
                         if c[:2] == ["systemctl", "restart"])
    assert reload_at < first_restart


def test_rewrite_for_rename_retires_stale_templated_unit(smd, monkeypatch):
    # AI6VN -> zz beside omni flips the 8081 holder: @omni vanishes, the
    # plain unit now serves omni and zz's page moves to @zz.
    host = _Host(smd, monkeypatch, active={"ka9q-web.service", "ka9q-web@omni.service"})
    lines, allowed = _rename(smd, monkeypatch, host, "AI6VN", "zz",
                             ["AI6VN", "omni"], ["zz", "omni"],
                             active={"ka9q-web.service", "ka9q-web@omni.service"})
    assert ["systemctl", "stop", "ka9q-web@omni.service"] in host.calls
    assert ["systemctl", "disable", "ka9q-web@omni.service"] in host.calls
    assert ["rm", "-f", "/etc/sigmond/ka9q-web/omni.env"] in host.calls
    # zz's page was up (on the plain unit): it comes up on @zz.
    assert "ka9q-web@zz.service" in host.did("restart")
    # omni's page was up: the plain unit, which the handler stopped, is
    # started by the handler after radiod (allowed), not here.
    assert allowed == {"ka9q-web.service"}
    text = "\n".join(lines)
    assert "ka9q-web: ka9q-web@omni.service  omni-status.local  :8083" in text
    assert "ka9q-web: ka9q-web@zz.service  zz-status.local  :8083" in text
    assert "stopped and disabled ka9q-web@omni.service" in text
    assert "restarted ka9q-web@zz.service" in text


def test_flip_with_parked_bystander_keeps_it_parked(smd, monkeypatch):
    # omni's page was parked: the plain unit (now omni's) must not be
    # started by the handler, and zz's page still comes up.
    host = _Host(smd, monkeypatch, active={"ka9q-web.service"})
    lines, allowed = _rename(smd, monkeypatch, host, "AI6VN", "zz",
                             ["AI6VN", "omni"], ["zz", "omni"],
                             active={"ka9q-web.service"})
    assert "ka9q-web.service" not in allowed
    assert "ka9q-web.service" not in host.did("restart")
    assert "ka9q-web@zz.service" in host.did("restart")
    assert any("left stopped" in x and "ka9q-web.service" in x for x in lines)


def test_flip_with_parked_renamed_page_starts_nothing_for_it(smd, monkeypatch):
    host = _Host(smd, monkeypatch, active={"ka9q-web@omni.service"})
    lines, allowed = _rename(smd, monkeypatch, host, "AI6VN", "zz",
                             ["AI6VN", "omni"], ["zz", "omni"],
                             active={"ka9q-web@omni.service"})
    assert host.did("restart") == ["ka9q-web.service"]   # omni's page, new def
    assert allowed == set()


def test_rewrite_for_rename_plain_unit_env_untouched(smd, monkeypatch):
    host = _Host(smd, monkeypatch, active={"ka9q-web.service", "ka9q-web@omni.service"})
    lines, allowed = _rename(smd, monkeypatch, host, "omni", "se",
                             ["AI6VN", "omni"], ["AI6VN", "se"],
                             active={"ka9q-web.service", "ka9q-web@omni.service"})
    assert ["systemctl", "stop", "ka9q-web@omni.service"] in host.calls
    assert ["rm", "-f", "/etc/sigmond/ka9q-web/omni.env"] in host.calls
    assert host.did("restart") == []
    assert allowed == {"ka9q-web@se.service"}


def test_start_gate_passes_only_allowed_ka9q_web_starts(smd):
    seen = []
    allowed = {"ka9q-web@se.service"}
    gated = smd._ka9q_web_start_gate(lambda *a: seen.append(a) or 0, allowed)
    assert gated("start", "ka9q-web.service") == 0
    gated("start", "ka9q-web@se.service")
    gated("start", "radiod@se.service")
    gated("stop", "ka9q-web.service")
    assert seen == [("start", "ka9q-web@se.service"), ("start", "radiod@se.service"),
                    ("stop", "ka9q-web.service")]


def test_dispatch_dry_run_reaches_handler_with_hooks(smd, monkeypatch):
    from sigmond.commands import radiod_rename as rr
    seen = {}

    def fake(args):
        seen["args"] = (args.old, args.new, args.dry_run)
        seen["rewrite"] = rr.ka9q_web_rewrite
        seen["port_map"] = rr.ka9q_web_port_map
        return 7

    monkeypatch.setattr(rr, "cmd_radiod_rename", fake)
    monkeypatch.setattr(rr, "ka9q_web_rewrite", rr.ka9q_web_rewrite)
    monkeypatch.setattr(rr, "ka9q_web_port_map", rr.ka9q_web_port_map)
    monkeypatch.setattr(rr, "systemctl", rr.systemctl)
    monkeypatch.setattr(smd, "_need_root", lambda name: pytest.fail("dry run elevates"))
    _with(monkeypatch, [_loc("a")])
    import sys as _sys
    monkeypatch.setattr(_sys, "argv", ["smd", "admin", "radiod", "rename", "a", "b", "--dry-run"])
    assert smd.main() == 7
    assert seen["args"] == ("a", "b", True)
    assert seen["port_map"] is smd._ka9q_web_port_map_for_rename
    assert seen["rewrite"] is not None and seen["rewrite"].__name__ != "ka9q_web_rewrite"
    assert rr.systemctl.__name__ == "gated"


def test_symlinked_plain_unit_is_restarted_by_the_hook(smd, monkeypatch):
    # /etc/systemd/system/ka9q-web.service is a symlink: the planner skips
    # it, so the handler neither stops nor starts it (web_units_for leaves
    # it out).  The hook must restart it after the reload, or the page keeps
    # the old -m and serves a dead status on 8081.
    host = _Host(smd, monkeypatch, active={"ka9q-web.service", "ka9q-web@se.service"})
    lines, allowed = _rename(smd, monkeypatch, host, "AI6VN", "omni",
                             ["AI6VN", "se"], ["omni", "se"],
                             active={"ka9q-web.service", "ka9q-web@se.service"},
                             handler_web=["ka9q-web@AI6VN.service"])
    reload_at = host.calls.index(["systemctl", "daemon-reload"])
    restart = host.calls.index(["systemctl", "restart", "ka9q-web.service"])
    assert reload_at < restart
    assert "ka9q-web.service" not in allowed
    assert "ka9q-web@se.service" not in host.did("restart")


def test_handler_owned_unit_still_active_is_restarted_not_deferred(smd, monkeypatch):
    # The handler's list names the plain unit, yet it is still running at
    # hook time (the handler's stop did not take): restart it here.
    host = _Host(smd, monkeypatch, active={"ka9q-web.service"})
    before = smd._ka9q_web_targets_for([_loc("AI6VN")])
    _with(monkeypatch, [_loc("omni")])
    allowed = set()
    smd._ka9q_web_rewrite_for_rename(
        "AI6VN", "omni", before=before, was_active={"ka9q-web.service": True},
        old_status="AI6VN-status.local", allowed=allowed,
        handler_web=["ka9q-web.service", "ka9q-web@AI6VN.service"],
        is_active=host.is_active)
    assert host.did("restart") == ["ka9q-web.service"]
    assert host.calls.index(["systemctl", "daemon-reload"]) < \
        host.calls.index(["systemctl", "restart", "ka9q-web.service"])
    assert allowed == set()


def test_page_that_was_not_up_is_disabled_after_the_writer(smd, monkeypatch):
    # The writer enables every target; a page that was down before stays
    # down at the next boot too.
    host = _Host(smd, monkeypatch, active={"ka9q-web.service"})
    lines, allowed = _rename(smd, monkeypatch, host, "omni", "se",
                             ["AI6VN", "omni"], ["AI6VN", "se"],
                             active={"ka9q-web.service"})
    writer = host.calls.index(["WRITER"])
    disable = host.calls.index(["systemctl", "disable", "ka9q-web@se.service"])
    assert writer < disable
    assert "ka9q-web.service" not in host.did("disable")
    assert any("ka9q-web@se.service" in x and "disabled" in x for x in lines)


def test_hook_failure_carries_the_actions_taken(smd, monkeypatch):
    host = _Host(smd, monkeypatch, active={"ka9q-web.service", "ka9q-web@omni.service"})
    real = host.run

    def run(cmd, **k):
        if cmd[:2] == ["systemctl", "restart"]:
            raise OSError("sudo went away")
        return real(cmd, **k)
    monkeypatch.setattr(smd, "_run", run)
    with pytest.raises(Exception) as ei:
        _rename(smd, monkeypatch, host, "AI6VN", "zz", ["AI6VN", "omni"], ["zz", "omni"],
                active={"ka9q-web.service", "ka9q-web@omni.service"})
    lines = ei.value.lines
    assert "ka9q-web: stopped and disabled ka9q-web@omni.service" in lines
    assert "ka9q-web: removed /etc/sigmond/ka9q-web/omni.env" in lines
    assert not any(x.startswith("  ") for x in lines)     # no port map


def test_hook_reload_failure_carries_the_writer(smd, monkeypatch):
    host = _Host(smd, monkeypatch, active={"ka9q-web.service"})
    real = host.run

    class _Bad:
        returncode = 1
        stdout = stderr = ""

    monkeypatch.setattr(smd, "_run", lambda cmd, **k: _Bad() if cmd == [
        "systemctl", "daemon-reload"] else real(cmd, **k))
    with pytest.raises(Exception) as ei:
        _rename(smd, monkeypatch, host, "AI6VN", "omni", ["AI6VN"], ["omni"],
                active={"ka9q-web.service"})
    assert ei.value.lines == ["ka9q-web: units regenerated (writer ran)"]


def test_dispatch_passes_the_handlers_web_units_to_the_hook(smd, monkeypatch):
    from sigmond.commands import radiod_rename as rr
    seen = {}

    def fake(args):
        rr.web_units_owned = ["ka9q-web@a.service"]
        seen["lines"] = rr.ka9q_web_rewrite("a", "b")
        return 0

    def hook(old, new, **k):
        seen["kw"] = k
        return []

    monkeypatch.setattr(rr, "cmd_radiod_rename", fake)
    monkeypatch.setattr(rr, "ka9q_web_rewrite", rr.ka9q_web_rewrite)
    monkeypatch.setattr(rr, "ka9q_web_port_map", rr.ka9q_web_port_map)
    monkeypatch.setattr(rr, "systemctl", rr.systemctl)
    monkeypatch.setattr(rr, "is_active", lambda u: False)
    monkeypatch.setattr(rr, "web_units_owned", None)
    monkeypatch.setattr(smd, "_need_root", lambda name: False)
    monkeypatch.setattr(smd, "_ka9q_web_rewrite_for_rename", hook)
    monkeypatch.setattr(smd, "_radiod_conf_status", lambda i: f"{i}-status.local")
    _with(monkeypatch, [_loc("a")])
    import sys as _sys
    monkeypatch.setattr(_sys, "argv", ["smd", "admin", "radiod", "rename", "a", "b", "--yes"])
    assert smd.main() == 0
    assert seen["kw"]["handler_web"] == ["ka9q-web@a.service"]


# ------------------------------------------- lifecycle shim lookup (AC0G-B1)

def test_shim_lookup_prefers_the_running_checkout(tmp_path):
    """B1 kept install.sh's 09-28 copy without templated_units, so
    `smd disable ka9q-web` left ka9q-web@ac0g-b1-b running."""
    from sigmond.component_state import fallback_shim_path
    repo, installed = tmp_path / "repo", tmp_path / "etc"
    repo.mkdir(); installed.mkdir()
    (installed / "ka9q-web.deploy.toml").write_text(
        '[systemd]\nunits = ["ka9q-web.service"]\n')
    assert fallback_shim_path("ka9q-web", repo=repo,
                              installed=installed) == installed / "ka9q-web.deploy.toml"
    (repo / "ka9q-web.deploy.toml").write_text(
        '[systemd]\nunits = ["ka9q-web.service"]\n'
        'templated_units = ["ka9q-web@.service"]\n')
    assert fallback_shim_path("ka9q-web", repo=repo,
                              installed=installed) == repo / "ka9q-web.deploy.toml"
    assert fallback_shim_path("nothing", repo=repo, installed=installed) is None


def test_repo_shim_declares_instance_sockets():
    """2.91: one ka9q-web-<rid>.socket per env file; nginx is no lifecycle
    unit of ka9q-web, so `smd stop ka9q-web` never stops it."""
    import tomllib
    from sigmond.component_state import fallback_shim_path
    path = fallback_shim_path("ka9q-web")
    assert path is not None and "etc/clients" in str(path)
    systemd = tomllib.loads(path.read_text())["systemd"]
    assert systemd["instance_units"] == ["ka9q-web-{instance}.socket"]
    assert systemd["env_dir"] == "/etc/sigmond/ka9q-web"
    assert systemd.get("units", []) == []
    assert systemd.get("templated_units", []) == []
