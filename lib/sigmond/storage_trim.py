"""SQLite sink janitor.

The sink (``/var/lib/sigmond/sink.db``) is a FIFO queue: producers
append rows; hs-uploader drains them and ``commit()`` deletes acked
rows.  If a producer has no consumer wired (currently hfdl.spots and
timestd.events on bee1 — no external upload destination is configured
for them), nothing ever deletes their rows and the queue grows
unbounded.

This module provides a TTL-based DELETE: rows older than a given
``max_age`` are removed -- but never a row an hs-uploader pipeline still
has to ship (sigmond.sink_shipped: the row is behind some consuming
pipeline's watermark).  Rows nothing consumes keep the plain age trim.
KC4AAA-2, 2026-12-10: the age trim deleted every FT spot decoded during a
5-hour satellite gap before it could ship.  Since 2026-12-15 (Rob) the
queue is bounded by size instead: ``enforce_space_cap`` drops shipped rows
first and, only past SINK_MAX_MB, the oldest unshipped ones, logged at
WARNING and recorded for `smd doctor` (sink-dropped-unshipped).

Same shape as ``sigmond.storage_migrate``:

* ``plan_trim()`` is pure — it inspects the sink and returns a
  ``TrimPlan`` describing what would be deleted.  Safe to call as
  any user that can read sink.db.
* ``execute_trim()`` does the destructive DELETE, requires
  ``plan.confirmed = True`` (set only after ``--yes``).
* Pluggable ``opener`` callable so tests can substitute a fake
  connection without touching the filesystem.

The CLI verb (``smd admin storage trim``) is in ``bin/smd``; this module
stays library-only so the same logic is unit-testable + reusable.
"""

# Docs: docs/operator/troubleshooting.md#uploads-pending-and-growing, docs/operator/day-2.md
from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple


DEFAULT_DB_PATH = "/var/lib/sigmond/sink.db"

log = logging.getLogger(__name__)

# Between two delete batches.  SQLite's waiting writers poll rather than
# queue, so back-to-back transactions could still starve them.
PAUSE_S = 0.02

# The space cap (Rob, 2026-12-15): an unshipped row is never trimmed by age;
# the queue is bounded by size instead.  A busy station queues ~60k FT rows a
# day plus a few thousand WSPR/noise rows, so a week-long outage stays well under
# the cap.  Four busy receivers on one host queue ~5 GB a day (KFS-MAIN,
# 2027-01-02): there, set PSK_RETENTION_MIN and WSPR_RETENTION_MIN to a few hours.
# SINK_MAX_MB overrides.  Past the cap, shipped rows go first, then the oldest
# unshipped ones, loudly, and the drop is recorded for `smd doctor`.
DEFAULT_SINK_MAX_MB = 2048
DROP_RECORD_PATH = "/var/lib/sigmond/sink-dropped.json"

# Floor for any retention window applied via this module.  Below this,
# the local SQLite sink stops serving its second-consumer role (a
# near-real-time spot store that other tools — e.g. Andrew Roland's
# scrapers, sigmond watchers — can query).  The number is conservative
# on purpose: a misconfigured 1-minute retention would silently strand
# rows the uploader hadn't shipped yet.  Operators who genuinely want
# tighter cleanup must set TRIM_MIN_FLOOR_SECONDS in the environment.
DEFAULT_MIN_RETENTION_SECONDS = 30 * 60


def min_retention_seconds(env: Optional[dict] = None) -> float:
    """Resolve the per-host minimum retention floor.

    Default is 30 min (DEFAULT_MIN_RETENTION_SECONDS).  Override via
    ``TRIM_MIN_FLOOR_SECONDS`` (env var, integer seconds).  Returns the
    default on any parse failure — the floor is a safety property, so
    a typo must never silently shrink it to zero.
    """
    e = env if env is not None else os.environ
    raw = (e.get("TRIM_MIN_FLOOR_SECONDS") or "").strip()
    if not raw:
        return float(DEFAULT_MIN_RETENTION_SECONDS)
    try:
        v = float(raw)
        return v if v > 0 else float(DEFAULT_MIN_RETENTION_SECONDS)
    except ValueError:
        return float(DEFAULT_MIN_RETENTION_SECONDS)


class RetentionTooShort(ValueError):
    """Raised when a caller asks for a retention below the min floor."""


