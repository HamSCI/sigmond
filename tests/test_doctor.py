"""`smd doctor` — find the deploy-tree damage before it blocks an update.

Every check here corresponds to something that actually blocked the
DASI002 (Scranton) update on 2026-08-15, each discovered only when a
command failed:

* **foreign ownership** — 2996 root-owned paths in hf-timestd and 938 in
  wspr-recorder, left by an older sigmond whose `_git()` ran as root.
  `git pull` failed with "cannot create directory ... Permission denied"
  and "failed to write object".  The current `_git()` delegates to
  `gitowner.run_git()` and no longer causes this, so the bug is fixed but
  the WRECKAGE persists on every box installed before the fix, with
  nothing to detect or repair it.
* **dirty tree** — a real uncommitted fix to timestd-metrology@.service
  (StartLimit keys moved from [Service], where systemd ignores them, to
  [Unit]) blocked the pull.  Discarding it blindly would have destroyed
  work; it had to be diffed against the incoming version first.
* **local commits** — the same class, but unpushed.
* **venv skew** — hf-timestd's venv held a COPIED ka9q-python 3.22.0
  while four sibling venvs were editable off the shared checkout and had
  already updated.  Pulling the checkout did not reach it, so the new
  code was silently absent from the one service that needed it most.

The point of the tool is that each of these is reported in one pass
instead of surfacing one failed command at a time.
"""
import shutil
import os
import subprocess
from pathlib import Path

import pytest

from sigmond.doctor import (
    component_checkouts, foreign_owned, git_state, venv_skew,
    Finding, summarise, manifest_drift, exec_mismatch,
    MIN_COMPONENT_ROWS,
)


# ── ownership ────────────────────────────────────────────────────────

def _tmpdir(test):
    """A mkdtemp dir that `test` removes when it ends (no leak into TMPDIR)."""
    import pathlib, shutil, tempfile
    d = pathlib.Path(tempfile.mkdtemp())
    test.addCleanup(shutil.rmtree, d, True)
    return d


def test_no_findings_when_everything_matches_the_expected_owner(tmp_path):
    (tmp_path / "a").write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b").write_text("y")

    assert foreign_owned(tmp_path, os.getuid()) == []


def test_foreign_owned_paths_are_reported(tmp_path):
    """The 2996-path case: files a service user cannot write."""
    (tmp_path / "a").write_text("x")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b").write_text("y")

    bad = foreign_owned(tmp_path, os.getuid() + 12345)

    # the root, the file, the subdir and its file
    assert len(bad) >= 3
    assert any(p.name == "b" for p in bad)


def test_ownership_scan_tolerates_a_missing_tree(tmp_path):
    assert foreign_owned(tmp_path / "nope", os.getuid()) == []


# ── git state ────────────────────────────────────────────────────────

def _git(*args, cwd):
    subprocess.run(["git", *args], cwd=cwd, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    _git("init", "-q", "-b", "main", cwd=r)
    _git("config", "user.email", "t@t", cwd=r)
    _git("config", "user.name", "t", cwd=r)
    (r / "f").write_text("one\n")
    _git("add", "f", cwd=r)
    _git("commit", "-qm", "one", cwd=r)
    return r


def test_a_clean_repo_reports_clean(repo):
    st = git_state(repo)

    assert st["dirty"] == []
    assert st["detached"] is False


def test_a_modified_file_is_reported_not_discarded(repo):
    """The metrology case — the tool must SAY so, never fix it."""
    (repo / "f").write_text("two\n")

    st = git_state(repo)

    assert st["dirty"] == ["f"]


def test_a_detached_head_is_reported(repo):
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True).stdout.strip()
    _git("checkout", "-q", head, cwd=repo)

    assert git_state(repo)["detached"] is True




def _detach(repo, run):
    """Put the repo on a detached HEAD and return the full sha."""
    sha = run('rev-parse', 'HEAD').stdout.strip()
    run('checkout', '--detach', sha)
    return sha


