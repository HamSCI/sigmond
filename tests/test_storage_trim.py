"""Tests for sigmond.storage_trim — TTL-based pending_uploads janitor."""

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond.storage_trim import (
    NotConfirmed, TrimPlan, TrimReport,
    execute_trim, parse_duration, plan_trim,
    RetentionTooShort, DEFAULT_MIN_RETENTION_SECONDS,
    min_retention_seconds, policy_from_env,
    plan_trim_all, execute_trim_all,
)


_QUEUE_DDL = """
CREATE TABLE pending_uploads (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    target_db       TEXT NOT NULL,
    target_table    TEXT NOT NULL,
    schema_version  INTEGER NOT NULL DEFAULT 0,
    payload_json    TEXT NOT NULL,
    queued_at       TEXT NOT NULL
)
"""


def _seed_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10.0)
    conn.execute(_QUEUE_DDL)
    conn.commit()
    return conn


def _insert(conn: sqlite3.Connection, *, target_db: str, target_table: str,
            queued_at: datetime) -> None:
    conn.execute(
        "INSERT INTO pending_uploads "
        "(target_db, target_table, schema_version, payload_json, queued_at) "
        "VALUES (?, ?, 0, '{}', ?)",
        (target_db, target_table, queued_at.isoformat()),
    )
    conn.commit()


# ---- planning ------------------------------------------------------------