# Per-target retention defaults (in minutes), used by `policy_from_env`
# when no env override is present.  Operators with different needs can
# bump any of these by setting the matching env var; the floor still
# applies post-resolution.
#
#   psk.spots   — FT8/FT4 spots from psk-recorder.  24 h, as wspr.  The
#                 uploader ships psk rows with the wspr cycle and deletes
#                 each row once the server acks it, so a row still here is
#                 unsent.  The old 60-min default deleted every spot of a
#                 link outage longer than an hour (KC4AAA-2, 2026-12-10).
#   wspr.spots  — WSPR spots from wspr-recorder.  Longer (24h) because
#                 the verifier's cross-server diff currently needs that
#                 window to catch wd20-style backlog catch-ups.
#   superdarn.detections — no hs-uploader transport wired yet (VT egress
#                 pending), so rows queue with nothing to drain them.
#                 30 days bounds the growth; when a transport does land
#                 it will start_at="now", so aged rows have archive
#                 value only, never delivery value.
#   hfdl.spots  — dumphfdl frames from hfdl-recorder.  No hs-uploader
#                 transport reads them; dumphfdl ships its own copy to
#                 airframes.io where the operator enables it.  The sink
#                 keeps a local archive: 7 days at ~14k rows/day bounds
#                 it while covering a week of propagation lookback.
#   codar.spots — codar-sounder's additive per-peak rows (CONTRACT §17).
#                 No hs-uploader transport reads them; CODAR reaches wd30
#                 as sigmondb.capture/arrival rows instead.  7 days at
#                 ~6k rows/day bounds them (AB4EJ held 31k from 5 days).
#   sigmondb.hfdl_frame / hfdl_heard / hfdl_listen — hfdl probe rows:
#                 shipped within minutes by the three hfdl-sigmondb
#                 pipelines; three days rides out an uploader or network
#                 outage over a weekend.  A station hears ~300,000 rows a
#                 day.  The trim keys on queued_at.  sigmondb.arrival and
#                 sigmondb.capture stay untrimmed.
#   timestd.events — no external consumer wired today; the sink is the
#                 archive.  Operators choose how long to keep before
#                 truncating.
_DEFAULT_RETENTION_MINUTES: Dict[Tuple[str, str], int] = {
    ("psk",  "spots"):  24 * 60,
    ("wspr", "spots"):  24 * 60,
    ("wspr", "noise"):  24 * 60,
    ("superdarn", "detections"):  30 * 24 * 60,
    ("hfdl", "spots"):  7 * 24 * 60,
    ("codar", "spots"):  7 * 24 * 60,
    ("sigmondb", "hfdl_frame"):   3 * 24 * 60,
    ("sigmondb", "hfdl_heard"):   3 * 24 * 60,
    ("sigmondb", "hfdl_listen"):  3 * 24 * 60,
    ("sigmondb", "station_status"):  24 * 60,
}

_ENV_OVERRIDES: Dict[Tuple[str, str], str] = {
    ("psk",  "spots"):  "PSK_RETENTION_MIN",
    ("wspr", "spots"):  "WSPR_RETENTION_MIN",
    ("wspr", "noise"):  "WSPR_RETENTION_MIN",
    ("superdarn", "detections"):  "SUPERDARN_RETENTION_MIN",
    ("hfdl", "spots"):  "HFDL_RETENTION_MIN",
    ("codar", "spots"):  "CODAR_RETENTION_MIN",
    ("sigmondb", "hfdl_frame"):   "HFDL_PROBE_RETENTION_MIN",
    ("sigmondb", "hfdl_heard"):   "HFDL_PROBE_RETENTION_MIN",
    ("sigmondb", "hfdl_listen"):  "HFDL_PROBE_RETENTION_MIN",
}


@dataclass
class RetentionPolicy:
    """Resolved per-target retention plan, ready for plan_trim()."""
    target_db: str
    target_table: str
    max_age_seconds: float
    source: str  # "env:VARNAME" or "default" — for human-readable reporting


