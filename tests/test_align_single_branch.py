"""smd align reaches a pin on a branch the station's clone never fetched.

AC0G-B4, v3.97 canary, 2026-12-13: B4's ka9q-radio checkout came from a
``--depth 1`` clone (install.sh before sigmond#13).  git makes such a clone
single-branch, and unshallowing it later leaves remote.origin.fetch naming
main alone.  v3.97 pins the HamSCI fork's fleet build (fleet-v397, not on
the fork's main), so the ancestry fetch brought nothing and classify refused
ka9q-radio "ancestry unknown".  The rig's images clone in full, so the
update test could not see it.

These tests use real git: an origin with the pin on a side branch, and a
station clone made the way B4's was.
"""
import getpass
import importlib.machinery
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "lib"))

from sigmond import align_apply  # noqa: E402


def _load_smd():
    loader = importlib.machinery.SourceFileLoader("smd_under_test_single_branch",
                                                  str(REPO / "bin" / "smd"))
    spec = importlib.util.spec_from_loader("smd_under_test_single_branch", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def _same_user(owner, argv):
    return list(argv)


def g(repo, *a):
    return subprocess.run(["git", "-C", str(repo), *a], check=True,
                          capture_output=True, text=True).stdout.strip()


class _Station(unittest.TestCase):
    """origin: main (one commit) + fleet (main + one commit, the pin).
    station: `git clone --depth 1` of origin, then unshallowed -- B4's shape."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        base = Path(self._tmp.name)
        self.origin = base / "origin"
        self.origin.mkdir()
        g(self.origin, "init", "-q", "-b", "main")
        g(self.origin, "config", "user.email", "t@t")
        g(self.origin, "config", "user.name", "t")
        (self.origin / "a.c").write_text("int a;\n")
        g(self.origin, "add", "-A")
        g(self.origin, "commit", "-qm", "upstream")
        self.live = g(self.origin, "rev-parse", "HEAD")
        g(self.origin, "switch", "-qc", "fleet")
        (self.origin / "a.c").write_text("int a, b;\n")
        g(self.origin, "commit", "-qam", "fleet build")
        self.pin = g(self.origin, "rev-parse", "HEAD")
        g(self.origin, "switch", "-q", "main")

        self.base = base / "git"
        self.base.mkdir()
        self.station = self.base / "ka9q-radio"
        subprocess.run(["git", "clone", "-q", "--depth", "1",
                        f"file://{self.origin}", str(self.station)],
                       check=True, capture_output=True)
        g(self.station, "fetch", "-q", "--unshallow")

    def tearDown(self):
        self._tmp.cleanup()

    def refspecs(self):
        return g(self.station, "config", "--get-all", "remote.origin.fetch").splitlines()


class WidenSingleBranchTests(_Station):
    def test_the_fixture_is_single_branch_like_b4(self):
        self.assertEqual(self.refspecs(), ["+refs/heads/main:refs/remotes/origin/main"])
        self.assertFalse(align_apply.has_commit(self.station, self.pin))

    def test_widens_a_single_branch_clone(self):
        changed = align_apply.widen_single_branch(self.station, "x", as_owner=_same_user)
        self.assertIs(changed, True)
        self.assertEqual(self.refspecs(), ["+refs/heads/*:refs/remotes/origin/*"])

    def test_after_widening_a_fetch_brings_the_pin_into_origin_history(self):
        align_apply.widen_single_branch(self.station, "x", as_owner=_same_user)
        align_apply.fetch(self.station, "x", as_owner=_same_user)
        self.assertTrue(align_apply.has_commit(self.station, self.pin))
        self.assertTrue(align_apply.in_origin_history(self.station, self.pin))

    def test_a_clone_that_fetches_every_branch_is_left_alone(self):
        g(self.station, "remote", "set-branches", "origin", "*")
        calls = []

        def run(argv, **kw):
            calls.append(argv)
            return subprocess.run(argv, **kw)

        self.assertIs(align_apply.widen_single_branch(self.station, "x", run=run,
                                                      as_owner=_same_user), False)
        self.assertFalse([c for c in calls if "set-branches" in c])

    def test_has_commit_is_true_for_a_local_commit(self):
        self.assertTrue(align_apply.has_commit(self.station, self.live))


class AlignAncestryWidensTests(_Station):
    """bin/smd _align_ancestry: the ancestry fetch widens a single-branch clone
    when the pin is still missing, fetches once more, and so answers the
    ancestry instead of None ("ancestry unknown")."""

    def setUp(self):
        super().setUp()
        self.smd = _load_smd()

    def ancestry(self, said):
        prefetched, skipped = {}, set()
        with mock.patch.object(self.smd, "_runuser", _same_user), \
                mock.patch.object(Path, "owner", lambda self: getpass.getuser()):
            fn = self.smd._align_ancestry(str(self.base), prefetched, None,
                                          said.append, skipped)
            fwd = fn("ka9q-radio", self.live, self.pin)
            back = fn("ka9q-radio", self.pin, self.live)
        return fwd, back, prefetched

    def test_the_fork_pin_on_a_side_branch_classifies_forward(self):
        said = []
        fwd, back, prefetched = self.ancestry(said)
        self.assertIs(fwd, True)
        self.assertIs(back, False)
        self.assertIn("ka9q-radio", prefetched)
        self.assertTrue(any("every branch" in s for s in said), said)
        self.assertTrue(align_apply.in_origin_history(self.station, self.pin))

    def test_a_pin_already_on_the_fetched_branch_does_not_widen(self):
        g(self.origin, "switch", "-q", "main")
        g(self.origin, "merge", "-q", "--ff-only", "fleet")
        said = []
        fwd, _, _ = self.ancestry(said)
        self.assertIs(fwd, True)
        self.assertEqual(self.refspecs(), ["+refs/heads/main:refs/remotes/origin/main"])
        self.assertFalse(any("every branch" in s for s in said), said)


if __name__ == "__main__":
    unittest.main()
