"""Tests for the wd30 fleetboard — server/heartbeat/{ingest,fleetboard}.py.

The server side exists to answer one question the stations cannot answer
for themselves: *is this station still here?*  Availability is derived
from heartbeat ARRIVAL times against a canonical roster, never from
anything a station said about itself — a host that has stopped cannot
report that it stopped.  The executable form of that rule is
``test_absence_overrides_self_report``; if only one test in this file
survives, it should be that one.

The server directory is NOT a package: it is rsynced flat onto wd30 next
to a verbatim copy of ``lib/sigmond/heartbeat_schema.py`` and imports it
as a sibling (``import heartbeat_schema``, resolved via ``sys.path[0]``).
These tests reproduce that flat layout by putting both directories on
``sys.path`` — importing the server modules through ``sigmond.*`` would
test a layout that does not exist on the server.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SERVER = REPO / "server" / "heartbeat"

if str(SERVER) not in sys.path:
    sys.path.insert(0, str(SERVER))

# On wd30 heartbeat_schema.py IS a file in the server dir (deploy-wd30.sh
# rsyncs it there).  In the repo it still lives in lib/sigmond/, so bind it
# under its flat name rather than putting lib/sigmond/ on sys.path — that
# would make every sigmond module importable as a top-level name for the
# rest of the session, which is neither the server's layout nor ours.
_schema_spec = importlib.util.spec_from_file_location(
    "heartbeat_schema", REPO / "lib" / "sigmond" / "heartbeat_schema.py")
heartbeat_schema = importlib.util.module_from_spec(_schema_spec)
_schema_spec.loader.exec_module(heartbeat_schema)
sys.modules["heartbeat_schema"] = heartbeat_schema

import fleetboard  # noqa: E402  (after the sys.path bootstrap)
import ingest  # noqa: E402
import roster_check  # noqa: E402


SCRIPTS = ("setup-wd30.sh", "deploy-wd30.sh", "authorize-stations.sh")


# ---------------------------------------------------------------------------
# fixtures / builders
# ---------------------------------------------------------------------------

def make_envelope(station="AC0G-B4", rollup="VALID",
                  reason="versions: 4 component versions read",
                  emitted_at="2026-08-20T14:05:06Z", interval_sec=300,
                  blocks=None):
    """A structurally valid envelope, shaped exactly like the producer's."""
    if blocks is None:
        blocks = {
            name: {"verdict": "VALID", "reason": f"{name} ok",
                   "data": {"probe": name}}
            for name in heartbeat_schema.BLOCK_NAMES
        }
    env = {
        "kind": heartbeat_schema.KIND,
        "schema_version": heartbeat_schema.SCHEMA_VERSION,
        "station": station,
        "callsign": "AC0G",
        "grid": "EM38ww",
        "emitted_at": emitted_at,
        "interval_sec": interval_sec,
        "uptime_s": 98765.4,
        "rollup": {"verdict": rollup, "reason": reason},
        "blocks": blocks,
    }
    assert heartbeat_schema.validate(env) == [], "builder must emit valid JSON"
    return env


#: The 3 blocks every PM heartbeat carries — scripts/proxmox/pm-heartbeat.py's
#: assemble() emits these and, when its host has the remote-access switch,
#: a fourth, `rac` (see its BLOCK_NAMES).  The `rac` tests add that one
#: per case with pm_with_rac().  A PM has no view of manifest/timing/gaps/
#: uploads at all.
PM_BLOCK_NAMES = ("versions", "doctor", "resources")


def make_pm_envelope(station="B4-100-PM", rollup="VALID",
                     reason="doctor: 3 checks clean",
                     emitted_at="2026-08-20T14:05:06Z", interval_sec=300):
    """A structurally valid PM envelope: 3 blocks + top-level role='pm',
    shaped exactly like pm-heartbeat.py's assemble() output."""
    blocks = {name: {"verdict": "VALID", "reason": f"{name} ok"}
             for name in PM_BLOCK_NAMES}
    env = {
        "kind": heartbeat_schema.KIND,
        "schema_version": heartbeat_schema.SCHEMA_VERSION,
        "station": station,
        "role": "pm",
        "emitted_at": emitted_at,
        "interval_sec": interval_sec,
        "uptime_s": 12345.6,
        "rollup": {"verdict": rollup, "reason": reason},
        "blocks": blocks,
    }
    assert heartbeat_schema.validate(env) == [], "builder must emit valid JSON"
    return env


