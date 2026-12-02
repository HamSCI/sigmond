"""`smd watch psk --band`: watch only the chosen band(s) (Rob, 2026-12-02, on
KFS-OMNI-SW: `smd watch psk --instance KFS-SW 17` printed 80 m lines because
N is a per-mode count, not a band)."""
import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader(
        "smd_under_test_watch_psk_band", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


smd = _load_smd()

L17 = "261202 053245 18100000 0 -14 0.1 1587 ~ CQ WV2M FN20 FT8"
L80 = "261202 053245 3573000 0 -14 0.1 1587 ~ CQ WV2M FN20 FT8"
L20 = "261202 053245 14074000 0 -9 0.2 900 ~ CQ K1ABC FN42 FT8"


@pytest.mark.parametrize("given,want", [
    (["17m"], {"17m"}), (["17"], {"17m"}), (["17m,20m"], {"17m", "20m"}),
    (["17", "20M"], {"17m", "20m"}), ([" 6 "], {"6m"}), (None, set()), ([], set()),
])
def test_parse_band_filter(given, want):
    assert smd._parse_band_filter(given) == want


def test_unknown_band_is_rejected_with_the_known_list():
    with pytest.raises(ValueError) as e:
        smd._parse_band_filter(["11m"])
    assert "11m" in str(e.value) and "17m" in str(e.value)


def test_band_of_spot_lines():
    assert smd._psk_line_band(L17) == "17m"
    assert smd._psk_line_band(L80) == "80m"
    assert smd._psk_line_band(L20) == "20m"
    assert smd._psk_line_band("garbage") == "??"


def test_filter_is_applied_before_the_cap():
    lines = [L80] * 16 + [L17] * 3
    assert smd._psk_filter_bands(lines, {"17m"}) == [L17] * 3
    assert smd._psk_filter_bands(lines, set()) == lines


def test_band_without_n_or_v_shows_every_spot_on_the_band():
    assert smd._psk_watch_cap(recent=0, verbose=False, bands={"17m"}) is None
    assert smd._psk_watch_cap(recent=10, verbose=False, bands={"17m"}) == 10
    assert smd._psk_watch_cap(recent=0, verbose=False, bands=set()) == 0
    assert smd._psk_watch_cap(recent=0, verbose=True, bands=set()) is None


def test_watch_psk_accepts_band_option():
    p = smd.argparse.ArgumentParser()
    smd._add_psk_watch_args(p)
    a = p.parse_args(["--instance", "KFS-SW", "--band", "17m", "--band", "20", "10"])
    assert a.band == ["17m", "20"] and a.recent == 10


# ── slot labels come from the spot lines, not the wall clock ────────────────

S0 = "261202 060000 18100000 0 12 0.1 1587 ~ CQ 3D2USU RH91 FT8"
S15 = "261202 060015 18100000 0 -17 0.2 900 ~ CQ VK4FH QG62 FT8"
F4 = "261202 060022 18104000 0 -3 0.1 1200 ~ CQ K1ABC FN42 FT4"


def test_slot_label_is_the_lines_own_slot():
    assert smd._psk_slot_label([S0], [], "06:00:30") == "06:00:00"


def test_two_slots_in_one_batch_are_both_named():
    assert smd._psk_slot_label([S15, S0], [], "06:00:45") == "06:00:00,06:00:15"


def test_ft4_only_batch_uses_the_ft4_slot():
    assert smd._psk_slot_label([], [F4], "06:00:45") == "06:00:15"


def test_empty_batch_falls_back_to_the_wall_slot():
    assert smd._psk_slot_label([], [], "06:00:45") == "06:00:45"
