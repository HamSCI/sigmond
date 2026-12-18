"""Tests for sigmond.heartbeat / sigmond.heartbeat_schema.

The station heartbeat exists because eight fleet defects were SILENT while
some metric reported success (see docs/PRODUCER-THREAT-MODEL.md, "Metrics
that lie").  The envelope is therefore assembled only from signals that
cannot lie, every field can say "I don't know", and "nothing measured"
can never render healthy.

Test order in this file is deliberate and mirrors the task brief: the
forbidden-fields test comes FIRST because it is the executable form of
the rule the whole feature exists to enforce.
"""

from unittest import mock
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond import heartbeat, heartbeat_schema
from sigmond.heartbeat import (
    ReaderUnavailable,
    assemble,
    parse_gap_row,
    prune_spool,
    write_tick,
)


NOW = datetime(2026, 8, 20, 14, 5, 6, tzinfo=timezone.utc)

CONFIG = {
    "station": "AC0G-B4",
    "callsign": "AC0G",
    "grid": "EM38ww22",          # deliberately > 6 chars (PII truncation)
    "interval_sec": 300,
}


# ---------------------------------------------------------------------------
# fake readers — a rich, fully-populated, all-VALID host
# ---------------------------------------------------------------------------

def rich_readers(**overrides):
    """Seven readers describing a healthy, richly-instrumented station."""
    readers = {
        "versions": lambda: {"components": {
            "sigmond": "05c2db2", "ka9q-radio": "7fca458",
            "hf-timestd": "deadbee", "hs-uploader": "f5406ca",
        }},
        "manifest": lambda: {
            "present": True,
            "blessed_source": "/etc/sigmond-appliance/manifest.txt",
            "drift": [],
        },
        "timing": lambda: {
            "source": "hf-timestd-authority",
            "t_level_active": "T2",
            "sigma_ns": 12000,
            "t_level_witnesses": ["T2", "T3"],
            "disagreement_flags": [],
            "t6_authority_state": "AUTHORITATIVE",
            "snapshot_age_s": 3.2,
        },
        "gaps": lambda: {
            "row_utc": "2026-08-20T13:00Z",
            "gaps": 0,
            "channel_hours": 6.0,
            "rate": 0.0,
            "row_age_s": 1200.0,
        },
        "integrity": lambda: {"rows": [{
            "kind": "radiod", "radiod": "b4", "ruler_state": "ok",
            "input_shortfall_samples": 0, "zero_blocks": 0,
            "radiod_down_s": 0.0, "floor_samples": 259_200,
            "floor_total": True}]},
        "uploads": lambda: {
            "readable": True,
            "pipelines": [],
            "cursors": [{
                "source_id": "b4", "dest_id": "wd30",
                "table_name": "spots", "last_ack": "2026-08-20T14:00:00Z",
                "cursor_len": 17,
            }],
        },
        "doctor": lambda: (True, []),
        "resources": lambda: {
            "llc": {"available": True, "radiod_occupancy_mib": 3.5},
            "irqs": {"xhci_hcd": {"delta_available": True,
                                  "observed_cores": [12, 13],
                                  "expected_cores": [12, 13],
                                  "per_core_count": [0, 1]}},
            "radiod": {"gaps": 0, "channel_hours": 6.0,
                       "gap_rate_per_channel_hour": 0.0},
            "udp": {"interval_s": 300.0},
        },
    }
    readers.update(overrides)
    return readers


def walk_keys(obj, path=""):
    """Yield (dotted_path, key) for every dict key at any depth."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            here = f"{path}.{k}" if path else str(k)
            yield here, k
            yield from walk_keys(v, here)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            yield from walk_keys(v, f"{path}[{i}]")


# ---------------------------------------------------------------------------
# 1. THE forbidden-fields test — this one is the point of the feature
# ---------------------------------------------------------------------------

FORBIDDEN = (
    "completeness_pct",
    "pending_uploads",
    "pending_count",
    "seconds_detected",
    "mismatched",
    "upload_queue_depth",
)


def test_envelope_carries_no_lying_metric_anywhere_at_any_depth():
    """No counter known to lie may appear as a key at ANY depth.

    Every name in FORBIDDEN produced a WRONG operational conclusion on
    this fleet before it was caught; see docs/PRODUCER-THREAT-MODEL.md
    ("Metrics that lie" table, and "Observability" as a threat class):

      * completeness_pct / samples_written read 100% over dropped
        blocks — radiod zero-fills, the recorder faithfully writes the
        zeros.  gap_count in the raw_buffer sidecars is the only honest
        loss signal, which is why the heartbeat's `gaps` block is fed
        by the gap-hourly TSV and nothing else.
      * pending_uploads / pending_count / upload_queue_depth count the
        SOURCE side of a transport that never DELETEs; a growing queue
        with a frozen oldest entry is normal, and a shrinking one
        proves nothing about delivery.  The heartbeat carries the
        uploader's own dead-letter and deliverable counts instead.
      * seconds_detected / mismatched are duration-shaped restatements
        of an event count; each gap costs up to +/-25.6 s of validity
        regardless of its own duration, so COUNT is the honest unit.

    Substring match, not exact match: `radiod_completeness_pct` would
    be the same lie wearing a prefix.
    """
    envelope = assemble(NOW, CONFIG, rich_readers(), uptime_s=98765.4)
    # Round-trip through JSON: this is the wire form the server sees,
    # and it proves the envelope is serializable at the same time.
    round_tripped = json.loads(json.dumps(envelope))

    offenders = [
        (where, key)
        for where, key in walk_keys(round_tripped)
        for bad in FORBIDDEN
        if bad in str(key)
    ]
    assert offenders == [], (
        "lying metric(s) present in the heartbeat envelope: "
        + ", ".join(f"{k!r} at {w}" for w, k in offenders)
    )


def test_key_walker_actually_finds_a_planted_key():
    """The forbidden-fields test is only worth as much as its walker."""
    planted = {"a": [{"b": {"completeness_pct": 100}}]}
    found = [k for _, k in walk_keys(planted)]
    assert "completeness_pct" in found
    assert set(found) == {"a", "b", "completeness_pct"}


# ---------------------------------------------------------------------------
# 2. Unknown paths — every block must be able to say "I don't know"
# ---------------------------------------------------------------------------

class FakeFinding:
    """Stand-in for bin/smd's Finding (component/kind/detail/fixable)."""

    def __init__(self, component, kind, detail):
        self.component = component
        self.kind = kind
        self.detail = detail


@pytest.mark.parametrize("block", heartbeat_schema.BLOCK_NAMES)
def test_any_reader_raising_makes_that_block_indeterminate(block):
    def boom():
        raise RuntimeError("boom")

    env = assemble(NOW, CONFIG, rich_readers(**{block: boom}))
    assert env["blocks"][block]["verdict"] == "INDETERMINATE"
    assert env["blocks"][block]["reason"] == (
        f"{block} reader raised RuntimeError: boom")
    if block in heartbeat.ROLLUP_EXCLUDED:
        # Shown on the board, kept out of the headline (Michael, 12-12).
        assert env["rollup"]["verdict"] == "VALID"
        return
    # "nothing measured" can never render healthy.
    assert env["rollup"]["verdict"] != "VALID"
    assert env["rollup"]["reason"].startswith(f"{block}: ")


@pytest.mark.parametrize("block", heartbeat_schema.BLOCK_NAMES)
def test_missing_reader_is_indeterminate_not_a_crash(block):
    readers = rich_readers()
    del readers[block]
    env = assemble(NOW, CONFIG, readers)
    assert env["blocks"][block]["verdict"] == "INDETERMINATE"
    assert env["blocks"][block]["reason"] == f"no {block} reader wired"


def test_reader_unavailable_message_surfaces_verbatim():
    """ReaderUnavailable is the reader's own sentence — no class-name noise."""
    def stale():
        raise ReaderUnavailable("authority.json stale (94s old)")

    env = assemble(NOW, CONFIG, rich_readers(timing=stale))
    assert env["blocks"]["timing"] == {
        "verdict": "INDETERMINATE",
        "reason": "authority.json stale (94s old)",
    }


def test_timing_none_is_indeterminate():
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: None))
    assert env["blocks"]["timing"]["verdict"] == "INDETERMINATE"


def test_versions_empty_is_indeterminate_not_valid():
    env = assemble(NOW, CONFIG,
                   rich_readers(versions=lambda: {"components": {}}))
    block = env["blocks"]["versions"]
    assert block["verdict"] == "INDETERMINATE"
    assert block["reason"] == "no component versions readable"


def test_manifest_absent_is_indeterminate_with_the_doctor_wording():
    env = assemble(NOW, CONFIG, rich_readers(manifest=lambda: {
        "present": False, "blessed_source": None, "drift": []}))
    block = env["blocks"]["manifest"]
    assert block["verdict"] == "INDETERMINATE"
    assert block["reason"] == (
        "manifest unassessed — host not on a blessed image")


def test_gaps_na_row_is_indeterminate_never_zero():
    """The sampler writes literal NA rather than a lying 0.00 rate."""
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: {
        "row_utc": "2026-08-20T13:00Z", "gaps": None, "channel_hours": 0.0,
        "rate": None, "row_age_s": 600.0}))
    block = env["blocks"]["gaps"]
    assert block["verdict"] == "INDETERMINATE"
    assert block["reason"] == "no channels measured last sampled hour"
    assert block["data"]["gap_rate"] is None
    assert block["data"]["gaps"] is None


def test_gaps_stale_row_is_indeterminate_naming_the_age():
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: {
        "row_utc": "2026-08-20T02:00Z", "gaps": 0, "channel_hours": 6.0,
        "rate": 0.0, "row_age_s": 9000.0}))
    block = env["blocks"]["gaps"]
    assert block["verdict"] == "INDETERMINATE"
    assert "9000s old" in block["reason"]
    assert "7200s" in block["reason"]


def test_gaps_stale_beats_a_zero_row():
    """A stale row of zeros must not read as a clean hour."""
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: {
        "row_utc": "2026-08-19T02:00Z", "gaps": 0, "channel_hours": 6.0,
        "rate": 0.0, "row_age_s": 90000.0}))
    assert env["blocks"]["gaps"]["verdict"] == "INDETERMINATE"