def policy_from_env(env: Optional[dict] = None,
                    *,
                    floor_seconds: Optional[float] = None,
                    ) -> List[RetentionPolicy]:
    """Build the retention-policy list from env vars + module defaults.

    Each entry pins one (target_db, target_table) to a max-age in
    seconds.  Env overrides take an integer minute count:

        PSK_RETENTION_MIN=120    # 2 h, applies to psk.spots
        WSPR_RETENTION_MIN=2880  # 48 h, applies to wspr.spots + wspr.noise

    Values below the floor are clamped UP to the floor; the
    ``source`` field on the returned policy records both the env var
    and the clamp ("env:PSK_RETENTION_MIN (clamped to floor)") so
    `smd admin storage trim --all` can surface the clamp to the operator.
    """
    e = env if env is not None else os.environ
    floor = floor_seconds if floor_seconds is not None else min_retention_seconds(e)
    out: List[RetentionPolicy] = []
    for (db, tbl), default_min in _DEFAULT_RETENTION_MINUTES.items():
        env_var = _ENV_OVERRIDES.get((db, tbl))
        raw = (e.get(env_var) or "").strip() if env_var else ""
        source = "default"
        if raw:
            try:
                minutes = float(raw)
                if minutes > 0:
                    source = f"env:{env_var}"
                    seconds = minutes * 60.0
                else:
                    seconds = default_min * 60.0
            except ValueError:
                seconds = default_min * 60.0
        else:
            seconds = default_min * 60.0
        if seconds < floor:
            source = f"{source} (clamped to floor {int(floor)}s)"
            seconds = floor
        out.append(RetentionPolicy(
            target_db=db,
            target_table=tbl,
            max_age_seconds=seconds,
            source=source,
        ))
    return out


class NotConfirmed(Exception):
    """Raised when execute_trim is called without plan.confirmed=True."""


@dataclass
class TrimPlan:
    """Concrete description of what `execute_trim` would delete."""

    db_path: str
    cutoff_iso: str
    # [(target_db, target_table, row_count), ...] for rows older than cutoff.
    # Grouped + ordered by (target_db, target_table) for stable display.
    rows_per_target: List[Tuple[str, str, int]] = field(default_factory=list)
    # Optional filters narrowing the DELETE.  When set, only rows
    # matching ALL set filters are eligible.  None means "any value".
    # Used by operators who want different TTLs per producer — e.g.,
    # hfdl gets 24 h (live-shipped to airframes.io by dumphfdl, the
    # SQLite copy is just a local archive) while timestd.events
    # retains for the science archive's lifetime.
    target_db: Optional[str] = None
    target_table: Optional[str] = None
    confirmed: bool = False

    @property
    def total_rows(self) -> int:
        return sum(n for _, _, n in self.rows_per_target)

    @property
    def is_empty(self) -> bool:
        return self.total_rows == 0


@dataclass
class TrimReport:
    rows_deleted: int = 0
    errors: List[str] = field(default_factory=list)


Opener = Callable[[str], sqlite3.Connection]


def _default_opener(path: str) -> sqlite3.Connection:
    return sqlite3.connect(path, timeout=30.0)


def plan_trim(
    db_path: str,
    max_age_seconds: float,
    *,
    target_db: Optional[str] = None,
    target_table: Optional[str] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
    opener: Optional[Opener] = None,
    enforce_floor: bool = True,
    guard=None,
    floor_seconds: Optional[float] = None,
) -> TrimPlan:
    """Inspect `db_path` and report rows with `queued_at < now - max_age`.

    Optional filters narrow the eligible set:
      - ``target_db`` ("hfdl", "timestd", "psk", ...) restricts the
        DELETE to one logical sink.  Operators set this when they
        want different TTLs per producer.
      - ``target_table`` further narrows within a target_db.

    Empty plan when:
    - the sink db doesn't exist (no producer has flushed)
    - the pending_uploads table doesn't exist (same — first-flush race)
    - the sink db is unreadable to this user
    - no rows match the cutoff under the active filters

    None of these are errors at the planning layer; a `TrimPlan` with
    no rows means "nothing to do" and `execute_trim` becomes a no-op.
    """
    now_fn = now_fn or (lambda: datetime.now(timezone.utc))
    opener = opener or _default_opener
    if enforce_floor:
        floor = floor_seconds if floor_seconds is not None else min_retention_seconds()
        if max_age_seconds < floor:
            raise RetentionTooShort(
                f"max_age_seconds={max_age_seconds:.0f}s is below the "
                f"min retention floor ({int(floor)}s = {int(floor/60)}min). "
                f"Override with TRIM_MIN_FLOOR_SECONDS, or pass "
                f"enforce_floor=False if you know what you're doing."
            )
    cutoff_dt = now_fn() - timedelta(seconds=max_age_seconds)
    cutoff_iso = cutoff_dt.isoformat()
    plan = TrimPlan(
        db_path=db_path,
        cutoff_iso=cutoff_iso,
        target_db=target_db,
        target_table=target_table,
    )
    try:
        conn = opener(db_path)
    except (sqlite3.OperationalError, sqlite3.DatabaseError, OSError):
        return plan
    try:
        clauses = ["queued_at < ?"]
        params: list = [cutoff_iso]
        if target_db is not None:
            clauses.append("target_db = ?")
            params.append(target_db)
        if target_table is not None:
            clauses.append("target_table = ?")
            params.append(target_table)
        gsql, gparams = _guard_clause(conn, guard)
        clauses.append(gsql)
        params += gparams
        where = " AND ".join(clauses)
        cur = conn.execute(
            f"SELECT target_db, target_table, COUNT(*) "
            f"FROM pending_uploads "
            f"WHERE {where} "
            f"GROUP BY target_db, target_table "
            f"ORDER BY target_db, target_table",
            params,
        )
        plan.rows_per_target = [
            (str(db), str(tbl), int(n)) for db, tbl, n in cur.fetchall()
        ]
    except sqlite3.OperationalError:
        # pending_uploads doesn't exist yet — first-flush race; treat
        # as empty plan, not an error.
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return plan