class TestPlanTrim(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.db_path = self.tmp.name
        self.now = datetime(2026, 5, 12, 1, 0, 0, tzinfo=timezone.utc)
        self.now_fn = lambda: self.now

    def tearDown(self):
        Path(self.db_path).unlink(missing_ok=True)

    def test_missing_db_returns_empty_plan(self):
        Path(self.db_path).unlink()
        plan = plan_trim(self.db_path, 3600, now_fn=self.now_fn)
        self.assertTrue(plan.is_empty)
        self.assertEqual(plan.rows_per_target, [])

    def test_empty_table_returns_empty_plan(self):
        conn = _seed_db(self.db_path)
        conn.close()
        plan = plan_trim(self.db_path, 3600, now_fn=self.now_fn)
        self.assertTrue(plan.is_empty)

    def test_missing_table_returns_empty_plan(self):
        # 0-byte sqlite file (the pre-create state) → table not yet there
        plan = plan_trim(self.db_path, 3600, now_fn=self.now_fn)
        self.assertTrue(plan.is_empty)

    def test_rows_grouped_by_target_db_and_table(self):
        conn = _seed_db(self.db_path)
        old = self.now - timedelta(hours=25)  # older than 24h cutoff
        for _ in range(3):
            _insert(conn, target_db="hfdl", target_table="spots", queued_at=old)
        for _ in range(7):
            _insert(conn, target_db="timestd", target_table="events", queued_at=old)
        for _ in range(2):
            _insert(conn, target_db="psk", target_table="spots", queued_at=old)
        # Recent rows — within cutoff, must NOT appear in plan
        recent = self.now - timedelta(minutes=5)
        for _ in range(99):
            _insert(conn, target_db="psk", target_table="spots", queued_at=recent)
        conn.close()

        plan = plan_trim(self.db_path, 24 * 3600, now_fn=self.now_fn)
        # ORDER BY target_db, target_table — alphabetical.
        self.assertEqual(
            plan.rows_per_target,
            [("hfdl", "spots", 3), ("psk", "spots", 2), ("timestd", "events", 7)],
        )
        self.assertEqual(plan.total_rows, 12)

    def test_cutoff_iso_is_now_minus_max_age(self):
        plan = plan_trim(
            self.db_path, max_age_seconds=3600, now_fn=self.now_fn,
        )
        expected = (self.now - timedelta(seconds=3600)).isoformat()
        self.assertEqual(plan.cutoff_iso, expected)

    def test_target_db_filter_narrows_plan(self):
        """`target_db='hfdl'` reports only hfdl rows; others untouched
        even though they're past the cutoff too."""
        conn = _seed_db(self.db_path)
        old = self.now - timedelta(hours=25)
        for _ in range(4):
            _insert(conn, target_db="hfdl", target_table="spots", queued_at=old)
        for _ in range(9):
            _insert(conn, target_db="timestd", target_table="events", queued_at=old)
        conn.close()

        plan = plan_trim(
            self.db_path, 24 * 3600,
            target_db="hfdl",
            now_fn=self.now_fn,
        )
        self.assertEqual(plan.rows_per_target, [("hfdl", "spots", 4)])
        self.assertEqual(plan.target_db, "hfdl")
        self.assertIsNone(plan.target_table)

    def test_target_table_filter_further_narrows(self):
        """`target_db='hfdl' + target_table='spots'` restricts to that
        one (db, table) tuple even when the same target_db has
        multiple tables."""
        conn = _seed_db(self.db_path)
        old = self.now - timedelta(hours=25)
        for _ in range(3):
            _insert(conn, target_db="hfdl", target_table="spots", queued_at=old)
        for _ in range(5):
            _insert(conn, target_db="hfdl", target_table="other", queued_at=old)
        conn.close()

        plan = plan_trim(
            self.db_path, 24 * 3600,
            target_db="hfdl", target_table="spots",
            now_fn=self.now_fn,
        )
        self.assertEqual(plan.rows_per_target, [("hfdl", "spots", 3)])

    def test_filter_passes_through_to_plan_for_execute(self):
        """The plan's filter fields persist so execute_trim's DELETE
        scope matches what the dry-run reported."""
        plan = plan_trim(
            self.db_path, 24 * 3600,
            target_db="hfdl", target_table="spots",
            now_fn=self.now_fn,
        )
        self.assertEqual(plan.target_db, "hfdl")
        self.assertEqual(plan.target_table, "spots")


# ---- execution -----------------------------------------------------------


class TestExecuteTrim(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.db_path = self.tmp.name
        self.now = datetime(2026, 5, 12, 1, 0, 0, tzinfo=timezone.utc)

    def tearDown(self):
        Path(self.db_path).unlink(missing_ok=True)

    def _count(self) -> int:
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM pending_uploads"
            ).fetchone()[0]
        finally:
            conn.close()

    def test_refuses_unconfirmed_plan(self):
        plan = TrimPlan(db_path=self.db_path, cutoff_iso="2026-01-01T00:00:00+00:00")
        plan.rows_per_target = [("hfdl", "spots", 1)]
        with self.assertRaises(NotConfirmed):
            execute_trim(plan)

    def test_empty_plan_is_noop(self):
        plan = TrimPlan(
            db_path=self.db_path,
            cutoff_iso="2026-01-01T00:00:00+00:00",
            confirmed=True,
        )
        report = execute_trim(plan)
        self.assertEqual(report.rows_deleted, 0)
        self.assertEqual(report.errors, [])

    def test_deletes_only_rows_older_than_cutoff(self):
        conn = _seed_db(self.db_path)
        old = self.now - timedelta(hours=25)
        recent = self.now - timedelta(minutes=5)
        for _ in range(5):
            _insert(conn, target_db="hfdl", target_table="spots", queued_at=old)
        for _ in range(3):
            _insert(conn, target_db="hfdl", target_table="spots", queued_at=recent)
        conn.close()

        plan = plan_trim(
            self.db_path, 24 * 3600, now_fn=lambda: self.now,
        )
        plan.confirmed = True
        report = execute_trim(plan)

        self.assertEqual(report.rows_deleted, 5)
        self.assertEqual(self._count(), 3)  # the recent rows survive

    def test_target_db_execute_only_deletes_filtered_rows(self):
        """Critical for the hfdl-only timer use case: passing
        target_db='hfdl' must NOT delete timestd rows even when they
        are also past the cutoff."""
        conn = _seed_db(self.db_path)
        old = self.now - timedelta(hours=25)
        for _ in range(4):
            _insert(conn, target_db="hfdl", target_table="spots", queued_at=old)
        for _ in range(6):
            _insert(conn, target_db="timestd", target_table="events", queued_at=old)
        conn.close()

        plan = plan_trim(
            self.db_path, 24 * 3600,
            target_db="hfdl",
            now_fn=lambda: self.now,
        )
        plan.confirmed = True
        report = execute_trim(plan)

        self.assertEqual(report.rows_deleted, 4)
        # timestd rows survived even though they were also past cutoff.
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute(
                "SELECT target_db, COUNT(*) FROM pending_uploads GROUP BY 1"
            )
            rows = dict(cur.fetchall())
        finally:
            conn.close()
        self.assertEqual(rows, {"timestd": 6})

    def test_target_table_execute_narrows_within_db(self):
        conn = _seed_db(self.db_path)
        old = self.now - timedelta(hours=25)
        for _ in range(3):
            _insert(conn, target_db="hfdl", target_table="spots", queued_at=old)
        for _ in range(5):
            _insert(conn, target_db="hfdl", target_table="other", queued_at=old)
        conn.close()

        plan = plan_trim(
            self.db_path, 24 * 3600,
            target_db="hfdl", target_table="spots",
            now_fn=lambda: self.now,
        )
        plan.confirmed = True
        report = execute_trim(plan)

        self.assertEqual(report.rows_deleted, 3)
        # The "other" rows within hfdl survived.
        conn = sqlite3.connect(self.db_path)
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM pending_uploads "
                "WHERE target_db='hfdl' AND target_table='other'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(n, 5)

    def test_executes_idempotently(self):
        conn = _seed_db(self.db_path)
        old = self.now - timedelta(hours=25)
        for _ in range(4):
            _insert(conn, target_db="psk", target_table="spots", queued_at=old)
        conn.close()

        plan = plan_trim(self.db_path, 24 * 3600, now_fn=lambda: self.now)
        plan.confirmed = True
        first = execute_trim(plan)
        self.assertEqual(first.rows_deleted, 4)

        # Re-running with the same plan deletes nothing (cutoff is fixed).
        # Note: plan.rows_per_target is now stale, but execute_trim runs
        # the DELETE based on cutoff_iso, not on the planned counts.
        # The is_empty short-circuit means this is a no-op without
        # touching the db — verify by deleting the file first to prove
        # the path isn't taken.
        plan_after = plan_trim(self.db_path, 24 * 3600, now_fn=lambda: self.now)
        plan_after.confirmed = True
        second = execute_trim(plan_after)
        self.assertEqual(second.rows_deleted, 0)


# ---- parse_duration ------------------------------------------------------


class TestTrimLeavesRoomForWriters(unittest.TestCase):
    """AC0G-B4, 2026-12-16: the trim found and deleted 13,000 rows in one
    transaction on a 1.9 GB sink, every 15 min.  It held the write lock past
    the recorders' busy timeout: 79 "database is locked" lines in 24 h."""

    ROWS = 4500

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "sink.db")
        conn = _seed_db(self.db)
        conn.execute("PRAGMA journal_mode=WAL")
        now = datetime(2026, 12, 16, tzinfo=timezone.utc)
        for when in (now - timedelta(days=2), now):
            conn.executemany(
                "INSERT INTO pending_uploads (target_db, target_table, "
                "payload_json, queued_at) VALUES ('psk', 'spots', '{}', ?)",
                [(when.isoformat(),)] * self.ROWS)
        conn.commit()
        conn.close()
        self.plan = plan_trim(self.db, 86400.0, now_fn=lambda: now)
        self.plan.confirmed = True

    def test_a_writer_gets_in_while_the_trim_looks_for_rows(self):
        other = sqlite3.connect(self.db, timeout=0, isolation_level=None)
        self.addCleanup(other.close)
        tries = {"in": 0, "locked_out": 0}

        def opener(path):
            conn = sqlite3.connect(path, timeout=5.0)

            def probe():
                if conn.total_changes == 0:         # still looking
                    try:
                        other.execute("BEGIN IMMEDIATE")
                        other.execute("ROLLBACK")
                        tries["in"] += 1
                    except sqlite3.OperationalError:
                        tries["locked_out"] += 1
                return 0
            conn.set_progress_handler(probe, 1000)
            return conn
        report = execute_trim(self.plan, opener=opener)
        self.assertEqual(report.errors, [])
        self.assertEqual(report.rows_deleted, self.ROWS)
        self.assertGreater(tries["in"], 0)
        self.assertLessEqual(tries["locked_out"], 2, tries)

    def test_each_transaction_is_small(self):
        sizes = []

        class Counting(sqlite3.Connection):
            def __exit__(self, *exc):
                done = super().__exit__(*exc)
                sizes.append(self.total_changes - sum(sizes))
                return done
        report = execute_trim(
            self.plan, opener=lambda p: sqlite3.connect(p, factory=Counting))
        self.assertEqual(report.rows_deleted, self.ROWS)
        self.assertEqual(sum(sizes), self.ROWS)
        self.assertLessEqual(max(sizes), 1000)

    def test_a_row_shipped_meanwhile_is_not_counted(self):
        """hs-uploader may delete a row between our look and our delete."""
        taken = []

        class Racing(sqlite3.Connection):
            def __enter__(self2):
                if not taken:
                    taken.append(1)
                    c = sqlite3.connect(self.db)
                    with c:
                        c.execute("DELETE FROM pending_uploads WHERE id <= 10")
                    c.close()
                return super().__enter__()
        report = execute_trim(
            self.plan, opener=lambda p: sqlite3.connect(p, factory=Racing))
        self.assertEqual(report.errors, [])
        self.assertEqual(report.rows_deleted, self.ROWS - 10)