def test_uploads_unreadable_is_indeterminate_before_touching_pipelines():
    """readable:false responses OMIT pipelines/cursors entirely."""
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": False,
        "reason": "OperationalError: unable to open database file"}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "INDETERMINATE"
    assert block["reason"] == (
        "OperationalError: unable to open database file")


def test_uploads_unreadable_without_a_reason_still_indeterminate():
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {"readable": False}))
    assert env["blocks"]["uploads"]["verdict"] == "INDETERMINATE"
    assert env["blocks"]["uploads"]["reason"] == "upload backlog unreadable"


def test_uploads_readable_with_no_pipelines_is_valid():
    """A readable store with no pipeline listed holds nothing stuck."""
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "pipelines": [], "cursors": []}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "VALID"
    assert block["reason"] == "no backlog, no dead letters"


def test_doctor_clean_none_is_indeterminate():
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (
        None, [FakeFinding("ownership", "ownership-unassessed", "boom")])))
    block = env["blocks"]["doctor"]
    assert block["verdict"] == "INDETERMINATE"
    assert "ownership-unassessed" in block["reason"]
    # nothing collected is lost, even when the sweep was incomplete
    assert block["data"]["findings"][0]["detail"] == "boom"


def test_resources_probe_errors_are_inconclusive():
    env = assemble(NOW, CONFIG, rich_readers(resources=lambda: {
        "llc": {"available": False},
        "irqs": {},
        "radiod": {"gap_rate_per_channel_hour": None},
        "errors": ["/proc/net/snmp: PermissionError"]}))
    block = env["blocks"]["resources"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert "/proc/net/snmp: PermissionError" in block["reason"]
    assert block["data"]["llc"] == {"available": False}
    assert block["data"]["irq"] == {"delta_available": False}
    assert block["data"]["gap_rate_per_channel_hour"] is None


def test_timing_standalone_fallback_is_inconclusive_not_valid():
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: {
        "source": "standalone-fallback", "t_level_active": None,
        "sigma_ns": None, "t_level_witnesses": [],
        "disagreement_flags": [], "snapshot_age_s": None}))
    block = env["blocks"]["timing"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert "standalone fallback" in block["reason"]


# ---------------------------------------------------------------------------
# 3. INVALID paths — measured, conclusive, bad
# ---------------------------------------------------------------------------

def test_gaps_above_zero_is_invalid_naming_count_and_rate():
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: {
        "row_utc": "2026-08-20T13:00Z", "gaps": 7, "channel_hours": 6.0,
        "rate": 1.1667, "row_age_s": 900.0}))
    block = env["blocks"]["gaps"]
    assert block["verdict"] == "INVALID"
    assert block["reason"] == "7 gap events (rate 1.17/ch-hr)"
    assert block["data"]["gap_rate"] == pytest.approx(1.1667)


def test_manifest_superset_only_is_valid_with_note():
    """The sanctioned contains-pin case (doctor.sha_contained): a drift
    entry with status='superset' is ancestry-verified containment, not
    drift — the block stays VALID but SAYS so, never disguising the
    superset as an exact match."""
    env = assemble(NOW, CONFIG, rich_readers(manifest=lambda: {
        "present": True, "blessed_source": "/etc/sigmond-appliance/manifest.txt",
        "drift": [
            {"component": "ka9q-radio", "status": "superset",
             "manifest": "cd44bbdd", "live": "7fca458a"},
        ]}))
    block = env["blocks"]["manifest"]
    assert block["verdict"] == "VALID"
    assert "superset" in block["reason"]
    assert "ka9q-radio" in block["reason"]


def test_manifest_mixed_superset_and_real_drift_is_invalid():
    """One sanctioned superset must never launder a REAL drift entry."""
    env = assemble(NOW, CONFIG, rich_readers(manifest=lambda: {
        "present": True, "blessed_source": "/etc/sigmond-appliance/manifest.txt",
        "drift": [
            {"component": "ka9q-radio", "status": "superset",
             "manifest": "cd44bbdd", "live": "7fca458a"},
            {"component": "hf-timestd", "status": "moved",
             "manifest": "aaaaaaa", "live": "bbbbbbb"},
        ]}))
    block = env["blocks"]["manifest"]
    assert block["verdict"] == "INVALID"
    assert "hf-timestd" in block["reason"]
    assert "ka9q-radio" not in block["reason"]


def test_manifest_drift_is_invalid_naming_components():
    env = assemble(NOW, CONFIG, rich_readers(manifest=lambda: {
        "present": True, "blessed_source": "/etc/sigmond-appliance/manifest.txt",
        "drift": [
            {"component": "ka9q-radio", "status": "moved",
             "manifest": "aaaaaaa", "live": "bbbbbbb"},
            {"component": "hf-timestd", "status": "live_only",
             "manifest": None, "live": "ccccccc"},
        ]}))
    block = env["blocks"]["manifest"]
    assert block["verdict"] == "INVALID"
    assert "ka9q-radio" in block["reason"]
    assert "hf-timestd" in block["reason"]


def test_uploads_carries_orphaned_dead_letters_from_the_summary():
    """Ruling 8 (v3.73): summarize() counts dead letters whose pipeline the
    manifest no longer builds -- after the key split, those under
    psk-pskreporter.  The heartbeat passes the count through."""
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "orphaned_dead_letters": 3,
        "pipelines": [{"name": "psk-recorder-pskreporter", "client":
                       "psk-recorder", "deliverable_count": 0,
                       "dead_letter_count": 0}],
        "cursors": []}))
    assert env["blocks"]["uploads"]["data"]["orphaned_dead_letters"] == 3


def test_uploads_without_the_orphan_count_adds_none():
    """An hs-uploader that predates the count: the key stays absent rather
    than reading 0, which would claim a count nobody took."""
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "pipelines": [], "cursors": []}))
    assert "orphaned_dead_letters" not in env["blocks"]["uploads"]["data"]


def test_uploads_dead_letters_are_invalid():
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True,
        "pipelines": [
            {"name": "wsprnet", "deliverable_count": 0, "dead_letter_count": 4},
            {"name": "pskreporter", "deliverable_count": 9,
             "dead_letter_count": 0},
        ],
        "cursors": []}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "INVALID"
    assert "wsprnet(4)" in block["reason"]


# v3.72 #1: hs-uploader now says how many dead letters are RECENT (24 h).
# Old ones are history: shown, never condemning.  A store whose hs-uploader
# predates the field keeps the old rule (test above) -- never greener than
# the truth.

def _uploads_block(*pipelines):
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "pipelines": list(pipelines), "cursors": []}))
    return env["blocks"]["uploads"]


def test_uploads_old_dead_letters_only_are_valid_and_shown():
    block = _uploads_block(
        {"name": "heartbeat", "deliverable_count": 0, "dead_letter_count": 376,
         "dead_letter_recent_count": 0,
         "dead_letter_newest": "2026-10-08T13:12:09+00:00"})
    assert block["verdict"] == "VALID"
    assert "376 old dead letters in heartbeat" in block["reason"]
    assert "newest 2026-10-08" in block["reason"]


def test_uploads_recent_dead_letters_are_invalid_counting_recent_only():
    block = _uploads_block(
        {"name": "heartbeat", "deliverable_count": 0, "dead_letter_count": 378,
         "dead_letter_recent_count": 2,
         "dead_letter_newest": "2026-10-14T11:00:00+00:00"})
    assert block["verdict"] == "INVALID"
    assert "heartbeat(2)" in block["reason"]


def test_uploads_retrying_outranks_old_dead_letters():
    block = _uploads_block(
        {"name": "heartbeat", "deliverable_count": 0, "dead_letter_count": 5,
         "dead_letter_recent_count": 0,
         "dead_letter_newest": "2026-10-01T00:00:00+00:00"},
        {"name": "pskreporter", "deliverable_count": 9,
         "dead_letter_count": 0, "dead_letter_recent_count": 0,
         "dead_letter_newest": None})
    assert block["verdict"] == "INCONCLUSIVE"


def test_uploads_deliverables_only_are_inconclusive():
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True,
        "pipelines": [{"name": "pskreporter", "deliverable_count": 9,
                       "dead_letter_count": 0}],
        "cursors": []}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert block["reason"] == "9 deliverables retrying (pskreporter)"


def test_doctor_findings_are_invalid_listing_kinds():
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (False, [
        FakeFinding("ka9q-radio", "dirty", "3 modified files"),
        FakeFinding("sigmond", "unpushed", "2 commits ahead"),
    ])))
    block = env["blocks"]["doctor"]
    assert block["verdict"] == "INVALID"
    assert "dirty" in block["reason"] and "unpushed" in block["reason"]
    assert block["data"]["findings"][0]["component"] == "ka9q-radio"


def test_timing_disagreement_flags_are_invalid():
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: {
        "source": "hf-timestd-authority", "t_level_active": "T6",
        "sigma_ns": 70000000, "t_level_witnesses": ["T2"],
        "disagreement_flags": ["T6_VS_T2_EPOCH", "T6_JUDGE_CRITICAL"],
        "t6_authority_state": "DEGRADED", "snapshot_age_s": 1.0}))
    block = env["blocks"]["timing"]
    assert block["verdict"] == "INVALID"
    assert "T6_VS_T2_EPOCH" in block["reason"]
    assert "T6_JUDGE_CRITICAL" in block["reason"]
    assert block["data"]["t6_authority_state"] == "DEGRADED"


def test_all_healthy_rolls_up_valid():
    env = assemble(NOW, CONFIG, rich_readers(), uptime_s=1.0)
    assert env["rollup"]["verdict"] == "VALID", env["blocks"]
    assert all(b["verdict"] == "VALID" for b in env["blocks"].values())


# ---------------------------------------------------------------------------
# 4. Rollup precedence
# ---------------------------------------------------------------------------

def _blocks_with(**verdicts):
    return {name: {"verdict": verdicts.get(name, "VALID"),
                   "reason": f"{name} reason"}
            for name in heartbeat_schema.BLOCK_NAMES}


