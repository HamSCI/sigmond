"""The operator can read chirp-recorder's settings, and a refusal is no fault.

KE9AEY 2026-12-28: `smd status` printed a red "[Errno 13] Permission denied:
'/etc/chirp-recorder/KE9AEY.toml'" for a chirp-recorder in good health."""
import contextlib
import grp
import importlib.machinery
import importlib.util
import inspect
import io
import os
import pwd
import subprocess
import types
from pathlib import Path

import pytest

from sigmond import operator_groups as og

REPO = Path(__file__).resolve().parent.parent
MSG = ("/etc/chirp-recorder/KE9AEY.toml: [Errno 13] Permission denied: "
       "'/etc/chirp-recorder/KE9AEY.toml'")


@pytest.fixture(scope="module")
def smd():
    os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
    loader = importlib.machinery.SourceFileLoader("smd_opgroups", str(REPO / "bin" / "smd"))
    mod = importlib.util.module_from_spec(
        importlib.util.spec_from_loader("smd_opgroups", loader))
    loader.exec_module(mod)
    return mod


@pytest.fixture
def machine(monkeypatch):
    """A station: two wizard accounts, one more person, one service."""
    users = {"sigmond": (999, 989), "hamsci": (1001, 1001), "mjh": (1000, 1000),
             "timestd": (984, 984)}
    groups = {"sigmond": (989, ["hamsci", "mjh", "timestd"]), "chirprec": (970, [])}

    def getpwnam(n):
        uid, gid = users[n]
        return types.SimpleNamespace(pw_uid=uid, pw_gid=gid)

    def getgrnam(n):
        gid, mem = groups[n]
        return types.SimpleNamespace(gr_gid=gid, gr_mem=list(mem))
    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    monkeypatch.setattr(grp, "getgrnam", getgrnam)
    return types.SimpleNamespace(users=users, groups=groups)


def _runner(calls, rc=0):
    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, rc, "", "")
    return run


def test_people_are_granted_and_services_are_not(machine):
    calls = []
    og.grant(_runner(calls))
    assert calls == [["usermod", "-aG", "chirprec", n] for n in ("hamsci", "mjh", "sigmond")]


def test_a_second_run_does_nothing(machine):
    machine.groups["chirprec"][1].extend(["hamsci", "mjh", "sigmond"])
    assert og.missing() == []


def test_a_station_without_chirp_recorder_is_left_alone(machine):
    del machine.groups["chirprec"]
    assert og.missing() == []


def test_a_machine_without_the_wizard_accounts(machine):
    del machine.users["hamsci"], machine.users["sigmond"]
    assert og.missing() == [("mjh", "chirprec")]


def test_align_grants_and_says_when_it_takes_effect(smd, machine, capsys):
    calls = []
    smd._align_grant_operator_groups(_runner(calls))
    assert len(calls) == 3
    assert "hamsci: added to group chirprec; takes effect at the next login" \
        in capsys.readouterr().out


@pytest.mark.parametrize("fail", ["rc", "raise"])
def test_a_failed_grant_never_fails_the_align(smd, machine, monkeypatch, capsys, fail):
    if fail == "raise":
        monkeypatch.setattr(og, "grant", lambda run: 1 / 0)
    smd._align_grant_operator_groups(_runner([], rc=1))
    out = capsys.readouterr().out
    assert ("could not be added" if fail == "rc" else "not checked") in out


def test_align_calls_it_with_no_argument_it_lacks(smd):
    assert "    _align_grant_operator_groups()\n" in inspect.getsource(smd._align_make_live)
    inspect.signature(smd._align_grant_operator_groups).bind()


def test_a_refused_read_is_a_note_for_the_operator_and_a_fault_for_root():
    note = og.unreadable_note(MSG, 1001)
    assert note.startswith("/etc/chirp-recorder/KE9AEY.toml: not readable from this account")
    assert "Errno" not in note
    assert og.unreadable_note(MSG, 0) is None
    assert og.unreadable_note("/etc/x.toml: no such config", 1001) is None


@pytest.mark.parametrize("euid,red", [(1001, False), (0, True)])
def test_smd_status_prints_the_note_not_a_fault(smd, monkeypatch, euid, red):
    src = inspect.getsource(smd.cmd_status)
    start = src.index("            for issue in issues:\n")
    end = src.index("    # CPU affinity summary", start)
    import textwrap
    out = io.StringIO()
    monkeypatch.setattr(smd.os, "geteuid", lambda: euid)
    scope = dict(vars(smd), issues=[{"severity": "fail", "message": MSG}])
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        exec(textwrap.dedent(src[start:end]), scope)
    assert ("✗" in out.getvalue()) is red
    assert ("not readable from this account" in out.getvalue()) is not red


def test_the_wizard_grants_it_on_a_new_station():
    text = (REPO / "scripts/proxmox/sigmond-wizard.sh").read_text()
    line = next(ln for ln in text.splitlines() if "usermod -aG \\$g" in ln)
    assert " chirprec " in line and " hamsci sigmond;" in line
