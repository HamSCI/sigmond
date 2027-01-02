"""The sink trim never deletes a row hs-uploader has not shipped.

KC4AAA-2 (South Pole, 2026-12-10): the satellite link was down 09:00-13:57Z.
psk-recorder kept decoding, and sigmond-storage-trim-all deleted every FT spot
older than its 60-minute retention before the link came back -- the wspr_cycle
backlog then shipped every gap cycle with "0 psk".  Raising the default to 24 h
(v3.97) only moves the cliff.  Rob's rule (2026-12-15):

1. Never delete a pending_uploads row by age while a consuming hs-uploader
   pipeline has not shipped it.  "Shipped" is that pipeline's own watermark:
   an id cursor for a sqlite source, the cycle time for wspr_cycle.
2. Bound the queue by space, not age: only past a size cap drop the oldest
   unshipped rows, loudly, with per-target counts.
3. Rows already shipped, and targets nothing uploads, keep their age trim.
"""

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond import sink_shipped as ss
from sigmond import storage_trim as st

NOW = datetime(2026, 12, 10, 14, 0, 0, tzinfo=timezone.utc)

SINK_DDL = """
CREATE TABLE pending_uploads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    target_db TEXT NOT NULL, target_table TEXT NOT NULL,
    schema_version INTEGER NOT NULL DEFAULT 0,
    payload_json TEXT NOT NULL, queued_at TEXT NOT NULL,
    producer TEXT, local INTEGER NOT NULL DEFAULT 0)
"""
WM_DDL = """
CREATE TABLE watermarks (source_id TEXT NOT NULL, dest_id TEXT NOT NULL,
    table_name TEXT NOT NULL, cursor BLOB NOT NULL, last_ack TEXT NOT NULL,
    PRIMARY KEY (source_id, dest_id, table_name))
"""

CYCLE_PIPE = """
[[pipeline]]
name = "wspr-wsprdaemon"
[pipeline.source]
type = "wspr_cycle"
include_psk = true
[pipeline.transport]
type = "wsprdaemon_tar"
"""
CAPTURE_PIPE = """
[[pipeline]]
name = "codar-sigmondb-capture"
[pipeline.source]
type = "sqlite"
database = "sigmondb"
table = "capture"
[pipeline.transport]
type = "wsprdaemon_tar"
"""


def _row(conn, db, tbl, minutes_ago, cycle=None, producer=None, local=0):
    t = NOW - timedelta(minutes=minutes_ago)
    payload = {"time": (cycle or t).strftime("%Y-%m-%dT%H:%M:00Z")}
    cur = conn.execute(
        "INSERT INTO pending_uploads (target_db, target_table, payload_json, "
        "queued_at, producer, local) VALUES (?,?,?,?,?,?)",
        (db, tbl, json.dumps(payload), t.isoformat(), producer, local))
    return cur.lastrowid


@pytest.fixture
def station(tmp_path):
    sink = tmp_path / "sink.db"
    conn = sqlite3.connect(sink)
    conn.execute(SINK_DDL)
    wm = tmp_path / "watermarks.db"
    w = sqlite3.connect(wm)
    w.execute(WM_DDL)
    manifest = tmp_path / "pipelines.toml"
    manifest.write_text(CYCLE_PIPE + CAPTURE_PIPE)
    yield {"sink": str(sink), "conn": conn, "wm": str(wm), "w": w,
           "manifest": str(manifest), "tmp": tmp_path}
    conn.close()
    w.close()


def _cursor(w, sid, value, dest="wsprdaemon-tar-sftp:gw1,gw2"):
    w.execute("INSERT OR REPLACE INTO watermarks VALUES (?,?,?,?,?)",
              (sid, dest, "t", str(value).encode(), NOW.isoformat()))
    w.commit()


def _guard(s):
    return ss.ShippedGuard.load(s["manifest"], s["wm"])


def _ids_left(conn):
    return [r[0] for r in conn.execute("SELECT id FROM pending_uploads ORDER BY id")]


def _trim_all(s, guard, cap_bytes=None):
    pps = st.plan_trim_all(s["sink"], now_fn=lambda: NOW, guard=guard)
    for pp in pps:
        pp.plan.confirmed = True
    st.execute_trim_all(pps, guard=guard)
    if cap_bytes is not None:
        return st.enforce_space_cap(s["sink"], cap_bytes, guard=guard)
    return None