def test_detached_at_its_pin_is_not_drift(repo):
    """A pinned component sits on a detached HEAD BY DESIGN.

    Reporting that as a fault held B4's heartbeat at INVALID for 288
    consecutive reports in one day, on a condition nobody would act on.
    The pin makes the state checkable: HEAD == .pin is correct.
    """
    import subprocess
    run = lambda *a: subprocess.run(['git', '-C', str(repo), *a],
                                    capture_output=True, text=True)
    sha = _detach(repo, run)
    (repo / '.pin').write_text(sha + "\n")
    st = git_state(repo)
    assert st['detached'] is True      # the raw state is still reported
    assert st['pin'] == sha
    assert st['at_pin'] is True        # ...and it is JUSTIFIED


def test_detached_away_from_its_pin_is_drift(repo):
    """The case the old check could not see: pinned, but not AT the pin."""
    import subprocess
    run = lambda *a: subprocess.run(['git', '-C', str(repo), *a],
                                    capture_output=True, text=True)
    _detach(repo, run)
    (repo / '.pin').write_text("0" * 40 + "\n")
    st = git_state(repo)
    assert st['detached'] is True
    assert st['at_pin'] is False


def test_detached_with_no_pin_is_drift(repo):
    """No .pin means nothing justifies the detachment -- still a finding."""
    import subprocess
    run = lambda *a: subprocess.run(['git', '-C', str(repo), *a],
                                    capture_output=True, text=True)
    _detach(repo, run)
    st = git_state(repo)
    assert st['detached'] is True
    assert st['pin'] == ''
    assert st['at_pin'] is False


def test_abbreviated_pin_still_matches(repo):
    """.pin files in the field hold short shas; HEAD prints full."""
    import subprocess
    run = lambda *a: subprocess.run(['git', '-C', str(repo), *a],
                                    capture_output=True, text=True)
    sha = _detach(repo, run)
    (repo / '.pin').write_text(sha[:7] + "\n")
    assert git_state(repo)['at_pin'] is True
def test_git_state_on_a_non_repo_is_not_an_error(tmp_path):
    assert git_state(tmp_path)["error"] is not None


# ── venv skew ────────────────────────────────────────────────────────

def test_a_venv_installed_from_the_shared_checkout_is_not_skewed():
    probe = lambda v: {"location": "/opt/git/sigmond/ka9q-python/ka9q",
                       "version": "3.24.0"}

    assert venv_skew(["/opt/git/sigmond/psk-recorder/venv"],
                     shared="/opt/git/sigmond/ka9q-python",
                     probe=probe) == []


def test_a_venv_with_its_own_copy_is_reported():
    """hf-timestd's case: a private copy that a checkout update cannot
    reach, so the new code is silently absent."""
    probe = lambda v: {"location": v + "/lib/python3.11/site-packages/ka9q",
                       "version": "3.22.0"}

    skew = venv_skew(["/opt/git/sigmond/hf-timestd/venv"],
                     shared="/opt/git/sigmond/ka9q-python",
                     probe=probe)

    assert len(skew) == 1
    assert "3.22.0" in skew[0]["version"]


def test_a_venv_without_the_package_is_skipped():
    assert venv_skew(["/x/venv"], shared="/s", probe=lambda v: None) == []


# ── summary ──────────────────────────────────────────────────────────

def test_summary_is_clean_when_there_are_no_findings():
    ok, text = summarise([])

    assert ok is True
    assert "clean" in text.lower()


def test_summary_reports_and_fails_when_findings_exist():
    ok, text = summarise([
        Finding("hf-timestd", "ownership", "2996 path(s) not owned by timestd",
                fixable=True),
        Finding("hf-timestd", "dirty", "1 modified file", fixable=False),
    ])

    assert ok is False
    assert "hf-timestd" in text
    assert "2996" in text


def test_untracked_files_are_not_reported_as_modified(repo):
    """`?? path` does NOT block a pull, and conflating it with ` M path`
    sends the operator looking for a local edit that isn't there.

    Untracked files get their own class because they are the `.awkshim`
    hazard: harmless in place, but swept into a commit by `git add -A`.
    """
    (repo / "junk").write_text("stray\n")

    st = git_state(repo)

    assert st["dirty"] == []
    assert st["untracked"] == ["junk"]


