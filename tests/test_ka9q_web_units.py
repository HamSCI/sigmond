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
from sigmond import ka9q_web_units as kw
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


# ------------------------------------------------ radiod rename (2.91 shape)
#
# The hook runs after the handler's writes.  _write_ka9q_web_units does the
# whole change: it retires ka9q-web-<old>.*, writes ka9q-web-<new>.*,
# daemon-reloads, enables the sockets and reloads nginx once.  The hook only
# keeps a page that was not up before switched off.  Nothing is restarted:
# a worker is spawned per connection and an old one ends with its browser.

from tests.test_ka9q_web_writer import Host as _WHost


def _ok(port):
    return True


def _station(smd, monkeypatch, tmp_path, ids, *, parked=()):
    """A migrated station serving ``ids``; the pages of ``parked`` are off."""
    before = smd._ka9q_web_targets_for([_loc(i) for i in ids])
    h = _WHost(smd, monkeypatch, tmp_path, before)
    real = smd._write_ka9q_web_units
    monkeypatch.setattr(smd, "_write_ka9q_web_units",
                        lambda **k: h.calls.append(["WRITER"]) or real(http_get=_ok))
    assert real(http_get=_ok)
    for rid in parked:
        h.enabled.discard(f"ka9q-web-{rid}.socket")
        h.active.discard(f"ka9q-web-{rid}.socket")
    h.calls.clear()
    return h, before


def _rename(smd, h, before, old, new, after_ids):
    """As the dispatch, then the handler, would: page state read first, the
    handler stops ka9q-web-<old>.socket, then the hook."""
    was = smd._ka9q_web_pages_up(before, lambda u: u in h.active)
    h.active.discard(f"ka9q-web-{old}.socket")
    h.targets = smd._ka9q_web_targets_for([_loc(i) for i in after_ids])
    allowed = set()
    lines = smd._ka9q_web_rewrite_for_rename(
        old, new, before=before, was_active=was,
        old_status=f"{old}-status.local", allowed=allowed)
    return lines, allowed


def _nginx_reloads(h):
    return [c for c in h.calls if c[0] == "systemctl" and c[-1] == "nginx"
            and c[1] in ("reload", "reload-or-restart", "restart")]


def _touching(h, unit):
    return [c for c in h.calls if c[0] == "systemctl" and c[-1] == unit
            and c[1] in ("stop", "disable", "restart", "start")]


def test_rename_writes_new_socket_and_retires_old(smd, monkeypatch, tmp_path):
    # A fresh 2.91 host (no legacy unit file): the hook must not bail.
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN"])
    lines, allowed = _rename(smd, h, before, "AI6VN", "omni", ["omni"])
    assert h.calls.count(["WRITER"]) == 1
    assert ["systemctl", "disable", "--now", "ka9q-web-AI6VN.socket"] in h.calls
    for gone in ("ka9q-web-AI6VN.socket", "ka9q-web-AI6VN@.service"):
        assert not (h.systemd / gone).exists()
    assert not (h.env / "AI6VN.env").exists()
    assert "ka9q-web-omni.socket" in h.enabled & h.active
    assert (h.env / "omni.env").read_text() == \
        kw.env_text("omni", "omni-status.local", 8081)      # port unchanged
    assert (h.systemd / "ka9q-web-omni@.service").read_text() == \
        kw.worker_text("omni", "omni-status.local")
    assert h.site.read_text() == kw.site_text([("omni", 8081)])
    # daemon-reload before the new socket starts; nginx reloaded once;
    # nothing restarted (workers end with their browser sessions).
    assert h.index(["systemctl", "daemon-reload"]) < \
        h.index(["systemctl", "enable", "--now", "ka9q-web-omni.socket"])
    assert len(_nginx_reloads(h)) == 1
    assert h.sysctl("restart") == []
    assert allowed == {"ka9q-web-omni.socket"}
    text = "\n".join(lines)
    assert "ka9q-web port map before:" in text and "ka9q-web port map after:" in text
    assert "ka9q-web-AI6VN.socket  AI6VN-status.local  :8081" in text
    assert "ka9q-web-omni.socket  omni-status.local  :8081" in text


def test_rename_on_unmigrated_host_migrates_and_renames(smd, monkeypatch, tmp_path):
    # Still on the resident units: ka9q-web.service (AI6VN, 8081) and
    # ka9q-web@omni.service, both up.  omni -> se migrates in the same step.
    before = smd._ka9q_web_targets_for([_loc("AI6VN"), _loc("omni")])
    legacy = {"ka9q-web.service", "ka9q-web@omni.service"}
    h = _WHost(smd, monkeypatch, tmp_path, before, enabled=legacy,
               active=legacy, instances=["ka9q-web@omni.service"])
    (h.systemd / "ka9q-web.service").write_text(
        "[Service]\nExecStart=/usr/local/sbin/ka9q-web -m AI6VN-status.local -p 8081\n")
    h.env.mkdir(parents=True, exist_ok=True)
    (h.env / "omni.env").write_text("STATUS=omni-status.local\nPORT=8083\n")
    real = smd._write_ka9q_web_units
    monkeypatch.setattr(smd, "_write_ka9q_web_units",
                        lambda **k: h.calls.append(["WRITER"]) or real(http_get=_ok))
    lines, allowed = _rename(smd, h, before, "omni", "se", ["AI6VN", "se"])
    assert h.calls.count(["WRITER"]) == 1
    for u in legacy:
        assert ["systemctl", "disable", "--now", u] in h.calls
        assert u not in h.active
    # Both pages were up on the old units: both sockets stay up.
    assert {"ka9q-web-AI6VN.socket", "ka9q-web-se.socket"} <= h.enabled & h.active
    assert allowed == {"ka9q-web-AI6VN.socket", "ka9q-web-se.socket"}
    assert not (h.env / "omni.env").exists()
    assert (h.env / "se.env").read_text() == kw.env_text("se", "se-status.local", 8083)
    assert len(_nginx_reloads(h)) == 1
    assert h.sysctl("restart") == []
    assert not any("left stopped" in x for x in lines)


