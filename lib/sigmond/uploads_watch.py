"""`smd watch uploads` and `smd watch verifier`, from hs-uploader's own records.

Every upload leaves through one service, hs-uploader.  It keeps two tables in
``watermarks.db``, which any account may read:

* ``attempts``: one row for each send, with its outcome.  `watch uploads`
  follows it.
* ``deliveries``: one row for each file sent.  Once a day hs-uploader asks the
  server which of them arrived and writes the answer (``check_verdict``).
  `watch verifier` shows it.

Both commands used to read the recorders' journals.  The recorders stopped
uploading, and wspr-recorder's verifier threads retired on 2026-11-14, so the
commands printed a heading and then nothing (AC0G-ND, 2026-12-27).
"""
# Docs: docs/operator/troubleshooting.md#no-spots-on-wsprnet, docs/operator/registration.md
from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

DB = Path('/var/lib/hs-uploader/watermarks.db')
POLL_S = 5.0
CHECK_POLL_S = 60.0
BAD = ('missing', 'short', 'corrupt')


def _query(db: Path, sql: str, args: tuple = ()) -> Optional[list]:
    """Rows, or None when the store is busy or lacks the table (try later)."""
    try:
        con = sqlite3.connect(f'file:{db}?mode=ro', uri=True, timeout=5)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None


def _size(n) -> str:
    n = n or 0
    return f'{n / 1e6:.1f} MB' if n >= 1e6 else f'{n / 1e3:.1f} kB'


def format_attempt(row: tuple) -> str:
    _id, ts, outcome, records, size, error, pipeline, artifact, server = row
    hms = str(ts)[11:19]
    if outcome == 'acked':
        return (f'[{hms}] sent   {pipeline:<26} {records or 0:>6} rows '
                f'{_size(size):>9}  {server}  {artifact}').rstrip()
    word = 'RETRY' if outcome == 'retry_later' else 'FAILED'
    return f'[{hms}] {word:<6} {pipeline:<26} {error or outcome}'


_ATTEMPTS = ('SELECT rowid, ts, outcome, records, bytes, error, pipeline, '
             'artifact, server FROM attempts WHERE ')


def waiting(db: Path) -> list:
    rows = _query(db, 'SELECT pipeline, COUNT(*), MIN(enqueued_at) '
                      'FROM deliverables GROUP BY 1 ORDER BY 1') or []
    return [f'waiting: {n} in {p}, the oldest since {str(t)[:16]}Z'
            for p, n, t in rows]


def run_uploads(db: Path, backlog_min: int, *,
                out: Callable = lambda s: print(s, flush=True),
                clock: Callable = time.time, sleep: Callable = time.sleep) -> int:
    since = (datetime.fromtimestamp(clock(), timezone.utc)
             - timedelta(minutes=backlog_min)).isoformat(timespec='seconds')
    last = None
    told = False
    try:
        for line in waiting(db):
            out(line)
        while True:
            if last is None:
                # Everything up to the first look, then only what follows it.
                top = _query(db, 'SELECT COALESCE(MAX(rowid), 0) FROM attempts')
                rows = None if top is None else _query(
                    db, _ATTEMPTS + 'ts >= ? AND rowid <= ? ORDER BY rowid',
                    (since, top[0][0]))
                if rows is not None:
                    last = top[0][0]
            else:
                rows = _query(db, _ATTEMPTS + 'rowid > ? ORDER BY rowid', (last,))
                if rows:
                    last = rows[-1][0]
            if rows is None and not told:
                out(f'cannot read {db} yet; still trying')
                told = True
            for r in rows or []:
                out(format_attempt(r))
            sleep(POLL_S)
    except KeyboardInterrupt:
        return 130


# check_verdict holds the server's later answer; verdict holds what the send
# itself learned (PSWS lists the file at once, wsprdaemon.org says "sent").
_LATEST = "CASE WHEN checked_at != '' THEN check_verdict ELSE verdict END"


def arrivals(db: Path) -> Optional[dict]:
    """pipeline -> counts of arrived, bad and unchecked files; last check."""
    rows = _query(db, f'SELECT pipeline, {_LATEST}, COUNT(*), MAX(checked_at) '
                      'FROM deliveries GROUP BY 1, 2')
    if rows is None:
        return None
    out: dict = {}
    for p, verdict, n, checked in rows:
        s = out.setdefault(p, {'arrived': 0, 'bad': 0, 'open': 0, 'last': ''})
        s['arrived' if verdict == 'arrived' else
          'bad' if verdict in BAD else 'open'] += n
        s['last'] = max(s['last'], checked or '')
    return dict(sorted(out.items()))


def format_arrivals(pipeline: str, s: dict) -> str:
    bad = f"{s['bad']} NOT ARRIVED" if s['bad'] else '0 not arrived'
    last = f"{s['last'][:16]}Z" if s['last'] else 'never'
    return (f"{pipeline:<26} {s['arrived']:>6} arrived  {bad:>14}  "
            f"{s['open']:>6} not checked yet   last check {last}")


def not_arrived(db: Path, limit: int = 10) -> list:
    marks = ','.join('?' * len(BAD))
    rows = _query(db, f'SELECT pipeline, dataset, sent_at, {_LATEST} '
                      f'FROM deliveries WHERE {_LATEST} IN ({marks}) '
                      'ORDER BY sent_at DESC LIMIT ?', (*BAD, limit)) or []
    return [f'  {v}: {d}  ({p}, sent {t})' for p, d, t, v in rows]


def run_verifier(db: Path, *,
                 out: Callable = lambda s: print(s, flush=True),
                 sleep: Callable = time.sleep) -> int:
    seen: Optional[dict] = None
    told = False
    try:
        while True:
            now = arrivals(db)
            if now is None:
                if not told:
                    out(f'cannot read {db} yet; still trying')
                    told = True
            else:
                # After the first table, print a line only when a check ran.
                fresh = {p: s for p, s in now.items() if seen is None
                         or s['last'] != seen.get(p, {}).get('last')}
                for p, s in fresh.items():
                    out(format_arrivals(p, s))
                if any(s['bad'] for s in fresh.values()):
                    for line in not_arrived(db):
                        out(line)
                if seen is None and not now:
                    out('nothing sent yet')
                seen = now
            sleep(CHECK_POLL_S)
    except KeyboardInterrupt:
        return 130