def test_modified_and_untracked_are_reported_separately(repo):
    (repo / "f").write_text("changed\n")
    (repo / "junk").write_text("stray\n")

    st = git_state(repo)

    assert st["dirty"] == ["f"]
    assert st["untracked"] == ["junk"]


def test_venv_contents_are_not_flagged_as_foreign(tmp_path):
    """A venv legitimately belongs to its SERVICE user, not the checkout
    owner — mag-recorder's venv alone produced 1330 false findings on the
    first live run.  A diagnostic that cries wolf gets ignored.

    Build metadata (egg-info, __pycache__) is NOT excluded: that is what
    blocked `pip install` on DASI002 with "Cannot update time stamp of
    directory 'ka9q_python.egg-info'".
    """
    (tmp_path / "venv" / "lib").mkdir(parents=True)
    (tmp_path / "venv" / "lib" / "x").write_text("service-owned")
    (tmp_path / "src.egg-info").mkdir()
    (tmp_path / "src.egg-info" / "PKG-INFO").write_text("blocks installs")

    bad = foreign_owned(tmp_path, os.getuid() + 12345)
    names = {p.name for p in bad}

    assert "x" not in names          # inside venv/ — excluded
    assert "PKG-INFO" in names       # egg-info — still reported


def test_inspecting_a_repo_does_not_write_the_index(repo):
    """`git status` refreshes the stat cache and REWRITES .git/index — so a
    diagnostic run as root leaves a root-owned index behind, recreating
    the exact damage it exists to find.  Observed on DASI002: `.git/index`
    reappeared immediately after `smd doctor --fix` repaired it.

    `--no-optional-locks` is git's documented flag for read-only status
    tools.  The index must be byte-identical after inspection.
    """
    idx = repo / ".git" / "index"
    before = idx.read_bytes(), idx.stat().st_mtime_ns

    git_state(repo)

    assert (idx.read_bytes(), idx.stat().st_mtime_ns) == before


def test_an_unreadable_entry_does_not_crash_the_scan(tmp_path, monkeypatch):
    """`/opt/git/sigmond/.ssh` is not readable by the invoking user, and on
    Python 3.13 `Path.exists()` propagates PermissionError rather than
    returning False — so `smd doctor` died with a traceback on B4 while
    working fine on B3 (3.11).  A diagnostic must survive the very
    permission problems it exists to report.
    """
    (tmp_path / "good").mkdir()
    (tmp_path / "good" / ".git").mkdir()
    (tmp_path / "unreadable").mkdir()

    real_exists = Path.exists

    def boom(self, *a, **kw):
        # Match the entry precisely: pytest's tmp_path embeds the test
        # name, so a substring check fires for every path under it.
        if self.parent.name == "unreadable" or self.name == "unreadable":
            raise PermissionError(13, "Permission denied", str(self))
        return real_exists(self, *a, **kw)

    monkeypatch.setattr(Path, "exists", boom)

    assert [d.name for d in component_checkouts(tmp_path)] == ["good"]


def test_tool_and_build_caches_are_not_flagged(tmp_path):
    """B4's first run buried the real findings: 18460 paths for `.vscode`,
    3080 for `dist`, 2340 for `.venv`, 1523 for `.ruff_cache`.  None of
    those block a git operation or an install — they are editor and build
    detritus whose ownership is irrelevant.

    `.git` and `*.egg-info` stay in scope: a root-owned `.git/index` is
    the signature of the bug this tool exists to find, and an unwritable
    egg-info is what blocks pip.
    """
    for junk in ('.venv', '.vscode', '.ruff_cache', 'dist', '__pycache__'):
        (tmp_path / junk).mkdir()
        (tmp_path / junk / 'x').write_text('noise')
    (tmp_path / '.git').mkdir()
    (tmp_path / '.git' / 'index').write_text('signal')
    (tmp_path / 'p.egg-info').mkdir()
    (tmp_path / 'p.egg-info' / 'PKG-INFO').write_text('signal')

    names = {p.name for p in foreign_owned(tmp_path, os.getuid() + 12345)}

    assert 'index' in names and 'PKG-INFO' in names
    assert 'x' not in names


