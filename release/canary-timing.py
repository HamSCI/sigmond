#!/usr/bin/env python3
"""Does this station still make its timing products?  Read only; run as root.

The v4.0 canary ran 24 hours with every sample named 0.3 s late and no L2 or
L3 rows, and every other check passed (2026-12-31).  Run this on each canary
20 minutes after its align, and again at the verdict:

    ssh <station> 'sudo -n python3 -' < release/canary-timing.py

It checks three things and exits 1 if any fails:
  1. the clock correction each channel took at the recorder's last start;
  2. L2 and L3 rows written over the last hour (or since that start);
  3. whether the recorder's last start moved the samples' times.  radiod's
     sample counter runs on through a recorder restart, so it tells.
"""
import glob
import json
import re
import sqlite3
import subprocess
import sys
import time

DATA = "/var/lib/timestd"
DB = f"{DATA}/phase2/timestd.db"
MAX_CORRECTION_S = 0.050
MAX_STEP_S = 0.020
MIN_AGE_H = 20 / 60
MIN_ROWS_PER_HOUR = {"L2_timing_measurements": 30, "L3_fusion_timing": 30}
COUNTER = 2 ** 32


def label_step(before, after):
    """Seconds by which ``after``'s labels moved against ``before``'s, from
    (start_system_time, start_rtp_timestamp, sample_rate).  Positive: the
    samples now carry an earlier time than they did."""
    rate = before[2]
    counted = (after[1] - before[1]) % COUNTER
    named = round((after[0] - before[0]) * rate)
    return ((counted - named + COUNTER // 2) % COUNTER - COUNTER // 2) / rate


def corrections(journal):
    """Each channel's first judged correction, in seconds."""
    first = {}
    for name, value in re.findall(
            r"(\S+): ring anchor updated with judged correction ([+-][\d.]+)s", journal):
        first.setdefault(name, float(value))
    return first


def _show(unit, prop):
    return subprocess.run(["systemctl", "show", unit, "-p", prop, "--value", "--timestamp=unix"],
                          capture_output=True, text=True).stdout.split()


def _starts(unit):
    return [int(x[1:]) for x in _show(unit, "ActiveEnterTimestamp") if x.startswith("@")]


def main():
    bad = []

    def say(ok, text):
        print(("ok    " if ok else "FAIL  ") + text)
        if not ok:
            bad.append(text)

    started = _starts("timestd-core-recorder")
    if not started:
        say(False, "timestd-core-recorder is not running")
        return 1
    started, now = started[0], time.time()
    age_h = (now - started) / 3600
    print(f"recorder started {time.strftime('%FT%TZ', time.gmtime(started))}, {age_h:.1f} h ago")

    journal = subprocess.run(
        ["journalctl", "-u", "timestd-core-recorder", "--since", f"@{started - 60}",
         "--until", f"@{started + 300}", "-o", "cat", "--no-pager"],
        capture_output=True, text=True).stdout
    took = corrections(journal)
    if not took:
        say(False, "no channel logged its clock correction at the start")
    for name, value in sorted(took.items()):
        say(abs(value) <= MAX_CORRECTION_S, f"{name}: start correction {value * 1e3:+.1f} ms")

    window_h = min(1.0, age_h)
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(now - window_h * 3600))
    if age_h < MIN_AGE_H:
        print(f"wait  the recorder needs {MIN_AGE_H * 60:.0f} min before its rows say anything; run this again then")
        return 1
    db = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=20)
    for table, need in MIN_ROWS_PER_HOUR.items():
        n = db.execute(f"select count(*) from {table} where timestamp_utc >= ?", (since,)).fetchone()[0]
        say(n >= need * window_h, f"{table}: {n} rows in {window_h * 60:.0f} min")

    radiod = _starts("radiod@*")
    if radiod and max(radiod) > started - 1800:
        print("skip  label step: radiod restarted too, so its counter began again")
        return bool(bad)
    for folder in sorted(glob.glob(f"{DATA}/raw_buffer/*/")):
        name, rows = folder.rstrip("/").split("/")[-1], []
        for path in sorted(glob.glob(folder + "*/*.json"))[-400:]:
            try:
                with open(path) as f:
                    d = json.load(f)
                row = (d["start_system_time"], d["start_rtp_timestamp"], d["sample_rate"])
                rows.append(row + (d.get("file_duration_sec", 600),))
            except (OSError, ValueError, KeyError):
                continue
        before = [r for r in rows if r[0] + r[3] <= started]
        after = [r for r in rows if r[0] >= started]
        if not before or not after:
            print(f"wait  {name}: no whole file on both sides of the start yet")
            continue
        step = label_step(max(before), min(after))
        say(abs(step) <= MAX_STEP_S, f"{name}: the start moved the labels by {step * 1e3:+.1f} ms")
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