def drop(drop_dir, name, obj, mtime=None):
    """Write a file into the drop as the SFTP rename would leave it."""
    path = Path(drop_dir) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    text = obj if isinstance(obj, str) else json.dumps(obj)
    path.write_text(text, encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


@pytest.fixture()
def drop_dir(tmp_path):
    d = tmp_path / "srv" / "incoming"
    d.mkdir(parents=True)
    return d


@pytest.fixture()
def db_path(tmp_path):
    return tmp_path / "var" / "heartbeats.db"


def rows(db, table="heartbeats"):
    conn = ingest.open_db(str(db))
    try:
        cur = conn.execute(f"SELECT * FROM {table} ORDER BY id")
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        conn.close()


def seed(db, station, received_at, envelope=None):
    """Seed one ARRIVAL.  Unless an envelope is given, each seeded tick is a
    distinct emission (emitted_at derived from received_at): since
    sigmond#51 the board stores one row per (station, emitted_at), so two
    seeds reusing the default fixed emitted_at would be a re-delivery of
    the same heartbeat, not two ticks."""
    import datetime as _dt
    conn = ingest.open_db(str(db))
    try:
        env = envelope
        if env is None:
            iso = _dt.datetime.fromtimestamp(float(received_at), tz=_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            env = make_envelope(station=station, emitted_at=iso)
        ingest.record_heartbeat(conn, station, received_at, env)
        conn.commit()
    finally:
        conn.close()


ROSTER = [
    {"name": "AC0G-B4", "profile": "dasi2", "role": "reference",
     "frozen": None, "canary": True},
    {"name": "DASI002", "profile": "dasi2", "role": "station",
     "frozen": "awaiting parts", "canary": False},
]


# ---------------------------------------------------------------------------
# 1. ingest — the drop dir
# ---------------------------------------------------------------------------

def test_valid_drop_is_ingested_and_unlinked(drop_dir, db_path):
    env = make_envelope()
    path = drop(drop_dir, "AC0G-B4_20260820T140506Z.json", env, mtime=1000.0)

    result = ingest.ingest_once(str(drop_dir), str(db_path))

    assert result["ingested"] == 1
    assert result["errors"] == 0
    assert not path.exists(), "an ingested file must not be left in the drop"
    (row,) = rows(db_path)
    assert row["station"] == "AC0G-B4"
    assert row["received_at"] == pytest.approx(1000.0)
    assert row["emitted_at"] == "2026-08-20T14:05:06Z"
    assert row["schema_version"] == 1
    assert row["rollup_verdict"] == "VALID"
    assert json.loads(row["payload"]) == env


def test_received_at_is_file_mtime_never_the_self_reported_emitted_at(
        drop_dir, db_path):
    # The whole availability story rests on this: the server clock at
    # rename time, not a timestamp the station chose.
    env = make_envelope(emitted_at="1999-01-01T00:00:00Z")
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", env, mtime=1787236000.0)

    ingest.ingest_once(str(drop_dir), str(db_path))

    (row,) = rows(db_path)
    assert row["received_at"] == pytest.approx(1787236000.0)
    assert row["emitted_at"] == "1999-01-01T00:00:00Z"


def test_malformed_json_is_quarantined_with_a_reject_row(drop_dir, db_path):
    path = drop(drop_dir, "AC0G-B4_20260820T140506Z.json", "{not json",
                mtime=1234.0)
    quarantine = drop_dir.parent / "quarantine"

    result = ingest.ingest_once(str(drop_dir), str(db_path))

    assert result["quarantined"] == 1
    assert result["ingested"] == 0
    assert not path.exists()
    assert (quarantine / path.name).exists()
    assert rows(db_path) == []
    (reject,) = rows(db_path, "rejects")
    assert reject["station_guess"] == "AC0G-B4"
    assert reject["filename"] == "AC0G-B4_20260820T140506Z.json"
    assert reject["received_at"] == pytest.approx(1234.0)
    assert "json" in reject["reason"].lower()


def test_schema_invalid_envelope_is_quarantined_not_ingested(
        drop_dir, db_path):
    env = make_envelope()
    env["kind"] = "not_a_heartbeat"          # fails validate(), parses fine
    path = drop(drop_dir, "DASI002_20260820T140506Z.json", env)

    result = ingest.ingest_once(str(drop_dir), str(db_path))

    assert result["quarantined"] == 1
    assert rows(db_path) == []
    assert (drop_dir.parent / "quarantine" / path.name).exists()
    (reject,) = rows(db_path, "rejects")
    assert reject["station_guess"] == "DASI002"
    assert "kind" in reject["reason"]


def test_quarantine_dir_is_created_when_absent(drop_dir, db_path):
    quarantine = drop_dir.parent / "quarantine"
    assert not quarantine.exists()
    drop(drop_dir, "x_20260820T140506Z.json", "{{{")

    ingest.ingest_once(str(drop_dir), str(db_path))

    assert quarantine.is_dir()


def test_partial_uploads_and_dotfiles_are_never_touched(drop_dir, db_path):
    env = make_envelope()
    part = drop(drop_dir, "AC0G-B4_20260820T140506Z.json.part", env)
    dot = drop(drop_dir, ".hidden.json", env)
    other = drop(drop_dir, "notes.txt", "hello")

    result = ingest.ingest_once(str(drop_dir), str(db_path))

    assert result["ingested"] == 0
    assert result["quarantined"] == 0
    assert part.exists() and dot.exists() and other.exists()
    assert rows(db_path) == []


@pytest.mark.parametrize("filename,expected", [
    ("AC0G-B4_20260820T140506Z.json", "AC0G-B4"),
    ("dasi-002-x_20260820T140506Z.json", "dasi-002-x"),
    ("noseparator.json", "unknown"),
    ("_20260820T140506Z.json", "unknown"),
    ("", "unknown"),
])
def test_station_guess_from_filename(filename, expected):
    assert ingest.station_guess(filename) == expected


def test_a_file_that_vanishes_mid_scan_is_skipped_silently(
        drop_dir, db_path, monkeypatch):
    # Concurrent sftp: .part-then-rename means we can lose the race but
    # never see a half file.  Losing the race is not an error.
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", make_envelope())
    real = ingest.read_bytes

    def vanish(path):
        raise FileNotFoundError(path)

    monkeypatch.setattr(ingest, "read_bytes", vanish)
    result = ingest.ingest_once(str(drop_dir), str(db_path))
    monkeypatch.setattr(ingest, "read_bytes", real)

    assert result["skipped"] == 1
    assert result["errors"] == 0
    assert result["ingested"] == 0


def test_unexpected_read_error_is_counted_and_exits_nonzero(
        drop_dir, db_path, monkeypatch):
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", make_envelope())

    def boom(path):
        raise PermissionError(path)

    monkeypatch.setattr(ingest, "read_bytes", boom)
    assert ingest.main(["--drop-dir", str(drop_dir), "--db", str(db_path)]) == 1


def test_clean_pass_exits_zero_and_is_idempotent(drop_dir, db_path):
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", make_envelope())

    argv = ["--drop-dir", str(drop_dir), "--db", str(db_path)]
    assert ingest.main(argv) == 0
    assert len(rows(db_path)) == 1
    # Second pass: nothing left to do, still clean, no duplicate row.
    assert ingest.main(argv) == 0
    assert len(rows(db_path)) == 1


def test_empty_drop_dir_and_missing_drop_dir_are_clean(tmp_path, db_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    assert ingest.main(["--drop-dir", str(empty), "--db", str(db_path)]) == 0
    missing = tmp_path / "nope"
    assert ingest.main(["--drop-dir", str(missing), "--db", str(db_path)]) == 0


def test_quarantine_collision_does_not_clobber_the_earlier_evidence(
        drop_dir, db_path):
    quarantine = drop_dir.parent / "quarantine"
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", "{bad one")
    ingest.ingest_once(str(drop_dir), str(db_path))
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", "{bad two")
    ingest.ingest_once(str(drop_dir), str(db_path))

    kept = sorted(p.name for p in quarantine.iterdir())
    assert len(kept) == 2, kept
    assert len(rows(db_path, "rejects")) == 2


def test_the_same_arrival_is_never_stored_twice(drop_dir, db_path):
    """A manual run racing the timer must not inflate the record.

    Both passes see the same file, both insert, and the loser's unlink
    fails harmlessly — leaving the table claiming a station reported
    twice at the same instant. UNIQUE(station, received_at) settles it.
    """
    env = make_envelope()
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", env, mtime=1000.0)
    first = ingest.ingest_once(str(drop_dir), str(db_path))
    # The identical file arrives again (or the same pass runs twice).
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", env, mtime=1000.0)
    second = ingest.ingest_once(str(drop_dir), str(db_path))

    assert first["ingested"] == 1
    assert second["ingested"] == 0
    assert second["duplicates"] == 1
    assert second["errors"] == 0
    assert len(rows(db_path)) == 1
    # The duplicate file is still cleared from the drop — it is stored.
    assert not (drop_dir / "AC0G-B4_20260820T140506Z.json").exists()


def test_a_later_arrival_from_the_same_station_is_not_a_duplicate(
        drop_dir, db_path):
    """A later TICK is a new row; a re-delivery of the SAME tick (same
    station, same emitted_at — sigmond#51) is a duplicate, however many
    times and under whatever filename it arrives."""
    env1 = make_envelope(emitted_at="2026-08-20T14:01:06Z")
    env2 = make_envelope(emitted_at="2026-08-20T14:06:06Z")
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", env1, mtime=1000.0)
    ingest.ingest_once(str(drop_dir), str(db_path))
    drop(drop_dir, "AC0G-B4_20260820T141006Z.json", env2, mtime=1300.0)
    result = ingest.ingest_once(str(drop_dir), str(db_path))
    assert result["ingested"] == 1
    assert result["duplicates"] == 0
    assert len(rows(db_path)) == 2
    # the uploader re-ships tick 1 (lost ack): same emission, new file, new mtime
    drop(drop_dir, "AC0G-B4_20260820T140506Z-again.json", env1, mtime=1400.0)
    result = ingest.ingest_once(str(drop_dir), str(db_path))
    assert result["duplicates"] == 1
    assert len(rows(db_path)) == 2


def test_ingest_writes_into_a_quarantine_it_does_not_own_the_mode_of(
        drop_dir, db_path):
    """setup-wd30.sh creates the quarantine 0750 owned by the OPERATOR —
    the station account has no access to the evidence of its own bad
    uploads. Ingest must move files in without widening that."""
    quarantine = drop_dir.parent / "quarantine"
    quarantine.mkdir(parents=True)
    quarantine.chmod(0o750)
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", "{bad")

    result = ingest.ingest_once(str(drop_dir), str(db_path))

    assert result["quarantined"] == 1
    assert (quarantine / "AC0G-B4_20260820T140506Z.json").exists()
    assert oct(quarantine.stat().st_mode)[-3:] == "750"


def test_index_exists_on_station_and_received_at(db_path):
    conn = ingest.open_db(str(db_path))
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")]
    finally:
        conn.close()
    assert any("station" in n for n in names), names


# ---------------------------------------------------------------------------
# 2. derive_status — absence detection
# ---------------------------------------------------------------------------

NOW = 1_787_236_000.0


def test_fresh_arrivals_are_available_and_show_the_envelope_rollup(db_path):
    seed(db_path, "AC0G-B4", NOW - 60,
         make_envelope(rollup="INCONCLUSIVE", reason="uploads: backlog 3"))
    seed(db_path, "DASI002", NOW - 30)

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    by_name = {s["station"]: s for s in statuses}
    b4 = by_name["AC0G-B4"]
    assert b4["availability"]["verdict"] == "VALID"
    # The envelope's own rollup is what the top verdict shows while the
    # station is demonstrably present.
    assert b4["top"]["verdict"] == "INCONCLUSIVE"
    assert b4["top"]["reason"] == "uploads: backlog 3"
    assert b4["last_received_at"] == pytest.approx(NOW - 60)
    assert b4["silent_for_s"] == pytest.approx(60)
    assert b4["canary"] is True
    assert by_name["DASI002"]["frozen"] == "awaiting parts"


def test_absence_overrides_self_report(db_path):
    """THE test: a station that stopped reporting goes red regardless of
    what its last heartbeat claimed about itself."""
    # Last word from this station was a clean bill of health...
    seed(db_path, "AC0G-B4", NOW - 3600,
         make_envelope(rollup="VALID", reason="everything is fine"))
    seed(db_path, "DASI002", NOW - 30)

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert b4["availability"]["verdict"] == "INVALID"
    assert b4["availability"]["reason"] == "silent 60m"
    # ...and it must NOT be what the board shows.
    assert b4["top"]["verdict"] == "INVALID"
    assert b4["top"]["reason"] == "silent 60m"
    assert "fine" not in b4["top"]["reason"]
    # The healthy station beside it is unaffected.
    assert {s["station"]: s for s in statuses}["DASI002"]["top"][
        "verdict"] == "VALID"


def test_never_heard_roster_station_is_indeterminate(db_path):
    seed(db_path, "AC0G-B4", NOW - 30)

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    d2 = {s["station"]: s for s in statuses}["DASI002"]
    assert d2["availability"]["verdict"] == "INDETERMINATE"
    assert d2["availability"]["reason"] == "never heard"
    assert d2["top"]["verdict"] == "INDETERMINATE"
    assert d2["last_received_at"] is None
    assert d2["silent_for_s"] is None
    # Every block reads "could not measure" — never a blank that could be
    # mistaken for health.
    assert set(d2["blocks"]) == set(heartbeat_schema.ALL_BLOCK_NAMES)
    assert all(b["verdict"] == "INDETERMINATE" for b in d2["blocks"].values())


def test_interval_from_the_envelope_beats_the_default(db_path):
    # 200 s of silence: fine at the 300 s default (3x = 900 s), late at
    # the envelope's declared 60 s cadence (3x = 180 s).
    seed(db_path, "AC0G-B4", NOW - 200, make_envelope(interval_sec=60))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert b4["availability"]["verdict"] == "INVALID"


def test_default_interval_used_when_the_envelope_has_none(db_path):
    env = make_envelope()
    env.pop("interval_sec")
    seed(db_path, "AC0G-B4", NOW - 200, env)

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert b4["availability"]["verdict"] == "VALID"


def test_declared_interval_cannot_stretch_the_silent_window(db_path):
    # A station declaring interval_sec=86400 (one day) must NOT get a
    # 3-day silent window: interval_sec is clamped to MAX_INTERVAL_SEC
    # (3600s), so 3x3600s = 10800s of silence is already INVALID —
    # despite the declared interval implying 3x86400s would be fine.
    assert fleetboard.MAX_INTERVAL_SEC == 3600
    silent_for = 3 * fleetboard.MAX_INTERVAL_SEC + 1
    seed(db_path, "AC0G-B4", NOW - silent_for,
        make_envelope(interval_sec=86400))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert b4["availability"]["verdict"] == "INVALID"


def test_only_the_latest_arrival_decides(db_path):
    seed(db_path, "AC0G-B4", NOW - 9000, make_envelope(emitted_at="2026-08-20T14:01:06Z", rollup="INVALID",
                                                       reason="old news"))
    seed(db_path, "AC0G-B4", NOW - 10, make_envelope(emitted_at="2026-08-20T14:02:06Z", rollup="VALID",
                                                     reason="fresh news"))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert b4["top"]["reason"] == "fresh news"


def test_blocks_without_a_data_key_do_not_break_the_board(db_path):
    blocks = {n: {"verdict": "VALID", "reason": f"{n} ok"}
              for n in heartbeat_schema.BLOCK_NAMES}
    blocks["timing"] = {"verdict": "INDETERMINATE",
                        "reason": "authority.json stale (94s old)"}
    seed(db_path, "AC0G-B4", NOW - 10, make_envelope(blocks=blocks))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert b4["blocks"]["timing"] == {
        "verdict": "INDETERMINATE", "reason": "authority.json stale (94s old)"}


def test_unreadable_payload_is_indeterminate_not_healthy(db_path):
    conn = ingest.open_db(str(db_path))
    try:
        conn.execute(
            "INSERT INTO heartbeats(station, received_at, emitted_at,"
            " schema_version, rollup_verdict, payload) VALUES (?,?,?,?,?,?)",
            ("AC0G-B4", NOW - 10, "2026-08-20T14:05:06Z", 1, "VALID",
             "{ truncated"))
        conn.commit()
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert b4["availability"]["verdict"] == "VALID"      # it did arrive
    assert b4["top"]["verdict"] == "INDETERMINATE"       # but says nothing


def test_status_rows_follow_roster_order(db_path):
    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()
    assert [s["station"] for s in statuses] == [r["name"] for r in ROSTER]


# ---------------------------------------------------------------------------
# 2b. PM-heartbeat awareness — role tag, n/a vs unknown blocks
# ---------------------------------------------------------------------------

def test_blocks_a_pm_does_not_claim_render_na_not_indeterminate(db_path):
    seed(db_path, "AC0G-B4", NOW - 10, make_pm_envelope(station="AC0G-B4"))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    for name in heartbeat_schema.BLOCK_NAMES:
        block = b4["blocks"][name]
        if name in PM_BLOCK_NAMES:
            assert block["verdict"] == "VALID"
        else:
            # Deliberately not claimed by a PM — n/a, never "unknown".
            assert block["verdict"] == fleetboard.NOT_CLAIMED
            assert block["verdict"] != "INDETERMINATE"

    html = fleetboard.render_html(
        [b4], [], {"count": 0, "window_s": 86400, "recent": []}, NOW)
    assert 'class="verdict v-NA"' in html
    # Nothing on this fully-alive PM row should read as "measured
    # nothing" (the CSS block always DEFINES v-INDETERMINATE; no *cell*
    # may use it here).
    assert 'class="verdict v-INDETERMINATE"' not in html


def test_never_heard_station_still_shows_unknown_not_na(db_path):
    # Regression: the never-heard path must still be the full-INDETERMINATE
    # block set (test_never_heard_roster_station_is_indeterminate pins this
    # too) — n/a is only for a block missing from an envelope that arrived.
    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()
    d2 = {s["station"]: s for s in statuses}["DASI002"]
    assert all(b["verdict"] == "INDETERMINATE" for b in d2["blocks"].values())
    assert all(b["verdict"] != fleetboard.NOT_CLAIMED
              for b in d2["blocks"].values())


def test_full_blocks_station_row_is_unchanged(db_path):
    """Regression pin: none of an ordinary station's seven blocks may pick
    up the n/a class — n/a is only for a genuinely absent block.  `rac`
    is such a block on a station row: only a Proxmox host can claim it."""
    seed(db_path, "AC0G-B4", NOW - 10, make_envelope())

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    b4 = {s["station"]: s for s in statuses}["AC0G-B4"]
    assert set(b4["blocks"]) == set(heartbeat_schema.ALL_BLOCK_NAMES)
    assert all(b4["blocks"][n]["verdict"] != fleetboard.NOT_CLAIMED
              for n in heartbeat_schema.BLOCK_NAMES)
    assert b4["blocks"]["rac"]["verdict"] == fleetboard.NOT_CLAIMED
    assert b4["remote_access_off"] is False
    assert b4["envelope_role"] is None


def test_envelope_role_pm_is_recorded_station_role_is_none(db_path):
    seed(db_path, "AC0G-B4", NOW - 10, make_pm_envelope(station="AC0G-B4"))
    seed(db_path, "DASI002", NOW - 10, make_envelope(station="DASI002"))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()

    by_name = {s["station"]: s for s in statuses}
    assert by_name["AC0G-B4"]["envelope_role"] == "pm"
    assert by_name["DASI002"]["envelope_role"] is None


def test_role_pm_renders_a_tag_in_the_station_cell():
    status = crafted_statuses()[0]
    status["envelope_role"] = "pm"
    status["canary"] = False
    html = fleetboard.render_html(
        [status], [], {"count": 0, "window_s": 86400, "recent": []}, 1.0)
    assert '<span class="tag">pm</span>' in html


def test_absent_role_renders_no_tag():
    status = crafted_statuses()[0]
    status["envelope_role"] = None
    status["canary"] = False
    status["frozen"] = None
    html = fleetboard.render_html(
        [status], [], {"count": 0, "window_s": 86400, "recent": []}, 1.0)
    assert '<span class="tag">' not in html


def test_render_html_shows_reports_as_when_it_differs_from_station():
    status = crafted_statuses()[0]
    status["station"] = "b4"
    status["reports_as"] = "AC0G/B4"
    html = fleetboard.render_html(
        [status], [], {"count": 0, "window_s": 86400, "recent": []}, 1.0)
    assert "reports as: AC0G/B4" in html


def test_render_html_omits_reports_as_when_equal_or_absent():
    status = crafted_statuses()[0]
    status["station"] = "b4"
    status["reports_as"] = "b4"
    html_equal = fleetboard.render_html(
        [status], [], {"count": 0, "window_s": 86400, "recent": []}, 1.0)
    assert "reports as:" not in html_equal

    status["reports_as"] = None
    html_absent = fleetboard.render_html(
        [status], [], {"count": 0, "window_s": 86400, "recent": []}, 1.0)
    assert "reports as:" not in html_absent


def test_silent_pm_row_flips_invalid_same_as_a_station(db_path):
    """Absence detection gets NO PM-specific carve-out: a silent PM row
    is INVALID exactly like a silent station row (see
    test_absence_overrides_self_report for the station case)."""
    pm_roster = [
        {"name": "B4-100-PM", "profile": "dasi2-pm", "role": None,
         "frozen": None, "canary": False},
    ]
    seed(db_path, "B4-100-PM", NOW - 3600,
         make_pm_envelope(station="B4-100-PM", rollup="VALID",
                          reason="everything is fine"))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, pm_roster, NOW)
    finally:
        conn.close()

    pm = statuses[0]
    assert pm["availability"]["verdict"] == "INVALID"
    assert pm["top"]["verdict"] == "INVALID"
    assert "silent" in pm["availability"]["reason"]
    assert "fine" not in pm["top"]["reason"]


# ---------------------------------------------------------------------------
# 2c. remote access — "off by the operator" is a decision, never a fault
#     (sigmond tasks/plan-remote-access.md section 4)
# ---------------------------------------------------------------------------

RAC_OFF = {"verdict": "VALID", "reason": "off by the operator since 2026-10-09T18:22:05Z",
           "data": {"wish": "off", "tunnel": "stopped", "channels_up": 0,
                    "channels_declared": 6, "since": "2026-10-09T18:22:05Z", "by": "vm"}}
RAC_NEVER = {"verdict": "VALID", "reason": "off: this station never registered for remote access",
             "data": {"wish": "off", "wish_source": "units", "registered": False,
                      "tunnel": "stopped", "channels_up": 0, "channels_declared": 6,
                      "since": None, "by": None}}
RAC_ON = {"verdict": "VALID", "reason": "on: 6 of 6 channels",
          "data": {"wish": "on", "tunnel": "running", "channels_up": 6, "channels_declared": 6}}
RAC_DOWN = {"verdict": "INVALID", "reason": "wanted on, not up: the tunnel service does not run",
            "data": {"wish": "on", "tunnel": "stopped", "channels_up": 0, "channels_declared": 6}}


def pm_with_rac(rac, station="AC0G-B4", rollup="VALID", reason="versions: host versions read"):
    env = make_pm_envelope(station=station, rollup=rollup, reason=reason)
    env["blocks"]["rac"] = rac
    assert heartbeat_schema.validate(env) == []
    return env


def pm_with_rac_unchecked(rac):
    """The same envelope with no validate() call: for a schema that predates `rac`."""
    env = make_pm_envelope(station="AC0G-B4-PM")
    env["blocks"]["rac"] = rac
    return env


def _row(db_path, envelope, age=10):
    seed(db_path, "AC0G-B4", NOW - age, envelope)
    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
    finally:
        conn.close()
    row = {s["station"]: s for s in statuses}["AC0G-B4"]
    html = fleetboard.render_html([row], [], {"count": 0, "window_s": 86400, "recent": []}, NOW)
    return row, html


def test_remote_access_off_by_the_operator_shows_as_a_decision(db_path):
    row, html = _row(db_path, pm_with_rac(RAC_OFF))
    assert row["top"]["verdict"] == "VALID"              # nothing to chase
    assert row["blocks"]["rac"]["label"] == fleetboard.OPERATOR_OFF
    assert row["remote_access_off"] is True
    assert ('<td class="verdict v-OFF" title="off by the operator since '
            '2026-10-09T18:22:05Z">off</td>') in html
    assert "remote access off by the operator" in html   # the row's tag: no hover needed
    assert "at its last heartbeat" not in html           # a live row states a present decision
    assert html.count('class="verdict v-INVALID"') == 0


def test_the_off_cell_escapes_the_reason_it_took_off_the_wire(db_path):
    hostile = 'off by the operator <script>alert(1)</script> "x"'
    row, html = _row(db_path, pm_with_rac(dict(RAC_OFF, reason=hostile)))
    assert row["blocks"]["rac"]["label"] == fleetboard.OPERATOR_OFF
    assert ('<td class="verdict v-OFF" title="off by the operator '
            '&lt;script&gt;alert(1)&lt;/script&gt; &quot;x&quot;">off</td>') in html
    assert "<script" not in html


def test_a_tunnel_that_runs_reads_ok_and_carries_no_off_label(db_path):
    row, html = _row(db_path, pm_with_rac(RAC_ON))
    assert "label" not in row["blocks"]["rac"]
    assert row["remote_access_off"] is False
    assert '<td class="verdict v-VALID" title="on: 6 of 6 channels">ok</td>' in html
    assert "remote access off" not in html
    assert 'class="verdict v-OFF"' not in html           # the CSS defines it; no cell uses it


def test_wanted_on_and_not_up_stays_a_fault(db_path):
    env = pm_with_rac(RAC_DOWN, rollup="INVALID",
                      reason="rac: wanted on, not up: the tunnel service does not run")
    row, html = _row(db_path, env)
    assert row["top"]["verdict"] == "INVALID"
    assert row["remote_access_off"] is False
    assert ('<td class="verdict v-INVALID" title="wanted on, not up: the tunnel '
            'service does not run">FAIL</td>') in html


@pytest.mark.parametrize("rac", [
    dict(RAC_OFF, verdict="INVALID"),                    # a fault never wears the label
    dict(RAC_OFF, verdict="INCONCLUSIVE"),               # "off, yet the tunnel service runs"
    dict(RAC_OFF, verdict="INDETERMINATE"),              # a stale state file: nobody can tell
    {"verdict": "VALID", "reason": "x"},                 # no data at all
    {"verdict": "VALID", "reason": "x", "data": "off"},
    {"verdict": "VALID", "reason": "x", "data": {"wish": ["off"]}},
    {"verdict": "VALID", "reason": "x", "data": {"wish": "OFF"}},
], ids=["invalid", "inconclusive", "indeterminate", "no-data", "data-not-a-dict",
         "wish-not-a-string", "wish-misspelt"])
def test_only_a_valid_block_whose_wish_reads_off_wears_the_label(db_path, rac):
    row, html = _row(db_path, pm_with_rac(rac))
    assert "label" not in row["blocks"]["rac"]
    assert row["remote_access_off"] is False
    assert 'class="verdict v-OFF"' not in html
    assert "remote access" not in html


def test_a_silent_host_stays_invalid_whatever_its_last_rac_block_said(db_path):
    row, html = _row(db_path, pm_with_rac(RAC_OFF), age=3 * 3600)
    assert row["availability"]["verdict"] == "INVALID"
    assert row["top"]["verdict"] == "INVALID" and "silent" in row["top"]["reason"]
    # The cell keeps the last-known state, but the tag may not state it in the
    # present tense on a row the board has just declared silent: absence beats
    # self-report, and "off by the operator" would read as the reason for it.
    assert row["blocks"]["rac"]["label"] == fleetboard.OPERATOR_OFF
    assert "remote access was off by the operator at its last heartbeat" in html
    assert "remote access off by the operator" not in html


def test_a_never_registered_station_has_a_tag_that_does_not_say_operator(db_path):
    row, html = _row(db_path, pm_with_rac(RAC_NEVER))
    assert row["top"]["verdict"] == "VALID"
    assert row["blocks"]["rac"]["label"] == fleetboard.OPERATOR_OFF   # same label, same cell
    assert row["remote_access_off"] is True
    assert ('<td class="verdict v-OFF" title="off: this station never registered '
            'for remote access">off</td>') in html
    assert "remote access off: never registered" in html
    assert "by the operator" not in html
    assert "at its last heartbeat" not in html


def test_a_silent_never_registered_station_speaks_in_the_past_tense(db_path):
    row, html = _row(db_path, pm_with_rac(RAC_NEVER), age=3 * 3600)
    assert row["availability"]["verdict"] == "INVALID"
    assert row["blocks"]["rac"]["label"] == fleetboard.OPERATOR_OFF
    assert "remote access was off (never registered) at its last heartbeat" in html
    assert "remote access off" not in html
    assert "by the operator" not in html


@pytest.mark.parametrize("wish_source, registered", [
    ("<b>HOSTILE</b>", False),                # markup where a source word belongs
    (["units", "HOSTILE"], False),            # a list
    ({"x": "HOSTILE"}, False),                # a mapping
    (None, False),
    (5, False),
    ("UNITS", False),                         # the word, misspelt
    ("units", None),                          # registered not stated
    ("units", 0),                             # falsy, but not False
    ("units", "HOSTILE"),                     # a string
    ("units", [False]),
    ("units", True),                          # it did register
    ("state", False),                         # registered or not, the source says an operator chose
], ids=["markup", "list", "mapping", "none", "int", "misspelt", "registered-none",
        "registered-zero", "registered-string", "registered-list", "registered-true",
        "source-state"])
def test_any_other_wish_source_or_registered_reads_as_the_operators_off(db_path, wish_source, registered):
    rac = dict(RAC_NEVER, reason="off by the operator since 2026-10-09T18:22:05Z",
               data=dict(RAC_NEVER["data"], wish_source=wish_source, registered=registered))
    row, html = _row(db_path, pm_with_rac(rac))
    assert row["blocks"]["rac"]["label"] == fleetboard.OPERATOR_OFF
    assert "remote access off by the operator" in html
    assert "never registered" not in html
    assert "HOSTILE" not in html                         # nothing out of `data` reaches the page
    assert "<b>" not in html


def test_a_silent_row_with_a_hostile_wish_source_reads_as_the_operators_off(db_path):
    rac = dict(RAC_OFF, data=dict(RAC_OFF["data"], wish_source="<b>HOSTILE</b>", registered=False))
    row, html = _row(db_path, pm_with_rac(rac), age=3 * 3600)
    assert "remote access was off by the operator at its last heartbeat" in html
    assert "HOSTILE" not in html


@pytest.mark.parametrize("role", [None, "station", "PM"], ids=["absent", "station", "wrong-case"])
def test_only_a_host_may_wear_the_label(db_path, role):
    """A station's own heartbeat never carries `rac`, and validate() does not
    forbid it: a station that sends one is not a host and is read as any block."""
    blocks = {name: {"verdict": "VALID", "reason": f"{name} ok"}
              for name in heartbeat_schema.BLOCK_NAMES}
    blocks["rac"] = RAC_OFF
    env = make_envelope(blocks=blocks)
    if role is not None:
        env["role"] = role
    assert heartbeat_schema.validate(env) == []
    row, html = _row(db_path, env)
    assert "label" not in row["blocks"]["rac"]
    assert row["remote_access_off"] is False
    assert row["blocks"]["rac"]["verdict"] == "VALID"
    assert '<td class="verdict v-VALID" title="off by the operator since 2026-10-09T18:22:05Z">ok</td>' in html
    assert 'class="verdict v-OFF"' not in html
    assert "remote access" not in html
    assert "<th>rac</th>" in html                        # the page still renders, columns aligned


def test_a_schema_copy_without_rac_does_not_take_the_page_down(db_path, monkeypatch):
    """The board reads the `rac` block through .get: whatever a future schema
    edit does to ALL_BLOCK_NAMES, the page still renders."""
    monkeypatch.setattr(heartbeat_schema, "ALL_BLOCK_NAMES", heartbeat_schema.BLOCK_NAMES)
    row, html = _row(db_path, pm_with_rac_unchecked(RAC_OFF))
    assert "rac" not in row["blocks"]
    assert row["remote_access_off"] is False
    assert "<th>rac</th>" not in html
    assert "remote access" not in html


def test_ingest_takes_a_host_envelope_that_carries_rac(drop_dir, db_path, monkeypatch):
    drop(drop_dir, "AC0G-B4-PM_20261009T190002Z.json", pm_with_rac(RAC_OFF, station="AC0G-B4-PM"))
    result = ingest.ingest_once(str(drop_dir), str(db_path))
    assert (result["ingested"], result["quarantined"]) == (1, 0)
    # Control: a server whose schema copy predates `rac` quarantines the very
    # same file, and a quarantined host looks silent.  So the server learns
    # the block before any host sends it (the release order says the same).
    monkeypatch.setattr(heartbeat_schema, "ALL_BLOCK_NAMES", heartbeat_schema.BLOCK_NAMES)
    drop(drop_dir, "AC0G-B4-PM_20261009T190502Z.json",
         dict(pm_with_rac_unchecked(RAC_OFF), emitted_at="2026-10-09T19:05:02Z"))
    result = ingest.ingest_once(str(drop_dir), str(db_path))
    assert (result["ingested"], result["quarantined"]) == (0, 1)


def test_the_board_draws_one_column_for_every_block_the_wire_knows():
    html = fleetboard.render_html(
        [], [], {"count": 0, "window_s": 86400, "recent": []}, 1.0)
    for name in heartbeat_schema.ALL_BLOCK_NAMES:
        assert f"<th>{name}</th>" in html
    assert html.index("<th>resources</th>") < html.index("<th>rac</th>")


def test_colspan_is_computed_not_hardcoded():
    html = fleetboard.render_html(
        [], [], {"count": 0, "window_s": 86400, "recent": []}, 1.0)
    match = re.search(r'colspan="(\d+)"', html)
    assert match, "the empty-roster row must declare a colspan"
    assert int(match.group(1)) == 6 + len(heartbeat_schema.ALL_BLOCK_NAMES)


# ---------------------------------------------------------------------------
# 3. unexpected stations + rejects
# ---------------------------------------------------------------------------

def test_unexpected_station_is_segregated_never_merged(db_path):
    seed(db_path, "AC0G-B4", NOW - 30)
    seed(db_path, "MYSTERY-1", NOW - 40)
    seed(db_path, "MYSTERY-1", NOW - 20)

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, ROSTER, NOW)
        unexpected = fleetboard.unexpected_stations(conn, ROSTER, NOW)
    finally:
        conn.close()

    assert "MYSTERY-1" not in [s["station"] for s in statuses]
    assert unexpected == [{"station": "MYSTERY-1", "count": 2,
                           "last_seen": pytest.approx(NOW - 20)}]


def test_unexpected_stations_matches_by_heartbeat_station_too(db_path):
    """A station reporting under its declared heartbeat_station must not
    be misfiled as a stranger just because that string is not the
    roster's `name`."""
    roster = [{"name": "b4", "profile": "dasi2",
              "heartbeat_station": "AC0G/B4"}]
    seed(db_path, "AC0G/B4", NOW - 30)

    conn = ingest.open_db(str(db_path))
    try:
        unexpected = fleetboard.unexpected_stations(conn, roster, NOW)
    finally:
        conn.close()

    assert unexpected == []


def test_unexpected_stations_flags_arrival_under_the_bare_name_when_a_mapping_is_declared(
        db_path):
    """A mapping that disagrees with what the station actually sends must
    go red, never vanish. The entry declares heartbeat_station="AC0G/B4",
    so ONLY that string is the effective known name — a heartbeat arriving
    under the bare roster name "b4" is exactly as unaccounted-for as one
    from a name nobody declared at all, and the roster row must still
    read never-heard (the lookup is keyed by the declared mapping, which
    never arrived)."""
    roster = [{"name": "b4", "profile": "dasi2",
              "heartbeat_station": "AC0G/B4"}]
    seed(db_path, "b4", NOW - 30)

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, roster, NOW)
        unexpected = fleetboard.unexpected_stations(conn, roster, NOW)
    finally:
        conn.close()

    assert "b4" in [u["station"] for u in unexpected]
    [status] = statuses
    assert status["availability"]["reason"] == "never heard"


def test_unexpected_stations_undeclared_entry_matches_its_own_name(db_path):
    """An entry with no heartbeat_station at all: its effective mapping
    is its own name, so an arrival under that name is expected, not a
    stranger."""
    roster = [{"name": "dasi002", "profile": "dasi2"}]
    seed(db_path, "dasi002", NOW - 30)

    conn = ingest.open_db(str(db_path))
    try:
        unexpected = fleetboard.unexpected_stations(conn, roster, NOW)
    finally:
        conn.close()

    assert unexpected == []


def test_unexpected_window_excludes_stale_strangers(db_path):
    seed(db_path, "MYSTERY-1", NOW - 90000)

    conn = ingest.open_db(str(db_path))
    try:
        assert fleetboard.unexpected_stations(conn, ROSTER, NOW) == []
        assert len(fleetboard.unexpected_stations(
            conn, ROSTER, NOW, window_s=200000)) == 1
    finally:
        conn.close()


def test_rejects_summary_counts_the_window(db_path, drop_dir):
    drop(drop_dir, "AC0G-B4_20260820T140506Z.json", "{bad", mtime=NOW - 100)
    drop(drop_dir, "GHOST_20260820T140506Z.json", "{bad", mtime=NOW - 200000)
    ingest.ingest_once(str(drop_dir), str(db_path))

    conn = ingest.open_db(str(db_path))
    try:
        summary = fleetboard.rejects_summary(conn, NOW)
    finally:
        conn.close()

    assert summary["count"] == 1
    assert summary["window_s"] == 86400
    assert summary["recent"][0]["station_guess"] == "AC0G-B4"


# ---------------------------------------------------------------------------
# 3b. heartbeat_station translation (sigmond#95) — the inventory maps a
# station's heartbeat name to its fleet name, and the board translates.
# ---------------------------------------------------------------------------

def test_heartbeat_station_lookup_translates_the_reporter_id(db_path):
    """The roster knows the host as 'b4'; its envelopes carry the
    reporter id 'AC0G/B4'.  The board must look the db up by the
    declared heartbeat_station, still label the row with the roster
    name, and never fall into unexpected_stations for the reporter id
    it was told to expect."""
    roster = [{"name": "b4", "profile": "dasi2", "role": "field",
              "frozen": None, "canary": False,
              "heartbeat_station": "AC0G/B4"}]
    seed(db_path, "AC0G/B4", NOW - 30, make_envelope(station="AC0G/B4"))

    conn = ingest.open_db(str(db_path))
    try:
        statuses = fleetboard.derive_status(conn, roster, NOW)
        unexpected = fleetboard.unexpected_stations(conn, roster, NOW)
    finally:
        conn.close()

    [status] = statuses
    assert status["station"] == "b4"
    assert status["availability"]["verdict"] == "VALID"
    assert status["reports_as"] == "AC0G/B4"
    assert unexpected == []


def test_old_style_roster_entry_without_heartbeat_station_still_matches_by_name(
        db_path):
    """A roster.json rsynced to the server before this feature has no
    heartbeat_station key at all — it must keep matching by name."""
    roster = [{"name": "AC0G-B4", "profile": "dasi2", "role": "reference",
              "frozen": None, "canary": True}]
    seed(db_path, "AC0G-B4", NOW - 30)

    conn = ingest.open_db(str(db_path))
    try:
        [status] = fleetboard.derive_status(conn, roster, NOW)
    finally:
        conn.close()

    assert status["availability"]["verdict"] == "VALID"
    assert status.get("reports_as") is None


# ---------------------------------------------------------------------------
# 4. renderer
# ---------------------------------------------------------------------------

def crafted_statuses():
    """One station per verdict state, so every CSS class must appear."""
    out = []
    for i, (verdict, reason) in enumerate([
            ("VALID", "all good"),
            ("INVALID", "silent 60m"),
            ("INCONCLUSIVE", "uploads: backlog 3"),
            ("INDETERMINATE", "never heard")]):
        out.append({
            "station": f"STN-{i}",
            "profile": "dasi2",
            "role": "station",
            "availability": {"verdict": verdict, "reason": reason},
            "top": {"verdict": verdict, "reason": reason},
            "last_received_at": None if verdict == "INDETERMINATE" else 1.0,
            "silent_for_s": None if verdict == "INDETERMINATE" else 42.0,
            "emitted_at": "2026-08-20T14:05:06Z",
            "blocks": {n: {"verdict": verdict, "reason": f"{n}: {reason}"}
                       for n in heartbeat_schema.BLOCK_NAMES},
            "frozen": None,
            "canary": i == 0,
            "envelope_role": None,
        })
    # A PM row: 3 claimed blocks + 4 not-claimed, so v-NA / "n/a" also
    # appears in any render built from this fixture.
    pm_blocks = {n: {"verdict": "VALID", "reason": f"{n} ok"}
                for n in heartbeat_schema.BLOCK_NAMES}
    for n in heartbeat_schema.BLOCK_NAMES:
        if n not in PM_BLOCK_NAMES:
            pm_blocks[n] = {"verdict": fleetboard.NOT_CLAIMED,
                            "reason": "not claimed by this producer"}
    out.append({
        "station": "B4-100-PM",
        "profile": "dasi2-pm",
        "role": None,
        "availability": {"verdict": "VALID", "reason": "heard 10s ago"},
        "top": {"verdict": "VALID", "reason": "doctor: 3 checks clean"},
        "last_received_at": 1.0,
        "silent_for_s": 10.0,
        "emitted_at": "2026-08-20T14:05:06Z",
        "blocks": pm_blocks,
        "frozen": None,
        "canary": False,
        "envelope_role": "pm",
    })
    return out


def test_render_html_shows_every_verdict_class_and_needs_no_js():
    html = fleetboard.render_html(
        crafted_statuses(),
        [{"station": "MYSTERY-1", "count": 3, "last_seen": 1.0}],
        {"count": 2, "window_s": 86400, "recent": []},
        1_787_236_000.0)

    for verdict in heartbeat_schema.VERDICTS:
        assert f"v-{verdict}" in html, verdict
    assert "<script" not in html.lower()
    assert 'http-equiv="refresh"' in html
    assert 'content="60"' in html
    for name in heartbeat_schema.BLOCK_NAMES:
        assert name in html
    assert "MYSTERY-1" in html
    assert "unexpected" in html.lower()
    assert "2" in html                              # the rejects count
    assert "2026-08-20" in html                     # generated-at footer


def test_render_html_escapes_station_names():
    statuses = crafted_statuses()
    statuses[0]["station"] = "<script>alert(1)</script>"
    html = fleetboard.render_html(statuses, [], {"count": 0,
                                                 "window_s": 86400,
                                                 "recent": []}, 1.0)
    assert "<script" not in html.lower()
    assert "&lt;script&gt;" in html


def test_block_cells_are_not_colour_only():
    # Colour alone excludes anyone reading this on a bad screen or with a
    # colour-vision deficiency, and a red/grey confusion here is the
    # difference between "measured bad" and "not measured at all".
    html = fleetboard.render_html(
        crafted_statuses(), [], {"count": 0, "window_s": 86400, "recent": []},
        1_787_236_000.0)
    for label in fleetboard.VERDICT_LABEL.values():
        assert label in html, label


def test_render_html_survives_an_empty_fleet():
    html = fleetboard.render_html([], [], {"count": 0, "window_s": 86400,
                                           "recent": []}, 1.0)
    assert "<html" in html.lower()


# ---------------------------------------------------------------------------
# 5. CLI / page assembly
# ---------------------------------------------------------------------------

def write_roster(tmp_path, roster=None):
    path = tmp_path / "roster.json"
    path.write_text(json.dumps(ROSTER if roster is None else roster))
    return path


def test_once_writes_the_page_and_exits(tmp_path, db_path):
    seed(db_path, "AC0G-B4", time.time() - 10)
    out = tmp_path / "board.html"

    rc = fleetboard.main(["--once", str(out), "--db", str(db_path),
                          "--roster", str(write_roster(tmp_path))])

    assert rc == 0
    html = out.read_text()
    assert "AC0G-B4" in html and "DASI002" in html


def test_serving_without_an_explicit_bind_address_is_refused(tmp_path,
                                                             db_path):
    # No default of 0.0.0.0: the operator names the LAN/WireGuard address.
    with pytest.raises(SystemExit) as exc:
        fleetboard.main(["--db", str(db_path),
                         "--roster", str(write_roster(tmp_path))])
    assert exc.value.code != 0


def test_load_roster_rejects_a_non_roster_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text('{"name": "AC0G-B4"}')
    with pytest.raises(ValueError):
        fleetboard.load_roster(str(bad))


def test_load_roster_rejects_an_empty_roster(tmp_path):
    empty = tmp_path / "empty.json"
    empty.write_text("[]")
    with pytest.raises(ValueError):
        fleetboard.load_roster(str(empty))


# ---------------------------------------------------------------------------
# 6. roster_check helper + shell scripts
# ---------------------------------------------------------------------------

def test_roster_check_refuses_an_empty_roster(tmp_path, capsys):
    path = tmp_path / "roster.json"
    path.write_text("[]")
    assert roster_check.main(["--check", str(path)]) == 1


def test_roster_check_refuses_a_non_list(tmp_path):
    path = tmp_path / "roster.json"
    path.write_text('{"name": "x"}')
    assert roster_check.main(["--check", str(path)]) == 1


def test_roster_check_refuses_unparseable_json(tmp_path):
    path = tmp_path / "roster.json"
    path.write_text("{{{")
    assert roster_check.main(["--check", str(path)]) == 1


def test_roster_check_prints_names(tmp_path, capsys):
    path = write_roster(tmp_path)
    assert roster_check.main(["--names", str(path)]) == 0
    assert capsys.readouterr().out.split() == ["AC0G-B4", "DASI002"]


def test_roster_check_refuses_a_nameless_entry(tmp_path):
    path = write_roster(tmp_path, [{"profile": "dasi2"}])
    assert roster_check.main(["--check", str(path)]) == 1


def test_roster_check_refuses_duplicate_heartbeat_station(tmp_path, capsys):
    """Two roster rows claiming the same heartbeat_station would both
    show the same station's heartbeats — a fleet.toml authoring bug
    that belongs caught here, not discovered as a mysteriously doubled
    row on the board."""
    path = write_roster(tmp_path, [
        {"name": "b4", "heartbeat_station": "AC0G/B4"},
        {"name": "b4-2", "heartbeat_station": "AC0G/B4"},
    ])
    assert roster_check.main(["--check", str(path)]) == 1
    assert "AC0G/B4" in capsys.readouterr().err


def test_roster_check_allows_entries_with_no_heartbeat_station(tmp_path):
    """Old-style entries, or a station with no declared mapping — undeclared
    never collides with anything, since each defaults to its own name."""
    path = write_roster(tmp_path, [
        {"name": "AC0G-B4"},
        {"name": "DASI002"},
    ])
    assert roster_check.main(["--check", str(path)]) == 0


# ---------------------------------------------------------------------------
# 6b. roster_check.merge_rosters — the dasi2 + dasi2-pm union
# ---------------------------------------------------------------------------

def test_merge_rosters_unions_both_halves_dasi2_first():
    dasi2 = [{"name": "AC0G-B4", "profile": "dasi2"},
            {"name": "DASI002", "profile": "dasi2"}]
    pm = [{"name": "B4-100-PM", "profile": "dasi2-pm"}]

    merged = roster_check.merge_rosters(dasi2, pm)

    assert [e["name"] for e in merged] == ["AC0G-B4", "DASI002", "B4-100-PM"]


def test_merge_rosters_allows_an_empty_pm_half():
    dasi2 = [{"name": "AC0G-B4", "profile": "dasi2"}]

    merged = roster_check.merge_rosters(dasi2, [])

    assert merged == dasi2


def test_merge_rosters_refuses_an_empty_dasi2_half():
    # The pm half legitimately empty is fine (fresh checkout); the dasi2
    # half empty is not — that is the core fleet the board exists to
    # watch, and the failure must name which half was the problem.
    with pytest.raises(ValueError) as exc:
        roster_check.merge_rosters([], [{"name": "B4-100-PM"}])
    assert "dasi2" in str(exc.value)


def test_merge_rosters_refuses_a_name_declared_in_both_halves():
    dasi2 = [{"name": "AC0G-B4", "profile": "dasi2"}]
    pm = [{"name": "AC0G-B4", "profile": "dasi2-pm"}]
    with pytest.raises(ValueError) as exc:
        roster_check.merge_rosters(dasi2, pm)
    assert "AC0G-B4" in str(exc.value)


def test_merge_rosters_refuses_non_list_halves():
    with pytest.raises(ValueError):
        roster_check.merge_rosters({"name": "x"}, [])
    with pytest.raises(ValueError):
        roster_check.merge_rosters([{"name": "x"}], {"name": "y"})


@pytest.mark.parametrize("script", SCRIPTS)
def test_shell_scripts_parse(script):
    path = SERVER / script
    assert path.exists(), path
    assert os.access(path, os.X_OK), f"{script} must be executable"
    subprocess.run(["bash", "-n", str(path)], check=True)


@pytest.mark.parametrize("unit", [
    "hamsci-hb-ingest.service", "hamsci-hb-ingest.timer",
    "hamsci-fleetboard.service"])
def test_units_exist_and_run_as_wsprdaemon(unit):
    text = (SERVER / "units" / unit).read_text()
    if unit.endswith(".service"):
        assert "User=wsprdaemon" in text
        assert "/opt/hamsci-fleetboard/" in text


def test_setup_script_never_defaults_the_board_to_all_interfaces():
    text = (SERVER / "units" / "hamsci-fleetboard.service").read_text()
    assert "--bind" in text
    assert "0.0.0.0" not in text


def test_sshd_snippet_keeps_authorized_keys_outside_the_chroot():
    text = (SERVER / "setup-wd30.sh").read_text()
    # Keys live outside /srv/hamsci-hb so the chrooted account can never
    # edit the list of keys that confines it.
    assert "/etc/ssh/authorized_keys.d" in text
    assert "AuthorizedKeysFile $KEYS_FILE" in text
    assert "ChrootDirectory $DROP_ROOT" in text
    assert "/srv/hamsci-hb" in text
    assert "ForceCommand internal-sftp" in text
    assert "sshd -t" in text          # validate before any reload


def test_http_handler_serves_the_board_and_404s_elsewhere(tmp_path, db_path):
    import threading
    import urllib.error
    import urllib.request
    from http.server import ThreadingHTTPServer

    seed(db_path, "AC0G-B4", time.time() - 10)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), fleetboard._BoardHandler)
    httpd.db_path = str(db_path)
    httpd.roster_loader = lambda: ROSTER
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            body = resp.read().decode()
        assert resp.status == 200
        assert "AC0G-B4" in body
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(base + "/etc/passwd", timeout=5)
        assert exc.value.code == 404
        exc.value.close()                 # the error holds the response's socket
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 7. review fixes — server-side operational hazards
# ---------------------------------------------------------------------------

def setup_text():
    return (SERVER / "setup-wd30.sh").read_text()


def test_quarantine_is_not_owned_or_writable_by_the_station_account():
    # Every authorized station shares one SFTP account. If that account
    # owns the quarantine, any of them can delete the evidence of its own
    # malformed uploads — and ingest.py's docstring calls the quarantine
    # exactly that: the evidence.
    text = setup_text()
    assert 'install -d -o "$OPERATOR" -g "$OPERATOR" -m 750 "$QUARANTINE"' \
        in text
    assert 'install -d -o "$HB_USER" -g "$HB_USER" -m 750 "$INCOMING"' in text
    # Only the drop is group-widened for ingest; the quarantine is not.
    assert 'chmod 770 "$INCOMING"' in text
    assert 'chmod 770 "$INCOMING" "$QUARANTINE"' not in text


def test_a_rejected_sshd_snippet_is_moved_aside_not_left_to_detonate():
    # A broken file in sshd_config.d is invisible while sshd keeps
    # running, then stops sshd from starting at the next reboot — locking
    # everyone out of the central server.
    text = setup_text()
    assert 'mv "$SSHD_SNIPPET" "$SSHD_SNIPPET.rejected"' in text
    # And the surviving config is re-checked, with both outcomes reported.
    after = text.split('mv "$SSHD_SNIPPET" "$SSHD_SNIPPET.rejected"', 1)[1]
    assert "sshd -t" in after
    assert "STILL FAILS" in after


def test_the_ingest_timer_is_not_started_before_the_code_is_deployed():
    # /opt/hamsci-fleetboard/ingest.py only exists after the first deploy;
    # --now would fail every 60 s against a missing file and bury the
    # real error. The script already declines to start the board for
    # exactly this reason.
    text = setup_text()
    assert "systemctl enable hamsci-hb-ingest.timer" in text
    assert "--now" not in text


def test_authorize_regenerates_the_roster_instead_of_trusting_a_stale_copy():
    text = (SERVER / "authorize-stations.sh").read_text()
    # No preference for an on-disk deploy artefact of unknown age: a host
    # removed from the inventory this morning must lose its key today.
    assert 'ROSTER="$HERE/roster.json"' not in text
    assert "fleet roster --json" in text


def test_generated_roster_is_git_ignored():
    ignored = (REPO / ".gitignore").read_text()
    assert "server/heartbeat/roster.json" in ignored


# --- sigmond#51: a re-delivered heartbeat is one observation ----------------

def test_redelivered_heartbeat_is_stored_once(db_path):
    """The same envelope (station, emitted_at) arriving twice — the uploader
    lost its ack at ENOSPC and re-shipped — must not become two rows."""
    conn = ingest.open_db(str(db_path))
    env = {"emitted_at": "2026-08-21T18:05:29Z", "schema_version": 1,
           "rollup": {"verdict": "VALID"}, "station": "dasi002"}
    assert ingest.record_heartbeat(conn, "dasi002", 1000.0, env) is True
    assert ingest.record_heartbeat(conn, "dasi002", 1061.0, env) is False
    assert ingest.record_heartbeat(conn, "dasi002", 1092.0, env) is False
    n, first = conn.execute("select count(*), min(received_at) from heartbeats").fetchone()
    assert (n, first) == (1, 1000.0)            # earliest ARRIVAL is the one kept
    # a genuinely new tick still lands
    env2 = dict(env, emitted_at="2026-08-21T18:10:29Z")
    assert ingest.record_heartbeat(conn, "dasi002", 1300.0, env2) is True


def test_open_db_dedupes_existing_rows_before_adding_the_unique_index(db_path):
    """Migration: a board that already holds duplicates (dasi002 had 3 rows
    for 18:05:29Z) must open cleanly, keeping the earliest arrival."""
    import sqlite3
    db_path.parent.mkdir(parents=True, exist_ok=True)
    raw = sqlite3.connect(str(db_path))
    raw.executescript(ingest.SCHEMA_V1_FOR_TESTS if hasattr(ingest, "SCHEMA_V1_FOR_TESTS") else ingest.SCHEMA)
    for rx in (1000.0, 1061.0, 1092.0):
        raw.execute("insert or ignore into heartbeats(station, received_at, emitted_at, schema_version, rollup_verdict, payload) values (?,?,?,?,?,?)",
                    ("dasi002", rx, "2026-08-21T18:05:29Z", 1, "VALID", "{}"))
    raw.commit(); raw.close()
    conn = ingest.open_db(str(db_path))
    n, first = conn.execute("select count(*), min(received_at) from heartbeats where station='dasi002'").fetchone()
    assert (n, first) == (1, 1000.0)
    idx = [r[1] for r in conn.execute("pragma index_list(heartbeats)")]
    assert any("emitted" in i for i in idx)


# --- sample integrity (plan Task 7) -------------------------------------------

def test_timing_cell_shows_levels():
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID",
         "reason": "T6 · A1 (declared A1, measured A1), T6 active, sigma 40 ns, 1 witness(es)"},
        name="timing")
    assert ">T6 · A1<" in cell
    assert "v-VALID" in cell