# ── manifest drift ──────────────────────────────────────────────────

def _filler_rows(n, start=0):
    """`n` synthetic component-row lines, for padding a small illustrative
    manifest above MIN_COMPONENT_ROWS without polluting the assertions
    under test -- each filler name/SHA pair is written identically into
    both the manifest and the `live` mapping by `_filler_live`, so it
    never itself shows up as a drift finding."""
    return ''.join(f"    filler-{i:02d}       ffff{i:03d}\n"
                   for i in range(start, start + n))


def _filler_live(n, start=0):
    return {f'filler-{i:02d}': f'ffff{i:03d}' for i in range(start, start + n)}


def test_manifest_drift_reports_moved_components(tmp_path):
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "image_version: v3.32\n"
        "\ncomponents (live):\n"
        "    hf-timestd       aaaaaaa\n"
        "    wspr-recorder    bbbbbbb\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 2)
    )
    live = {'hf-timestd': 'ccccccc', 'wspr-recorder': 'bbbbbbb',
            **_filler_live(MIN_COMPONENT_ROWS - 2)}
    out = manifest_drift(live, str(manifest))
    assert [d['component'] for d in out] == ['hf-timestd']
    assert out[0]['manifest'] == 'aaaaaaa'
    assert out[0]['live'] == 'ccccccc'


def test_manifest_drift_on_a_missing_manifest_is_not_an_error(tmp_path):
    """A host installed from an older image (predating this manifest
    format) has nothing to compare against — that is not drift, it is
    simply unassessable, and must not raise."""
    assert manifest_drift({'hf-timestd': 'ccccccc'},
                          str(tmp_path / 'nope.txt')) == []


def test_manifest_drift_reports_component_added_since_install(tmp_path):
    """Present live, absent from the manifest: installed after the image
    was built. Distinct from a moved SHA — there is no manifest value to
    compare against."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
        "    hf-timestd       aaaaaaa\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 1)
    )
    live = {'hf-timestd': 'aaaaaaa', 'meteor-scatter': 'ddddddd',
            **_filler_live(MIN_COMPONENT_ROWS - 1)}
    out = manifest_drift(live, str(manifest))
    assert [d['component'] for d in out] == ['meteor-scatter']
    assert out[0]['manifest'] is None
    assert out[0]['live'] == 'ddddddd'


def test_manifest_drift_reports_component_missing_since_install(tmp_path):
    """Present in the manifest, absent live: removed, or failed to
    install. Distinct from a moved SHA — there is no live value to
    compare against."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
        "    hf-timestd       aaaaaaa\n"
        "    codar-sounder    eeeeeee\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 2)
    )
    live = {'hf-timestd': 'aaaaaaa', **_filler_live(MIN_COMPONENT_ROWS - 2)}
    out = manifest_drift(live, str(manifest))
    assert [d['component'] for d in out] == ['codar-sounder']
    assert out[0]['manifest'] == 'eeeeeee'
    assert out[0]['live'] is None