class TestParseDuration(unittest.TestCase):

    def test_seconds_suffix(self):
        self.assertEqual(parse_duration("30s"), 30.0)

    def test_minutes_suffix(self):
        self.assertEqual(parse_duration("5m"), 300.0)

    def test_hours_suffix(self):
        self.assertEqual(parse_duration("2h"), 7200.0)

    def test_days_suffix(self):
        self.assertEqual(parse_duration("7d"), 7 * 86400.0)

    def test_float_value(self):
        self.assertEqual(parse_duration("1.5h"), 5400.0)

    def test_bare_number_is_seconds(self):
        self.assertEqual(parse_duration("90"), 90.0)

    def test_empty_string_raises(self):
        with self.assertRaises(ValueError):
            parse_duration("")

    def test_unknown_suffix_raises(self):
        # "5x" — bad suffix means bare-number parse also fails
        with self.assertRaises(ValueError):
            parse_duration("5x")

    def test_negative_raises(self):
        with self.assertRaises(ValueError):
            parse_duration("-30s")

    def test_whitespace_tolerated(self):
        self.assertEqual(parse_duration("  24h  "), 86400.0)


# ---- min retention floor (PR 4) ------------------------------------------


class TestMinRetentionFloor(unittest.TestCase):
    """The 30-min floor guards against operators accidentally shrinking
    retention below what the slowest downstream consumer needs to drain.
    """

    def test_default_floor_is_30_min(self):
        self.assertEqual(min_retention_seconds(env={}), 30 * 60)

    def test_env_override_changes_floor(self):
        self.assertEqual(
            min_retention_seconds(env={"TRIM_MIN_FLOOR_SECONDS": "3600"}),
            3600.0,
        )

    def test_env_override_garbage_falls_back_to_default(self):
        # Typo / non-numeric must NOT silently zero the floor.
        self.assertEqual(
            min_retention_seconds(env={"TRIM_MIN_FLOOR_SECONDS": "soon"}),
            30 * 60,
        )

    def test_plan_trim_below_floor_raises(self):
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        tmp.close()
        try:
            conn = _seed_db(tmp.name)
            conn.close()
            with self.assertRaises(RetentionTooShort):
                plan_trim(tmp.name, max_age_seconds=60)  # 1 min < 30 min
        finally:
            Path(tmp.name).unlink(missing_ok=True)

    def test_plan_trim_enforce_floor_false_bypasses(self):
        tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        tmp.close()
        try:
            conn = _seed_db(tmp.name)
            conn.close()
            # Below-floor age is allowed when caller opts out (used by
            # plan_trim_all after policy_from_env already clamped).
            plan = plan_trim(
                tmp.name, max_age_seconds=60, enforce_floor=False,
            )
            self.assertEqual(plan.total_rows, 0)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