def test_timing_cell_shows_u():
    """Michael 12-13: the cell shows U beside the levels."""
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID",
         "reason": "T6 · A1 (declared A1, measured A1) · U 180 ns, T6 active, sigma 40 ns"},
        name="timing")
    assert ">T6 · A1 · U 180 ns<" in cell
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID", "reason": "T4 · A1? · U 2 ms, T4 active"}, name="timing")
    assert ">T4 · A1? · U 2 ms<" in cell
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID", "reason": "T5 · A1? · U 1.5 µs, T5 active"}, name="timing")
    assert ">T5 · A1? · U 1.5 µs<" in cell


def test_timing_cell_reads_the_rolled_over_u():
    """The heartbeat now writes "1 µs" / "1 ms" where it wrote "1000 ns" /
    "1000 µs" (12-14); the regex keeps matching what it writes."""
    from sigmond.heartbeat import _levels_text
    for ns, want in ((999.6, "1 µs"), (999_960, "1 ms"), (999_940, "999.9 µs")):
        label = _levels_text({"tier": "T5", "a_level": "A1", "time_uncertainty_ns": ns})
        cell = fleetboard._verdict_cell(
            {"verdict": "VALID", "reason": f"{label}, T5 active"}, name="timing")
        assert f">T5 · A1? · U {want}<" in cell, cell


