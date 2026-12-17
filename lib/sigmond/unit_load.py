"""Say when systemd holds so many units that an align would stall the host.

systemd loads every unit again at each `daemon-reload`, and starts nothing
meanwhile: no login session, no timer.  A normal station holds about 450 units
and reloads in about a second.  AC0G-SIGMA held 10,906 on 2026-12-16, of which
10,415 were dead records of KDE's crash helper, and took 20 to 33 seconds.
"""
from __future__ import annotations

import subprocess
from collections import Counter

LIMIT = 1000


def warning_lines(*, run=subprocess.run, limit: int = LIMIT) -> list[str]:
    """Lines to print before an align; empty on a normal host, or when systemd
    cannot be read (a warning must never stop the align it precedes)."""
    try:
        r = run(["systemctl", "list-units", "--all", "--no-legend", "--plain"],
                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    rows = [line.split(None, 4) for line in r.stdout.splitlines() if line.strip()]
    if len(rows) <= limit:
        return []
    lines = [f"WARN: systemd holds {len(rows)} units (a normal station holds about 450).  "
             "Each reload will be slow, and logins and timers wait while it runs."]
    failed = Counter(f[0].split("@", 1)[0] for f in rows
                     if len(f) >= 3 and f[2] == "failed" and "@" in f[0])
    if failed:
        family, n = failed.most_common(1)[0]
        if n > limit // 2:
            lines.append(f"  {n} of them are failed {family}@ records with no process.  "
                         "To clear them first, stopping nothing:")
            lines.append(f"  sudo systemctl reset-failed '{family}@*'")
    return lines
