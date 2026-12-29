"""Which sink rows hs-uploader has shipped -- so the trim never deletes the rest.

The sink (``/var/lib/sigmond/sink.db``, table ``pending_uploads``) is read by
hs-uploader pipelines.  Some sources delete a row once it is acked; others keep
it and only move a cursor: ``wspr_cycle`` (WSPR spots, noise and, with
``include_psk``, FT spots) never deletes, and a ``sqlite`` source with
``delete_on_commit = false`` keeps its rows for a second consumer.  For those,
the only record of "shipped" is the pipeline's cursor in hs-uploader's
``watermarks.db``.

KC4AAA-2 (South Pole, 2026-12-10): a 5-hour satellite gap, and the age trim
deleted every FT spot decoded during it before it could ship.  Rob's rule
(2026-12-15): a row a pipeline consumes is deletable only once EVERY consuming
pipeline's cursor has passed it.  Rows nothing consumes keep the plain age trim.

What this module reads, read-only, and how it mirrors hs-uploader
(sources/sqlite.py, sources/wspr_cycle.py, watermark/sqlite.py):

* the manifest ``/etc/hs-uploader/pipelines.toml`` plus ``pipelines.d/*.toml``,
  ``[[pipeline]]`` entries with a ``source`` table;
* ``sqlite`` source: consumes (database, table), source_id
  ``sqlite:<db>.<table>`` or ``sqlite:<db>.<table>@<producer>[/<radiod_id>]``;
  its cursor is the last shipped row id (ASCII decimal);
* ``wspr_cycle`` source: consumes wspr.spots, wspr.noise and (include_psk)
  psk.spots, source_id ``sqlite:wspr.cycle``; its cursor is the last shipped
  cycle time, compared against ``json_extract(payload_json, '$.time')``;
* one ``watermarks`` row per (source_id, dest_id, table): two pipelines with the
  same source_id (two transports) each need their own cursor past the row.

Everything uncertain errs towards KEEPING rows: a consumer with no cursor yet,
an unreadable watermarks.db, or an unreadable manifest that exists.  The space
cap (storage_trim.enforce_space_cap) is what bounds a queue that cannot ship.
A row marked ``local = 1`` is never shipped by any source (hs-uploader
``_local_rows``), so it keeps the age trim.
"""

# Docs: docs/operator/troubleshooting.md#uploads-pending-and-growing
from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

try:
    import tomllib
except ImportError:                      # pragma: no cover - py<3.11
    tomllib = None  # type: ignore[assignment]

MANIFEST_PATH = "/etc/hs-uploader/pipelines.toml"
WATERMARKS_PATH = "/var/lib/hs-uploader/watermarks.db"
CYCLE_SOURCE_ID = "sqlite:wspr.cycle"
CYCLE_TARGETS = (("wspr", "spots"), ("wspr", "noise"))


@dataclass(frozen=True)
class Consumer:
    """One pipeline reading one sink target."""
    target_db: str
    target_table: str
    source_id: str
    kind: str                       # "id" (sqlite) or "time" (wspr_cycle)
    producer: Optional[str] = None
    radiod_id: Optional[str] = None


def _pipelines(manifest: Path) -> Optional[List[dict]]:
    """The [[pipeline]] entries, or None when the manifest exists but cannot
    be read (callers then protect every row).  A missing manifest is []."""
    files = []
    if manifest.exists():
        files.append(manifest)
    d = manifest.parent / "pipelines.d"
    if d.is_dir():
        files += sorted(p for p in d.iterdir()
                        if p.name.endswith(".toml") and not p.name.startswith("."))
    out: List[dict] = []
    for f in files:
        try:
            doc = tomllib.loads(f.read_text())
        except Exception:
            return None
        out += [p for p in doc.get("pipeline") or [] if isinstance(p, dict)]
    return out


def consumers_from(pipelines: List[dict]) -> List[Consumer]:
    out: List[Consumer] = []
    for p in pipelines:
        src = p.get("source") or {}
        kind = str(src.get("type", "")).strip().lower()
        if kind == "sqlite" and src.get("database") and src.get("table"):
            db, tbl = str(src["database"]), str(src["table"])
            producer = src.get("producer")
            radiod = src.get("radiod_id")
            sid = f"sqlite:{db}.{tbl}"
            if producer is not None:
                sid += f"@{producer}"
                if radiod is not None:
                    sid += f"/{radiod}"
            out.append(Consumer(db, tbl, sid, "id",
                                str(producer) if producer is not None else None,
                                str(radiod) if radiod is not None else None))
        elif kind == "wspr_cycle":
            targets = list(CYCLE_TARGETS)
            if src.get("include_psk"):
                targets.append(("psk", "spots"))
            for db, tbl in targets:
                out.append(Consumer(db, tbl, CYCLE_SOURCE_ID, "time"))
    return out


