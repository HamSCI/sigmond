"""`smd admin instance add <client> <id> --variant f32` (Geminids 2026)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'lib'))

from sigmond import instance as I

BASE = ('# Per-instance config for meteor-scatter@AC0G/ND\n\n'
        '[instance]\nreporter_id = "AC0G/ND"\nsources = []\n\n'
        '[[radiod]]\nstatus = "nd-status.local"\n')


@pytest.fixture
def etc(tmp_path):
    d = tmp_path / "etc"
    (d / "meteor-scatter" / "env").mkdir(parents=True)
    (d / "meteor-scatter" / "AC0G-ND.toml").write_text(BASE)
    (d / "meteor-scatter" / "env" / "AC0G-ND.env").write_text(
        "METEOR_SCATTER_DELIVERY_MODE=deposit\n")
    return d


def test_variant_copies_the_base_and_names_itself(etc):
    cfg, env = I.create_variant("meteor-scatter", "AC0G=ND", "F32", etc_root=etc)
    assert cfg == etc / "meteor-scatter" / "AC0G-ND-F32.toml"
    assert env == etc / "meteor-scatter" / "env" / "AC0G-ND-F32.env"
    assert I.config_variant(cfg) == "f32"
    assert I.config_reporter_id(cfg) == "AC0G=ND"
    assert 'status = "nd-status.local"' in cfg.read_text()
    assert "METEOR_SCATTER_DELIVERY_MODE=deposit" in env.read_text()
    assert (etc / "meteor-scatter" / "AC0G-ND.toml").read_text() == BASE


def test_variant_needs_the_base(etc):
    with pytest.raises(I.InstanceMissing):
        I.create_variant("meteor-scatter", "W2NAF", "f32", etc_root=etc)


def test_variant_refuses_an_existing_file_without_force(etc):
    I.create_variant("meteor-scatter", "AC0G=ND", "f32", etc_root=etc)
    with pytest.raises(I.InstanceExists):
        I.create_variant("meteor-scatter", "AC0G=ND", "f32", etc_root=etc)


def test_force_adds_the_key_to_a_hand_made_config_and_nothing_else(etc):
    hand = etc / "meteor-scatter" / "AC0G-ND-F32.toml"
    hand.write_text(BASE.replace('sources = []', 'sources = []\n# hand'))
    I.create_variant("meteor-scatter", "AC0G=ND", "f32", etc_root=etc, force=True)
    text = hand.read_text()
    assert I.config_variant(hand) == "f32"
    assert "# hand" in text and text.count("variant") == 1
    I.create_variant("meteor-scatter", "AC0G=ND", "f32", etc_root=etc, force=True)
    assert hand.read_text() == text


def test_dry_run_writes_nothing(etc):
    cfg, _ = I.create_variant("meteor-scatter", "AC0G=ND", "f32",
                              etc_root=etc, dry_run=True)
    assert not cfg.exists()


@pytest.mark.parametrize("bad", ["", "F-32", "toolongname"])
def test_bad_variant_names(etc, bad):
    with pytest.raises(I.InvalidReporterId):
        I.create_variant("meteor-scatter", "AC0G=ND", bad, etc_root=etc)


def test_list_instances_skips_a_variant(etc, monkeypatch):
    I.create_variant("meteor-scatter", "AC0G=ND", "f32", etc_root=etc)
    real = Path
    monkeypatch.setattr(I, "Path", lambda p="": real(str(p).replace("/etc", str(etc), 1)
                                                      if str(p).startswith("/etc") else p))
    got = [i.reporter_id for i in I.list_instances(["meteor-scatter"])]
    assert got == ["AC0G=ND"]