def test_manifest_drift_skips_a_retired_component_in_an_old_manifest(tmp_path):
    """A station installed from v3.98 holds an image manifest that lists
    onion.  v3.99 retired onion (RETIRED_CHECKOUTS), so the update leaves
    it unplanned and the live read never reports it.  That absence follows
    the release, not a failed install: it must not read as drift.  The
    v3.99 update test failed on exactly this (onion:drift, 2026-12-17)."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
        "    hf-timestd       aaaaaaa\n"
        "    onion            124c28c\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 2)
    )
    live = {'hf-timestd': 'aaaaaaa', **_filler_live(MIN_COMPONENT_ROWS - 2)}
    assert manifest_drift(live, str(manifest)) == []


def test_manifest_drift_is_silent_when_nothing_moved(tmp_path):
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
        "    hf-timestd       aaaaaaa\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 1)
    )
    live = {'hf-timestd': 'aaaaaaa', **_filler_live(MIN_COMPONENT_ROWS - 1)}
    assert manifest_drift(live, str(manifest)) == []


def test_manifest_drift_tolerates_the_release_manifest_shape(tmp_path):
    """The Release-attached manifest carries an `image_sha256:` field the
    host copy at /etc/sigmond-appliance/manifest.txt does not. The parser
    must not depend on it, and must skip the non-component preamble and
    the trailing free-text lines below the block."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "image_version: v3.32\n"
        "appliance_commit: 9f6d417605b78a6171b5cf81a1802c1bfcba7679\n"
        "appliance_tag: v3.32\n"
        "built_utc: 2026-08-16T14:49:08+00:00\n"
        "image_sha256: 6c11624261e3c8d123df700656486257b522268710e820b0c3a64cc78d723d53\n"
        "\n"
        "components (live):\n"
        "    hf-timestd       aaaaaaa\n"
        "    superdarn-sounder eeeeeee\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 2) +
        "\n"
        "no recorded updates since install\n"
    )
    live = {'hf-timestd': 'ccccccc', 'superdarn-sounder': 'eeeeeee',
            **_filler_live(MIN_COMPONENT_ROWS - 2)}
    out = manifest_drift(live, str(manifest))
    assert [d['component'] for d in out] == ['hf-timestd']


def test_manifest_drift_tolerates_differing_abbreviation_length(tmp_path):
    """`git rev-parse --short` picks abbreviation length by repo size at
    call time, not a fixed 7 -- the real v3.32 manifest already has 7, 8
    and 9-character SHAs side by side. A live read of the SAME commit,
    abbreviated to a different length than the manifest recorded, must
    not be reported as drift."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
        "    hf-timestd       0b8a729\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 1)
    )
    live = {'hf-timestd': '0b8a729ab',         # same commit, longer read
            **_filler_live(MIN_COMPONENT_ROWS - 1)}
    assert manifest_drift(live, str(manifest)) == []


def test_manifest_drift_still_catches_a_genuinely_different_commit(tmp_path):
    """A shared short prefix must not mask a real difference -- the
    common-prefix comparison has to fail once the strings actually
    diverge, not just pass anything that starts the same."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
        "    hf-timestd       0b8a729\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 1)
    )
    live = {'hf-timestd': '0b8a999',           # diverges at the 5th char
            **_filler_live(MIN_COMPONENT_ROWS - 1)}
    out = manifest_drift(live, str(manifest))
    assert [d['component'] for d in out] == ['hf-timestd']
    assert out[0]['status'] == 'moved'


def test_manifest_drift_does_not_trust_a_too_short_shared_prefix(tmp_path):
    """Below MIN_SHA_PREFIX characters a shared prefix isn't good enough
    evidence of identity -- collisions become plausible. The safe
    direction is to report a (dismissible) false 'moved' rather than
    silently equate two SHAs that might be different commits."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
        "    hf-timestd       abc\n"
        + _filler_rows(MIN_COMPONENT_ROWS - 1)
    )
    live = {'hf-timestd': 'abcdef0',           # 'abc' is a literal prefix
            **_filler_live(MIN_COMPONENT_ROWS - 1)}
    out = manifest_drift(live, str(manifest))
    assert [d['component'] for d in out] == ['hf-timestd']
    assert out[0]['status'] == 'moved'


def test_manifest_drift_on_a_manifest_missing_the_components_header(tmp_path):
    """No `components (live):` line anywhere -- e.g. a manifest cut off
    before the block ever started. Must read as unassessable, the same
    as no manifest at all, NOT as 'this image shipped zero components'
    (which would report every live component as newly added)."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "image_version: v3.32\n"
        "appliance_commit: deadbeef\n"
    )
    live = {'hf-timestd': 'aaaaaaa', 'wspr-recorder': 'bbbbbbb'}
    assert manifest_drift(live, str(manifest)) == []