# ---- policy_from_env (PR 4) ----------------------------------------------


class TestPolicyFromEnv(unittest.TestCase):

    def test_defaults_when_no_env(self):
        policies = policy_from_env(env={})
        by_target = {(p.target_db, p.target_table): p for p in policies}
        self.assertEqual(by_target[("psk",  "spots")].max_age_seconds,
                         24 * 60 * 60)        # default 24 h, as wspr
        self.assertEqual(by_target[("wspr", "spots")].max_age_seconds,
                         24 * 60 * 60)        # default 24 h
        self.assertEqual(by_target[("wspr", "noise")].max_age_seconds,
                         24 * 60 * 60)
        self.assertEqual(
            by_target[("superdarn", "detections")].max_age_seconds,
            30 * 24 * 60 * 60)                # default 30 days
        self.assertEqual(by_target[("hfdl", "spots")].max_age_seconds,
                         7 * 24 * 60 * 60)    # default 7 days
        self.assertEqual(by_target[("codar", "spots")].max_age_seconds,
                         7 * 24 * 60 * 60)    # default 7 days
        for p in policies:
            self.assertEqual(p.source, "default")

    def test_psk_spots_outlast_a_link_outage_like_wspr(self):
        # Under server-merge the uploader deletes a psk row once the
        # server acks it, so any row still in the sink is unsent.  A
        # 60-min trim deleted every FT8/FT4 spot of KC4AAA-2's 5-hour
        # satellite gap on 2026-12-10.  psk must keep unsent spots as
        # long as wspr does.
        policies = policy_from_env(env={})
        by_target = {(p.target_db, p.target_table): p for p in policies}
        self.assertGreaterEqual(
            by_target[("psk", "spots")].max_age_seconds,
            by_target[("wspr", "spots")].max_age_seconds)

    def test_psk_env_override_applies(self):
        policies = policy_from_env(env={"PSK_RETENTION_MIN": "120"})
        psk = [p for p in policies if (p.target_db, p.target_table)
               == ("psk", "spots")][0]
        self.assertEqual(psk.max_age_seconds, 120 * 60)
        self.assertEqual(psk.source, "env:PSK_RETENTION_MIN")

    def test_wspr_env_overrides_apply_to_both_spots_and_noise(self):
        policies = policy_from_env(env={"WSPR_RETENTION_MIN": "180"})
        wspr = [p for p in policies if p.target_db == "wspr"]
        for p in wspr:
            self.assertEqual(p.max_age_seconds, 180 * 60)
            self.assertEqual(p.source, "env:WSPR_RETENTION_MIN")

    def test_below_floor_clamps_up(self):
        # PSK retention of 10 min must be clamped to the 30-min floor.
        policies = policy_from_env(env={"PSK_RETENTION_MIN": "10"})
        psk = [p for p in policies if (p.target_db, p.target_table)
               == ("psk", "spots")][0]
        self.assertEqual(psk.max_age_seconds, 30 * 60)
        self.assertIn("clamped to floor", psk.source)

    def test_zero_or_negative_env_falls_back_to_default(self):
        policies = policy_from_env(env={"PSK_RETENTION_MIN": "0"})
        psk = [p for p in policies if (p.target_db, p.target_table)
               == ("psk", "spots")][0]
        # 0 means "use default" (24 h), which is above the floor.
        self.assertEqual(psk.max_age_seconds, 24 * 60 * 60)

    def test_superdarn_env_override_applies(self):
        policies = policy_from_env(env={"SUPERDARN_RETENTION_MIN": "1440"})
        sd = [p for p in policies if (p.target_db, p.target_table)
              == ("superdarn", "detections")][0]
        self.assertEqual(sd.max_age_seconds, 1440 * 60)
        self.assertEqual(sd.source, "env:SUPERDARN_RETENTION_MIN")

    def test_hfdl_env_override_applies(self):
        policies = policy_from_env(env={"HFDL_RETENTION_MIN": "1440"})
        hf = [p for p in policies if (p.target_db, p.target_table)
              == ("hfdl", "spots")][0]
        self.assertEqual(hf.max_age_seconds, 1440 * 60)
        self.assertEqual(hf.source, "env:HFDL_RETENTION_MIN")

    def test_codar_env_override_applies(self):
        policies = policy_from_env(env={"CODAR_RETENTION_MIN": "1440"})
        cs = [p for p in policies if (p.target_db, p.target_table)
              == ("codar", "spots")][0]
        self.assertEqual(cs.max_age_seconds, 1440 * 60)
        self.assertEqual(cs.source, "env:CODAR_RETENTION_MIN")

    def test_hfdl_probe_tables_keep_three_days(self):
        policies = policy_from_env(env={})
        by_target = {(p.target_db, p.target_table): p for p in policies}
        for tbl in ("hfdl_frame", "hfdl_heard", "hfdl_listen"):
            p = by_target[("sigmondb", tbl)]
            self.assertEqual(p.max_age_seconds, 4320 * 60)
            self.assertEqual(p.source, "default")

    def test_station_status_keeps_one_day(self):
        policies = policy_from_env(env={})
        by_target = {(p.target_db, p.target_table): p for p in policies}
        p = by_target[("sigmondb", "station_status")]
        self.assertEqual(p.max_age_seconds, 1440 * 60)
        self.assertEqual(p.source, "default")

    def test_hfdl_probe_env_override_applies_to_all_three(self):
        policies = policy_from_env(env={"HFDL_PROBE_RETENTION_MIN": "60"})
        by_target = {(p.target_db, p.target_table): p for p in policies}
        for tbl in ("hfdl_frame", "hfdl_heard", "hfdl_listen"):
            p = by_target[("sigmondb", tbl)]
            self.assertEqual(p.max_age_seconds, 60 * 60)
            self.assertEqual(p.source, "env:HFDL_PROBE_RETENTION_MIN")

    def test_arrival_and_capture_stay_untrimmed(self):
        policies = policy_from_env(env={})
        targets = {(p.target_db, p.target_table) for p in policies}
        self.assertNotIn(("sigmondb", "arrival"), targets)
        self.assertNotIn(("sigmondb", "capture"), targets)

    def test_garbage_env_falls_back_to_default(self):
        policies = policy_from_env(env={"PSK_RETENTION_MIN": "tomorrow"})
        psk = [p for p in policies if (p.target_db, p.target_table)
               == ("psk", "spots")][0]
        self.assertEqual(psk.max_age_seconds, 24 * 60 * 60)