# ── which pipelines consume which targets ──────────────────────────────────

def test_consumers_come_from_the_manifest_and_pipelines_d(station):
    d = station["tmp"] / "pipelines.d"
    d.mkdir()
    (d / "hfdl.toml").write_text(CAPTURE_PIPE.replace("capture", "hfdl_frame")
                                 .replace("codar-sigmondb", "hfdl-sigmondb"))
    g = _guard(station)
    assert g.consumes("psk", "spots") and g.consumes("wspr", "noise")
    assert g.consumes("sigmondb", "capture")
    assert g.consumes("sigmondb", "hfdl_frame")
    assert not g.consumes("hfdl", "spots")


def test_psk_is_consumed_only_when_include_psk(station):
    Path(station["manifest"]).write_text(CYCLE_PIPE.replace("include_psk = true",
                                                            "include_psk = false"))
    g = _guard(station)
    assert g.consumes("wspr", "spots")
    assert not g.consumes("psk", "spots")


def test_no_manifest_means_no_consumers(station):
    g = ss.ShippedGuard.load(str(station["tmp"] / "absent.toml"), station["wm"])
    assert not g.consumes("psk", "spots")


# ── the South Pole case ────────────────────────────────────────────────────

def test_an_outage_keeps_every_unshipped_ft_spot(station):
    """Link down 5 h: FT spots older than the 24 h... no -- older than ANY
    retention are kept while the cycle cursor sits before them."""
    c = station["conn"]
    shipped_cycle = NOW - timedelta(hours=30)
    _cursor(station["w"], "sqlite:wspr.cycle", shipped_cycle.strftime("%Y-%m-%dT%H:%M:00Z"))
    old_shipped = _row(c, "psk", "spots", 31 * 60)            # before the cursor
    unshipped = [_row(c, "psk", "spots", m) for m in (29 * 60, 26 * 60, 25 * 60)]
    c.commit()
    _trim_all(station, _guard(station))
    left = _ids_left(c)
    assert old_shipped not in left, "a shipped row past retention is still trimmed"
    assert all(i in left for i in unshipped), "an unshipped FT spot was deleted by age"


def test_no_cursor_yet_means_nothing_is_shipped(station):
    c = station["conn"]
    ids = [_row(c, "wspr", "spots", 48 * 60) for _ in range(3)]
    c.commit()
    _trim_all(station, _guard(station))
    assert _ids_left(c) == ids


def test_a_sqlite_source_ships_by_id(station):
    c = station["conn"]
    a = _row(c, "sigmondb", "capture", 10 * 24 * 60)
    b = _row(c, "sigmondb", "capture", 9 * 24 * 60)
    c.commit()
    _cursor(station["w"], "sqlite:sigmondb.capture", a)
    g = _guard(station)
    sql, params = g.deletable_clause()
    got = [r[0] for r in c.execute(
        f"SELECT id FROM pending_uploads WHERE {sql} ORDER BY id", params)]
    assert got == [a], "only the row at or below the id cursor is shipped"