@pytest.mark.parametrize("verdicts,expected", [
    ({}, "VALID"),
    ({"timing": "INCONCLUSIVE"}, "INCONCLUSIVE"),
    ({"timing": "INDETERMINATE"}, "INDETERMINATE"),
    ({"timing": "INVALID"}, "INVALID"),
    ({"timing": "INCONCLUSIVE", "gaps": "INDETERMINATE"}, "INDETERMINATE"),
    ({"timing": "INDETERMINATE", "gaps": "INVALID"}, "INVALID"),
    ({"timing": "INCONCLUSIVE", "gaps": "INVALID",
      "doctor": "INDETERMINATE"}, "INVALID"),
    ({name: "INCONCLUSIVE" for name in heartbeat_schema.BLOCK_NAMES},
     "INCONCLUSIVE"),
])
def test_rollup_worst_wins(verdicts, expected):
    from sigmond.heartbeat import rollup as rollup_fn
    assert rollup_fn(_blocks_with(**verdicts))["verdict"] == expected


def test_rollup_tie_resolves_to_first_block_in_declared_order():
    from sigmond.heartbeat import rollup as rollup_fn
    # manifest precedes doctor in BLOCK_NAMES
    out = rollup_fn(_blocks_with(doctor="INVALID", manifest="INVALID"))
    assert out["verdict"] == "INVALID"
    assert out["reason"] == "manifest: manifest reason"


def test_rollup_reason_points_at_the_evidence():
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: {
        "row_utc": "2026-08-20T13:00Z", "gaps": 2, "channel_hours": 6.0,
        "rate": 0.33, "row_age_s": 100.0}))
    assert env["rollup"]["reason"] == "gaps: 2 gap events (rate 0.33/ch-hr)"


def test_rollup_of_nothing_is_indeterminate_never_valid():
    from sigmond.heartbeat import rollup as rollup_fn
    assert rollup_fn({})["verdict"] == "INDETERMINATE"


def test_precedence_table_covers_every_verdict():
    assert set(heartbeat_schema.PRECEDENCE) == set(heartbeat_schema.VERDICTS)
    assert (heartbeat_schema.PRECEDENCE["INVALID"]
            > heartbeat_schema.PRECEDENCE["INDETERMINATE"]
            > heartbeat_schema.PRECEDENCE["INCONCLUSIVE"]
            > heartbeat_schema.PRECEDENCE["VALID"])


# ---------------------------------------------------------------------------
# 5. write_tick / prune
# ---------------------------------------------------------------------------

def test_write_tick_is_atomic_and_leaves_no_tmp(tmp_path):
    env = assemble(NOW, CONFIG, rich_readers())
    path = write_tick(env, spool_dir=tmp_path)

    assert path.name == "AC0G-B4_20260820T140506Z.json"
    assert path.parent == tmp_path
    assert list(tmp_path.glob("*.tmp")) == []
    assert json.loads(path.read_text()) == env


def test_write_tick_creates_the_spool_dir(tmp_path):
    env = assemble(NOW, CONFIG, rich_readers())
    spool = tmp_path / "deep" / "spool"
    path = write_tick(env, spool_dir=spool)
    assert path.exists()


def test_write_tick_removes_its_tmp_when_the_write_fails(tmp_path, monkeypatch):
    env = assemble(NOW, CONFIG, rich_readers())

    def explode(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", explode)
    with pytest.raises(OSError):
        write_tick(env, spool_dir=tmp_path)
    assert list(tmp_path.glob("*.tmp")) == []
    assert list(tmp_path.glob("*.json")) == []


def test_write_tick_station_name_cannot_escape_the_spool(tmp_path):
    env = assemble(NOW, dict(CONFIG, station="../../etc/evil"),
                   rich_readers())
    path = write_tick(env, spool_dir=tmp_path)
    assert path.parent == tmp_path
    assert "/" not in path.name.replace(".json", "")


@pytest.mark.parametrize("station", [".b4", "..b4", ".", "..", "./b4"])
def test_write_tick_station_name_can_never_produce_a_dotfile(tmp_path,
                                                             station):
    """A dotfile tick is a PERMANENTLY INVISIBLE heartbeat.

    The server ingest skips dotfiles by design (they are never ours, and
    the drop's only completeness guarantee is the .json suffix).  A
    station configured as ".b4" would therefore spool, upload and be
    ignored on arrival, with every hop reporting success — the exact
    silent-failure shape this feature exists to remove.
    """
    env = assemble(NOW, dict(CONFIG, station=station), rich_readers())
    path = write_tick(env, spool_dir=tmp_path)
    assert not path.name.startswith("."), path.name
    assert path.name.endswith(".json")
    assert path.parent == tmp_path


def test_prune_removes_only_ticks_older_than_24h(tmp_path):
    now = time.time()
    fresh = tmp_path / "s_20260820T140506Z.json"
    old = tmp_path / "s_20260819T010203Z.json"
    keeper_tmp = tmp_path / "s_20260819T010203Z.json.tmp"
    for p in (fresh, old, keeper_tmp):
        p.write_text("{}")
    os.utime(fresh, (now - 3600, now - 3600))
    os.utime(old, (now - 25 * 3600, now - 25 * 3600))
    os.utime(keeper_tmp, (now - 25 * 3600, now - 25 * 3600))

    pruned = prune_spool(tmp_path, now=now)

    assert pruned == 1
    assert fresh.exists()
    assert not old.exists()
    # only *.json is pruned; a stray .tmp is a defect to notice, not to
    # quietly sweep up
    assert keeper_tmp.exists()


def test_write_tick_prunes_while_keeping_the_newest(tmp_path):
    ancient = tmp_path / "AC0G-B4_20260101T000000Z.json"
    ancient.write_text("{}")
    old = time.time() - 48 * 3600
    os.utime(ancient, (old, old))

    env = assemble(NOW, CONFIG, rich_readers())
    path = write_tick(env, spool_dir=tmp_path)

    assert path.exists()
    assert not ancient.exists()


# ---------------------------------------------------------------------------
# 6. validate()
# ---------------------------------------------------------------------------

def test_validate_accepts_assemble_output():
    env = assemble(NOW, CONFIG, rich_readers(), uptime_s=1.0)
    assert heartbeat_schema.validate(env) == []


def test_validate_accepts_an_all_unknown_envelope():
    """An envelope where NOTHING could be read is still well-formed."""
    def boom():
        raise RuntimeError("boom")

    env = assemble(NOW, CONFIG, {n: boom for n in heartbeat_schema.BLOCK_NAMES})
    assert heartbeat_schema.validate(env) == []
    assert env["rollup"]["verdict"] == "INDETERMINATE"


@pytest.mark.parametrize("mutate,needle", [
    (lambda e: e.update(kind="something_else"), "kind"),
    (lambda e: e.update(schema_version=99), "schema_version"),
    (lambda e: e.pop("schema_version"), "schema_version"),
    (lambda e: e.pop("station"), "station"),
    (lambda e: e.update(station=""), "station"),
    (lambda e: e.update(station=None), "station"),
    (lambda e: e.pop("emitted_at"), "emitted_at"),
    (lambda e: e.pop("interval_sec"), "interval_sec"),
    (lambda e: e.pop("rollup"), "rollup"),
    (lambda e: e["rollup"].update(verdict="OK"), "rollup verdict"),
    (lambda e: e["blocks"].update(sunspots={"verdict": "VALID",
                                            "reason": "r"}), "unknown block"),
    (lambda e: e["blocks"]["gaps"].pop("verdict"), "no verdict"),
    (lambda e: e["blocks"]["gaps"].pop("reason"), "no reason"),
    (lambda e: e["blocks"]["gaps"].update(verdict="PROBABLY_FINE"), "gaps"),
    (lambda e: e.pop("blocks"), "blocks missing"),
])
def test_validate_rejects_structural_damage(mutate, needle):
    env = assemble(NOW, CONFIG, rich_readers())
    mutate(env)
    errors = heartbeat_schema.validate(env)
    assert errors, f"expected an error mentioning {needle!r}"
    assert any(needle in e for e in errors), errors


def test_validate_allows_additive_fields_everywhere():
    env = assemble(NOW, CONFIG, rich_readers())
    env["future_field"] = {"anything": 1}
    env["blocks"]["timing"]["confidence"] = 0.9
    env["blocks"]["timing"]["data"]["new_tier"] = "T7"
    assert heartbeat_schema.validate(env) == []


def test_validate_rejects_a_non_dict():
    assert heartbeat_schema.validate(["not", "a", "dict"])


# ---------------------------------------------------------------------------
# 7. station is required
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("config", [
    {"interval_sec": 300},
    {"station": "", "interval_sec": 300},
    {"station": "   ", "interval_sec": 300},
    {"station": None, "interval_sec": 300},
    {"station": 42, "interval_sec": 300},
])
def test_assemble_without_a_station_raises(config):
    """Failing the unit loudly beats emitting an unattributable heartbeat."""
    with pytest.raises(ValueError, match="station"):
        assemble(NOW, config, rich_readers())


def test_grid_is_truncated_to_six_characters():
    env = assemble(NOW, CONFIG, rich_readers())
    assert env["grid"] == "EM38ww"


def test_grid_none_stays_none():
    env = assemble(NOW, dict(CONFIG, grid=None), rich_readers())
    assert env["grid"] is None


def test_emitted_at_is_utc_iso8601_z():
    env = assemble(NOW, CONFIG, rich_readers())
    assert env["emitted_at"] == "2026-08-20T14:05:06Z"
    # epoch seconds are accepted too, and land on the same instant
    from_epoch = assemble(NOW.timestamp(), CONFIG, rich_readers())
    assert from_epoch["emitted_at"] == env["emitted_at"]


def test_uptime_is_none_not_zero_when_unavailable():
    env = assemble(NOW, CONFIG, rich_readers())
    assert env["uptime_s"] is None


# ---------------------------------------------------------------------------
# 8. gap-hourly TSV parsing — the cross-repo format contract
# ---------------------------------------------------------------------------

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "gap-hourly.tsv"


def test_fixture_header_matches_the_samplers_own_header():
    """If gap_hourly.HEADER ever changes, this fixture is stale."""
    from sigmond.gap_hourly import HEADER
    assert FIXTURE.read_text().splitlines()[0] == HEADER


def test_parse_gap_row_reads_the_last_data_row():
    now = datetime(2026, 8, 20, 13, 30, tzinfo=timezone.utc).timestamp()
    row = parse_gap_row(FIXTURE.read_text(), now=now)
    assert row["row_utc"] == "2026-08-20T13:00Z"
    assert row["gaps"] is None            # literal NA -> not measured
    assert row["rate"] is None
    assert row["channel_hours"] == 0.0
    assert row["row_age_s"] == pytest.approx(1800.0)


def test_parse_gap_row_reads_counts_and_rates():
    text = "\n".join(FIXTURE.read_text().splitlines()[:3])  # ends on the 3-gap row
    now = datetime(2026, 8, 20, 12, 30, tzinfo=timezone.utc).timestamp()
    row = parse_gap_row(text, now=now)
    assert row["gaps"] == 3
    assert row["rate"] == pytest.approx(0.5)
    assert row["channel_hours"] == pytest.approx(6.0)
    assert row["row_age_s"] == pytest.approx(1800.0)


def test_parse_gap_row_header_only_file_raises():
    from sigmond.gap_hourly import HEADER
    with pytest.raises(ReaderUnavailable, match="no data rows"):
        parse_gap_row(HEADER + "\n")


def test_parse_gap_row_empty_file_raises():
    with pytest.raises(ReaderUnavailable, match="no data rows"):
        parse_gap_row("")


def test_parse_gap_row_malformed_row_raises():
    with pytest.raises(ReaderUnavailable, match="malformed"):
        parse_gap_row("2026-08-20T13:00Z\t0\n")


def test_parse_gap_row_unparseable_timestamp_has_no_age():
    row = parse_gap_row("not-a-time\t0\t6.00\t0.00\t1\n", now=1000.0)
    assert row["row_age_s"] is None
    # ... and that becomes INDETERMINATE, never a fresh clean hour
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: row))
    assert env["blocks"]["gaps"]["verdict"] == "INDETERMINATE"


