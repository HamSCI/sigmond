"""smd check: platform.log-rotation (K9TRV-2, 2027-01-01)."""
import subprocess

import pytest

from tests.check_fakes import make_env, svc
from sigmond.commands import check as C

START = 'Starting logrotate.service - Rotate log files...'
DUP = 'error: cloud-init-base:1 duplicate log entry for /var/log/cloud-init.log'
FAILED_RUN = [START, DUP, 'error: found error in file cloud-init-base, skipping',
              'logrotate.service: Main process exited, code=exited, status=1/FAILURE',
              "logrotate.service: Failed with result 'exit-code'.",
              'Failed to start logrotate.service - Rotate log files.']
GOOD_RUN = [START, 'logrotate.service: Deactivated successfully.',
            'Finished logrotate.service - Rotate log files.']


@pytest.fixture
def rotate_d(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'LOGROTATE_DIR', tmp_path)
    for name in ('cloud-init', 'cloud-init-base'):
        (tmp_path / name).write_text('/var/log/cloud-init*.log { rotate 6 }\n')
    return tmp_path


def env(journal=(), state='inactive', timer='active', obsolete=()):
    states = {C.LOGROTATE_UNIT: state, C.LOGROTATE_TIMER: timer}
    return make_env(service=lambda unit: svc(states[unit]),
                    journal=lambda units, minutes: list(journal),
                    obsolete_logrotate=lambda: list(obsolete))


def test_good_run_is_ok():
    assert C.logrotate_line(env(GOOD_RUN)).mark == C.OK


def test_leftover_copy_names_the_fix(rotate_d):
    ln = C.logrotate_line(env(FAILED_RUN, 'failed', obsolete=['cloud-init']))
    assert ln.mark == C.WAIT
    # One command: sigmond-check on the host prefixes only the first.
    assert ln.text.endswith(f'Fix: sudo mv {rotate_d}/cloud-init /var/backups/')


def test_a_differing_obsolete_file_is_not_offered_for_removal(rotate_d):
    (rotate_d / 'cloud-init').write_text('/var/log/cloud-init*.log { rotate 99 }\n')
    ln = C.logrotate_line(env(FAILED_RUN, 'failed', obsolete=['cloud-init']))
    assert ln.mark == C.WAIT and 'sudo mv' not in ln.text
    assert 'duplicate log entry for /var/log/cloud-init.log' in ln.text


def test_duplicate_that_dpkg_does_not_call_obsolete_gets_no_mv(rotate_d):
    assert 'sudo mv' not in C.logrotate_line(env(FAILED_RUN, 'failed')).text


def test_failure_still_shows_after_a_reboot_cleared_the_state():
    assert C.logrotate_line(env(FAILED_RUN, 'inactive')).mark == C.WAIT


def test_a_later_good_run_clears_it():
    assert C.logrotate_line(env(FAILED_RUN + GOOD_RUN)).mark == C.OK


def test_failed_state_counts_when_the_journal_cannot_be_read():
    def refuse(units, minutes):
        raise C.Unreadable('the journal')
    e = env(state='failed')
    e.journal = refuse
    assert C.logrotate_line(e).mark == C.WAIT


def test_stopped_timer_waits():
    ln = C.logrotate_line(env(GOOD_RUN, timer='inactive'))
    assert ln.mark == C.WAIT and 'enable --now logrotate.timer' in ln.text


def test_no_logrotate_is_absent():
    assert C.logrotate_line(env(state='absent')).mark == C.ABSENT


def test_obsolete_files_come_from_dpkg():
    out = (' /etc/cloud/x.tmpl 2b0c obsolete\n /etc/logrotate.d/cloud-init 1136 obsolete\n'
           ' /etc/logrotate.d/cloud-init-base 1136\n')
    run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, out, '')
    assert C.obsolete_logrotate_files(run) == ['cloud-init']


def test_no_dpkg_means_no_obsolete_files():
    def run(argv, **kw):
        raise FileNotFoundError(argv[0])
    assert C.obsolete_logrotate_files(run) == []