def test_timing_cell_without_u_reads_as_before():
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID", "reason": "T6 · A1?, T6 active, sigma 40 ns"}, name="timing")
    assert ">T6 · A1?<" in cell


def test_timing_cell_marks_an_undeclared_a_level():
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID", "reason": "T6 · A1?, T6 active, sigma 40 ns"}, name="timing")
    assert ">T6 · A1?<" in cell


def test_timing_cell_old_reason_falls_back():
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID", "reason": "T6 active, sigma 40 ns, 1 witness(es)"}, name="timing")
    assert ">ok<" in cell


def test_levels_label_only_on_the_timing_column():
    cell = fleetboard._verdict_cell(
        {"verdict": "VALID", "reason": "T6 · A1 looks like a label"}, name="gaps")
    assert ">ok<" in cell


def test_integrity_column_rendered():
    html = fleetboard.render_html([], [], [], 0)
    assert "<th>integrity</th>" in html


def test_timing_cell_survives_a_non_string_reason():
    # A station controls the reason; a list there must not take the page down.
    cell = fleetboard._verdict_cell({"verdict": "VALID", "reason": ["T6 · A1"]}, name="timing")
    assert ">ok<" in cell


# ---------------------------------------------------------------------------
# join_sender_buffer — a stream's two ends (task 9)
# ---------------------------------------------------------------------------

