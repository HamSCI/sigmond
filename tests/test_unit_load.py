"""The warning before an align on a host with thousands of loaded units."""
import subprocess
from types import SimpleNamespace

from sigmond import unit_load


def runner(stdout, rc=0):
    def run(argv, **kw):
        assert argv[:2] == ["systemctl", "list-units"] and "--all" in argv
        return SimpleNamespace(returncode=rc, stdout=stdout, stderr="")
    return run


def row(name, active="active", sub="running"):
    return f"{name} loaded {active} {sub} Some words here\n"


def test_a_normal_station_says_nothing():
    out = "".join(row(f"svc{i}.service") for i in range(440))
    assert unit_load.warning_lines(run=runner(out)) == []


def test_sigma_names_the_family_its_count_and_the_command():
    out = "".join(row(f"drkonqi-coredump-processor@{i}-20{i}-0.service", "failed", "failed")
                  for i in range(10415))
    out += "".join(row(f"svc{i}.service") for i in range(490))
    out += row("chirp-recorder@AC0G-S.service", "failed", "failed")
    text = "\n".join(unit_load.warning_lines(run=runner(out)))
    assert "10906" in text and "10415" in text
    assert "systemctl reset-failed 'drkonqi-coredump-processor@*'" in text
    assert "chirp-recorder" not in text


def test_many_live_units_warn_without_a_command():
    out = "".join(row(f"svc{i}.service") for i in range(1500))
    text = "\n".join(unit_load.warning_lines(run=runner(out)))
    assert "1500" in text and "reset-failed" not in text


def test_an_unreadable_systemd_never_stops_align():
    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)
    assert unit_load.warning_lines(run=boom) == []
    assert unit_load.warning_lines(run=runner("", rc=1)) == []


def test_align_prints_it_before_the_plan_and_before_any_move():
    from pathlib import Path
    src = (Path(__file__).resolve().parent.parent / "bin" / "smd").read_text()
    apply_ = src[src.index("def _align_apply("):src.index("def _align_own_units(")]
    dry = src[src.index("def cmd_align("):]
    assert apply_.index("_align_warn_unit_load()") < apply_.index("_align_live_state(base)")
    assert dry.index("_align_warn_unit_load()") < dry.index("print('  components:')")
