"""The inventory cache: keep a client's last `inventory --json` answer until
its config or code changes, or an hour passes."""
import json
import os
import subprocess
import time

import pytest

from sigmond import inventory_cache as ic


ANSWER = json.dumps({"client": "demo", "contract_version": "0.9"})


class FakeRun:
    def __init__(self, rc=0, out=ANSWER):
        self.calls = 0
        self.rc, self.out = rc, out

    def __call__(self, argv, **kw):
        self.calls += 1
        assert argv[1:] == ["inventory", "--json"]
        return subprocess.CompletedProcess(argv, self.rc, self.out, "")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A client with a binary, an /etc/<name> config tree and a git checkout."""
    monkeypatch.delenv("SIGMOND_INVENTORY_FRESH", raising=False)
    binary = tmp_path / "bin" / "demo"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    etc = tmp_path / "etc"
    (etc / "demo").mkdir(parents=True)
    (etc / "demo" / "demo.toml").write_text("a = 1\n")
    repo = tmp_path / "git" / "demo"
    (repo / ".git" / "refs" / "heads").mkdir(parents=True)
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo / ".git" / "refs" / "heads" / "main").write_text("a" * 40 + "\n")
    cache = tmp_path / "cache"
    kw = dict(etc_root=etc, git_base=tmp_path / "git", cache_dir=cache)
    return dict(binary=str(binary), etc=etc, repo=repo, cache=cache, kw=kw)


def _ask(world, run, **extra):
    return ic.run_inventory(world["binary"], "demo", 5.0, run=run,
                            **{**world["kw"], **extra})


def test_second_call_reuses_the_answer(world):
    run = FakeRun()
    a = _ask(world, run)
    b = _ask(world, run)
    assert run.calls == 1
    assert a.returncode == b.returncode == 0
    assert json.loads(b.stdout) == json.loads(ANSWER)


def test_a_config_change_asks_again(world):
    run = FakeRun()
    _ask(world, run)
    cfg = world["etc"] / "demo" / "demo.toml"
    later = time.time() + 5
    cfg.write_text("a = 2\n")
    os.utime(cfg, (later, later))
    _ask(world, run)
    assert run.calls == 2


def test_a_new_config_file_asks_again(world):
    run = FakeRun()
    _ask(world, run)
    (world["etc"] / "demo" / "extra.env").write_text("X=1\n")
    _ask(world, run)
    assert run.calls == 2


def test_a_new_commit_asks_again(world):
    run = FakeRun()
    _ask(world, run)
    (world["repo"] / ".git" / "refs" / "heads" / "main").write_text("b" * 40 + "\n")
    _ask(world, run)
    assert run.calls == 2


def test_a_commit_in_packed_refs_counts(world):
    run = FakeRun()
    (world["repo"] / ".git" / "refs" / "heads" / "main").unlink()
    (world["repo"] / ".git" / "packed-refs").write_text(f"{'c' * 40} refs/heads/main\n")
    _ask(world, run)
    (world["repo"] / ".git" / "packed-refs").write_text(f"{'d' * 40} refs/heads/main\n")
    _ask(world, run)
    assert run.calls == 2


def test_an_hour_old_answer_asks_again(world):
    run = FakeRun()
    t = [1_000_000.0]
    _ask(world, run, now=lambda: t[0])
    t[0] += ic.MAX_AGE_S - 1
    _ask(world, run, now=lambda: t[0])
    assert run.calls == 1
    t[0] += 2
    _ask(world, run, now=lambda: t[0])
    assert run.calls == 2


def test_a_failed_answer_is_never_kept(world):
    bad = FakeRun(rc=1, out="")
    assert _ask(world, bad).returncode == 1
    good = FakeRun()
    _ask(world, good)
    assert good.calls == 1


def test_malformed_json_is_never_kept(world):
    run = FakeRun(out="not json")
    _ask(world, run)
    _ask(world, run)
    assert run.calls == 2


def test_fresh_env_skips_the_cache(world, monkeypatch):
    run = FakeRun()
    _ask(world, run)
    monkeypatch.setenv("SIGMOND_INVENTORY_FRESH", "1")
    _ask(world, run)
    assert run.calls == 2


def test_an_unwritable_cache_still_answers(world, tmp_path):
    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x")
    run = FakeRun()
    out = _ask(world, run, cache_dir=blocker / "sub")
    assert out.returncode == 0 and run.calls == 1


def test_a_moved_binary_asks_again(world, tmp_path):
    run = FakeRun()
    _ask(world, run)
    other = tmp_path / "bin2" / "demo"
    other.parent.mkdir()
    other.write_text("#!/bin/sh\n")
    ic.run_inventory(str(other), "demo", 5.0, run=run, **world["kw"])
    assert run.calls == 2


def test_contract_adapter_reads_through_the_cache(monkeypatch):
    from sigmond.clients.contract import ContractAdapter
    seen = []

    def fake(binary, name, timeout, **kw):
        seen.append((binary, name))
        return subprocess.CompletedProcess([binary], 0, ANSWER, "")

    monkeypatch.setattr(ic, "run_inventory", fake)
    ca = ContractAdapter()
    ca.name, ca.binary = "demo", "demo"
    monkeypatch.setattr(ca, "find_binary", lambda: "/usr/bin/demo")
    ca.read_view()
    assert seen == [("/usr/bin/demo", "demo")]
