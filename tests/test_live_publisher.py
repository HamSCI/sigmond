"""live-publisher in sigmond: the catalog entry, the CPU map, and the operator's
switch `smd config live-publisher mag --on|--off|--default`."""
import subprocess
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from sigmond.commands import live_publisher as LP  # noqa: E402
from sigmond.cpu import AFFINITY_UNITS  # noqa: E402


def catalog():
    return tomllib.loads((ROOT / "etc/catalog.toml").read_text())


def test_catalog_entry_is_a_discretionary_client():
    cat = catalog()
    e = cat["client"]["live-publisher"]
    assert e["kind"] == "client" and e["contract"] == "0.8"
    assert e["install_script"] == "/opt/git/sigmond/live-publisher/install.sh"
    # In no profile: `smd install live-publisher` adds it to a station.  (Adding
    # it to a profile's optional list would move the frozen bring-up plans in
    # tests/data/bringup_plan_snapshot_9d77c22.json; a decision for later.)
    for name, prof in cat["profile"].items():
        assert "live-publisher" not in prof.get("clients", []), name


def test_live_publisher_runs_off_radiods_cores():
    assert AFFINITY_UNITS.get("live-publisher.service") == "other"


def args(feed=None, state=None):
    return SimpleNamespace(feed=feed, state=state)


class Runs:
    def __init__(self, active=True):
        self.calls, self.active = [], active

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        rc = 0 if (argv[:2] != ["systemctl", "is-active"] or self.active) else 3
        return subprocess.CompletedProcess(argv, rc)


def test_off_writes_the_switch_and_reloads_a_running_service(tmp_path, capsys):
    p = tmp_path / "live-publisher.toml"
    run = Runs()
    assert LP.cmd_config_live_publisher(args("mag", "off"), path=p, run=run) == 0
    assert tomllib.loads(p.read_text())["feeds"]["mag"]["enabled"] is False
    if run.calls:                                   # systemctl present on this host
        assert ["systemctl", "reload", LP.UNIT] in run.calls


def test_opt_out_keeps_the_operators_other_lines(tmp_path):
    p = tmp_path / "live-publisher.toml"
    p.write_text('# notes\n[relay]\nurl = "wss://r.example/live/ingest"\n\n'
                 '[feeds.mag]\n# The magnetometer ...\n# enabled = false\n')
    LP.set_feed("mag", False, p)
    d = tomllib.loads(p.read_text())
    assert d["feeds"]["mag"]["enabled"] is False
    assert d["relay"]["url"] == "wss://r.example/live/ingest" and "# notes" in p.read_text()


def test_on_then_default_removes_the_choice(tmp_path):
    p = tmp_path / "live-publisher.toml"
    LP.set_feed("mag", True, p)
    assert tomllib.loads(p.read_text())["feeds"]["mag"]["enabled"] is True
    LP.set_feed("mag", None, p)
    assert "enabled" not in tomllib.loads(p.read_text()).get("feeds", {}).get("mag", {})


def test_repeating_a_choice_changes_nothing(tmp_path):
    p = tmp_path / "live-publisher.toml"
    assert LP.set_feed("mag", False, p) is True
    assert LP.set_feed("mag", False, p) is False


def test_unknown_feed_refused(tmp_path):
    with pytest.raises(ValueError):
        LP.set_feed("bands", True, tmp_path / "x.toml")


def test_a_state_without_a_feed_is_a_usage_error(tmp_path):
    assert LP.cmd_config_live_publisher(args(None, "off"), path=tmp_path / "x.toml",
                                        run=Runs()) == 2


def test_smd_parses_the_verb():
    out = subprocess.run([sys.executable, str(ROOT / "bin/smd"), "config", "live-publisher",
                          "--help"], capture_output=True, text=True,
                         env={"PYTHONPATH": str(ROOT / "lib"), "PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stderr
    assert "--off" in out.stdout and "mag" in out.stdout


def test_opt_out_survives_the_clients_own_reinstall(tmp_path):
    """The switch sigmond writes is the file live-publisher's installer keeps."""
    install = ROOT.parent / "live-publisher/install.sh"
    if not install.exists():
        install = Path("/home/mjh/hamsci/repos/live-publisher/install.sh")
    if not install.exists():
        pytest.skip("no live-publisher checkout")
    p = tmp_path / "live-publisher.toml"
    LP.set_feed("mag", False, p)
    subprocess.run(["bash", str(install), "--render-config-only", str(p)], check=True,
                   capture_output=True)
    assert tomllib.loads(p.read_text())["feeds"]["mag"]["enabled"] is False


def test_set_feed_never_follows_a_planted_tmp_symlink(tmp_path):
    """The config write runs as root.  A symlink planted at a predictable
    '<name>.tmp' beside the config must not redirect the write: the file it
    points at stays untouched, and the config is written in place."""
    p = tmp_path / "live-publisher.toml"
    victim = tmp_path / "victim"
    victim.write_text("keep me\n")
    (tmp_path / "live-publisher.toml.tmp").symlink_to(victim)
    LP.set_feed("mag", False, p)
    assert victim.read_text() == "keep me\n"
    assert "enabled = false" in p.read_text()
    assert not p.is_symlink()


def test_set_feed_keeps_the_config_mode(tmp_path):
    p = tmp_path / "live-publisher.toml"
    p.write_text("")
    p.chmod(0o640)
    LP.set_feed("mag", False, p)
    assert (p.stat().st_mode & 0o777) == 0o640
    assert not [x for x in tmp_path.iterdir() if x.name != p.name]   # no temp left behind