def _ev(eid, stage, t, end=None, status="kfs-omni-status.local", causes=None,
        stream="default"):
    e = {"id": eid, "t": t, "end": end, "stage": stage, "counter": "c",
         "amount": 1, "unit": "packets", "client": None,
         "cause": (causes or ["unknown"])[0], "causes": causes or [],
         "stream": ({"status": status} if stream == "default" else stream)}
    return e


def _integ_env(events, verdict="VALID"):
    return {"blocks": {"integrity": {"verdict": verdict, "reason": "x",
                                     "data": {"events": events}}}}


def test_join_adds_sender_buffer_when_sender_overlaps():
    envs = {
        "KFS-MAIN": _integ_env([_ev("m1", "receive_queue",
                                    "2026-12-21T12:01:00Z",
                                    "2026-12-21T12:03:00Z")]),
        "KFS-OMNI": _integ_env([_ev("o1", "sending",
                                    "2026-12-21T12:02:00Z",
                                    "2026-12-21T12:02:00Z")]),
    }
    assert fleetboard.join_sender_buffer(envs) == {"m1": ["sender_buffer"]}


def test_join_ignores_sender_an_hour_away():
    envs = {
        "KFS-MAIN": _integ_env([_ev("m1", "wire", "2026-12-21T12:01:00Z",
                                    "2026-12-21T12:03:00Z")]),
        "KFS-OMNI": _integ_env([_ev("o1", "sending", "2026-12-21T13:02:00Z")]),
    }
    assert fleetboard.join_sender_buffer(envs) == {}


