"""The catalog's `branch`: what sigmond follows when no commit is named.

frc_contesting keeps `main` as a standalone dashboard; the sigmond files live on
`dashboard-integration` (Michael, 2026-12-26).  Real git throughout."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import subprocess
from pathlib import Path

import pytest

from sigmond import catalog, installer, provenance
from sigmond.catalog import CatalogEntry, _entry_from_toml_block, _entry_to_block

REPO = Path(__file__).resolve().parent.parent
NAME = 'frc-contesting'
SIDE = 'dashboard-integration'


def _load_smd():
    os.environ.setdefault('SIGMOND_NO_VENV_REEXEC', '1')
    loader = importlib.machinery.SourceFileLoader(
        'smd_under_test_catalog_branch', str(REPO / 'bin' / 'smd'))
    mod = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


smd = _load_smd()


def git(repo, *args):
    r = subprocess.run(['git', '-C', str(repo), '-c', 'user.name=t',
                        '-c', 'user.email=t@t', *args],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def commit(repo, name):
    (repo / name).write_text(name)
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', name)
    return git(repo, 'rev-parse', 'HEAD')


@pytest.fixture
def origin(tmp_path):
    up = tmp_path / 'upstream'
    up.mkdir()
    git(up, 'init', '-q', '-b', 'main')
    commit(up, 'standalone')
    git(up, 'checkout', '-q', '-b', SIDE)
    commit(up, 'deploy.toml')
    git(up, 'checkout', '-q', 'main')
    return up


def entry(origin, branch=SIDE):
    return CatalogEntry(name=NAME, kind='client', description='', repo=str(origin),
                        branch=branch)


@pytest.fixture
def named(monkeypatch, origin):
    monkeypatch.setattr(catalog, 'load_catalog',
                        lambda path=None: {NAME: entry(origin)})


def test_field_round_trips():
    e = _entry_from_toml_block(NAME, {'branch': SIDE})
    assert e.branch == SIDE and _entry_to_block(e)['branch'] == SIDE
    assert _entry_from_toml_block(NAME, {}).branch is None


def test_the_shipped_catalog_names_the_dashboard_branch():
    assert catalog.load_catalog(REPO / 'etc' / 'catalog.toml')[NAME].branch == SIDE


def test_fresh_clone_lands_on_the_named_branch(tmp_path, origin):
    d = installer.clone_repo(entry(origin), base=tmp_path / 'b')
    assert (d / 'deploy.toml').exists()


def test_fresh_clone_without_a_name_takes_the_default(tmp_path, origin):
    d = installer.clone_repo(entry(origin, None), base=tmp_path / 'b')
    assert not (d / 'deploy.toml').exists()


def test_a_named_commit_wins_over_the_branch(tmp_path, origin):
    old = git(origin, 'rev-parse', 'main')
    d = installer.clone_repo(entry(origin), base=tmp_path / 'b', ref=old)
    assert git(d, 'rev-parse', 'HEAD') == old


def test_refresh_moves_along_the_named_branch(tmp_path, origin):
    base = tmp_path / 'b'
    d = installer.clone_repo(entry(origin), base=base)
    git(d, 'checkout', '-q', '--detach')
    git(origin, 'checkout', '-q', SIDE)
    new = commit(origin, 'later')
    installer.clone_repo(entry(origin), base=base, pull_if_exists=True)
    assert git(d, 'rev-parse', 'HEAD') == new


def test_default_ref_is_the_named_branch(tmp_path, origin, named):
    d = installer.clone_repo(entry(origin), base=tmp_path / 'b')
    assert smd._git_default_ref(d) == f'origin/{SIDE}'


def test_an_absent_named_branch_never_falls_back_to_main(tmp_path, origin, named):
    d = tmp_path / NAME
    git(tmp_path, 'clone', '-q', '--single-branch', str(origin), str(d))
    assert smd._git_default_ref(d) == ''


def test_other_checkouts_keep_the_remote_default(tmp_path, origin, named):
    d = tmp_path / 'other'
    git(tmp_path, 'clone', '-q', str(origin), str(d))
    assert smd._git_default_ref(d) == 'origin/main'


def test_provenance_compares_a_pinned_checkout_with_the_named_branch(
        tmp_path, origin, named):
    d = installer.clone_repo(entry(origin), base=tmp_path / 'b')
    git(d, 'checkout', '-q', '--detach')
    assert provenance._upstream_branch(d) == SIDE


def test_latest_moves_a_pinned_checkout_with_two_remotes(
        tmp_path, origin, named, monkeypatch):
    """W2NAF's checkout has a second remote that carries the same branch."""
    d = tmp_path / NAME
    git(tmp_path, 'clone', '-q', str(origin), str(d))
    git(d, 'remote', 'add', 'fork', str(origin))
    git(d, 'fetch', '-q', 'fork')
    git(d, 'checkout', '-q', '--detach')
    monkeypatch.setattr(smd, '_runuser', lambda owner, cmd: cmd)
    monkeypatch.setattr(smd, '_record_update_step', lambda *a, **k: None)
    row, = smd._latest_rows([d])
    assert smd._latest_move(row)
    assert git(d, 'rev-parse', 'HEAD') == git(origin, 'rev-parse', SIDE)
    assert git(d, 'symbolic-ref', '--short', 'HEAD') == SIDE