def test_rename_flip_moves_the_bystander_page_without_a_restart(smd, monkeypatch, tmp_path):
    # AI6VN -> zz beside omni: omni now sorts first and takes 8081.  Its
    # socket is not touched; the nginx reload moves the page.
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN", "omni"])
    lines, allowed = _rename(smd, h, before, "AI6VN", "zz", ["zz", "omni"])
    assert _touching(h, "ka9q-web-omni.socket") == []
    assert h.site.read_text() == kw.site_text([("omni", 8081), ("zz", 8083)])
    assert (h.env / "omni.env").read_text() == \
        kw.env_text("omni", "omni-status.local", 8081)
    assert len(_nginx_reloads(h)) == 1
    assert h.sysctl("restart") == []
    assert allowed == {"ka9q-web-omni.socket", "ka9q-web-zz.socket"}
    assert any("<- 8081 holder changes" in x for x in lines)


def test_rename_of_a_bystander_leaves_the_8081_page_alone(smd, monkeypatch, tmp_path):
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN", "omni"])
    env_before = (h.env / "AI6VN.env").read_text()
    lines, allowed = _rename(smd, h, before, "omni", "se", ["AI6VN", "se"])
    assert _touching(h, "ka9q-web-AI6VN.socket") == []
    assert (h.env / "AI6VN.env").read_text() == env_before
    assert ["systemctl", "disable", "--now", "ka9q-web-omni.socket"] in h.calls
    assert not (h.env / "omni.env").exists()
    assert allowed == {"ka9q-web-AI6VN.socket", "ka9q-web-se.socket"}
    assert not any("holder" in x for x in lines)


def test_flip_with_parked_bystander_keeps_it_parked(smd, monkeypatch, tmp_path):
    # omni's page was parked: the writer enables every socket, so the hook
    # switches omni's off again; zz's page still comes up.
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN", "omni"],
                         parked=["omni"])
    lines, allowed = _rename(smd, h, before, "AI6VN", "zz", ["zz", "omni"])
    assert allowed == {"ka9q-web-zz.socket"}
    assert "ka9q-web-omni.socket" not in h.enabled | h.active
    assert "ka9q-web-zz.socket" in h.enabled & h.active
    assert any("left stopped" in x and "ka9q-web-omni.socket" in x for x in lines)


def test_flip_with_parked_renamed_page_starts_nothing_for_it(smd, monkeypatch, tmp_path):
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN", "omni"],
                         parked=["AI6VN"])
    lines, allowed = _rename(smd, h, before, "AI6VN", "zz", ["zz", "omni"])
    assert allowed == {"ka9q-web-omni.socket"}
    assert "ka9q-web-zz.socket" not in h.enabled | h.active
    assert _touching(h, "ka9q-web-omni.socket") == []


def test_page_that_was_not_up_is_disabled_after_the_writer(smd, monkeypatch, tmp_path):
    # The writer enables every target; a page that was down before stays
    # down, at the next boot too.
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN", "omni"],
                         parked=["omni"])
    lines, allowed = _rename(smd, h, before, "omni", "se", ["AI6VN", "se"])
    nginx = h.index(["systemctl", "reload-or-restart", "nginx"])
    off = h.index(["systemctl", "disable", "--now", "ka9q-web-se.socket"])
    assert nginx < off
    assert _touching(h, "ka9q-web-AI6VN.socket") == []
    assert any("ka9q-web-se.socket" in x and "disabled" in x for x in lines)


def test_hook_failure_carries_the_actions_taken(smd, monkeypatch, tmp_path):
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN", "omni", "se"],
                         parked=["omni", "se"])
    real = h.run

    def run(cmd, **k):
        if cmd == ["systemctl", "disable", "--now", "ka9q-web-sx.socket"]:
            raise OSError("sudo went away")
        return real(cmd, **k)
    monkeypatch.setattr(smd, "_run", run)
    with pytest.raises(Exception) as ei:
        _rename(smd, h, before, "se", "sx", ["AI6VN", "omni", "sx"])
    lines = ei.value.lines
    assert lines[0].startswith("ka9q-web: pages rewritten")
    assert any("ka9q-web-omni.socket" in x and "left stopped" in x for x in lines)
    assert not any(x.startswith("  ") for x in lines)     # no port map