def test_join_open_event_without_end_counts_as_its_start():
    envs = {
        "R": _integ_env([_ev("r1", "wire", "2026-12-21T12:00:00Z", None)]),
        "S": _integ_env([_ev("s1", "sending", "2026-12-21T12:00:00Z", None)]),
    }
    assert fleetboard.join_sender_buffer(envs) == {"r1": ["sender_buffer"]}


def test_join_requires_same_status_and_stage_roles():
    envs = {
        "R": _integ_env([
            _ev("r1", "wire", "2026-12-21T12:00:00Z"),
            _ev("r2", "fft", "2026-12-21T12:00:00Z"),
            _ev("r3", "wire", "2026-12-21T12:00:00Z", stream=None)]),
        "S": _integ_env([
            _ev("s1", "sending", "2026-12-21T12:00:00Z",
                status="other-status.local"),
            _ev("s2", "wire", "2026-12-21T12:00:00Z")]),
    }
    assert fleetboard.join_sender_buffer(envs) == {}


def test_join_does_not_duplicate_a_local_cause():
    envs = {
        "R": _integ_env([_ev("r1", "wire", "2026-12-21T12:00:00Z",
                             causes=["sender_buffer"])]),
        "S": _integ_env([_ev("s1", "sending", "2026-12-21T12:00:00Z")]),
    }
    assert fleetboard.join_sender_buffer(envs) == {}