def test_manifest_drift_on_a_truncated_components_block(tmp_path):
    """The header is present but nothing usable follows -- capture cut
    off mid-write. A real manifest never ships with zero components (the
    build-side gate refuses fewer than 10), so this is corruption, not a
    legitimately empty image, and must not flood the report with
    'live_only' for every installed component."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(
        "components (live):\n"
    )
    live = {'hf-timestd': 'aaaaaaa', 'wspr-recorder': 'bbbbbbb'}
    assert manifest_drift(live, str(manifest)) == []


def _manifest_text(n):
    """A synthetic `components (live):` block with exactly n rows."""
    rows = ''.join(f"    component-{i:02d}      aaaaaa{i % 10}\n"
                   for i in range(n))
    return "components (live):\n" + rows


def test_manifest_drift_below_the_component_row_floor_is_unassessable(tmp_path):
    """One row short of MIN_COMPONENT_ROWS -- a partially-truncated file,
    e.g. 9 of a real ~20-row manifest surviving a cut-off write. Below
    the floor the build and firstboot sides already enforce
    (`build-usb-v3.sh` / `build-golden-vm.sh` / `firstboot-v3.sh`, all
    gated at >= 10), this end must agree it's unusable too -- not treat
    the 9 rows as a legitimately thin image and report every other live
    component as spuriously added."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(_manifest_text(MIN_COMPONENT_ROWS - 1))
    live = {f'component-{i:02d}': f'aaaaaa{i % 10}'
           for i in range(MIN_COMPONENT_ROWS - 1)}
    live['extra-component'] = 'ffffff0'   # would be a flood of one if trusted
    assert manifest_drift(live, str(manifest)) == []


def test_manifest_drift_at_the_component_row_floor_is_assessable(tmp_path):
    """Exactly MIN_COMPONENT_ROWS rows -- the boundary itself must work
    normally, not be swept into 'malformed' by an off-by-one."""
    manifest = tmp_path / 'manifest.txt'
    manifest.write_text(_manifest_text(MIN_COMPONENT_ROWS))
    live = {f'component-{i:02d}': f'aaaaaa{i % 10}'
           for i in range(MIN_COMPONENT_ROWS)}
    live['component-00'] = 'deadbee'      # genuine drift on one component
    out = manifest_drift(live, str(manifest))
    assert [d['component'] for d in out] == ['component-00']
    assert out[0]['status'] == 'moved'


# ── exec mismatch ────────────────────────────────────────────────────
# The radiod-swap incident this check exists for: a systemd drop-in
# pointed ExecStart at a DIFFERENT binary than the one that had been
# installed, and "verification" checked the installed file, never the
# running process. The lesson: verify /proc/<pid>/exe, not the file you
# installed.

def test_exec_mismatch_flags_running_wrong_binary():
    services = [
        {'name': 'radiod', 'pid': 101, 'expected': '/usr/local/sbin/radiod'},
        {'name': 'wspr-recorder', 'pid': 102, 'expected': '/opt/wspr/bin/wsprd'},
    ]
    resolve = lambda pid: {101: '/usr/local/sbin/radiod.patched',
                           102: '/opt/wspr/bin/wsprd'}[pid]
    out = exec_mismatch(services, resolve)
    assert [m['name'] for m in out] == ['radiod']
    assert out[0]['running'] == '/usr/local/sbin/radiod.patched'
    assert out[0]['expected'] == '/usr/local/sbin/radiod'


def test_exec_mismatch_skips_a_service_with_no_pid():
    """A stopped service is not a wrong binary — it must not be flagged."""
    services = [{'name': 'hf-timestd', 'pid': None,
                'expected': '/opt/timestd/bin/core'}]

    assert exec_mismatch(services, resolve=lambda pid: '/whatever') == []


