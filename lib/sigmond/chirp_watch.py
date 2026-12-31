"""`smd watch chirp`: chirp-recorder's arrivals as they land.

chirp-recorder appends to ``<output_dir>/rows/YYYY-MM-DD.jsonl`` (the row's
UTC date).  Every 30 s, for each sweep it listens to, it writes one
``capture`` row and one ``arrival`` row for each echo it found.  So a capture
with no arrivals means "listened, heard nothing", and no capture at all means
the recorder wrote nothing.  The view keeps those two apart.

chirp-recorder also has a ``physics/`` tree of virtual heights, but it writes
that only for a transmitter whose sweep offset somebody measured.  Stations
run without it, so the watch reads the rows.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from sigmond import watch_json

WINDOW_S = 30.0          # chirp-recorder's default [processing] interval_s


def sweep_label(row: dict) -> str:
    """Centre in MHz and sweep rate in kHz/s, which together name a sweep."""
    return (f"{(row.get('centre_hz') or 0) / 1e6:.4f} "
            f"{(row.get('rate_hz_per_s') or 0) / 1e3:+.2f}")


class RowTail:
    """New rows since the last read, across the change of UTC day."""

    def __init__(self, rows_dir: Path, now: datetime):
        self.rows_dir = Path(rows_dir)
        self._pos: dict = {}
        for p in self._paths(now):       # start at the end: no backlog
            try:
                self._pos[p] = p.stat().st_size
            except OSError:
                self._pos[p] = 0

    def _paths(self, now: datetime) -> list:
        # Yesterday's file still takes the rows of an interval that began
        # before midnight.
        return [self.rows_dir / f'{d:%Y-%m-%d}.jsonl'
                for d in (now - timedelta(days=1), now)]

    def read(self, now: datetime) -> list:
        rows = []
        for p in self._paths(now):
            pos = self._pos.setdefault(p, 0)
            try:
                with open(p, 'rb') as fh:
                    fh.seek(pos)
                    data = fh.read()
            except FileNotFoundError:
                continue
            whole = data[:data.rfind(b'\n') + 1]   # a half-written line waits
            self._pos[p] = pos + len(whole)
            for line in whole.splitlines():
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        return rows


def rollup(rows: list) -> dict:
    """sweep label -> its captures, arrivals and the possible transmitters."""
    out: dict = {}
    for r in rows:
        if r.get('table') not in ('capture', 'arrival'):
            continue
        s = out.setdefault(sweep_label(r),
                           {'captures': 0, 'arrivals': [], 'expected': []})
        if r['table'] == 'capture':
            s['captures'] += 1
            s['expected'] = sorted(r.get('expected') or {})
        else:
            s['arrivals'].append(r)
    return dict(sorted(out.items()))


def _levels(arrivals: list) -> str:
    v = [a['level_db'] for a in arrivals
         if isinstance(a.get('level_db'), (int, float))]
    if not v:
        return ''
    return (f'  level={min(v):+.1f}/{max(v):+.1f} dB' if len(v) > 1
            else f'  level={v[0]:+.1f} dB')


def format_arrival(a: dict) -> str:
    dop = a.get('doppler_hz')
    basis = (a.get('engineering') or {}).get('t_level') or '-'
    return (f"{str(a.get('time', ''))[11:19]}  "
            f"delay={(a.get('delay_ns') or 0) / 1e6:8.3f} ms  "
            f"level={a.get('level_db') or 0:+5.1f} dB  "
            f"over noise={a.get('margin_db') or 0:+5.1f} dB  "
            + (f'doppler={dop:+.3f} Hz' if isinstance(dop, (int, float))
               else 'doppler=      -  ')
            + f'  clock={basis}')


def format_window(sweeps: dict, wall: str, cap: Optional[int],
                  empty: int = 2) -> list:
    """The lines for one window.  cap: 0 = counts, N = N a sweep, None = all.

    empty: how many windows in a row brought no rows.  The first window is
    short and rows can land just after a boundary, so one proves nothing.
    """
    head = f'win UTC {wall} ({int(WINDOW_S)}s)'
    if not sweeps:
        return [f'{head}  ' + ('no rows yet' if empty < 2 else
                               'nothing written: is chirp-recorder running?')]
    total = sum(len(s['arrivals']) for s in sweeps.values())
    heard = sum(1 for s in sweeps.values() if s['arrivals'])
    lines = [f'{head}  echoes={total:>3}  sweeps={heard}/{len(sweeps)}  '
             + '  '.join(f"[{k}: {len(s['arrivals'])}]"
                         for k, s in sweeps.items())
             + _levels([a for s in sweeps.values() for a in s['arrivals']])]
    if cap == 0:
        return lines
    for k, s in sweeps.items():
        if not s['arrivals']:
            continue
        who = f"  one of {', '.join(s['expected'])}" if s['expected'] else ''
        lines.append(f"  {k}  echoes={len(s['arrivals'])}{who}")
        shown = s['arrivals'] if cap is None else s['arrivals'][:cap]
        lines += [f'    {format_arrival(a)}' for a in shown]
        if len(s['arrivals']) > len(shown):
            lines.append(f"    ... ({len(s['arrivals']) - len(shown)} more)")
    return lines


def _round(v, places: int):
    return round(v, places) if isinstance(v, (int, float)) else None


def json_window(sweeps: dict, wall: str, cap: Optional[int], empty: int,
                receiver: str = '') -> None:
    """The same window as data (sigmond.watch_json)."""
    if not watch_json.active():
        return
    rows, total = [], 0
    for k, s in sweeps.items():
        total += len(s['arrivals'])
        for a in watch_json.cap_rows(s['arrivals'], cap):
            rows.append({
                'time': str(a.get('time', ''))[11:19],
                'mhz': round((a.get('centre_hz') or 0) / 1e6, 4),
                'sweep_khz_s': round((a.get('rate_hz_per_s') or 0) / 1e3, 2),
                'delay_ms': round((a.get('delay_ns') or 0) / 1e6, 3),
                'level_db': _round(a.get('level_db'), 1),
                'over_noise_db': _round(a.get('margin_db'), 1),
                'doppler_hz': _round(a.get('doppler_hz'), 3),
                'one_of': ', '.join(s['expected'])})
    watch_json.emit(
        'chirp', wall,
        {'Echoes': total,
         'Sweeps heard': sum(1 for s in sweeps.values() if s['arrivals']),
         'Sweeps': len(sweeps)},
        receiver=receiver, rows=rows, more=total - len(rows),
        alert='Nothing written: is chirp-recorder running?'
              if not sweeps and empty >= 2 else None)


def run(rows_dir: Path, cap: Optional[int], *, receiver: str = '',
        out: Callable = lambda s: print(s, flush=True),
        clock: Callable = time.time, sleep: Callable = time.sleep) -> int:
    def utc(t):
        return datetime.fromtimestamp(t, timezone.utc)
    tail = RowTail(rows_dir, utc(clock()))
    empty = 0
    try:
        while True:
            fire = (math.floor(clock() / WINDOW_S) + 1) * WINDOW_S
            sleep(max(0.1, fire - clock()))
            sweeps = rollup(tail.read(utc(clock())))
            empty = 0 if sweeps else empty + 1
            json_window(sweeps, f'{utc(fire):%H:%M:%S}', cap, empty, receiver)
            for line in format_window(sweeps, f'{utc(fire):%H:%M:%S}', cap,
                                      empty):
                out(line)
    except KeyboardInterrupt:
        return 130