def _cursors(watermarks: Path) -> Optional[Dict[str, List[str]]]:
    """source_id -> every cursor recorded for it, or None when unreadable."""
    if not watermarks.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{watermarks}?mode=ro", uri=True, timeout=10.0)
        try:
            rows = conn.execute("SELECT source_id, cursor FROM watermarks").fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    out: Dict[str, List[str]] = defaultdict(list)
    for sid, cur in rows:
        if isinstance(cur, (bytes, bytearray, memoryview)):
            try:
                cur = bytes(cur).decode("ascii")
            except UnicodeDecodeError:
                continue
        if cur:
            out[str(sid)].append(str(cur))
    return dict(out)


@dataclass
class ShippedGuard:
    """Answers "may this row be deleted by age?" as one SQL clause."""
    consumers: List[Consumer] = field(default_factory=list)
    cursors: Optional[Dict[str, List[str]]] = None     # None: unreadable
    protect_all: bool = False                           # manifest unreadable

    @classmethod
    def load(cls, manifest: str = MANIFEST_PATH,
             watermarks: str = WATERMARKS_PATH) -> "ShippedGuard":
        pipes = _pipelines(Path(manifest))
        if pipes is None:
            return cls([], None, protect_all=True)
        return cls(consumers_from(pipes), _cursors(Path(watermarks)))

    def consumes(self, db: str, table: str) -> bool:
        return any(c.target_db == db and c.target_table == table
                   for c in self.consumers)

    def targets(self) -> List[Tuple[str, str]]:
        seen: List[Tuple[str, str]] = []
        for c in self.consumers:
            if (c.target_db, c.target_table) not in seen:
                seen.append((c.target_db, c.target_table))
        return seen

    def _group_ok(self, group: List[Consumer]) -> Tuple[str, list]:
        """SQL true when every pipeline in this same-source_id group has
        shipped the row (or the row is outside the group's scope)."""
        c0 = group[0]
        scope, sp = [], []
        if c0.producer is not None:
            scope.append("producer = ?")
            sp.append(c0.producer)
        recs = (self.cursors or {}).get(c0.source_id, [])
        if self.cursors is None or len(recs) < len(group):
            passed, pp = "0", []        # some pipeline has no cursor: keep
        elif c0.kind == "id":
            try:
                floor = min(int(r) for r in recs)
            except ValueError:
                return ("NOT (" + " AND ".join(scope) + ")" if scope else "0"), sp
            passed, pp = "id <= ?", [floor]
        else:
            passed, pp = "json_extract(payload_json, '$.time') <= ?", [min(recs)]
        if scope:
            return f"(NOT ({' AND '.join(scope)}) OR {passed})", sp + pp
        return passed, pp

    def shipped_clause(self, db: str, table: str) -> Tuple[str, list]:
        """SQL true for a row of (db, table) that every consumer has shipped."""
        groups: Dict[str, List[Consumer]] = defaultdict(list)
        for c in self.consumers:
            if c.target_db == db and c.target_table == table:
                groups[c.source_id].append(c)
        parts, params = [], []
        for g in groups.values():
            s, p = self._group_ok(g)
            parts.append(f"({s})")
            params += p
        return (" AND ".join(parts) if parts else "1"), params

    def deletable_clause(self, local_column: bool = True) -> Tuple[str, list]:
        """SQL true for a row the age trim may delete: its target has no
        consumer, every consumer has shipped it, or it is a local row."""
        if self.protect_all:
            return ("local = 1" if local_column else "0"), []
        excl, params = [], []
        for db, tbl in self.targets():
            s, p = self.shipped_clause(db, tbl)
            excl.append(f"(target_db = ? AND target_table = ? AND NOT ({s}))")
            params += [db, tbl] + p
        if not excl:
            return "1", []
        clause = "NOT (" + " OR ".join(excl) + ")"
        if local_column:
            clause = f"(local = 1 OR {clause})"
        return clause, params

    def unshipped_targets(self) -> List[Tuple[str, str]]:
        return self.targets()


def has_local_column(conn: sqlite3.Connection) -> bool:
    try:
        return "local" in {r[1] for r in conn.execute("PRAGMA table_info(pending_uploads)")}
    except sqlite3.Error:
        return False