def test_exec_mismatch_reports_unreadable_proc_as_unknown():
    """The process exited mid-check, or permission was denied — either
    way the check cannot see what ran. Guessing would be worse than
    admitting it, so this must be distinguishable from a real mismatch,
    not silently dropped or silently flagged."""
    def resolve(pid):
        raise OSError(2, 'No such file or directory')

    services = [{'name': 'radiod', 'pid': 999,
                'expected': '/usr/local/sbin/radiod'}]
    out = exec_mismatch(services, resolve)

    assert len(out) == 1
    assert out[0]['status'] == 'unknown'
    assert out[0]['name'] == 'radiod'


def test_exec_mismatch_is_silent_when_running_the_expected_binary():
    services = [{'name': 'radiod', 'pid': 101,
                'expected': '/usr/local/sbin/radiod'}]

    assert exec_mismatch(services, resolve=lambda pid: '/usr/local/sbin/radiod') == []


def test_exec_mismatch_does_not_flag_a_symlink_difference(tmp_path):
    """The deploy tree path and the running /proc/<pid>/exe path may
    legitimately differ by symlink — e.g. expected points through a
    'current' symlink into a versioned install dir. Flagging that is
    noise a real defect would drown in.
    """
    real = tmp_path / 'radiod-1.2.3'
    real.write_text('binary')
    link = tmp_path / 'current'
    link.symlink_to(real)

    services = [{'name': 'radiod', 'pid': 101, 'expected': str(link)}]

    assert exec_mismatch(services, resolve=lambda pid: str(real)) == []


# ── exec mismatch: review findings ──────────────────────────────────
# Review found three gaps: a `resolve` that signals failure by
# RETURNING a falsy value (matching `venv_skew`'s `probe` convention,
# not raising) crashed the whole pass with an uncaught TypeError from
# `os.path.realpath(None)`; the same falsy-return case produced a
# spurious 'mismatch' when it returned '' rather than None; and a
# deleted backing file (`/proc/<pid>/exe` resolves to the path plus the
# literal " (deleted)" suffix, raising nothing) was indistinguishable
# from a genuine wrong-binary swap.

def test_exec_mismatch_treats_a_none_returning_resolve_as_unknown():
    """A `resolve` written to match `venv_skew`'s sibling `probe`
    convention — return a falsy value, don't raise — must not crash the
    whole exec_mismatch() call for every other service."""
    services = [{'name': 'radiod', 'pid': 101,
                'expected': '/usr/local/sbin/radiod'}]

    out = exec_mismatch(services, resolve=lambda pid: None)

    assert out == [{'name': 'radiod', 'status': 'unknown',
                    'expected': '/usr/local/sbin/radiod', 'running': None}]


def test_exec_mismatch_treats_an_empty_string_resolve_as_unknown_not_mismatch():
    """A falsy non-None return ('') must not be compared against
    `expected` as if it were a real path — that produces a spurious
    'mismatch' against a service that may be running exactly right."""
    services = [{'name': 'radiod', 'pid': 101,
                'expected': '/usr/local/sbin/radiod'}]

    out = exec_mismatch(services, resolve=lambda pid: '')

    assert out == [{'name': 'radiod', 'status': 'unknown',
                    'expected': '/usr/local/sbin/radiod', 'running': None}]


def test_exec_mismatch_still_flags_a_genuine_mismatch_alongside_falsy_handling():
    """Guard against a fix for the falsy-return cases swallowing real
    mismatches too."""
    services = [{'name': 'radiod', 'pid': 101,
                'expected': '/usr/local/sbin/radiod'}]

    out = exec_mismatch(services, resolve=lambda pid: '/usr/local/sbin/radiod.patched')

    assert out == [{'name': 'radiod', 'status': 'mismatch',
                    'expected': '/usr/local/sbin/radiod',
                    'running': '/usr/local/sbin/radiod.patched'}]


