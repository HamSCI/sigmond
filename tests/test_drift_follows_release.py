"""The drift report compares against the release the station follows
(2026-12-08 plan, B4).

A station aligned to a candidate diffs against that candidate's manifest,
not the latest blessed release; the report names that target, groups its
action lines by fix, and knows ft8_lib as one of sigmond's own checkouts.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from sigmond.drift import build_report as br
from sigmond.drift.model import Item, Report
from sigmond.drift.source import followed_manifest
from sigmond.drift.strays import stray_items

from tests import test_align_cli as _tac

smd = _tac.smd


# ---- which target ----------------------------------------------------------

def test_followed_manifest_for_a_candidate(tmp_path):
    mf = tmp_path / "sigmond-v3.97-rc.manifest.txt"
    mf.write_text("x")
    rec = {"release": "v3.97", "candidate": True, "manifest_file": str(mf)}
    assert followed_manifest(rec) == str(mf)


def test_no_manifest_for_blessed_none_or_a_vanished_file(tmp_path):
    assert followed_manifest({"release": "v3.96"}) is None
    assert followed_manifest(None) is None
    assert followed_manifest({"release": "v3.97", "candidate": True,
                              "manifest_file": str(tmp_path / "gone")}) is None
    assert followed_manifest({"release": "v3.97", "candidate": True}) is None


def _aligned(tmp_path, monkeypatch, record):
    from sigmond import align_apply
    p = tmp_path / "aligned.json"
    p.write_text(json.dumps(record))
    monkeypatch.setattr(align_apply, "ALIGNED_RECORD", p)


def test_dry_args_follow_the_candidate(tmp_path, monkeypatch):
    mf = tmp_path / "rc.manifest.txt"
    mf.write_text("x")
    _aligned(tmp_path, monkeypatch, {"release": "v3.97", "candidate": True,
                                     "manifest_file": str(mf)})
    dry = smd._align_dry_args(argparse.Namespace(report=True, release=None))
    assert dry.manifest == str(mf)


def test_dry_args_keep_an_explicit_target(tmp_path, monkeypatch):
    mf = tmp_path / "rc.manifest.txt"
    mf.write_text("x")
    _aligned(tmp_path, monkeypatch, {"release": "v3.97", "candidate": True,
                                     "manifest_file": str(mf)})
    dry = smd._align_dry_args(argparse.Namespace(report=True, release="v3.96"))
    assert getattr(dry, "manifest", None) is None
    dry = smd._align_dry_args(argparse.Namespace(report=True, release=None,
                                                 manifest="/other"))
    assert dry.manifest == "/other"


def test_dry_args_blessed_station_unchanged(tmp_path, monkeypatch):
    _aligned(tmp_path, monkeypatch, {"release": "v3.96"})
    dry = smd._align_dry_args(argparse.Namespace(report=True, release=None))
    assert getattr(dry, "manifest", None) is None


# ---- the report carries its target -----------------------------------------

def _readers(tmp_path, **kw):
    base = tmp_path / "base"
    base.mkdir(exist_ok=True)
    d = dict(base=base, decoder_dir=tmp_path / "decoders",
             unit_dir=tmp_path / "units", sigmond_repo=tmp_path / "sigmond",
             exceptions_path=tmp_path / "exc.toml",
             is_enabled=lambda u: False, unit_env=lambda u: {},
             service_active=lambda u: True, template_instances=lambda u: 0,
             catalog_override=tmp_path / "c.toml",
             pins_file=tmp_path / "p.toml", coordination=tmp_path / "x.toml")
    d.update(kw)
    return br.Readers(**d)


def test_build_records_the_target(tmp_path):
    fol = {"release": "v3.97", "candidate": True,
           "components": {"sigmond": "a" * 40}}
    rep = br.build("S", readers=_readers(tmp_path, release="v3.97",
                                         baseline="candidate", following=fol))
    assert rep.following == fol
    assert rep.to_json()["following"] == {"release": "v3.97",
                                          "candidate": True}


def test_drift_report_uses_the_target_release(tmp_path, monkeypatch):
    """_align_drift_report hands the plan's target to the report."""
    import types
    rel = types.SimpleNamespace(tag="v3.97", candidate=True,
                                components={"sigmond": "a" * 40})
    seen = {}

    def fake_build(station, *, readers):
        seen["following"] = readers.following
        return Report(station=station, release=None, baseline="none")
    monkeypatch.setattr(br, "build", fake_build)
    monkeypatch.setattr(br, "station_name", lambda: "S")
    smd._align_drift_report(rel, [], [], str(tmp_path))
    assert seen["following"] == {"release": "v3.97", "candidate": True,
                                 "components": {"sigmond": "a" * 40}}


# ---- text ------------------------------------------------------------------

def _rep(**kw):
    r = Report(station="S", release="v3.95", baseline="blessed", items=[
        Item("source", "drift", "hf-timestd", "a -> b", "smd align --apply"),
        Item("source", "drift", "sigmond", "c -> d", "smd align --apply"),
        Item("unit", "fault", "x.timer", "not enabled", "smd enable x")])
    for k, v in kw.items():
        setattr(r, k, v)
    return r


def test_action_lines_group_by_fix_and_name_the_components():
    lines = br.render_text(_rep())
    i = lines.index("  to put it right:")
    assert lines[i + 1:i + 3] == [
        "    smd enable x  (x.timer)",
        "    smd align --apply  (hf-timestd, sigmond)"]


def test_label_names_the_target_when_it_differs_from_the_record():
    lines = br.render_text(_rep(following={"release": "v3.96",
                                           "candidate": False}))
    assert lines[0] == ("  drift report (blessed v3.96; "
                        "this station aligned to blessed v3.95):")
    lines = br.render_text(_rep(following={"release": "v3.95",
                                           "candidate": False}))
    assert lines[0] == "  drift report (blessed v3.95):"


def test_no_action_lines_when_nothing_differs():
    r = Report(station="S", release="v3.95", baseline="blessed")
    assert "  to put it right:" not in br.render_text(r)


# ---- ft8_lib ---------------------------------------------------------------

def test_ft8_lib_is_not_a_stray(tmp_path):
    base = tmp_path / "base"
    (base / "ft8_lib" / ".git").mkdir(parents=True)
    (base / "mystery" / ".git").mkdir(parents=True)
    items = stray_items(decoder_dir=tmp_path / "d", base=base,
                        catalog_names=set(), unit_refs=[],
                        unit_env=lambda u: {})
    subjects = {Path(i.subject).name for i in items}
    assert subjects == {"mystery"}