def test_parses_a_row_actually_produced_by_the_sampler(tmp_path):
    """Cross-check against gap_hourly's real writer, not a hand-typed row.

    This is the live end of the cross-repo contract: whatever
    build_row()/append_row() emit must parse here, including the
    honest NA row an empty window produces.
    """
    from sigmond.gap_hourly import append_row, build_row

    out = tmp_path / "gap-hourly.tsv"
    fields = build_row(base=str(tmp_path / "no-such-raw-buffer"))
    append_row(out, fields)

    row = parse_gap_row(out.read_text())
    assert row["gaps"] is None           # empty window -> NA, never 0
    assert row["rate"] is None
    assert row["channel_hours"] == 0.0
    assert row["row_age_s"] is not None and row["row_age_s"] < 120

    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: row))
    assert env["blocks"]["gaps"]["verdict"] == "INDETERMINATE"
    assert env["blocks"]["gaps"]["reason"] == (
        "no channels measured last sampled hour")


# ---------------------------------------------------------------------------
# 9. Default (production) readers — the wiring, exercised without a host
# ---------------------------------------------------------------------------

from sigmond.heartbeat import (  # noqa: E402  (grouped with its own section)
    HeartbeatPaths,
    _read_authority,
    _read_backlog,
    _read_gap_tsv,
    default_readers,
    read_uptime,
)

AUTHORITY_V1 = {
    "schema": "v1",
    "utc_published": "2026-08-20T14:05:00Z",
    "a_level": "A1",
    "t_level_active": "T2",
    "t_level_available": ["T2", "T3"],
    "t_level_witnesses": ["T3"],
    "rtp_to_utc_offset_ns": 123456,
    "sigma_ns": 9000,
    "stations_contributing": [],
    "last_transition_utc": None,
    "disagreement_flags": [],
    "t6_authority_state": "AUTHORITATIVE",
}


def test_read_authority_missing_file(tmp_path):
    with pytest.raises(ReaderUnavailable, match="^authority.json missing$"):
        _read_authority(str(tmp_path / "nope.json"))


def test_read_authority_stale_names_the_age(tmp_path):
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(AUTHORITY_V1))
    now = time.time()
    os.utime(path, (now - 120, now - 120))
    with pytest.raises(ReaderUnavailable) as excinfo:
        _read_authority(str(path), now=now)
    assert str(excinfo.value) == "authority.json stale (120s old)"


def test_read_authority_fresh_returns_the_carried_fields(tmp_path):
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(AUTHORITY_V1))
    now = time.time()
    os.utime(path, (now - 5, now - 5))

    out = _read_authority(str(path), now=now)

    assert out["source"] == "hf-timestd-authority"
    assert out["t_level_active"] == "T2"
    assert out["sigma_ns"] == 9000
    assert out["t_level_witnesses"] == ["T3"]
    assert out["disagreement_flags"] == []
    assert out["t6_authority_state"] == "AUTHORITATIVE"
    assert out["snapshot_age_s"] == pytest.approx(5.0, abs=0.5)
    # and it maps to a VALID timing block
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: out))
    assert env["blocks"]["timing"]["verdict"] == "VALID"


T3_REASON = ("fused D_clock is calibrated (zeroed against the host); "
             "not evidence about the clock (ruling 2026-10-22)")


def test_read_authority_carries_the_t3_demotion(tmp_path):
    """hf-timestd's ruling of 2026-10-22 (review-fusion-kalman-20261022.md
    section 15, step 5) takes T3 dark: a T3-only station runs on T2, and
    authority.json says why in t3_unavailable_reason.  The heartbeat
    carries the field and names the demotion in its reason."""
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(dict(
        AUTHORITY_V1, t_level_witnesses=[], t_level_available=["T2"],
        t3_unavailable_reason=T3_REASON)))
    now = time.time()
    os.utime(path, (now - 5, now - 5))
    out = _read_authority(str(path), now=now)
    assert out["t3_unavailable_reason"] == T3_REASON

    out["t_level_witnesses"] = ["T4"]
    block = assemble(NOW, CONFIG, rich_readers(timing=lambda: out))[
        "blocks"]["timing"]
    assert block["verdict"] == "VALID"
    assert block["data"]["t3_unavailable_reason"] == T3_REASON
    assert "T3 unavailable" in block["reason"]
    assert "calibrated" in block["reason"]


def test_an_older_authority_without_the_field_reads_none(tmp_path):
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(AUTHORITY_V1))
    now = time.time()
    os.utime(path, (now - 5, now - 5))
    out = _read_authority(str(path), now=now)
    assert out["t3_unavailable_reason"] is None
    block = assemble(NOW, CONFIG, rich_readers(timing=lambda: out))[
        "blocks"]["timing"]
    assert "T3 unavailable" not in block["reason"]


def test_read_authority_unsupported_schema_is_unavailable(tmp_path):
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(dict(AUTHORITY_V1, schema="v2")))
    with pytest.raises(ReaderUnavailable, match="unsupported schema"):
        _read_authority(str(path), now=time.time())


def test_read_authority_corrupt_json_is_a_surprise_not_a_tidy_state(tmp_path):
    """A corrupt authority file must read as a surprise, not an expected
    state — assemble attaches the exception class so it looks like one."""
    path = tmp_path / "authority.json"
    path.write_text("{not json")
    now = time.time()
    os.utime(path, (now - 1, now - 1))

    with pytest.raises(ValueError):
        _read_authority(str(path), now=now)

    env = assemble(NOW, CONFIG,
                   rich_readers(timing=lambda: _read_authority(str(path), now=now)))
    block = env["blocks"]["timing"]
    assert block["verdict"] == "INDETERMINATE"
    assert "JSONDecodeError" in block["reason"]


def test_read_gap_tsv_missing_file_is_unavailable(tmp_path):
    with pytest.raises(ReaderUnavailable, match="never ran"):
        _read_gap_tsv(str(tmp_path / "gap-hourly.tsv"))


def test_read_gap_tsv_reads_the_fixture(tmp_path):
    path = tmp_path / "gap-hourly.tsv"
    path.write_text(FIXTURE.read_text())
    row = _read_gap_tsv(str(path),
                        now=datetime(2026, 8, 20, 13, 30,
                                     tzinfo=timezone.utc).timestamp())
    assert row["row_utc"] == "2026-08-20T13:00Z"


def test_default_readers_doctor_is_indeterminate_until_injected():
    """collect_findings lives in bin/smd; heartbeat.py must never import it."""
    readers = default_readers(HeartbeatPaths())
    with pytest.raises(ReaderUnavailable, match="doctor findings not wired"):
        readers["doctor"]()

    env = assemble(NOW, CONFIG, dict(rich_readers(), doctor=readers["doctor"]))
    assert env["blocks"]["doctor"] == {
        "verdict": "INDETERMINATE", "reason": "doctor findings not wired"}


def test_default_readers_uses_the_injected_doctor_reader():
    readers = default_readers(HeartbeatPaths(), doctor_reader=lambda: (True, []))
    assert readers["doctor"]() == (True, [])
    assert set(readers) == set(heartbeat_schema.BLOCK_NAMES)