def execute_trim(
    plan: TrimPlan,
    *,
    opener: Optional[Opener] = None,
    guard=None,
) -> TrimReport:
    """Apply the plan: DELETE rows with `queued_at < plan.cutoff_iso`.

    Requires `plan.confirmed = True`; raise `NotConfirmed` otherwise so
    a forgotten `--yes` doesn't silently destroy data.  Idempotent: a
    second call with the same plan deletes 0 rows.

    Failures (sink unreadable, transient lock, etc.) are recorded on
    the report rather than raised — the caller can decide whether a
    partial trim is OK.
    """
    if not plan.confirmed:
        raise NotConfirmed(
            "execute_trim refused: plan.confirmed=False. Set "
            "plan.confirmed=True only after operator approval (smd "
            "storage trim requires --yes)."
        )
    report = TrimReport()
    if plan.is_empty:
        return report
    opener = opener or _default_opener
    conn: Optional[sqlite3.Connection] = None
    clauses = ["queued_at < ?"]
    params: list = [plan.cutoff_iso]
    if plan.target_db is not None:
        clauses.append("target_db = ?")
        params.append(plan.target_db)
    if plan.target_table is not None:
        clauses.append("target_table = ?")
        params.append(plan.target_table)
    where = " AND ".join(clauses)
    # Look first, then delete by id in small transactions.  Looking takes no
    # write lock, so the recorders and hs-uploader keep writing while it
    # scans.  A DELETE that looks for its own rows holds the lock for the
    # whole scan: on B4's 1.9 GB sink (2026-12-16) that outlasted the
    # writers' busy timeout ("database is locked", 79 times in 24 h).
    # Ids are AUTOINCREMENT, so a row hs-uploader takes meanwhile is simply
    # gone; its id never names another row.
    #
    # Small commits also let the auto-checkpoint recycle the WAL: one
    # 12.8M-row transaction wrote a 13.6 GB WAL and filled B4's disk
    # (2026-07-23).  A long trim also shrinks the WAL file every LOOK_ROWS
    # (busy is fine -- the next one catches up); a short one leaves it alone,
    # because that checkpoint locks writers out too.
    LOOK_ROWS, DELETE_ROWS = 100_000, 500
    try:
        conn = opener(plan.db_path)
        gsql, gparams = _guard_clause(conn, guard)
        where = f"{where} AND {gsql}"
        params = [*params, *gparams]
        last_id = -1
        while True:
            ids = conn.execute(
                f"SELECT id FROM pending_uploads WHERE {where} AND id > ? "
                f"ORDER BY id LIMIT ?", [*params, last_id, LOOK_ROWS]).fetchall()
            for i in range(0, len(ids), DELETE_ROWS):
                with conn:
                    cur = conn.executemany(
                        "DELETE FROM pending_uploads WHERE id = ?",
                        ids[i:i + DELETE_ROWS])
                report.rows_deleted += int(cur.rowcount)
                time.sleep(PAUSE_S)
            if len(ids) < LOOK_ROWS:
                break
            last_id = ids[-1][0]
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
    except Exception as exc:
        report.errors.append(f"DELETE on {plan.db_path}: {exc}")
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    return report


