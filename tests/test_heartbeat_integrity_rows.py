"""_integrity_rows parses each day file once per tick and skips lines that
cannot fall in the window, yet returns exactly the rows the plain
parse-everything reader returned."""
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))

import pytest

from sigmond import heartbeat as HB

# 00:30:30 UTC: the hour's window starts yesterday at 23:30:30.
NOW = datetime(2026, 12, 12, 0, 30, 30, tzinfo=timezone.utc).timestamp()


def _reference(directory, now):
    """The reader as it was before the tick trim: parse every line."""
    day = datetime.fromtimestamp(now, tz=timezone.utc)
    names = [(day - timedelta(days=1)).strftime("%Y%m%d"), day.strftime("%Y%m%d")]
    start = now - HB.INTEGRITY_WINDOW_SEC
    rows = []
    for name in names:
        try:
            text = Path(directory, f"{name}.jsonl").read_text()
        except FileNotFoundError:
            continue
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            try:
                t = datetime.strptime(row.get("utc", ""), HB.GAP_ROW_UTC_FORMAT_S
                                      ).replace(tzinfo=timezone.utc).timestamp()
            except (TypeError, ValueError):
                continue
            if start < t <= now + 60:
                row["_t"] = t
                rows.append(row)
    return rows


def _stamp(t):
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(t, kind="machine", **kw):
    r = {"kind": kind, "utc": _stamp(t), "n": int(t) % 1000}
    r.update(kw)
    return json.dumps(r)


ODD = [
    "", "not json", "[1, 2]", "3", '{"kind": "machine"}', '{"kind": "machine", "utc": 5}',
    '{"kind": "machine", "utc": "2026-13-45T99:00:00Z"}',
    '{"kind": "machine", "utc": "yesterday"}',
    '{"kind": "machine", "utc": "2026-12-11T23:45:0Z"}',      # strptime takes it
    '{"kind": "machine", "utc": "2026-12-12T0:5:00Z"}',       # not zero-padded
    '{"kind": "machine", "utc": "2026-12-12T00:10:00Z"} trailing',
    '{"steps": [{"utc": "2000-01-01T00:00:00Z"}], "kind": "radiod", '
    '"utc": "2026-12-12T00:20:00Z"}',                          # nested utc first
    '{"kind": "machine", "utc": "2026-12-12T00:11:00+00:00"}',
    '{"kind": "machine", "utc": "2026-12-12T00:+1:00Z"}',       # int() takes +1
    '{"kind": "machine", "utc": "2026-12-12T00: 5:00Z"}',
    '{"kind": "machine", "utc": "2026-12-12T00:2_:00Z"}',
    '{"kind": "machine", "utc": "2026-12-12T00:12:00Z", "utc": "2000-01-01T00:00:00Z"}',
    '{"utc": "2026-12-12T00:13:00Z", "kind": "load"}',
]


def _fixture(tmp_path):
    y = [_row(NOW - 40000 + 30 * i, kind="radiod") for i in range(0, 1300)]
    y += [_row(NOW - 3600 - 1), _row(NOW - 3600), _row(NOW - 3600 + 1)]
    y += ODD[:8]
    td = [_row(NOW - 1800 + 60 * i, kind=k)
          for i, k in enumerate(["machine", "radiod", "load"] * 10)]
    td += ODD[8:]
    td += [_row(NOW + 60), _row(NOW + 61), _row(NOW + 5000)]
    (tmp_path / "20261211.jsonl").write_text("\n".join(y) + "\n")
    (tmp_path / "20261212.jsonl").write_text("\n".join(td) + "\n")


@pytest.mark.parametrize("dt", [0, -45, 17, 1800, 3500, 7000])
def test_rows_identical_to_parse_everything(tmp_path, dt):
    _fixture(tmp_path)
    now = NOW + dt
    got = HB._integrity_rows(str(tmp_path), now)
    assert got == _reference(str(tmp_path), now)
    assert got                                         # the fixture does reach the window


def test_window_spans_midnight_and_keeps_order(tmp_path):
    _fixture(tmp_path)
    rows = HB._integrity_rows(str(tmp_path), NOW)
    ts = [r["_t"] for r in rows]
    midnight = datetime(2026, 12, 12, tzinfo=timezone.utc).timestamp()
    assert any(t < midnight for t in ts) and any(t >= midnight for t in ts)
    assert NOW - 3600 not in ts                        # start is exclusive
    assert NOW + 60 in ts and NOW + 61 not in ts       # now + 60 is inclusive


def test_second_call_in_a_tick_does_not_reparse(tmp_path, monkeypatch):
    _fixture(tmp_path)
    first = HB._integrity_rows(str(tmp_path), NOW)
    calls = []
    real = json.loads
    monkeypatch.setattr(HB.json, "loads", lambda s, *a, **k: calls.append(1) or real(s, *a, **k))
    again = HB._integrity_rows(str(tmp_path), NOW + 0.4)     # the next reader's own clock
    assert calls == []
    assert again == _reference(str(tmp_path), NOW + 0.4)
    assert first == _reference(str(tmp_path), NOW)


def test_cached_rows_are_copies(tmp_path):
    _fixture(tmp_path)
    HB._integrity_rows(str(tmp_path), NOW)[0]["junk"] = 1
    assert "junk" not in HB._integrity_rows(str(tmp_path), NOW)[0]


def test_appended_row_is_seen(tmp_path):
    _fixture(tmp_path)
    HB._integrity_rows(str(tmp_path), NOW)
    with open(tmp_path / "20261212.jsonl", "a") as fh:
        fh.write(_row(NOW + 10, kind="load") + "\n")
    assert HB._integrity_rows(str(tmp_path), NOW + 20) == _reference(str(tmp_path), NOW + 20)


@pytest.mark.parametrize("stamp", ["2026-12-23T00:+1:00Z", "2026-12-23T00: 1:00Z",
                                   "2026-12-23T00:-0:00Z", "2026-12-23T00:2_:00Z"])
def test_signed_or_spaced_fields_are_dropped(tmp_path, stamp):
    now = datetime(2026, 12, 23, 0, 30, 0, tzinfo=timezone.utc).timestamp()
    (tmp_path / "20261223.jsonl").write_text(
        json.dumps({"kind": "machine", "utc": stamp}) + "\n"
        + _row(now - 60) + "\n")
    got = HB._integrity_rows(str(tmp_path), now)
    assert [r["_t"] for r in got] == [now - 60]
    assert got == _reference(str(tmp_path), now)
    with pytest.raises(ValueError):
        HB._utc_epoch_s(stamp)