def test_join_same_station_loopback_is_allowed():
    envs = {"ONE": _integ_env([
        _ev("r1", "receive_queue", "2026-12-21T12:00:00Z",
            status="loop.local"),
        _ev("s1", "sending", "2026-12-21T12:00:00Z", status="loop.local")])}
    assert fleetboard.join_sender_buffer(envs) == {"r1": ["sender_buffer"]}


def test_join_survives_malformed_envelopes():
    good = _ev("r1", "wire", "2026-12-21T12:00:00Z")
    envs = {
        "none": None, "str": "x", "noblocks": {},
        "na": {"blocks": {"integrity": {"verdict": "n/a"}}},
        "baddata": {"blocks": {"integrity": {"data": "oops"}}},
        "noevents": {"blocks": {"integrity": {"data": {}}}},
        "junk": _integ_env([None, 3, {"stage": "sending"},
                            _ev("b", "sending", "not-a-time"),
                            _ev("c", "sending", "2026-12-21T12:00:00Z",
                                stream={"status": 5})]),
        "R": _integ_env([good]),
        "S": _integ_env([_ev("s1", "sending", "2026-12-21T12:00:00Z")]),
    }
    assert fleetboard.join_sender_buffer(envs) == {"r1": ["sender_buffer"]}


def test_render_shows_joined_cause_marked_joined():
    status = {"station": "KFS-MAIN", "blocks": {},
              "integrity_envelope": _integ_env([_ev(
                  "m1", "receive_queue", "2026-12-21T12:01:00Z",
                  "2026-12-21T12:03:00Z")])}
    sender = {"station": "KFS-OMNI", "blocks": {},
              "integrity_envelope": _integ_env([_ev(
                  "o1", "sending", "2026-12-21T12:02:00Z")])}
    page = fleetboard.render_html([status, sender], [], {}, 0)
    assert "sender_buffer (joined)" in page
    assert "m1" in page