def test_heartbeat_module_does_not_reach_into_bin_smd():
    """No import machinery: the library must not depend on the CLI.

    Checked against the parsed AST, not the text, so the module is free
    to EXPLAIN in prose why it does not do this.
    """
    import ast

    import sigmond.heartbeat as hb

    tree = ast.parse(Path(hb.__file__).read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert not any(m.startswith("importlib") for m in imported), imported
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert "SourceFileLoader" not in (names | attrs)


def _hs_uploader_importable() -> bool:
    """Can a fresh interpreter import hs_uploader without our PYTHONPATH?"""
    import subprocess as _sp
    import sys as _sys
    return _sp.run([_sys.executable, "-c", "import hs_uploader"],
                   capture_output=True).returncode == 0


@pytest.mark.skipif(
    _hs_uploader_importable(),
    reason="hs_uploader is installed in this interpreter, so the subprocess "
           "finds it via site-packages whatever PYTHONPATH says.  A station "
           "does not install it into sigmond's venv -- that separation is the "
           "point of reading the backlog out-of-process -- so this asserts "
           "production behaviour and can only run where production's "
           "condition holds.  The translation contract it guards is covered "
           "unconditionally by the tests below.")
def test_read_backlog_unreachable_module_is_unavailable(tmp_path):
    paths = HeartbeatPaths(hs_uploader_src=str(tmp_path / "no-such-src"),
                           watermarks_db=str(tmp_path / "watermarks.db"))
    with pytest.raises(ReaderUnavailable, match="hs_uploader.backlog"):
        _read_backlog(paths)


# The contract that actually matters, tested without depending on what
# happens to be installed: every way the out-of-process reader can fail
# becomes ReaderUnavailable carrying a reason, never a crash and never a
# silent zero that would read as "no backlog".

def _paths(tmp_path):
    return HeartbeatPaths(hs_uploader_src=str(tmp_path / "src"),
                          watermarks_db=str(tmp_path / "watermarks.db"))


def test_read_backlog_nonzero_exit_is_unavailable(tmp_path, monkeypatch):
    import subprocess as _sp

    def fake_run(*a, **k):
        return _sp.CompletedProcess(a[0], 1, "", "ModuleNotFoundError: hs_uploader")
    monkeypatch.setattr(_sp, "run", fake_run)
    with pytest.raises(ReaderUnavailable, match="exited 1"):
        _read_backlog(_paths(tmp_path))


def test_read_backlog_unparseable_output_is_unavailable(tmp_path, monkeypatch):
    import subprocess as _sp

    def fake_run(*a, **k):
        return _sp.CompletedProcess(a[0], 0, "not json at all", "")
    monkeypatch.setattr(_sp, "run", fake_run)
    with pytest.raises(ReaderUnavailable, match="unparseable"):
        _read_backlog(_paths(tmp_path))


def test_read_backlog_timeout_is_unavailable(tmp_path, monkeypatch):
    import subprocess as _sp

    def fake_run(*a, **k):
        raise _sp.TimeoutExpired(a[0], 5)
    monkeypatch.setattr(_sp, "run", fake_run)
    with pytest.raises(ReaderUnavailable, match="timed out"):
        _read_backlog(_paths(tmp_path))


def test_read_backlog_oserror_is_unavailable(tmp_path, monkeypatch):
    import subprocess as _sp

    def fake_run(*a, **k):
        raise OSError("no interpreter")
    monkeypatch.setattr(_sp, "run", fake_run)
    with pytest.raises(ReaderUnavailable, match="could not run"):
        _read_backlog(_paths(tmp_path))


def test_read_backlog_returns_the_parsed_object(tmp_path, monkeypatch):
    import subprocess as _sp

    def fake_run(*a, **k):
        return _sp.CompletedProcess(a[0], 0, '{"pending": 7}', "")
    monkeypatch.setattr(_sp, "run", fake_run)
    assert _read_backlog(_paths(tmp_path)) == {"pending": 7}


def test_read_backlog_runs_no_module_planted_in_the_cwd(tmp_path, monkeypatch):
    # Ruling C14-1: `smd check` reaches this reader in-process, often as
    # root.  A hs_uploader/backlog.py in root's working directory must
    # never run.
    import subprocess as _sp
    planted = tmp_path / "hs_uploader"
    planted.mkdir()
    mark = tmp_path / "RAN"
    (planted / "__init__.py").write_text("")
    (planted / "backlog.py").write_text(
        f"open({str(mark)!r}, 'w').write('x')\nprint('{{}}')\n")
    monkeypatch.chdir(tmp_path)
    try:
        _read_backlog(_paths(tmp_path))
    except ReaderUnavailable:
        pass                # no real hs_uploader here; only the mark matters
    assert not mark.exists(), "the planted backlog module ran"
    # Positive control: the same interpreter, run plainly from here, does
    # load the planted module.
    _sp.run([sys.executable, "-m", "hs_uploader.backlog", "x"],
            capture_output=True, timeout=20)
    assert mark.exists(), "the harness cannot see a planted run"


def test_read_backlog_child_gets_dash_P_and_root_cwd(tmp_path, monkeypatch):
    # A real child reports its argv and working directory, so dropping
    # either protection alone fails here.
    fake = tmp_path / "python"
    fake.write_text('#!/bin/sh\nprintf \'{"argv": "%s", "cwd": "%s", '
                    '"pp": "%s"}\' "$*" "$(pwd)" "$PYTHONPATH"\n')
    fake.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(fake))
    monkeypatch.chdir(tmp_path)
    got = _read_backlog(_paths(tmp_path))
    assert got["argv"].split()[:3] == ["-P", "-m", "hs_uploader.backlog"]
    assert got["cwd"] == "/"
    assert got["pp"] == str(tmp_path / "src")


def test_read_uptime_parses_proc_uptime(tmp_path):
    path = tmp_path / "uptime"
    path.write_text("123456.78 987654.32\n")
    assert read_uptime(str(path)) == pytest.approx(123456.78)


def test_read_uptime_is_none_not_zero_on_failure(tmp_path):
    assert read_uptime(str(tmp_path / "nope")) is None


def test_heartbeat_schema_imports_nothing_from_sigmond():
    """It is rsynced verbatim next to the server code on another host."""
    source = Path(heartbeat_schema.__file__).read_text()
    for line in source.splitlines():
        stripped = line.strip()
        assert not stripped.startswith("import "), stripped
        assert not stripped.startswith("from "), stripped


# ---------------------------------------------------------------------------
# 10. Review fixes — states that used to render healthy and must not
# ---------------------------------------------------------------------------

# Mirrors authority_manager._build_bootstrap_pending_state(): a real,
# fresh, schema-v1 authority.json published while the bootstrap
# coordinator has probing gated.  No tier, no witnesses, no offset, and
# — crucially — no disagreement flags, so every other check passes.
BOOTSTRAP_PENDING = {
    "source": "hf-timestd-authority",
    "t_level_active": None,
    "sigma_ns": None,
    "t_level_witnesses": [],
    "disagreement_flags": [],
    "t6_authority_state": None,
    "snapshot_age_s": 2.0,
}


def test_bootstrap_pending_authority_is_inconclusive_not_valid():
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: BOOTSTRAP_PENDING))
    block = env["blocks"]["timing"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert block["reason"] == (
        "T? · A?, authority present but no adjudicated tier and no witnesses")
    assert env["rollup"]["verdict"] == "INCONCLUSIVE"


def test_tier_t0_is_inconclusive_not_valid():
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: dict(
        BOOTSTRAP_PENDING, t_level_active="T0", t_level_witnesses=["T3"])))
    block = env["blocks"]["timing"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert block["reason"] == "T0 · A?, authority present but no adjudicated tier"


def test_tier_active_but_no_witnesses_is_inconclusive():
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: dict(
        BOOTSTRAP_PENDING, t_level_active="T2", sigma_ns=9000,
        t_level_witnesses=[])))
    block = env["blocks"]["timing"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert block["reason"] == "T2 · A?, authority present but no witnesses"
    assert env["rollup"]["verdict"] != "VALID"


def test_a_witnessed_tier_is_still_valid():
    """The fix must not swallow the genuinely-good case."""
    env = assemble(NOW, CONFIG, rich_readers())
    assert env["blocks"]["timing"]["verdict"] == "VALID"
    assert env["blocks"]["timing"]["reason"] == (
        "T2 · A?, T2 active, sigma 12000 ns, 2 witness(es)")


@pytest.mark.parametrize("bad", ["VALIID", "ok", "", None, 0, "valid"])
def test_unknown_verdict_never_rolls_up_valid(bad):
    """Fail closed: a verdict this schema cannot interpret is not health."""
    from sigmond.heartbeat import rollup as rollup_fn
    blocks = _blocks_with()
    blocks["timing"]["verdict"] = bad
    out = rollup_fn(blocks)
    assert out["verdict"] == "INDETERMINATE"
    assert out["verdict"] in heartbeat_schema.VERDICTS
    assert "unknown verdict" in out["reason"]
    assert "timing" in out["reason"]


def test_block_with_no_verdict_key_never_rolls_up_valid():
    from sigmond.heartbeat import rollup as rollup_fn
    blocks = _blocks_with()
    blocks["gaps"].pop("verdict")
    assert rollup_fn(blocks)["verdict"] == "INDETERMINATE"


def test_unknown_verdict_loses_to_a_real_invalid():
    from sigmond.heartbeat import rollup as rollup_fn
    blocks = _blocks_with(doctor="INVALID")
    blocks["timing"]["verdict"] = "VALIID"
    out = rollup_fn(blocks)
    assert out["verdict"] == "INVALID"
    assert out["reason"].startswith("doctor: ")


def test_interval_sec_defaults_so_the_envelope_always_validates():
    config = {"station": "AC0G-B4", "callsign": "AC0G", "grid": "EM38ww"}
    env = assemble(NOW, config, rich_readers())
    assert env["interval_sec"] == 300
    assert heartbeat_schema.validate(env) == []


def test_explicit_interval_sec_is_preserved():
    env = assemble(NOW, dict(CONFIG, interval_sec=60), rich_readers())
    assert env["interval_sec"] == 60


def test_doctor_not_clean_with_no_findings_is_indeterminate():
    """Contradictory input fails toward caution, not toward healthy."""
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (False, [])))
    block = env["blocks"]["doctor"]
    assert block["verdict"] == "INDETERMINATE"
    assert block["reason"] == "doctor reported not-clean but no findings"
    assert env["rollup"]["verdict"] != "VALID"


def test_doctor_clean_true_with_no_findings_is_still_valid():
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (True, [])))
    assert env["blocks"]["doctor"]["verdict"] == "VALID"


def test_future_stamped_gap_row_is_indeterminate():
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: {
        "row_utc": "2026-08-20T15:00Z", "gaps": 0, "channel_hours": 6.0,
        "rate": 0.0, "row_age_s": -3300.0}))
    block = env["blocks"]["gaps"]
    assert block["verdict"] == "INDETERMINATE"
    assert block["reason"] == "gap row is future-stamped (clock step?)"
    assert env["rollup"]["verdict"] != "VALID"


