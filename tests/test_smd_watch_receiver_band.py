"""Rob 2026-12-02: `smd watch wspr --band`, and `--receiver` in place of
`--instance` on every watch command (`--instance` stays as a hidden alias)."""
import importlib.machinery
import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))


def _load_smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader(
        "smd_under_test_watch_receiver_band", str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


smd = _load_smd()

HELPERS = ["_add_wspr_watch_args", "_add_psk_watch_args", "_add_meteor_watch_args",
           "_add_hfdl_watch_args", "_add_codar_watch_args", "_add_superdarn_watch_args",
           "_add_hf_tec_watch_args", "_add_verifier_watch_args"]


def _parser(helper):
    p = smd.argparse.ArgumentParser(prog="x")
    getattr(smd, helper)(p)
    return p


@pytest.mark.parametrize("helper", HELPERS)
def test_receiver_is_the_option_and_instance_a_hidden_alias(helper):
    p = _parser(helper)
    assert p.parse_args(["--receiver", "KFS-SW"]).instance == "KFS-SW"
    assert p.parse_args(["--instance", "KFS-SW"]).instance == "KFS-SW"
    assert p.parse_args([]).instance is None
    text = p.format_help()
    assert "--receiver" in text and "--instance" not in text


@pytest.mark.parametrize("given,want", [
    (["20m"], {"20"}), (["20"], {"20"}), (["80eu"], {"80eu"}), (["2200m"], {"2200"}),
    (["630,160m"], {"630", "160"}), (["17", "15M"], {"17", "15"}), (None, set()),
])
def test_wspr_band_filter(given, want):
    assert smd._parse_wspr_band_filter(given) == want


def test_wspr_unknown_band_is_refused_with_the_list():
    with pytest.raises(ValueError) as e:
        smd._parse_wspr_band_filter(["11m"])
    assert "11m" in str(e.value) and "2200m" in str(e.value) and "80eu" in str(e.value)


def test_watch_wspr_accepts_band():
    a = _parser("_add_wspr_watch_args").parse_args(["--band", "17m", "--band", "20", "5"])
    assert a.band == ["17m", "20"] and a.recent == 5


def test_wspr_band_counts_filter():
    counts = {"20": 5, "17": 2, "40": 9}
    assert smd._wspr_filter_counts(counts, {"17", "20"}) == {"20": 5, "17": 2}
    assert smd._wspr_filter_counts(counts, set()) == counts


def test_preflight_for_a_named_receiver_lists_this_hosts_receivers(monkeypatch, capsys):
    import subprocess as sp
    listing = ("wspr-recorder@KFS-OMNI.service loaded active running x\n"
               "wspr-recorder@KFS-SW.service loaded active running x\n")

    def run(argv, **k):
        out = "" if "--state=active" in argv else listing
        return sp.CompletedProcess(argv, 0, out, "")
    monkeypatch.setattr(smd.subprocess, "run", run)
    assert smd._watch_preflight("wspr-watch", "wspr-recorder@KFS-XX.service") == 1
    out = capsys.readouterr()
    assert "KFS-OMNI, KFS-SW" in out.out + out.err
    assert "--receiver" in out.out + out.err


def test_preflight_for_all_receivers_does_not_list(monkeypatch, capsys):
    import subprocess as sp
    monkeypatch.setattr(smd.subprocess, "run",
                        lambda argv, **k: sp.CompletedProcess(argv, 0, "", ""))
    assert smd._watch_preflight("wspr-watch", "wspr-recorder@*") == 1
    assert "receivers on this host" not in "".join(capsys.readouterr())
