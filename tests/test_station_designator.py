"""The station designator names one sigmond install (AC0G-B1), and
[fleet] participate says whether it takes part in the fleet.

Design 2026-12-06 ("three identities, kept apart"): a reporter id names a
client's receiver; the designator names the station, receivers or not.  The
station report travels under the designator, never a reporter id.
"""
from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond.coordination import (Coordination, Heartbeat, Station,  # noqa: E402
                                  load_coordination, parse_coordination,
                                  station_designator, write_station_identity)


# ---- parsing ---------------------------------------------------------------

def test_designator_and_participate_parse():
    c = parse_coordination({"station": {"designator": "AC0G-B1"},
                            "fleet": {"participate": False},
                            "site": {"name": "AC0G home"}})
    assert c.station.designator == "AC0G-B1"
    assert c.fleet.participate is False
    assert c.site.name == "AC0G home"


def test_absent_blocks_default_to_participating():
    c = parse_coordination({})
    assert c.station.designator == ""
    assert c.fleet.participate is True
    assert c.site.name == ""


# ---- station_designator ----------------------------------------------------

def test_designator_wins():
    c = Coordination(station=Station(designator="ac0g-b1"),
                     heartbeat=Heartbeat(station="OTHER"))
    assert station_designator(c, hostname="x") == "AC0G-B1"


def test_falls_back_to_the_heartbeat_station():
    c = Coordination(heartbeat=Heartbeat(station="AC0G-B4"))
    assert station_designator(c, hostname="x") == "AC0G-B4"


def test_falls_back_to_the_hostname_upper_cased():
    assert station_designator(Coordination(), hostname="ac0g-b1.local") == "AC0G-B1"


def test_never_a_slash_or_equals():
    # The server splits a callsign at / or =; AC0G/B1 would fail its check.
    c = Coordination(heartbeat=Heartbeat(station="AC0G/S"))
    assert station_designator(c, hostname="x") == "AC0G-S"
    c = Coordination(station=Station(designator="AC0G=B4"))
    assert station_designator(c, hostname="x") == "AC0G-B4"


def test_none_coord_uses_the_hostname():
    assert station_designator(None, hostname="sigma") == "SIGMA"


# ---- writers keep it -------------------------------------------------------

def test_render_writes_the_designator(tmp_path):
    from sigmond.commands.config import _patch_station_block
    p = tmp_path / "coordination.toml"
    p.write_text('[host]\ncall = "AC0G"\n\n')
    _patch_station_block(p, Station(designator="AC0G-B1"))
    assert load_coordination(p).station.designator == "AC0G-B1"


def test_render_keeps_a_designator_the_profile_leaves_blank(tmp_path):
    from sigmond.commands.config import _patch_station_block
    p = tmp_path / "coordination.toml"
    p.write_text('[station]\ndesignator = "AC0G-B1"\n')
    _patch_station_block(p, Station(reporter_id="AC0G/B1"))
    st = load_coordination(p).station
    assert st.designator == "AC0G-B1" and st.reporter_id == "AC0G/B1"


def test_station_identity_writer_keeps_the_designator(tmp_path):
    p = tmp_path / "coordination.toml"
    p.write_text('[station]\nreporter_id = "AC0G/B4"\ndesignator = "AC0G-B4"\n')
    write_station_identity("AC0G/S", path=p)
    st = load_coordination(p).station
    assert st.reporter_id == "AC0G/S" and st.designator == "AC0G-B4"


def test_site_profile_carries_the_designator(tmp_path):
    from sigmond.site_profile import load_site_profile
    prof = tmp_path / "site-profile.toml"
    prof.write_text('[station]\ncallsign = "AC0G"\ndesignator = "ac0g-b1"\n')
    assert load_site_profile(prof).designator == "AC0G-B1"


# ---- smd config station ----------------------------------------------------

def _cfg(tmp_path, monkeypatch, profile='[station]\ncallsign = "AC0G"\n'):
    from sigmond.commands import config as cfg
    prof = tmp_path / "site-profile.toml"
    if profile is not None:
        prof.write_text(profile)
    coord = tmp_path / "coordination.toml"
    coord.write_text('[host]\ncall = "AC0G"\n')
    monkeypatch.setattr(cfg, "SITE_PROFILE_PATH", prof)
    monkeypatch.setattr(cfg, "COORDINATION_PATH", coord)
    return cfg, prof, coord


def _args(**kw):
    base = dict(designator=None, participate=None, dry_run=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_config_station_sets_the_designator_in_both_files(tmp_path, monkeypatch):
    cfg, prof, coord = _cfg(tmp_path, monkeypatch)
    assert cfg.cmd_config_station(_args(designator="ac0g-b1")) == 0
    assert tomllib.loads(prof.read_text())["station"]["designator"] == "AC0G-B1"
    assert load_coordination(coord).station.designator == "AC0G-B1"
    assert load_coordination(coord).host.call == "AC0G"


def test_config_station_without_a_profile_writes_coordination(tmp_path, monkeypatch):
    cfg, prof, coord = _cfg(tmp_path, monkeypatch, profile=None)
    assert cfg.cmd_config_station(_args(designator="AC0G-B1")) == 0
    assert not prof.exists()
    assert load_coordination(coord).station.designator == "AC0G-B1"


def test_config_station_refuses_a_bad_designator(tmp_path, monkeypatch):
    cfg, prof, coord = _cfg(tmp_path, monkeypatch)
    before = coord.read_text()
    for bad in ("AC0G/B1", "AC0G=B1", "AC0G B1", "x" * 40, "-AC0G"):
        assert cfg.cmd_config_station(_args(designator=bad)) == 1
    assert coord.read_text() == before


def test_config_station_participate_off_and_on(tmp_path, monkeypatch):
    cfg, prof, coord = _cfg(tmp_path, monkeypatch)
    assert cfg.cmd_config_station(_args(participate="off")) == 0
    assert load_coordination(coord).fleet.participate is False
    assert cfg.cmd_config_station(_args(participate="on")) == 0
    assert load_coordination(coord).fleet.participate is True
    assert load_coordination(coord).host.call == "AC0G"


def test_config_station_dry_run_writes_nothing(tmp_path, monkeypatch):
    cfg, prof, coord = _cfg(tmp_path, monkeypatch)
    before = (prof.read_text(), coord.read_text())
    assert cfg.cmd_config_station(_args(designator="AC0G-B1", dry_run=True)) == 0
    assert (prof.read_text(), coord.read_text()) == before


def test_config_station_needs_a_flag(tmp_path, monkeypatch):
    cfg, _, _ = _cfg(tmp_path, monkeypatch)
    assert cfg.cmd_config_station(_args()) == 1


def test_smd_parses_config_station():
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_align_cli import smd
    a = smd._build_parser().parse_args(["config", "station", "--designator", "AC0G-B1",
                      "--participate", "off"])
    assert (a.designator, a.participate) == ("AC0G-B1", "off")


# ---- the drift report names the station by its designator ------------------

def test_station_name_is_the_designator(monkeypatch):
    from sigmond.drift import build_report as br
    monkeypatch.setattr("sigmond.coordination.load_coordination",
                        lambda *a, **k: Coordination(
                            station=Station(designator="AC0G-B1",
                                            uploader_call="AC0G/B1")))
    assert br.station_name() == "AC0G-B1"