def test_two_consumers_both_must_pass(station):
    Path(station["manifest"]).write_text(
        CYCLE_PIPE + CYCLE_PIPE.replace("wspr-wsprdaemon", "wspr-other"))
    c = station["conn"]
    r = _row(c, "wspr", "spots", 30 * 60)
    c.commit()
    cyc = (NOW - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:00Z")
    _cursor(station["w"], "sqlite:wspr.cycle", cyc, dest="a")   # only one of two
    sql, params = _guard(station).deletable_clause()
    assert not list(c.execute(f"SELECT id FROM pending_uploads WHERE {sql}", params))
    _cursor(station["w"], "sqlite:wspr.cycle", cyc, dest="b")
    sql, params = _guard(station).deletable_clause()
    assert [x[0] for x in c.execute(f"SELECT id FROM pending_uploads WHERE {sql}", params)] == [r]


def test_unconsumed_targets_keep_their_age_trim(station):
    c = station["conn"]
    old = _row(c, "hfdl", "spots", 8 * 24 * 60)
    new = _row(c, "hfdl", "spots", 60)
    c.commit()
    _trim_all(station, _guard(station))
    assert _ids_left(c) == [new] and old not in _ids_left(c)


def test_local_rows_are_never_shipped_so_they_age_out(station):
    c = station["conn"]
    r = _row(c, "psk", "spots", 48 * 60, local=1)
    c.commit()
    _trim_all(station, _guard(station))
    assert r not in _ids_left(c)


def test_unreadable_watermarks_protect_consumed_rows(station):
    c = station["conn"]
    r = _row(c, "psk", "spots", 48 * 60)
    c.commit()
    g = ss.ShippedGuard.load(station["manifest"], str(station["tmp"] / "nope.db"))
    _trim_all(station, g)
    assert r in _ids_left(c)


def test_single_target_trim_respects_the_guard(station):
    c = station["conn"]
    r = _row(c, "wspr", "noise", 48 * 60)
    c.commit()
    g = _guard(station)
    plan = st.plan_trim(station["sink"], 3600, target_db="wspr", target_table="noise",
                        now_fn=lambda: NOW, guard=g)
    assert plan.is_empty
    plan.confirmed = True
    st.execute_trim(plan, guard=g)
    assert r in _ids_left(c)


# ── the space cap ──────────────────────────────────────────────────────────

def test_under_the_cap_nothing_more_is_dropped(station):
    c = station["conn"]
    ids = [_row(c, "psk", "spots", m) for m in (100, 90)]
    c.commit()
    rep = _trim_all(station, _guard(station), cap_bytes=50 * 1024 * 1024)
    assert rep.dropped_unshipped == {} and _ids_left(c) == ids


def test_over_the_cap_drops_shipped_first_then_oldest_unshipped(station):
    c = station["conn"]
    cyc = (NOW - timedelta(hours=10)).strftime("%Y-%m-%dT%H:%M:00Z")
    _cursor(station["w"], "sqlite:wspr.cycle", cyc)
    big = "x" * 4000
    shipped = []
    unshipped = []
    for m in range(600, 0, -1):                       # 10 h of rows, oldest first
        t = NOW - timedelta(minutes=m)
        cur = c.execute(
            "INSERT INTO pending_uploads (target_db, target_table, payload_json, "
            "queued_at) VALUES ('psk','spots',?,?)",
            (json.dumps({"time": t.strftime("%Y-%m-%dT%H:%M:00Z"), "pad": big}),
             t.isoformat()))
        (shipped if m >= 600 else unshipped).append(cur.lastrowid)
    for m in range(1200, 600, -1):                    # older, all shipped
        t = NOW - timedelta(minutes=m)
        cur = c.execute(
            "INSERT INTO pending_uploads (target_db, target_table, payload_json, "
            "queued_at) VALUES ('psk','spots',?,?)",
            (json.dumps({"time": t.strftime("%Y-%m-%dT%H:%M:00Z"), "pad": big}),
             (NOW - timedelta(minutes=30)).isoformat()))   # young by queued_at
        shipped.append(cur.lastrowid)
    c.commit()
    used = st.sink_used_bytes(station["sink"])
    rep = st.enforce_space_cap(station["sink"], used // 3, guard=_guard(station))
    left = set(_ids_left(c))
    assert not (set(shipped) & left), "shipped rows go before any unshipped one"
    assert rep.dropped_unshipped.get("psk.spots", 0) > 0
    # the unshipped rows that survive are the NEWEST ones
    gone = [i for i in unshipped if i not in left]
    kept = [i for i in unshipped if i in left]
    assert gone and kept and max(gone) < min(kept)
    assert st.sink_used_bytes(station["sink"]) <= used // 3


def test_a_cap_drop_is_recorded_for_doctor(station, monkeypatch):
    rec = station["tmp"] / "sink-dropped.json"
    monkeypatch.setattr(st, "DROP_RECORD_PATH", rec)
    c = station["conn"]
    for m in range(300, 0, -1):
        _row(c, "psk", "spots", m)
    c.commit()
    st.enforce_space_cap(station["sink"], 1, guard=_guard(station), now_fn=lambda: NOW)
    data = json.loads(rec.read_text())
    assert data["dropped_unshipped"]["psk.spots"] > 0
    assert data["at"].startswith("2026-12-10")


def _big_rows(c, n):
    """n unshipped-looking FT rows, one a minute, oldest first; returns ids."""
    ids = []
    for m in range(n, 0, -1):
        t = NOW - timedelta(minutes=m)
        ids.append(c.execute(
            "INSERT INTO pending_uploads (target_db, target_table, payload_json, "
            "queued_at) VALUES ('psk','spots',?,?)",
            (json.dumps({"time": t.strftime("%Y-%m-%dT%H:%M:00Z"), "pad": "x" * 2000}),
             t.isoformat())).lastrowid)
    c.commit()
    return ids


def test_rows_shipped_during_a_cap_pass_are_not_reported_lost(station, monkeypatch):
    """KFS-MAIN, 2026-12-30: a 19 h pass judged 62,000 rows by the progress it
    read at its start, and reported spots that had reached the server as lost."""
    monkeypatch.setattr(st, "PAUSE_S", 0)
    monkeypatch.setattr(st, "DROP_RECORD_PATH", station["tmp"] / "sink-dropped.json")
    _big_rows(station["conn"], 3000)
    _cursor(station["w"], "sqlite:wspr.cycle",
            (NOW - timedelta(minutes=2400)).strftime("%Y-%m-%dT%H:%M:00Z"))
    loads = []

    def load():
        loads.append(1)
        if len(loads) == 2:                     # hs-uploader catches up mid-pass
            _cursor(station["w"], "sqlite:wspr.cycle", NOW.strftime("%Y-%m-%dT%H:%M:00Z"))
        return _guard(station)

    monkeypatch.setattr(st, "load_guard", load)
    rep = st.enforce_space_cap(station["sink"], st.sink_used_bytes(station["sink"]) // 4)
    assert rep.errors == [] and rep.used_after <= rep.cap_bytes
    assert sum(rep.dropped_shipped.values()) > 600
    assert rep.dropped_unshipped == {}
    assert not (station["tmp"] / "sink-dropped.json").exists()


def test_the_cap_walks_the_sink_once_and_never_sorts_it(station, monkeypatch):
    monkeypatch.setattr(st, "PAUSE_S", 0)
    monkeypatch.setattr(st, "DROP_RECORD_PATH", station["tmp"] / "sink-dropped.json")
    _big_rows(station["conn"], 2000)
    selects = []

    def opener(path):
        conn = sqlite3.connect(path)
        conn.set_trace_callback(
            lambda q: selects.append(q) if q.startswith("SELECT id") else None)
        return conn

    st.enforce_space_cap(station["sink"], 1, guard=_guard(station), opener=opener)
    assert len(selects) > 3
    for q in selects:
        plan = " ".join(r[3] for r in station["conn"].execute("EXPLAIN QUERY PLAN " + q))
        assert "TEMP B-TREE" not in plan and "rowid>" in plan, plan


def test_default_cap_is_generous_and_env_overridable(monkeypatch):
    monkeypatch.delenv("SINK_MAX_MB", raising=False)
    assert st.sink_cap_bytes() >= 1024 * 1024 * 1024
    monkeypatch.setenv("SINK_MAX_MB", "200")
    assert st.sink_cap_bytes() == 200 * 1024 * 1024


# ── smd doctor: a cap drop is visible for 7 days ───────────────────────────

def _smd():
    import importlib.machinery
    import importlib.util
    path = Path(__file__).resolve().parent.parent / "bin" / "smd"
    loader = importlib.machinery.SourceFileLoader("smd_sink_drop", str(path))
    spec = importlib.util.spec_from_loader("smd_sink_drop", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def test_doctor_reports_a_recent_cap_drop_softly(tmp_path):
    smd = _smd()
    rec = tmp_path / "sink-dropped.json"
    rec.write_text(json.dumps({"at": NOW.isoformat(), "cap_bytes": 2048 * 1048576,
                               "dropped_unshipped": {"psk.spots": 1200}}))
    found = smd._sink_drop_findings(path=rec, now=NOW.timestamp() + 3600)
    assert [f.kind for f in found] == ["sink-dropped-unshipped"]
    assert "psk.spots 1200" in found[0].detail
    from sigmond.doctor import hard_findings
    assert hard_findings(found) == [], "a cap drop reports but fails nothing"


def test_doctor_forgets_a_drop_after_7_days(tmp_path):
    smd = _smd()
    rec = tmp_path / "sink-dropped.json"
    rec.write_text(json.dumps({"at": NOW.isoformat(), "dropped_unshipped": {"x.y": 1}}))
    assert smd._sink_drop_findings(path=rec, now=NOW.timestamp() + 8 * 86400) == []
    assert smd._sink_drop_findings(path=tmp_path / "none.json") == []