def test_writer_failure_raises_and_allows_nothing(smd, monkeypatch, tmp_path):
    h, before = _station(smd, monkeypatch, tmp_path, ["AI6VN"])
    monkeypatch.setattr(smd, "_write_ka9q_web_units", lambda **k: False)
    allowed = set()
    h.targets = smd._ka9q_web_targets_for([_loc("omni")])
    with pytest.raises(RuntimeError) as ei:
        smd._ka9q_web_rewrite_for_rename(
            "AI6VN", "omni", before=before,
            was_active={"ka9q-web-AI6VN.socket": True},
            old_status="AI6VN-status.local", allowed=allowed)
    assert allowed == set()
    assert any("writer failed" in x for x in ei.value.lines)


def test_hook_skips_a_host_without_ka9q_web(smd, monkeypatch, tmp_path):
    before = smd._ka9q_web_targets_for([_loc("AI6VN")])
    h = _WHost(smd, monkeypatch, tmp_path, before)
    monkeypatch.setattr(smd, "_write_ka9q_web_units",
                        lambda **k: pytest.fail("no ka9q-web here"))
    lines = smd._ka9q_web_rewrite_for_rename(
        "AI6VN", "omni", before=before, was_active={},
        old_status="AI6VN-status.local", allowed=set())
    assert lines == ["ka9q-web: no units installed here; nothing to regenerate"]


def test_ka9q_web_present_in_either_shape(smd, monkeypatch, tmp_path):
    h = _WHost(smd, monkeypatch, tmp_path, [])
    assert not smd._ka9q_web_present()
    (h.systemd / "ka9q-web@.service").write_text("legacy\n")
    assert smd._ka9q_web_present()
    (h.systemd / "ka9q-web@.service").unlink()
    (h.systemd / "ka9q-web-a.socket").write_text("x\n")
    assert smd._ka9q_web_present()
    (h.systemd / "ka9q-web-a.socket").unlink()
    h.env.mkdir(parents=True, exist_ok=True)
    (h.env / "a.env").write_text("x\n")
    assert smd._ka9q_web_present()


def test_pages_up_reads_the_legacy_units_while_not_migrated(smd):
    before = smd._ka9q_web_targets_for([_loc("AI6VN"), _loc("omni"), _loc("se")])
    up = {"ka9q-web.service", "ka9q-web-se.socket"}
    assert smd._ka9q_web_pages_up(before, lambda u: u in up) == {
        "ka9q-web-AI6VN.socket": True,       # the resident 8081 unit
        "ka9q-web-omni.socket": False,
        "ka9q-web-se.socket": True}
    assert smd._ka9q_web_pages_up(before, lambda u: u == "ka9q-web@omni.service") \
        ["ka9q-web-omni.socket"] is True


def test_start_gate_passes_only_ka9q_web_sockets(smd):
    seen = []
    allowed = {"ka9q-web-se.socket"}
    gated = smd._ka9q_web_start_gate(lambda *a: seen.append(a) or 0, allowed)
    for unit in ("ka9q-web.service", "ka9q-web@se.service",
                 "ka9q-web-omni.socket", "ka9q-web-se@1.service"):
        assert gated("start", unit) == 0
    gated("start", "ka9q-web-se.socket")
    gated("start", "radiod@se.service")
    gated("stop", "ka9q-web-omni.socket")
    assert seen == [("start", "ka9q-web-se.socket"), ("start", "radiod@se.service"),
                    ("stop", "ka9q-web-omni.socket")]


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



def test_dispatch_reads_page_state_before_the_handler(smd, monkeypatch):
    # An unmigrated host: the 8081 page runs on the resident unit, so the
    # page state the hook gets says up although ka9q-web-a.socket is not.
    from sigmond.commands import radiod_rename as rr
    seen = {}

    def fake(args):
        seen["lines"] = rr.ka9q_web_rewrite("a", "b")
        return 0

    def hook(old, new, **k):
        seen["kw"] = k
        return []

    monkeypatch.setattr(rr, "cmd_radiod_rename", fake)
    monkeypatch.setattr(rr, "ka9q_web_rewrite", rr.ka9q_web_rewrite)
    monkeypatch.setattr(rr, "ka9q_web_port_map", rr.ka9q_web_port_map)
    monkeypatch.setattr(rr, "systemctl", rr.systemctl)
    monkeypatch.setattr(rr, "is_active", lambda u: u == "ka9q-web.service")
    monkeypatch.setattr(smd, "_need_root", lambda name: False)
    monkeypatch.setattr(smd, "_ka9q_web_rewrite_for_rename", hook)
    monkeypatch.setattr(smd, "_radiod_conf_status", lambda i: f"{i}-status.local")
    _with(monkeypatch, [_loc("a")])
    import sys as _sys
    monkeypatch.setattr(_sys, "argv", ["smd", "admin", "radiod", "rename", "a", "b", "--yes"])
    assert smd.main() == 0
    assert seen["kw"]["was_active"] == {"ka9q-web-a.socket": True}
    assert "handler_web" not in seen["kw"]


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
