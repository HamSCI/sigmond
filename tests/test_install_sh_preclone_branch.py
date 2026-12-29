"""install.sh pre-clones each catalog repo at the branch the catalog names.

K9TRV, 2026-12-28: frc-contesting was cloned at its remote's default branch,
`main`, which has no deploy.toml and no units.  The catalog names
`dashboard-integration`, so `smd align` then had nothing to enable.
"""
import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def _git(*args, cwd):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   cwd=cwd, check=True, capture_output=True)


def _block() -> str:
    """The loop that clones, as install.sh runs it."""
    text = (REPO / "install.sh").read_text()
    start = text.index("to_clone=$(")
    return text[start:text.index("# Make sure the sigmond group owns", start)] + "fi\n"


def test_the_clone_takes_the_catalog_branch(tmp_path):
    remote = tmp_path / "remote"
    remote.mkdir()
    _git("init", "-q", "-b", "main", cwd=remote)
    _git("commit", "-q", "--allow-empty", "-m", "main", cwd=remote)
    _git("checkout", "-q", "-b", "dash", cwd=remote)
    (remote / "deploy.toml").write_text("x")
    _git("add", ".", cwd=remote)
    _git("commit", "-q", "-m", "dash", cwd=remote)
    _git("checkout", "-q", "main", cwd=remote)

    lib = tmp_path / "suite/sigmond/lib/sigmond"
    lib.mkdir(parents=True)
    (lib / "__init__.py").write_text("")
    (lib / "catalog.py").write_text(
        "from types import SimpleNamespace as NS\n"
        "def load_catalog():\n"
        f"    r = {str(remote)!r}\n"
        "    return {'on-branch': NS(repo=r, branch='dash'),\n"
        "            'on-default': NS(repo=r, branch=None)}\n")
    block = _block().replace("/opt/git/sigmond", str(tmp_path / "suite"))
    script = ("set -euo pipefail\nSUDO=\nok() { echo \"ok $*\"; }\n"
              "warn() { echo \"warn $*\"; }\n" + block)
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env={**os.environ, "HOME": str(tmp_path)})
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "suite/on-branch/deploy.toml").exists(), r.stdout
    assert (tmp_path / "suite/on-default/.git").exists(), r.stdout
    assert not (tmp_path / "suite/on-default/deploy.toml").exists()


def test_the_catalog_still_names_a_branch_for_the_dashboard():
    text = (REPO / "etc/catalog.toml").read_text()
    entry = text[text.index("[client.frc-contesting]"):]
    assert re.search(r'^branch\s*=\s*"dashboard-integration"', entry, re.M)