@dataclass
class PolicyPlan:
    """One resolved policy paired with its planned trim."""
    policy: RetentionPolicy
    plan: TrimPlan


def plan_trim_all(
    db_path: str,
    *,
    policies: Optional[List[RetentionPolicy]] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
    opener: Optional[Opener] = None,
    guard=None,
) -> List[PolicyPlan]:
    """Walk every retention policy and plan a per-(db,table) trim.

    Returns one PolicyPlan per policy, in the order policies were
    given (or the env-derived default order).  Empty plans are kept —
    they're still operationally interesting ("no rows to trim for
    psk.spots — uploader is keeping up").
    """
    policies = policies if policies is not None else policy_from_env()
    guard = guard if guard is not None else load_guard()
    out: List[PolicyPlan] = []
    for pol in policies:
        plan = plan_trim(
            db_path,
            pol.max_age_seconds,
            target_db=pol.target_db,
            target_table=pol.target_table,
            now_fn=now_fn,
            opener=opener,
            # policy_from_env already clamped; don't double-enforce.
            enforce_floor=False,
            guard=guard,
        )
        out.append(PolicyPlan(policy=pol, plan=plan))
    return out


def execute_trim_all(
    policy_plans: List[PolicyPlan],
    *,
    opener: Optional[Opener] = None,
    guard=None,
) -> List[Tuple[RetentionPolicy, TrimReport]]:
    """Execute every plan in `policy_plans` and return per-policy reports.

    Each ``plan.confirmed`` must already be True (the CLI sets it after
    ``--yes``).  Any single un-confirmed plan raises ``NotConfirmed``
    immediately — no partial execution.
    """
    out: List[Tuple[RetentionPolicy, TrimReport]] = []
    guard = guard if guard is not None else load_guard()
    for pp in policy_plans:
        report = execute_trim(pp.plan, opener=opener, guard=guard)
        out.append((pp.policy, report))
    return out


# ---- the shipped guard and the space cap ---------------------------------


def load_guard():
    """The ShippedGuard for this host's hs-uploader manifest and watermarks."""
    from sigmond.sink_shipped import ShippedGuard
    return ShippedGuard.load()


def _guard_clause(conn: sqlite3.Connection, guard) -> Tuple[str, list]:
    """SQL limiting an age trim to rows no pipeline still has to ship."""
    from sigmond.sink_shipped import has_local_column
    guard = guard if guard is not None else load_guard()
    return guard.deletable_clause(local_column=has_local_column(conn))


def sink_cap_bytes(env: Optional[dict] = None) -> int:
    e = env if env is not None else os.environ
    raw = (e.get("SINK_MAX_MB") or "").strip()
    try:
        mb = float(raw) if raw else DEFAULT_SINK_MAX_MB
    except ValueError:
        mb = DEFAULT_SINK_MAX_MB
    return int(max(mb, 1) * 1024 * 1024)


def sink_used_bytes(db_path: str, opener: Optional[Opener] = None) -> int:
    """Bytes the sink's live pages hold (page_count - freelist_count): a
    DELETE frees pages at once, without a VACUUM shrinking the file."""
    conn = (opener or _default_opener)(db_path)
    try:
        return _used(conn)
    finally:
        conn.close()


@dataclass
class CapReport:
    cap_bytes: int = 0
    used_before: int = 0
    used_after: int = 0
    dropped_shipped: Dict[str, int] = field(default_factory=dict)
    dropped_unshipped: Dict[str, int] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)


def _used(conn) -> int:
    pc = conn.execute("PRAGMA page_count").fetchone()[0]
    fl = conn.execute("PRAGMA freelist_count").fetchone()[0]
    ps = conn.execute("PRAGMA page_size").fetchone()[0]
    return (pc - fl) * ps