def test_future_stamped_row_with_gaps_still_reports_indeterminate():
    """Age is not evidence when the two clocks disagree."""
    env = assemble(NOW, CONFIG, rich_readers(gaps=lambda: {
        "row_utc": "2026-08-20T15:00Z", "gaps": 4, "channel_hours": 6.0,
        "rate": 0.67, "row_age_s": -60.0}))
    assert env["blocks"]["gaps"]["verdict"] == "INDETERMINATE"


def test_validate_accepts_a_strict_subset_of_block_names():
    """RELIED-UPON CONTRACT: a producer may emit only SOME blocks.

    ``heartbeat_schema.validate()`` never requires every name in
    ``BLOCK_NAMES`` to be present — a block is a question the producer
    is ABLE to answer, and a producer that cannot see a given question
    at all (e.g. a Proxmox host, which has no view of `timing`/`gaps`/
    `uploads`/`manifest`) must be able to emit only the blocks that
    apply to it without being rejected as malformed.

    scripts/proxmox/pm-heartbeat.py (sigmond fleet-awareness task PM-1)
    is the first real producer that relies on this: it emits
    ``{versions, doctor, resources}``, plus ``rac`` on a host that carries
    the switch script, and nothing else. This test turns
    an earlier code review's "missing block names are not flagged"
    observation into documented, tested behavior, so nobody "fixes"
    validate() into requiring the full set and silently breaks every
    partial producer.
    """
    envelope = {
        "kind": heartbeat_schema.KIND,
        "schema_version": heartbeat_schema.SCHEMA_VERSION,
        "station": "b4-pm",
        "emitted_at": "2026-08-20T14:05:06Z",
        "interval_sec": 300,
        "rollup": {"verdict": "VALID", "reason": "versions: 2 read"},
        "blocks": {
            "versions": {"verdict": "VALID", "reason": "2 read"},
            "doctor": {"verdict": "VALID", "reason": "3 checks passed"},
            "resources": {"verdict": "VALID", "reason": "host counters read"},
        },
    }
    block_names = set(envelope["blocks"])
    assert block_names < set(heartbeat_schema.BLOCK_NAMES), (
        "fixture must be a STRICT subset to pin the behavior under test")
    assert heartbeat_schema.validate(envelope) == []


def test_validate_accepts_the_hosts_rac_block():
    """A Proxmox host reports the operator's switch for remote access in a
    block of its own (tasks/plan-remote-access.md section 4).  The server's
    copy of validate() must know the name before any host sends it: an
    unknown block name quarantines the whole envelope, and a quarantined
    host looks silent on the board."""
    envelope = {
        "kind": heartbeat_schema.KIND,
        "schema_version": heartbeat_schema.SCHEMA_VERSION,
        "station": "b4-pm",
        "emitted_at": "2026-10-09T19:00:02Z",
        "interval_sec": 300,
        "rollup": {"verdict": "VALID", "reason": "versions: 2 read"},
        "blocks": {
            "versions": {"verdict": "VALID", "reason": "2 read"},
            "rac": {"verdict": "VALID", "reason": "off by the operator since 2026-10-09T18:22:05Z",
                    "data": {"wish": "off"}},
        },
    }
    assert heartbeat_schema.validate(envelope) == []
    envelope["blocks"]["tunnel"] = {"verdict": "VALID", "reason": "x"}
    assert any("unknown block 'tunnel'" in e for e in heartbeat_schema.validate(envelope))


def test_the_stations_own_block_set_holds_no_host_block():
    """sigmond.heartbeat assembles BLOCK_NAMES.  A host block there would
    make every decoder VM report a block it has no view of."""
    assert heartbeat_schema.HOST_BLOCK_NAMES == ("rac",)
    assert not set(heartbeat_schema.HOST_BLOCK_NAMES) & set(heartbeat_schema.BLOCK_NAMES)
    assert heartbeat_schema.ALL_BLOCK_NAMES == (
        heartbeat_schema.BLOCK_NAMES + heartbeat_schema.HOST_BLOCK_NAMES)
    assert len(heartbeat_schema.BLOCK_NAMES) == 8


# --- sigmond#53: uploads policy -------------------------------------------

def test_uploads_disabled_by_policy_reads_valid_with_reason():
    """A station that has switched outbound uploads off by policy is NOT
    'unsure' — the board must say so in words, and the data must carry the
    policy so a reader can tell policy from idleness."""
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "pipelines": [], "cursors": [],
        "policy": {"enabled": False, "reason": "no HF antenna"}}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "uploads disabled by policy (no HF antenna) — heartbeat only")
    assert block["data"]["policy"] == {"enabled": False, "reason": "no HF antenna"}


def test_uploads_disabled_by_policy_keeps_a_real_backlog_verdict():
    """Leftover dead letters are still dead letters; policy is appended,
    not substituted — the board must not paint junk green by policy."""
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "cursors": [],
        "pipelines": [{"name": "wspr-wsprdaemon", "dead_letter_count": 7,
                       "deliverable_count": 0}],
        "policy": {"enabled": False, "reason": "no HF antenna"}}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "INVALID"
    assert block["reason"] == (
        "dead letters in wspr-wsprdaemon(7) (uploads disabled by policy; leftovers)")


def test_uploads_policy_enabled_changes_nothing():
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "pipelines": [], "cursors": [],
        "policy": {"enabled": True, "reason": ""}}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "VALID"
    assert block["reason"] == "no backlog, no dead letters"


def test_default_readers_merge_uploads_policy_into_raw():
    """The production wiring: default_readers(uploads_policy=...) hands the
    policy to the uploads reader so the mapper sees it beside the backlog."""
    from sigmond.heartbeat import default_readers
    with mock.patch("sigmond.heartbeat._read_backlog",
                    return_value={"readable": True, "pipelines": [], "cursors": []}):
        readers = default_readers(
            uploads_policy={"enabled": False, "reason": "no HF antenna"})
        raw = readers["uploads"]()
    assert raw["policy"] == {"enabled": False, "reason": "no HF antenna"}
    assert raw["readable"] is True


# --- sigmond#49: the board must see disk pressure --------------------------

def _disk(path, pct_used, avail_mib, total_gib=245):
    return {"path": path, "total_bytes": total_gib * 2**30,
            "avail_bytes": avail_mib * 2**20, "pct_used": pct_used}


def test_resources_disk_healthy_is_valid_and_named():
    env = assemble(NOW, CONFIG, rich_readers(resources=lambda: {
        "llc": {"available": False}, "irqs": {}, "radiod": {},
        "disk": [_disk("/", 64.0, 85 * 1024)]}))
    block = env["blocks"]["resources"]
    assert block["verdict"] == "VALID"
    assert block["data"]["disk"][0]["path"] == "/"
    assert "disk / 64%" in block["reason"]


def test_resources_disk_pressure_is_inconclusive():
    env = assemble(NOW, CONFIG, rich_readers(resources=lambda: {
        "llc": {"available": False}, "irqs": {}, "radiod": {},
        "disk": [_disk("/", 92.0, 20 * 1024)]}))
    block = env["blocks"]["resources"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert "disk pressure" in block["reason"] and "/ 92%" in block["reason"]


def test_resources_disk_nearly_full_is_invalid():
    """The 2026-08-21 drill: 100% full, board read VALID.  Never again."""
    env = assemble(NOW, CONFIG, rich_readers(resources=lambda: {
        "llc": {"available": False}, "irqs": {}, "radiod": {},
        "disk": [_disk("/", 100.0, 0)]}))
    block = env["blocks"]["resources"]
    assert block["verdict"] == "INVALID"
    assert "disk nearly full" in block["reason"] and "/ 100%" in block["reason"]


def test_resources_disk_low_absolute_headroom_is_invalid_even_at_low_percent():
    """A 4 TB disk at 96% has hundreds of GB; a 20 GB root at 80% with
    300 MiB left is about to fail writes — judge headroom too."""
    env = assemble(NOW, CONFIG, rich_readers(resources=lambda: {
        "llc": {"available": False}, "irqs": {}, "radiod": {},
        "disk": [_disk("/", 80.0, 300, total_gib=20)]}))
    assert env["blocks"]["resources"]["verdict"] == "INVALID"


def test_resources_worst_filesystem_decides():
    env = assemble(NOW, CONFIG, rich_readers(resources=lambda: {
        "llc": {"available": False}, "irqs": {}, "radiod": {},
        "disk": [_disk("/", 40.0, 100 * 1024), _disk("/var/lib/timestd", 98.0, 500)]}))
    block = env["blocks"]["resources"]
    assert block["verdict"] == "INVALID"
    assert "/var/lib/timestd 98%" in block["reason"]


def test_resources_without_disk_field_is_unchanged():
    """Older producers carry no disk list — must not become INDETERMINATE."""
    env = assemble(NOW, CONFIG, rich_readers(resources=lambda: {
        "llc": {"available": False}, "irqs": {}, "radiod": {}}))
    assert env["blocks"]["resources"]["verdict"] == "VALID"


def test_uploads_discard_mode_reads_valid_and_says_discard():
    """Discard ships nothing on purpose; the board must not read it as hold
    (which keeps a backlog) or as a fault."""
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "pipelines": [], "cursors": [],
        "policy": {"enabled": False, "mode": "discard", "reason": "bench"}}))
    block = env["blocks"]["uploads"]
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "discard mode (bench) — data acked locally, nothing shipped")


# ---------------------------------------------------------------------------
# v3.71: a lost RX888 on the doctor block
# ---------------------------------------------------------------------------

def test_doctor_with_only_sdr_recovered_is_inconclusive_and_says_how_often():
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (False, [
        FakeFinding("ka9q-radio", "sdr-recovered",
                    "RX888 lost 2 time(s) in 24 h, last at 2026-10-10 14:48Z "
                    "(radiod-exit, 1 event(s)); recovered")])))
    block = env["blocks"]["doctor"]
    assert block["verdict"] == "INCONCLUSIVE"
    assert "sdr-recovered" in block["reason"]
    assert "lost 2 time(s) in 24 h" in block["reason"]
    assert heartbeat_schema.validate(env) == []


