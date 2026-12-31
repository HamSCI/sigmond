"""install.sh puts ka9q-python's `ka9q` on every user's PATH, like smd.

The block runs here on its own, cut from install.sh, with its two paths moved
under tmp_path."""
import subprocess
from pathlib import Path

import pytest

TEXT = (Path(__file__).resolve().parent.parent / 'install.sh').read_text()
START = 'KA9Q_BIN="$VENV_DIR/bin/ka9q"\n'
END = '    warn "could not link $INSTALL_KA9Q"\nfi\n'


@pytest.fixture
def box(tmp_path):
    (tmp_path / 'venv/bin').mkdir(parents=True)
    (tmp_path / 'local').mkdir()
    ours = tmp_path / 'venv/bin/ka9q'
    ours.write_text('#!/bin/sh\necho ours\n')
    ours.chmod(0o755)
    return tmp_path, ours, tmp_path / 'local/ka9q'


def run(tmp, sudo=''):
    block = TEXT[TEXT.index(START):TEXT.index(END) + len(END)]
    assert block.count('/usr/local/bin/ka9q') == 1
    block = block.replace('/usr/local/bin/ka9q', str(tmp / 'local/ka9q'))
    r = subprocess.run(['bash', '-c', 'set -euo pipefail\n'
                        'ok(){ echo "OK $*"; }; warn(){ echo "WARN $*"; }\n'
                        f'SUDO="{sudo}"; VENV_DIR="{tmp}/venv"\n{block}echo END'],
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.endswith('END\n'), r.stderr
    return r.stdout


def test_it_links_the_venvs_program_and_repeats_quietly(box):
    tmp, ours, link = box
    for _ in range(2):
        assert 'OK' in run(tmp)
        assert link.is_symlink() and link.resolve() == ours
    assert subprocess.run([str(link)], capture_output=True, text=True).stdout == 'ours\n'


def test_a_dangling_link_is_replaced(box):
    tmp, ours, link = box
    link.symlink_to(tmp / 'gone')
    assert 'OK' in run(tmp) and link.resolve() == ours


@pytest.mark.parametrize('kind', ['file', 'link'])
def test_someone_elses_ka9q_stays(box, kind):
    tmp, ours, link = box
    other = tmp / 'other'
    other.write_text('theirs')
    if kind == 'file':
        link.write_text('theirs')
    else:
        link.symlink_to(other)
    assert 'WARN' in run(tmp) and link.read_text() == 'theirs'


def test_a_venv_without_it_makes_no_link(box):
    tmp, ours, link = box
    ours.unlink()
    assert 'WARN' in run(tmp) and not link.is_symlink()


def test_a_refused_link_does_not_fail_the_install(box):
    tmp, _, link = box
    assert 'WARN could not link' in run(tmp, sudo='false') and not link.exists()


def test_it_comes_after_the_venv_is_built():
    assert TEXT.index('venv_atomic_install "$VENV_DIR"') < TEXT.index(START)