def test_exec_mismatch_reports_a_deleted_backing_file_distinctly():
    """B3's own relocation-behind-symlinks operation produces exactly
    this: /proc/<pid>/exe for a process whose backing file was replaced
    while it kept running resolves to the path plus a literal
    ' (deleted)' suffix, raising nothing. That is a different situation
    from a wrong-but-present binary (restart to pick up the new file,
    vs investigate a genuine swap) and must not be reported as an
    ordinary 'mismatch'."""
    services = [{'name': 'radiod', 'pid': 101,
                'expected': '/usr/local/sbin/radiod'}]

    out = exec_mismatch(
        services, resolve=lambda pid: '/usr/local/sbin/radiod (deleted)')

    assert out == [{'name': 'radiod', 'status': 'deleted',
                    'expected': '/usr/local/sbin/radiod',
                    'running': '/usr/local/sbin/radiod (deleted)'}]


def test_exec_mismatch_reports_deleted_even_when_the_deleted_path_also_differs():
    """A deleted backing file is reported as 'deleted' regardless of
    whether the (stripped) underlying path also happens to differ from
    `expected` — the deletion itself is the anomaly worth surfacing, and
    guessing whether it's ALSO a wrong-binary swap would be worse than
    just saying 'go look'."""
    services = [{'name': 'radiod', 'pid': 101,
                'expected': '/usr/local/sbin/radiod'}]

    out = exec_mismatch(
        services,
        resolve=lambda pid: '/usr/local/sbin/radiod.patched (deleted)')

    assert out == [{'name': 'radiod', 'status': 'deleted',
                    'expected': '/usr/local/sbin/radiod',
                    'running': '/usr/local/sbin/radiod.patched (deleted)'}]


# --- sigmond#49: a venv that cannot import its own package is a finding ----
import unittest  # noqa: E402
from pathlib import Path  # noqa: E402


class VenvImportTests(unittest.TestCase):
    def test_import_name_from_pyproject(self):
        import tempfile
        from sigmond.doctor import import_name_for
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        (d / "pyproject.toml").write_text('[project]\nname = "mag-recorder"\n')
        self.assertEqual(import_name_for(d), "mag_recorder")
        (d / "pyproject.toml").write_text('[project]\nname = "sigmond"\n[tool.sigmond]\nimport_name = "sigmond"\n')
        self.assertEqual(import_name_for(d), "sigmond")
        (d / "pyproject.toml").unlink()
        self.assertIsNone(import_name_for(d))

    def test_venv_import_check_reports_failure_text(self):
        import tempfile, os, stat
        from sigmond.doctor import venv_import_check
        d = _tmpdir(self); (d / "bin").mkdir()
        py = d / "bin" / "python"
        py.write_text("#!/bin/bash\necho 'ModuleNotFoundError: No module named sigmond' >&2\nexit 1\n")
        py.chmod(py.stat().st_mode | stat.S_IXUSR)
        err = venv_import_check(py, "sigmond")
        self.assertIsNotNone(err)
        self.assertIn("ModuleNotFoundError", err)

    def test_venv_import_check_ok_returns_none(self):
        import sys
        from sigmond.doctor import venv_import_check
        self.assertIsNone(venv_import_check(Path(sys.executable), "json"))

    def test_venv_import_check_missing_python_is_a_finding_text(self):
        from sigmond.doctor import venv_import_check
        err = venv_import_check(Path("/nonexistent/venv/bin/python"), "x")
        self.assertIsNotNone(err)


def test_parse_manifest_drops_retired_components_by_default():
    # One place decides that a retired component is not a component, so
    # every reader of an older manifest (adopt, restore, align, fleet,
    # provenance, release_point) agrees without its own filter.
    from sigmond.doctor import (MIN_COMPONENT_ROWS,
                                _parse_manifest_components)
    text = ("components (live):\n"
            "    onion            124c28c\n"
            + ''.join(f"    filler-{i:02d}       ffff{i:03d}\n"
                      for i in range(MIN_COMPONENT_ROWS - 1)))
    rows = _parse_manifest_components(text)
    assert rows is not None, "the retired row still counts toward the floor"
    assert 'onion' not in rows
    kept = _parse_manifest_components(text, include_retired=True)
    assert kept['onion'] == '124c28c'