def test_sdr_recovered_beside_any_other_finding_is_invalid():
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (False, [
        FakeFinding("ka9q-radio", "sdr-recovered", "lost 1 time(s)"),
        FakeFinding("sigmond", "dirty", "1 modified file"),
    ])))
    assert env["blocks"]["doctor"]["verdict"] == "INVALID"


@pytest.mark.parametrize("kind", ["sdr-lost", "sdr-flapping", "sdr-down-long", "sdr-record-unreadable"])
def test_a_lost_flapping_or_long_down_rx888_is_invalid(kind):
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (False, [
        FakeFinding("ka9q-radio", kind, "RX888 off the bus now")])))
    block = env["blocks"]["doctor"]
    assert block["verdict"] == "INVALID"
    assert kind in block["reason"] and "RX888 off the bus now" in block["reason"]


def test_an_sdr_detail_reaches_the_reason_printable_and_bounded():
    env = assemble(NOW, CONFIG, rich_readers(doctor=lambda: (False, [
        FakeFinding("ka9q-radio", "sdr-recovered", "\x1b[31m" + "é" * 1000)])))
    reason = env["blocks"]["doctor"]["reason"]
    assert reason.isascii() and reason.isprintable()
    assert len(reason) < 300


def test_the_wire_contract_stands():
    assert heartbeat_schema.KIND == "station_heartbeat"
    assert heartbeat_schema.SCHEMA_VERSION == 1
    assert heartbeat_schema.VERDICTS == ("VALID", "INVALID", "INCONCLUSIVE", "INDETERMINATE")
    assert heartbeat_schema.PRECEDENCE == {"VALID": 0, "INCONCLUSIVE": 1,
                                           "INDETERMINATE": 2, "INVALID": 3}


def test_only_past_recovered_events_count_as_soft():
    # Soft = something happened, the station works again, someone should know:
    # the RX888 came back (sdr-recovered), or the sink space cap dropped
    # unshipped rows (sink-dropped-unshipped; reported for 7 days).
    from sigmond.doctor import SOFT_FINDING_KINDS
    assert SOFT_FINDING_KINDS == frozenset({"sdr-recovered", "sink-dropped-unshipped"})


# ---------------------------------------------------------------------------
# resources carries the storage ledger's worst stage
# ---------------------------------------------------------------------------

def _storage(stage, stores=None, alarms=0):
    return {"worst_stage": stage, "stores": stores or [], "alarms": alarms}


def _res_raw(**kw):
    return {"llc": {"available": True}, "irqs": {}, **kw}


def test_storage_final_makes_resources_invalid():
    from sigmond.heartbeat import _map_resources
    raw = _res_raw(storage=_storage("FINAL"))
    assert _map_resources(raw)["verdict"] == "INVALID"


def test_storage_watch_is_inconclusive():
    from sigmond.heartbeat import _map_resources
    for stage in ("WATCH", "TIGHTEN", "DEMAND"):
        raw = _res_raw(storage=_storage(stage))
        assert _map_resources(raw)["verdict"] == "INCONCLUSIVE", stage
    block = _map_resources(_res_raw(storage=_storage("OK")))
    assert block["verdict"] == "VALID"


def test_missing_ledger_status_is_indeterminate_not_valid():
    from sigmond.heartbeat import _map_resources
    raw = _res_raw(storage=None)
    assert _map_resources(raw)["verdict"] == "INDETERMINATE"


def test_disk_invalid_beats_storage_valid():
    from sigmond.heartbeat import _map_resources
    raw = _res_raw(storage=_storage("OK"),
                   disk=[{"path": "/", "pct_used": 99.0,
                          "avail_bytes": 10 * 2**20}])
    assert _map_resources(raw)["verdict"] == "INVALID"


def test_storage_fault_makes_resources_invalid():
    from sigmond.heartbeat import _map_resources
    assert _map_resources(_res_raw(storage=_storage("FAULT")))["verdict"] == "INVALID"


def _write_status(tmp_path, stage, generated_at, stores=None, alarms=None):
    p = tmp_path / "storage-status.json"
    p.write_text(json.dumps({
        "schema": 1, "generated_at": generated_at, "worst_stage": stage,
        "stores": stores or [], "alarms": alarms or []}))
    return p


def test_read_storage_status_shapes_the_block(tmp_path):
    from sigmond.heartbeat import _read_storage_status
    p = _write_status(tmp_path, "WATCH", "2026-08-20T14:00:00Z",
                      stores=[{"name": "iq", "used_pct": 81.2,
                               "stage": "WATCH", "extra": 1}],
                      alarms=["a", "b"])
    got = _read_storage_status(p, NOW.timestamp())
    assert got == {"worst_stage": "WATCH", "alarms": 2,
                   "stores": [{"name": "iq", "used_pct": 81.2,
                               "stage": "WATCH", "days": None}]}


def test_read_storage_status_carries_each_stores_days(tmp_path):
    from sigmond.heartbeat import _read_storage_status
    p = _write_status(tmp_path, "OK", "2026-08-20T14:00:00Z",
                      stores=[{"name": "root", "used_pct": 40.0, "stage": "OK",
                               "days": 6.5}])
    got = _read_storage_status(p, NOW.timestamp())
    assert got["stores"] == [{"name": "root", "used_pct": 40.0, "stage": "OK", "days": 6.5}]


def test_stale_storage_status_is_indeterminate(tmp_path):
    from sigmond.heartbeat import _read_storage_status, _map_resources
    p = _write_status(tmp_path, "OK", "2026-08-20T13:50:00Z")  # 906 s old
    got = _read_storage_status(p, NOW.timestamp())
    assert got is None
    assert _map_resources(_res_raw(storage=got))["verdict"] == "INDETERMINATE"


def test_unreadable_storage_status_is_none(tmp_path):
    from sigmond.heartbeat import _read_storage_status
    assert _read_storage_status(tmp_path / "nope.json", NOW.timestamp()) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    assert _read_storage_status(bad, NOW.timestamp()) is None
    link = tmp_path / "link.json"
    link.symlink_to(_write_status(tmp_path, "OK", "2026-08-20T14:05:00Z"))
    assert _read_storage_status(link, NOW.timestamp()) is None


def test_storage_status_path_matches_the_ledger():
    from sigmond.heartbeat import STORAGE_STATUS_PATH
    from sigmond.storage.tick import STATUS_PATH
    assert STORAGE_STATUS_PATH == STATUS_PATH


# The storage key only where the ledger's timer runs (final review item 8)

def test_no_storage_key_where_the_ledger_timer_is_absent():
    from sigmond.heartbeat import _add_storage, _map_resources
    fields = {"load1": 0.1}
    _add_storage(fields, timer_enabled=lambda: False,
                 read=lambda: {"worst_stage": "OK", "stores": [], "alarms": 0})
    assert "storage" not in fields
    raw = _res_raw()
    raw.pop("storage", None)
    assert _map_resources(raw)["verdict"] == "VALID"      # the old verdict stands


def test_the_storage_key_where_the_ledger_timer_runs():
    from sigmond.heartbeat import _add_storage
    fields = {}
    _add_storage(fields, timer_enabled=lambda: True, read=lambda: None)
    assert "storage" in fields and fields["storage"] is None    # stale: INDETERMINATE
    fields = {}
    _add_storage(fields, timer_enabled=lambda: True, read=lambda: _storage("OK"))
    assert fields["storage"]["worst_stage"] == "OK"


def test_the_timer_check_asks_systemctl_and_fails_to_absent():
    from types import SimpleNamespace
    from sigmond.heartbeat import _storage_timer_enabled
    seen = []

    def run(argv, **kw):
        seen.append(argv)
        return SimpleNamespace(returncode=0)
    assert _storage_timer_enabled(run=run) is True
    assert seen == [["systemctl", "is-enabled", "--quiet", "sigmond-storage.timer"]]
    assert _storage_timer_enabled(run=lambda a, **k: SimpleNamespace(returncode=1)) is False

    def boom(argv, **kw):
        raise OSError("no systemctl")
    assert _storage_timer_enabled(run=boom) is False


def test_read_authority_carries_the_standard_timing_fields_to_the_label(tmp_path):
    """AC0G-B4 and SIGMA, v3.97 canary 2026-12-13: authority.json carried
    time_uncertainty_ns = 2017, but the board's timing cell read "T6 · A1"
    with no U.  _read_authority copied a fixed list of keys and dropped the
    five standard fields that _map_timing reads.  Through the real reader,
    the label must end in " · U 2.0 µs"."""
    path = tmp_path / "authority.json"
    path.write_text(json.dumps(dict(
        AUTHORITY_V1, t_level_active="T6", t_level_witnesses=["T5", "T4"],
        time_uncertainty_ns=2017, time_coverage_factor=2, time_source="GNSS",
        clock_state="locked", time_method="ts1-pps-injection",
        frequency_source="GNSS", frequency_provenance="measured",
        time_floor_source="placeholder")))
    now = time.time()
    os.utime(path, (now - 5, now - 5))
    out = _read_authority(str(path), now=now)
    for key in ("time_uncertainty_ns", "time_source", "clock_state",
                "time_method", "frequency_provenance"):
        assert key in out, key
    env = assemble(NOW, CONFIG, rich_readers(timing=lambda: out))
    timing = env["blocks"]["timing"]
    assert timing["data"]["time_uncertainty_ns"] == 2017
    assert " · U " in timing["reason"], timing["reason"]


# Arrival at the repository (hs-uploader's per-pipeline `arrival` key).
# Absent key = an older hs-uploader: the text stays exactly as before.

def _listing(through, unconfirmed=()):
    return {"kind": "listing", "confirmed_through": through,
            "unconfirmed": list(unconfirmed)}


def test_uploads_valid_names_arrival_confirmed():
    block = _uploads_block(
        {"name": "grape-psws", "deliverable_count": 0, "dead_letter_count": 0,
         "arrival": _listing("OBS2026-12-17T00-00")})
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "no backlog, no dead letters; "
        "arrival confirmed through OBS2026-12-17T00-00 (grape-psws)")
    assert block["data"]["arrival"] == {
        "grape-psws": _listing("OBS2026-12-17T00-00")}


