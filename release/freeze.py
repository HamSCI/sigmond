#!/usr/bin/env python3
"""Hold a release's parts list still while the release is in canary.

  release/freeze.py set vN COMMIT "why"     write release/frozen.toml when the canary starts
  release/freeze.py check                   exit 1 when release/components.toml differs from the tested one

A canary proves one exact parts list.  On 2026-12-26 v3.102's list moved on main an hour after its canary
began, so main described a release that nobody had tested.  GitHub runs `check` on every push to main and
every pull request (.github/workflows/release-freeze.yml).  It warns; it does not block.

The freeze ends when the tag vN stands on origin, which the bless creates.  To stop a canary early, delete
release/frozen.toml.  Exit 2 means the freeze itself could not be read.  Standard library only.
"""
import pathlib
import re
import subprocess
import sys
import tomllib

LIST = "release/components.toml"
FROZEN = "release/frozen.toml"
VERSION = re.compile(r"^v\d+\.\d+(\.\d+)?$")


def fail(text):
    print(f"::error file={FROZEN}::{text}")
    print(f"freeze: {text}", file=sys.stderr)
    return 2


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=60)


def parts(text):
    d = tomllib.loads(text)
    return {"version": d["version"], **d["components"]}


def list_at(commit):
    r = git("show", f"{commit}:{LIST}")
    if r.returncode:                                  # a shallow clone may lack it
        git("fetch", "-q", "origin", commit)
        r = git("show", f"{commit}:{LIST}")
    if r.returncode:
        raise ValueError(f"no {LIST} at commit {commit}: {r.stderr.strip()[:200]}")
    return parts(r.stdout)


def blessed(version):
    """True only when origin itself shows the tag; a failed read keeps the freeze."""
    r = git("ls-remote", "--tags", "origin", f"refs/tags/{version}")
    return r.returncode == 0 and bool(r.stdout.strip())


def check():
    if not pathlib.Path(FROZEN).exists():
        print("freeze: no release is in canary")
        return 0
    try:
        f = tomllib.loads(pathlib.Path(FROZEN).read_text())
        version, commit, why = f["release"], f["commit"], f["why"]
        if not (VERSION.match(version) and re.fullmatch(r"[0-9a-f]{40}", commit)):
            raise ValueError("release or commit is malformed")
        if blessed(version):
            print(f"freeze: {version} is blessed; its freeze is over")
            return 0
        tested, now = list_at(commit), parts(pathlib.Path(LIST).read_text())
    except (KeyError, TypeError, ValueError, OSError, AttributeError) as e:
        return fail(f"cannot read the freeze: {type(e).__name__}: {e}")
    moved = [k for k in sorted(tested.keys() | now.keys()) if tested.get(k) != now.get(k)]
    if not moved:
        print(f"freeze: {version} is in canary, and its list matches the tested commit {commit[:8]}")
        return 0

    def short(v):
        return "absent" if v is None else v[:8]
    changes = ", ".join(f"{k} {short(tested.get(k))} -> {short(now.get(k))}" for k in moved)
    print(f"::error file={LIST}::{version} is in canary at {commit[:8]} ({why}), and this list differs from the one "
          f"under test: {changes}.  Put the change in the next release, or stop the canary and start its tests again.")
    return 1


def set_(version, commit, why):
    r = git("rev-parse", "-q", "--verify", commit + "^{commit}")
    full = r.stdout.strip()
    try:
        if r.returncode or not VERSION.match(version):
            raise ValueError(f"unknown commit {commit}, or a malformed release name {version}")
        named = list_at(full)["version"]
        if named != version:
            raise ValueError(f"the list at {full[:8]} names {named}, not {version}")
        if re.search(r'["\\\x00-\x1f]', why) or not why.strip():
            raise ValueError("the reason is one line of plain text without quotes")
    except (KeyError, ValueError) as e:
        print(f"freeze: {e}", file=sys.stderr)
        return 2
    pathlib.Path(FROZEN).write_text(
        "# The release now in canary (release/freeze.py).  Its parts list stays as it was at this commit until the bless.\n"
        f'release = "{version}"\ncommit = "{full}"\nwhy = "{why}"\n')
    print(f"wrote {FROZEN}: {version} at {full[:8]}")
    return 0


if __name__ == "__main__":
    a = sys.argv[1:]
    if a == ["check"]:
        sys.exit(check())
    if len(a) == 4 and a[0] == "set":
        sys.exit(set_(*a[1:]))
    print(__doc__)
    sys.exit(2)
