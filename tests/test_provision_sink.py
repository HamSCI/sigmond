"""bringup.provision_sink: root makes the shared sink.db group-writable
without following a link a sigmond-group member planted.

/var/lib/sigmond is 2775 root:sigmond, so any group member may put a
symlink or hard link where sink.db should be.  A `chgrp`/`chmod` by path
would then hand /etc/shadow to the group.  The helper opens the name with
O_NOFOLLOW, checks it is a regular file with one link, and changes the
open file only.
"""
from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond import bringup  # noqa: E402


@pytest.fixture
def owners():
    calls = []
    return calls, (lambda fd, uid, gid: calls.append((uid, gid)))


def _prov(path, owners):
    calls, fchown = owners
    return bringup.provision_sink(path, gid=4242, fchown=fchown)


def test_absent_is_created_664_root_sigmond(tmp_path, owners):
    sink = tmp_path / "sigmond" / "sink.db"
    old = os.umask(0o077)
    try:
        ok, msg = _prov(sink, owners)
    finally:
        os.umask(old)
    assert ok, msg
    assert stat.S_IMODE(sink.stat().st_mode) == 0o664
    assert stat.S_IMODE(sink.parent.stat().st_mode) == 0o2775
    assert (0, 4242) in owners[0]           # the file (and the directory)
    assert sink.read_bytes() == b""


def test_existing_wrong_mode_is_repaired_and_content_kept(tmp_path, owners):
    sink = tmp_path / "sink.db"
    sink.write_bytes(b"SQLite format 3\x00")
    os.chmod(sink, 0o600)
    ok, msg = _prov(sink, owners)
    assert ok, msg
    assert stat.S_IMODE(sink.stat().st_mode) == 0o664
    assert sink.read_bytes() == b"SQLite format 3\x00"


def test_symlink_is_refused_and_its_target_untouched(tmp_path, owners):
    target = tmp_path / "shadow"
    target.write_text("secret")
    os.chmod(target, 0o600)
    sink = tmp_path / "sink.db"
    sink.symlink_to(target)
    ok, msg = _prov(sink, owners)
    assert not ok and "link" in msg
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert owners[0] == [(0, 4242)] or owners[0] == []   # the dir at most
    assert sink.is_symlink()


def test_hard_link_is_refused(tmp_path, owners):
    target = tmp_path / "shadow"
    target.write_text("secret")
    os.chmod(target, 0o600)
    sink = tmp_path / "sink.db"
    os.link(target, sink)
    ok, msg = _prov(sink, owners)
    assert not ok and "link" in msg
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert (0, 4242) not in owners[0][1:]


def test_not_a_regular_file_is_refused(tmp_path, owners):
    sink = tmp_path / "sink.db"
    sink.mkdir()
    ok, msg = _prov(sink, owners)
    assert not ok


def test_symlinked_directory_is_refused(tmp_path, owners):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "sigmond"
    link.symlink_to(real)
    ok, msg = _prov(link / "sink.db", owners)
    assert not ok
    assert not (real / "sink.db").exists()


def test_missing_group_is_refused(tmp_path):
    ok, msg = bringup.provision_sink(tmp_path / "sink.db",
                                     group="no-such-group-xyz")
    assert not ok and "no-such-group-xyz" in msg


def test_the_step_runs_the_helper_not_a_shell():
    argv = bringup.SINK_PROVISION_ARGV
    assert argv[0] == sys.executable and "bash" not in argv
    # Isolated: no cwd, user site or PYTHON* variables on a root step.
    assert argv[1] == "-I"
    assert "provision_sink_main" in argv[-1]


def test_the_step_imports_the_helper_from_this_checkout():
    import subprocess
    code = bringup.SINK_PROVISION_ARGV[-1].replace(
        "sys.exit(provision_sink_main())",
        "import sigmond; print(sigmond.__file__)")
    r = subprocess.run([sys.executable, "-I", "-c", code],
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip().startswith(
        str(Path(bringup.__file__).resolve().parent))