# ---- plan_trim_all + execute_trim_all (PR 4) -----------------------------


class TestPlanTrimAll(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".db")
        self.tmp.close()
        self.db_path = self.tmp.name
        self.now = datetime(2026, 5, 18, 12, 0, 0, tzinfo=timezone.utc)
        self.now_fn = lambda: self.now
        conn = _seed_db(self.db_path)
        # Four psk rows: two old (30h, 26h: beyond the 24h default), one
        # held through a 5-hour link outage (must survive), one fresh.
        _insert(conn, target_db="psk",  target_table="spots",
                queued_at=self.now - timedelta(hours=30))
        _insert(conn, target_db="psk",  target_table="spots",
                queued_at=self.now - timedelta(hours=26))
        _insert(conn, target_db="psk",  target_table="spots",
                queued_at=self.now - timedelta(hours=5))
        _insert(conn, target_db="psk",  target_table="spots",
                queued_at=self.now - timedelta(minutes=10))
        # Two wspr rows: one old (48h, beyond 24h default), one fresh (1h).
        _insert(conn, target_db="wspr", target_table="spots",
                queued_at=self.now - timedelta(hours=48))
        _insert(conn, target_db="wspr", target_table="spots",
                queued_at=self.now - timedelta(hours=1))
        conn.close()

    def tearDown(self):
        Path(self.db_path).unlink(missing_ok=True)

    def test_default_policies_plan_correct_per_target(self):
        # With defaults: psk=24h, wspr=24h. Two psk rows are >24h old
        # (the 5h outage row stays), one wspr row is >24h old.
        plans = plan_trim_all(
            self.db_path,
            policies=policy_from_env(env={}),
            now_fn=self.now_fn,
        )
        by_target = {(pp.policy.target_db, pp.policy.target_table): pp
                     for pp in plans}
        self.assertEqual(by_target[("psk", "spots")].plan.total_rows, 2)
        self.assertEqual(by_target[("wspr", "spots")].plan.total_rows, 1)
        # wspr.noise has no rows in this fixture → empty plan.
        self.assertEqual(by_target[("wspr", "noise")].plan.total_rows, 0)

    def test_execute_all_deletes_per_policy(self):
        plans = plan_trim_all(
            self.db_path,
            policies=policy_from_env(env={}),
            now_fn=self.now_fn,
        )
        for pp in plans:
            pp.plan.confirmed = True
        reports = execute_trim_all(plans)
        deleted = {(pol.target_db, pol.target_table): rep.rows_deleted
                   for pol, rep in reports}
        self.assertEqual(deleted[("psk", "spots")], 2)
        self.assertEqual(deleted[("wspr", "spots")], 1)
        self.assertEqual(deleted[("wspr", "noise")], 0)

    def test_execute_all_unconfirmed_raises(self):
        plans = plan_trim_all(
            self.db_path,
            policies=policy_from_env(env={}),
            now_fn=self.now_fn,
        )
        with self.assertRaises(NotConfirmed):
            execute_trim_all(plans)


if __name__ == "__main__":
    unittest.main()
