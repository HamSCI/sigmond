"""`smd watch uploads|verifier` follow hs-uploader's records."""
import argparse
import importlib.machinery
import importlib.util
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sigmond import uploads_watch as uw

NOW = datetime(2026, 12, 27, 22, 25, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def db(tmp_path):
    p = tmp_path / 'watermarks.db'
    con = sqlite3.connect(p)
    # Columns as hs-uploader's store holds them (AC0G-ND, 2026-12-27).
    con.executescript('''
      CREATE TABLE attempts (rowid INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT,
        source_id TEXT, dest_id TEXT, table_name TEXT, outcome TEXT,
        records INTEGER, bytes INTEGER, error TEXT, pipeline TEXT, client TEXT,
        artifact TEXT, sha256 TEXT, server TEXT);
      CREATE TABLE deliverables (id INTEGER PRIMARY KEY, pipeline TEXT,
        enqueued_at TEXT);
      CREATE TABLE deliveries (pipeline TEXT, dataset TEXT, sent_at TEXT,
        verdict TEXT DEFAULT '', checked_at TEXT DEFAULT '',
        check_verdict TEXT DEFAULT '', PRIMARY KEY (pipeline, dataset));''')
    con.commit()
    con.close()
    return p


def write(db, sql, *args):
    con = sqlite3.connect(db)
    con.execute(sql, args)
    con.commit()
    con.close()


def attempt(db, ts, outcome='acked', pipeline='wspr-wsprdaemon', error=None,
            artifact='AC0G_ND_261227_2220.tbz'):
    write(db, 'INSERT INTO attempts (ts, outcome, records, bytes, error, '
              'pipeline, artifact, server) VALUES (?,?,?,?,?,?,?,?)',
          ts, outcome, 1487, 32279, error, pipeline, artifact,
          'gw1.wsprdaemon.org')


def delivery(db, name, verdict='sent', checked='', answer='', pipeline='wspr'):
    write(db, 'INSERT INTO deliveries VALUES (?,?,?,?,?,?)', pipeline, name,
          '2026-12-27T20:00:00Z', verdict, checked, answer)


def steps(*actions):
    """A sleep that runs one action a call, then presses Ctrl-C."""
    todo = list(actions)

    def sleep(_s):
        if not todo:
            raise KeyboardInterrupt
        todo.pop(0)()
    return sleep


def test_uploads_replays_the_backlog_then_follows_without_repeats(db):
    attempt(db, '2026-12-27T21:00:00+00:00', artifact='old')
    attempt(db, '2026-12-27T22:23:12+00:00', artifact='recent')
    lines = []
    rc = uw.run_uploads(
        db, 10, out=lines.append, clock=lambda: NOW,
        sleep=steps(lambda: attempt(db, '2026-12-27T22:25:12+00:00',
                                    artifact='new'), lambda: None))
    assert rc == 130
    assert [ln.split()[-1] for ln in lines] == ['recent', 'new']
    assert '[22:23:12] sent' in lines[0] and '1487 rows' in lines[0]
    assert '32.3 kB' in lines[0] and 'gw1.wsprdaemon.org' in lines[0]


def test_uploads_with_no_backlog_still_shows_the_next_send(db):
    attempt(db, '2026-12-27T22:23:12+00:00', artifact='recent')
    lines = []
    uw.run_uploads(db, 0, out=lines.append, clock=lambda: NOW, sleep=steps(
        lambda: attempt(db, '2026-12-27T22:25:12+00:00', artifact='new')))
    assert [ln.split()[-1] for ln in lines] == ['new']


def test_a_failed_send_says_so_and_the_queue_shows(db):
    attempt(db, '2026-12-27T22:24:00+00:00', 'retry_later', 'mag-psws',
            'sftp rc=255: Connection closed')
    attempt(db, '2026-12-27T22:24:10+00:00', 'rejected', 'mag-psws', 'refused')
    write(db, 'INSERT INTO deliverables VALUES (1, ?, ?)', 'mag-psws',
          '2026-12-27T03:05:46+00:00')
    lines = []
    uw.run_uploads(db, 10, out=lines.append, clock=lambda: NOW, sleep=steps())
    assert lines[0] == ('waiting: 1 in mag-psws, the oldest since '
                        '2026-12-27T03:05Z')
    assert 'RETRY' in lines[1] and 'Connection closed' in lines[1]
    assert 'FAILED' in lines[2]


def test_an_unreadable_store_is_said_once(tmp_path):
    lines = []
    uw.run_uploads(tmp_path / 'none.db', 10, out=lines.append,
                   clock=lambda: NOW, sleep=steps(lambda: None, lambda: None))
    assert len(lines) == 1 and 'cannot read' in lines[0]


def test_verifier_counts_and_names_what_did_not_arrive(db):
    delivery(db, 'a', checked='2026-12-27T22:01:09Z', answer='arrived')
    delivery(db, 'b', checked='2026-12-27T22:01:09Z', answer='missing')
    delivery(db, 'c')                              # sent, not checked yet
    delivery(db, 'd', verdict='arrived')           # PSWS listed it at once
    lines = []
    uw.run_verifier(db, out=lines.append, sleep=steps())
    assert '2 arrived' in lines[0] and '1 NOT ARRIVED' in lines[0]
    assert '1 not checked yet' in lines[0]
    assert 'last check 2026-12-27T22:01Z' in lines[0]
    assert 'missing: b' in lines[1]


def test_verifier_speaks_again_only_after_a_check(db):
    delivery(db, 'a', checked='2026-12-26T22:01:09Z', answer='arrived')
    lines = []
    uw.run_verifier(db, out=lines.append, sleep=steps(
        lambda: delivery(db, 'b'),
        lambda: write(db, "UPDATE deliveries SET check_verdict='arrived', "
                          "checked_at='2026-12-27T22:01:09Z'")))
    assert len(lines) == 2
    assert '2 arrived' in lines[1] and '0 not arrived' in lines[1]


def _smd():
    path = str(Path(__file__).resolve().parent.parent / 'bin' / 'smd')
    ldr = importlib.machinery.SourceFileLoader('smd_uploads_watch', path)
    mod = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(ldr.name, ldr))
    ldr.exec_module(mod)
    return mod


def test_the_commands_use_the_store_where_it_exists(db, monkeypatch):
    smd, seen = _smd(), []
    monkeypatch.setattr(uw, 'DB', db)
    monkeypatch.setattr(uw, 'run_uploads', lambda d, m: seen.append((d, m)) or 0)
    monkeypatch.setattr(uw, 'run_verifier', lambda d: seen.append(d) or 0)
    assert smd.cmd_uploads_watch(argparse.Namespace(backlog=7)) == 0
    assert smd.cmd_verifier_watch(argparse.Namespace(instance=None)) == 0
    assert seen == [(db, 7), db]