def _drop_oldest(conn, cap: int, rep: CapReport, clause: Callable[[], Tuple[str, list]],
                 *, shipped_only: bool, batch: int = 500) -> None:
    """Delete rows in queue order, ``batch`` at a time, until under ``cap``.

    Walks the primary key once.  Ids are AUTOINCREMENT, so id order is the order
    rows were queued; ordering by queued_at, which has no index, read and sorted
    the whole sink for every batch (KFS-MAIN, 2026-12-31: 33 h on a 9.5 GB sink,
    slower than the recorders filled it).

    ``clause`` is asked again for every batch: hs-uploader keeps shipping during
    a pass, and a row it has just shipped must not be reported as never uploaded.
    """
    last_id, batches = -1, 0
    while _used(conn) > cap:
        shipped, params = clause()
        where = f"id > ? AND ({shipped})" if shipped_only else "id > ?"
        args = [*params, last_id, *(params if shipped_only else []), batch]
        rows = conn.execute(
            f"SELECT id, target_db, target_table, ({shipped}) FROM pending_uploads "
            f"WHERE {where} ORDER BY id LIMIT ?", args).fetchall()
        if not rows:
            return
        with conn:
            conn.executemany("DELETE FROM pending_uploads WHERE id = ?",
                             [(r[0],) for r in rows])
        for _, db, tbl, was_shipped in rows:
            counts = rep.dropped_shipped if was_shipped else rep.dropped_unshipped
            k = f"{db}.{tbl}"
            counts[k] = counts.get(k, 0) + 1
        last_id = rows[-1][0]
        batches += 1
        if batches % 200 == 0:          # keep the WAL file small, as execute_trim does
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        time.sleep(PAUSE_S)


def enforce_space_cap(
    db_path: str,
    cap_bytes: Optional[int] = None,
    *,
    guard=None,
    opener: Optional[Opener] = None,
    now_fn: Optional[Callable[[], datetime]] = None,
) -> CapReport:
    """Bound the sink by size: past ``cap_bytes``, delete rows already shipped
    (oldest first), then -- only if still over -- the oldest unshipped rows,
    logged at WARNING with per-target counts and recorded in DROP_RECORD_PATH.
    Without ``guard``, hs-uploader's progress is read afresh for every batch."""
    from sigmond.sink_shipped import has_local_column
    cap = int(cap_bytes if cap_bytes is not None else sink_cap_bytes())
    rep = CapReport(cap_bytes=cap)
    if not Path(db_path).exists():
        return rep
    conn = None
    try:
        conn = (opener or _default_opener)(db_path)
        rep.used_before = _used(conn)
        if rep.used_before > cap:
            local = has_local_column(conn)

            def clause() -> Tuple[str, list]:
                g = guard if guard is not None else load_guard()
                return g.deletable_clause(local_column=local)

            # The second walk takes what hs-uploader shipped during the first.
            for shipped_only in (True, True, False):
                _drop_oldest(conn, cap, rep, clause, shipped_only=shipped_only)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        rep.used_after = _used(conn)
    except sqlite3.Error as exc:
        rep.errors.append(f"space cap on {db_path}: {exc}")
    finally:
        if conn is not None:
            conn.close()
    if rep.dropped_unshipped:
        log.warning(
            "sink over its %d MB cap: DROPPED UNSHIPPED rows (never uploaded): %s",
            cap // (1024 * 1024),
            ", ".join(f"{k} {n}" for k, n in sorted(rep.dropped_unshipped.items())))
        now = (now_fn or (lambda: datetime.now(timezone.utc)))()
        try:
            Path(DROP_RECORD_PATH).write_text(json.dumps({
                "at": now.isoformat(), "cap_bytes": cap,
                "dropped_unshipped": rep.dropped_unshipped,
                "dropped_shipped": rep.dropped_shipped}, indent=2) + "\n")
        except OSError as exc:
            rep.errors.append(f"could not record the drop in {DROP_RECORD_PATH}: {exc}")
    return rep


def parse_duration(spec: str) -> float:
    """Parse `30s`, `5m`, `2h`, `7d` (or a bare number = seconds).

    Returns seconds as a float.  Raises ValueError on a malformed
    spec — caller (CLI verb) should surface that to the operator.
    """
    s = spec.strip().lower()
    if not s:
        raise ValueError("empty duration")
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    if s[-1] in units:
        head, suffix = s[:-1], s[-1]
        try:
            value = float(head)
        except ValueError as e:
            raise ValueError(f"invalid number in duration {spec!r}: {e}")
        if value < 0:
            raise ValueError(f"negative duration not allowed: {spec!r}")
        return value * units[suffix]
    # Bare number = seconds.
    try:
        value = float(s)
    except ValueError as e:
        raise ValueError(f"invalid duration {spec!r}: {e}")
    if value < 0:
        raise ValueError(f"negative duration not allowed: {spec!r}")
    return value
