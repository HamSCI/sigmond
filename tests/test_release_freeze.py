"""release/freeze.py: the parts list of a release in canary must stay as tested."""
import pathlib
import subprocess
import sys

import pytest

TOOL = pathlib.Path(__file__).resolve().parent.parent / "release" / "freeze.py"


def git(repo, *a):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          check=True, capture_output=True, text=True).stdout.strip()


def tool(repo, *a):
    return subprocess.run([sys.executable, str(TOOL), *a], cwd=repo, capture_output=True, text=True)


def pins(repo, version="v9.1", **parts):
    parts = {"alpha": "a" * 40, "beta": "b" * 40, **parts}
    (repo / "release").mkdir(exist_ok=True)
    body = "".join(f'{k} = "{v}"\n' for k, v in parts.items() if v)
    (repo / "release" / "components.toml").write_text(f'# list\nversion = "{version}"\n\n[components]\n{body}')
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "list")
    return git(repo, "rev-parse", "HEAD")


def frozen(repo):
    commit = pins(repo, gamma="c" * 40)
    r = tool(repo, "set", "v9.1", commit, "canary on B4 and SIGMA")
    assert r.returncode == 0, r.stderr
    return commit


def test_no_freeze_lets_every_list_through(tmp_path):
    r = tmp_path / "r"
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    pins(r)
    done = tool(r, "check")
    assert done.returncode == 0 and "no release is in canary" in done.stdout


@pytest.fixture
def canary(tmp_path):
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git")], check=True)
    r = tmp_path / "r"
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    git(r, "remote", "add", "origin", str(tmp_path / "origin.git"))
    return r, frozen(r)


def test_the_tested_list_passes(canary):
    assert tool(canary[0], "check").returncode == 0


def test_a_moved_part_is_named_with_both_commits(canary):
    r, commit = canary
    pins(r, gamma="c" * 40, beta="d" * 40)
    done = tool(r, "check")
    assert done.returncode == 1
    assert "beta" in done.stdout and "bbbbbbbb" in done.stdout and "dddddddd" in done.stdout
    assert "alpha" not in done.stdout
    assert commit[:8] in done.stdout and "v9.1" in done.stdout


def test_a_part_added_or_dropped_is_named(canary):
    r, _ = canary
    pins(r, gamma=None, delta="e" * 40)
    done = tool(r, "check")
    assert done.returncode == 1 and "gamma" in done.stdout and "delta" in done.stdout


def test_a_new_version_name_is_named(canary):
    r, _ = canary
    pins(r, version="v9.2", gamma="c" * 40)
    done = tool(r, "check")
    assert done.returncode == 1 and "v9.2" in done.stdout


def test_a_comment_in_the_list_changes_nothing(canary):
    r, _ = canary
    f = r / "release" / "components.toml"
    f.write_text("# another note\n" + f.read_text())
    assert tool(r, "check").returncode == 0


def test_the_bless_ends_the_freeze(canary):
    r, commit = canary
    git(r, "tag", "v9.1", commit)
    git(r, "push", "-q", "origin", "v9.1")
    pins(r, version="v9.2", beta="d" * 40)
    done = tool(r, "check")
    assert done.returncode == 0 and "blessed" in done.stdout


def test_a_local_tag_alone_does_not_end_it(canary):
    r, commit = canary
    git(r, "tag", "v9.1", commit)
    pins(r, version="v9.2")
    assert tool(r, "check").returncode == 1


def test_tags_that_cannot_be_read_do_not_end_it(canary, tmp_path):
    r, _ = canary
    (tmp_path / "origin.git").rename(tmp_path / "gone")
    pins(r, version="v9.2")
    assert tool(r, "check").returncode == 1


@pytest.mark.parametrize("text", ["", "release = 3\n", 'release = "v9.1"\ncommit = "' + "f" * 40 + '"\nwhy = "x"\n', "not toml ["])
def test_a_freeze_it_cannot_read_fails(canary, text):
    r, _ = canary
    (r / "release" / "frozen.toml").write_text(text)
    assert tool(r, "check").returncode == 2


def test_set_refuses_a_commit_whose_list_names_another_release(canary):
    r, commit = canary
    done = tool(r, "set", "v9.2", commit, "x")
    assert done.returncode == 2 and "v9.1" in done.stderr
