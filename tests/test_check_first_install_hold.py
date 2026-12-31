"""A new station that stores and sends nothing is waiting for its operator.
It is no fault (first-install pages, 2026-12-31)."""
from types import SimpleNamespace

import pytest

from tests.check_fakes import make_env
from sigmond.bringup import UPLOAD_HOLD_REASON
from sigmond.commands import check
from sigmond.setup_status import CONFIRMED_REASON


def line(mode, reason):
    up = SimpleNamespace(mode=mode, reason=reason)
    return check.uploads_line(make_env(coordination=lambda: SimpleNamespace(uploads=up),
                                       sdr_present=lambda: True))


@pytest.mark.parametrize('reason', [
    UPLOAD_HOLD_REASON, CONFIRMED_REASON,
    CONFIRMED_REASON + ' (carried over from [uploads] mode = hold)'])
def test_a_new_stations_hold_waits_and_names_the_next_command(reason):
    got = line('hold', reason)
    assert got.mark == check.WAIT
    assert got.text.endswith('run: smd setup')


def test_a_hold_somebody_set_on_purpose_still_fails():
    assert line('hold', 'no HF antenna').mark == check.FAIL
    assert line('hold', '').mark == check.FAIL


def test_the_confirmed_reason_still_reads_as_a_new_station():
    assert CONFIRMED_REASON.startswith(check.NEW_STATION)
