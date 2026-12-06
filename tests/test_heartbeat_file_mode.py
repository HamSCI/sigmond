"""Heartbeat spool files are group/world readable whatever the writer's umask.

WD30's hamsci-hb-ingest reads /srv/hamsci-hb/incoming as user wsprdaemon
through group hamsci-hb.  sftp put carries the spool file's mode across, so a
writer running under umask 077 shipped mode-600 files that ingest could not
read (2026-12-05 03:28Z .. 12-06 22:00Z: every board row went stale).
Both write_tick functions must give the file 0644 before the rename.
"""

import importlib.util
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest

from sigmond import heartbeat

REPO = Path(__file__).resolve().parent.parent
PM_SCRIPT = REPO / "scripts" / "proxmox" / "pm-heartbeat.py"
_spec = importlib.util.spec_from_file_location("pm_heartbeat_mode", PM_SCRIPT)
pm_heartbeat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pm_heartbeat)

ENVELOPE = {"station": "WB6CXC-7", "emitted_at": "2026-12-06T22:00:00Z"}


@pytest.fixture
def strict_umask():
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_station_write_tick_is_0644_under_umask_077(tmp_path, strict_umask):
    path = heartbeat.write_tick(dict(ENVELOPE), spool_dir=tmp_path)
    assert _mode(path) == 0o644


def test_pm_write_tick_is_0644_under_umask_077(tmp_path, strict_umask):
    path = pm_heartbeat.write_tick(dict(ENVELOPE, station="WB6CXC-7-pm"), tmp_path)
    assert _mode(path) == 0o644


def test_ingest_unit_makes_unreadable_drops_group_readable_first():
    """Stations on a pre-fix sigmond keep shipping mode-600 files until they
    update, so the WD30 ingest unit itself grants g+r (as root, '+') before
    the unprivileged ingest runs."""
    unit = (REPO / "server" / "heartbeat" / "units" / "hamsci-hb-ingest.service").read_text()
    pre = [l for l in unit.splitlines() if l.startswith("ExecStartPre=+")]
    assert len(pre) == 1
    line = pre[0]
    assert "/srv/hamsci-hb/incoming" in line
    assert "! -perm -g=r" in line and "chmod g+r" in line
    assert "-maxdepth 1" in line and "-type f" in line