def test_uploads_several_listing_pipelines_join_with_semicolons():
    block = _uploads_block(
        {"name": "a", "arrival": _listing("D1")},
        {"name": "b", "arrival": _listing("D2")},
        {"name": "c", "arrival": _listing(None)})
    assert block["reason"].endswith(
        "; arrival confirmed through D1 (a); arrival confirmed through D2 (b)")


def test_uploads_names_not_checkable():
    block = _uploads_block(
        {"name": "wspr-wsprdaemon", "deliverable_count": 0,
         "dead_letter_count": 0, "arrival": {"kind": "none"}},
        {"name": "other", "arrival": {"kind": "none"}})
    assert block["verdict"] == "VALID"
    assert block["reason"].endswith(
        "; arrival not checkable: wspr-wsprdaemon, other")
    assert block["data"]["arrival"]["wspr-wsprdaemon"] == {"kind": "none"}


LOST = "arrival lost after handoff (repository side): "


def test_unconfirmed_dataset_is_valid_with_a_note():
    # Ruling R11: after handoff the day belongs to PSWS.  A loss there is
    # information, not a station fault.
    block = _uploads_block(
        {"name": "grape-psws", "deliverable_count": 0, "dead_letter_count": 0,
         "arrival": _listing("OBS2026-12-16T00-00", ["OBS2026-12-17T00-00"])})
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "no backlog, no dead letters; "
        "arrival confirmed through OBS2026-12-16T00-00 (grape-psws); "
        + LOST + "grape-psws OBS2026-12-17T00-00")


def test_unconfirmed_list_caps_at_three_then_plus_n_more():
    block = _uploads_block(
        {"name": "grape-psws",
         "arrival": _listing(None, ["d1", "d2", "d3", "d4", "d5"])})
    assert block["verdict"] == "VALID"
    assert block["reason"].endswith(LOST + "grape-psws d1, d2, d3, +2 more")


def test_arrival_never_touches_invalid_or_retrying():
    """Arrival text rides VALID only; worse blocks stay byte-identical."""
    def both(pipe):
        old = {k: v for k, v in pipe.items() if k != "arrival"}
        new, old = _uploads_block(pipe), _uploads_block(old)
        assert "arrival" not in new["data"]
        # the pipelines list echoes its input; every other field is identical
        new["data"] = {k: v for k, v in new["data"].items() if k != "pipelines"}
        old["data"] = {k: v for k, v in old["data"].items() if k != "pipelines"}
        return new, old
    new, old = both(
        {"name": "heartbeat", "dead_letter_recent_count": 2,
         "dead_letter_count": 2, "arrival": _listing("D1", ["D2"])})
    assert new == old
    assert new["verdict"] == "INVALID"
    assert new["reason"] == "dead letters in heartbeat(2)"
    new, old = both(
        {"name": "p", "deliverable_count": 9, "dead_letter_count": 0,
         "arrival": _listing("D1", ["D2"])})
    assert new == old
    assert new["reason"] == "9 deliverables retrying (p)"


def _policy_block(mode, arrival):
    env = assemble(NOW, CONFIG, rich_readers(uploads=lambda: {
        "readable": True, "cursors": [],
        "policy": {"enabled": False, "mode": mode, "reason": "test"},
        "pipelines": [{"name": "p", "arrival": arrival}]}))
    return env["blocks"]["uploads"]


def test_discard_mode_carries_no_arrival():
    block = _policy_block("discard", _listing("D1", ["D2"]))
    assert block["verdict"] == "VALID"
    assert "arrival" not in block["reason"]
    assert "arrival" not in block["data"]


def test_disabled_policy_carries_no_arrival():
    block = _policy_block("off", _listing("D1", ["D2"]))
    assert block["verdict"] == "VALID"
    assert "arrival" not in block["reason"]
    assert "arrival" not in block["data"]


def test_lost_arrival_keeps_old_history_note_and_comes_last():
    block = _uploads_block(
        {"name": "h", "dead_letter_count": 5, "dead_letter_recent_count": 0,
         "dead_letter_newest": "2026-10-01T00:00:00+00:00"},
        {"name": "g", "arrival": _listing("D1", ["D2"])})
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "no backlog; 5 old dead letters in h, newest 2026-10-01; "
        "arrival confirmed through D1 (g); " + LOST + "g D2")


def test_lost_arrival_alone_is_valid():
    block = _uploads_block({"name": "g", "arrival": _listing(None, ["D2"])})
    assert block["verdict"] == "VALID"
    assert block["reason"] == "no backlog, no dead letters; " + LOST + "g D2"


def test_unconfirmed_cap_boundary():
    three = _uploads_block({"name": "g", "arrival": _listing(None, list("abc"))})
    assert three["reason"].endswith(LOST + "g a, b, c")
    four = _uploads_block({"name": "g", "arrival": _listing(None, list("abcd"))})
    assert four["reason"].endswith(LOST + "g a, b, c, +1 more")


def test_lost_arrival_in_two_pipelines():
    block = _uploads_block(
        {"name": "g", "arrival": _listing(None, ["D2"])},
        {"name": "m", "arrival": _listing(None, ["Z1"])})
    assert block["verdict"] == "VALID"
    assert block["reason"].endswith(LOST + "g D2; m Z1")


def test_none_and_listing_pipelines_mix():
    block = _uploads_block(
        {"name": "w", "arrival": {"kind": "none"}},
        {"name": "g", "arrival": _listing("D1")})
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "no backlog, no dead letters; arrival confirmed through D1 (g); "
        "arrival not checkable: w")


def test_malformed_arrival_never_raises():
    for bad in ({"kind": "listing", "confirmed_through": None, "unconfirmed": 5},
                {"kind": "listing", "confirmed_through": None,
                 "unconfirmed": "abc"},
                {"kind": "listing", "confirmed_through": 7,
                 "unconfirmed": [1, None]},
                "garbage", 42, ["x"], {"kind": "bogus"}, {}):
        block = _uploads_block({"name": "g", "arrival": bad})
        assert block["verdict"] == "VALID", bad
        assert block["reason"] == "no backlog, no dead letters", bad


def test_older_hs_uploader_without_arrival_unchanged():
    block = _uploads_block(
        {"name": "grape-psws", "deliverable_count": 0, "dead_letter_count": 0})
    assert block["verdict"] == "VALID"
    assert block["reason"] == "no backlog, no dead letters"
    assert "arrival" not in block["data"]


# kind "receipt": a wsprdaemon pipeline checked against gateway receipts.
# Missing or corrupt at the gateway is our side of the boundary, so its
# unconfirmed tarballs read as a failed handoff, not a repository loss.

def _receipt(through, unconfirmed=(), count=None):
    arr = {"kind": "receipt", "confirmed_through": through,
           "unconfirmed": list(unconfirmed)}
    if count is not None:
        arr["unconfirmed_count"] = count
    return arr


HANDOFF = "handoff to the gateway failed: "


def test_receipt_names_arrival_confirmed():
    block = _uploads_block(
        {"name": "wspr-wd", "deliverable_count": 0, "dead_letter_count": 0,
         "arrival": _receipt("AC0G_B1_261217_1200.tbz")})
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "no backlog, no dead letters; "
        "arrival confirmed through AC0G_B1_261217_1200.tbz (wspr-wd)")
    assert block["data"]["arrival"] == {
        "wspr-wd": _receipt("AC0G_B1_261217_1200.tbz")}


def test_receipt_unconfirmed_reads_handoff_failed():
    block = _uploads_block(
        {"name": "wspr-wd",
         "arrival": _receipt("T1.tbz", ["T2.tbz", "T3.tbz"])})
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "no backlog, no dead letters; arrival confirmed through T1.tbz "
        "(wspr-wd); " + HANDOFF + "wspr-wd T2.tbz, T3.tbz")
    assert LOST not in block["reason"]


def test_receipt_plus_n_more_uses_unconfirmed_count():
    block = _uploads_block(
        {"name": "w", "arrival": _receipt(None, ["a", "b", "c", "d"], 57)})
    assert block["reason"].endswith(HANDOFF + "w a, b, c, +54 more")


def test_listing_plus_n_more_uses_unconfirmed_count():
    arr = dict(_listing(None, ["d1", "d2", "d3", "d4"]), unconfirmed_count=30)
    block = _uploads_block({"name": "g", "arrival": arr})
    assert block["reason"].endswith(LOST + "g d1, d2, d3, +27 more")


def test_bad_unconfirmed_count_falls_back_to_list_length():
    for bad in ("57", None, -1, 2, True, 3.5):
        arr = _receipt(None, ["a", "b", "c", "d"])
        arr["unconfirmed_count"] = bad
        block = _uploads_block({"name": "w", "arrival": arr})
        assert block["reason"].endswith(HANDOFF + "w a, b, c, +1 more"), bad


def test_listing_and_receipt_losses_both_shown_in_order():
    block = _uploads_block(
        {"name": "g", "arrival": _listing(None, ["D2"])},
        {"name": "w", "arrival": _receipt(None, ["T2.tbz"])},
        {"name": "n", "arrival": {"kind": "none"}})
    assert block["verdict"] == "VALID"
    assert block["reason"] == (
        "no backlog, no dead letters; arrival not checkable: n; "
        + LOST + "g D2; " + HANDOFF + "w T2.tbz")


def test_receipt_never_touches_invalid_or_retrying():
    block = _uploads_block(
        {"name": "w", "deliverable_count": 9, "dead_letter_count": 0,
         "arrival": _receipt("T1", ["T2"])})
    assert block["reason"] == "9 deliverables retrying (w)"
    assert "arrival" not in block["data"]


def test_malformed_receipt_never_raises():
    for bad in ({"kind": "receipt", "confirmed_through": None, "unconfirmed": 5},
                {"kind": "receipt", "confirmed_through": None,
                 "unconfirmed": "abc", "unconfirmed_count": "x"},
                {"kind": "receipt", "confirmed_through": 7,
                 "unconfirmed": [1, None], "unconfirmed_count": 99}):
        block = _uploads_block({"name": "w", "arrival": bad})
        assert block["verdict"] == "VALID", bad
        assert block["reason"] == "no backlog, no dead letters", bad