def test_render_joined_mark_is_per_station_when_ids_collide():
    def st(name, events):
        return {"station": name, "blocks": {},
                "integrity_envelope": _integ_env(events)}
    main = st("MAIN", [_ev("1", "receive_queue", "2026-12-21T12:01:00Z",
                           "2026-12-21T12:03:00Z")])
    omni = st("OMNI", [_ev("1", "sending", "2026-12-21T12:02:00Z")])
    other = st("OTHER", [_ev("1", "wire", "2026-12-21T15:00:00Z",
                             status="elsewhere.local"),
                         _ev("1", "fft", "2026-12-21T12:02:00Z")])
    page = fleetboard.render_html([main, omni, other], [], {}, 0)
    assert page.count("(joined)") == 1
    row = [r for r in page.split("<tr>") if "(joined)" in r][0]
    assert "MAIN" in row and "OMNI" not in row and "OTHER" not in row


# --- final fix wave: address sets (B4) and causes shown once (C4) -------------

def test_join_kfs_wire_event_on_its_received_status_set():
    """Spec 8's own example: KFS-MAIN's wire loss beside KFS-OMNI's
    SndbufErrors.  The wire event carries every status the machine receives."""
    envs = {
        "KFS-MAIN": _integ_env([_ev("m1", "wire", "2026-12-21T12:01:00Z",
                                    "2026-12-21T12:03:00Z",
                                    stream={"statuses": ["b1a-status",
                                                         "kfs-omni-status"]})]),
        "KFS-OMNI": _integ_env([_ev("o1", "sending", "2026-12-21T12:02:00Z",
                                    status="KFS-OMNI-status.local:5006")]),
    }
    assert fleetboard.join_by_station(envs) == {("KFS-MAIN", "m1"): ["sender_buffer"]}


def test_join_two_radiod_sender_on_its_second_radiod():
    envs = {
        "R": _integ_env([_ev("r1", "receive_queue", "2026-12-21T12:00:00Z",
                             status="b4b-status.local")]),
        "S": _integ_env([_ev("s1", "sending", "2026-12-21T12:00:00Z",
                             stream={"status": "b4-status.local",
                                     "statuses": ["b4-status", "b4b-status"]})]),
    }
    assert fleetboard.join_by_station(envs) == {("R", "r1"): ["sender_buffer"]}


def test_join_hostwide_receive_queue_event():
    envs = {
        "R": _integ_env([_ev("r1", "receive_queue", "2026-12-21T12:00:00Z",
                             stream={"statuses": ["kfs-omni-status"]})]),
        "S": _integ_env([_ev("s1", "sending", "2026-12-21T12:00:00Z")]),
    }
    assert fleetboard.join_by_station(envs) == {("R", "r1"): ["sender_buffer"]}


def test_board_normalises_status_as_the_station_does():
    from sigmond import integrity_events
    for a in ("KFS-OMNI-status.local", "b1a-status.local:5006", "x.local.",
              "239.1.2.3:5006", "", None, 5):
        assert fleetboard._norm_status(a) == integrity_events.normalise_status(a)


def test_local_causes_are_listed_once():
    e = _ev("r1", "wire", "2026-12-21T12:00:00Z", causes=["unknown"])
    assert fleetboard._local_causes(e) == ["unknown"]
    e = _ev("r1", "wire", "2026-12-21T12:00:00Z", causes=["compaction", "cpu_at_cap"])
    assert fleetboard._local_causes(e) == ["compaction", "cpu_at_cap"]
