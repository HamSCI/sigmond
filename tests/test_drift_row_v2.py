"""sigmondb.station_drift schema 2: the station reports for itself.

The row keeps every schema-1 column and adds the station's designator,
site, role, the release it follows, its component versions, instruments,
clients and fix-grouped actions (2026-12-08 plan, Phase B3).  The server is
built to exactly these names; a rename breaks ingest.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "lib"))

from sigmond.coordination import (Coordination, Host, Radiod,  # noqa: E402
                                  Site, Station)
from sigmond.drift import facts, publish  # noqa: E402
from sigmond.drift.model import Item, Report  # noqa: E402
from sigmond.receivers import Receiver  # noqa: E402

SCHEMA1 = {"time", "reporter_id", "host_key", "hostname", "receivers_json",
           "release", "baseline", "n_fault", "n_drift", "n_accepted",
           "counts_json", "faults_json", "reminders_json", "schema_version"}
SCHEMA2_NEW = {"station", "site_name", "role", "rx_call", "rx_grid",
               "following_json", "versions_json", "instruments_json",
               "clients_json", "actions_json"}

SHA = {"sigmond": "65e7b56" + "a" * 33, "hf-timestd": "1234567" + "b" * 33}


def _report():
    r = Report(station="AC0G-B1", release="v3.95", baseline="blessed",
               generated_at="2026-12-08T01:02:03Z")
    r.following = {"release": "v3.96", "candidate": False,
                   "components": dict(SHA)}
    r.items = [
        Item("source", "drift", "hf-timestd", "1234567 -> 7654321",
             "smd align --apply"),
        Item("source", "drift", "sigmond", "a -> b", "smd align --apply"),
        Item("unit", "fault", "x.service", "dead", "smd restart x"),
    ]
    return r


def _coord():
    return Coordination(
        host=Host(call="AC0G", grid="EM38ww"),
        station=Station(designator="AC0G-B1"),
        site=Site(name="AC0G home"),
        radiods={"b1a": Radiod(id="b1a", status_dns="b1a-status.local",
                               sdr_serial="ABC"),
                 "b1b": Radiod(id="b1b", status_dns="b1b-status.local")})


INSTR = [{"type": "rx888", "model": "RX888mk2", "state": "ok",
          "serial": "ABC", "detail": {}}]
VERS = {"sigmond": {"sha": "65e7b56aa", "pin": "65e7b56aa", "want": "65e7b56aa"}}
CLIENTS = {"hf-timestd": "active", "ka9q-radio": "failed"}


def _row(mid, **kw):
    args = dict(machine_id=mid, coord=_coord(), receivers=[],
                hostname="b1", instruments=INSTR, versions=VERS,
                clients=CLIENTS, role="radiod-only")
    args.update(kw)
    return publish.build_row(_report(), **args)


def _mid(tmp_path):
    p = tmp_path / "machine-id"
    p.write_text("0123456789abcdef\n")
    return p


def test_schema_2_has_every_column_and_only_strings_for_new_ones(tmp_path):
    row = _row(_mid(tmp_path))
    assert publish.SCHEMA_VERSION == 2 and row["schema_version"] == 2
    assert set(row) == SCHEMA1 | SCHEMA2_NEW
    for k in SCHEMA2_NEW:
        assert isinstance(row[k], str), k


def test_identity_columns(tmp_path):
    row = _row(_mid(tmp_path))
    assert row["station"] == "AC0G-B1"
    assert row["reporter_id"] == "AC0G-B1"     # same value in v2
    assert row["rx_call"] == "AC0G-B1"
    assert row["rx_grid"] == "EM38ww"
    assert row["site_name"] == "AC0G home"
    assert row["role"] == "radiod-only"


def test_role_is_full_or_radiod_only(tmp_path):
    assert _row(_mid(tmp_path), role="full")["role"] == "full"
    assert _row(_mid(tmp_path), role="bogus")["role"] == "full"


def test_following_json(tmp_path):
    f = json.loads(_row(_mid(tmp_path))["following_json"])
    assert f == {"release": "v3.96", "candidate": False}


def test_following_falls_back_to_the_aligned_record(tmp_path):
    r = _report()
    r.following = None
    row = publish.build_row(r, machine_id=_mid(tmp_path), coord=_coord(),
                            receivers=[], hostname="b1", instruments=[],
                            versions={}, clients={}, role="full")
    assert json.loads(row["following_json"]) == {"release": "v3.95",
                                                 "candidate": False}


def test_instruments_clients_versions_pass_through(tmp_path):
    row = _row(_mid(tmp_path))
    assert json.loads(row["instruments_json"]) == INSTR
    assert json.loads(row["clients_json"]) == CLIENTS
    assert json.loads(row["versions_json"]) == VERS


def test_actions_group_items_by_fix(tmp_path):
    acts = json.loads(_row(_mid(tmp_path))["actions_json"])
    assert acts == [
        {"fix": "smd restart x", "subjects": ["x.service"], "count": 1},
        {"fix": "smd align --apply", "subjects": ["hf-timestd", "sigmond"],
         "count": 2},
    ]


def test_receivers_name_their_instrument(tmp_path):
    recs = [Receiver(reporter_id="AC0G/B1A", radiod="b1a-status.local"),
            Receiver(reporter_id="AC0G/B1B", radiod="b1b-status.local"),
            Receiver(reporter_id="AC0G/K", kiwisdr="kiwi.lan:8073")]
    rx = json.loads(_row(_mid(tmp_path), receivers=recs)["receivers_json"])
    by = {r["reporter_id"]: r["instrument"] for r in rx}
    assert by == {"AC0G/B1A": "rx888", "AC0G/B1B": "", "AC0G/K": "kiwisdr"}


def test_hostless_receiver_entry_names_its_instrument(tmp_path):
    rx = json.loads(_row(_mid(tmp_path))["receivers_json"])
    assert rx[0]["reporter_id"] == "AC0G-B1"
    assert rx[0]["instrument"] == "rx888"


def test_a_failing_live_reader_costs_only_its_column(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no")
    monkeypatch.setattr(publish, "_live_instruments", boom)
    monkeypatch.setattr(publish, "_live_versions", boom)
    monkeypatch.setattr(publish, "_live_clients", boom)
    row = publish.build_row(_report(), machine_id=_mid(tmp_path),
                            coord=_coord(), receivers=[], hostname="b1",
                            role="full")
    assert json.loads(row["instruments_json"]) == []
    assert json.loads(row["versions_json"]) == {}
    assert json.loads(row["clients_json"]) == {}


# ---- facts: versions -------------------------------------------------------

def test_versions_sha_pin_want(tmp_path):
    a = tmp_path / "sigmond"
    a.mkdir()
    (a / ".pin").write_text(SHA["sigmond"] + "\n")
    b = tmp_path / "hf-timestd"
    b.mkdir()
    c = tmp_path / "local-only"
    c.mkdir()
    heads = {"sigmond": SHA["sigmond"], "hf-timestd": "f" * 40,
             "local-only": "c" * 40}
    out = facts.versions([a, b, c], want=SHA,
                         git=lambda p: heads[Path(p).name])
    assert out == {
        "sigmond": {"sha": SHA["sigmond"][:9], "pin": SHA["sigmond"][:9],
                    "want": SHA["sigmond"][:9]},
        "hf-timestd": {"sha": "f" * 9, "pin": "", "want": SHA["hf-timestd"][:9]},
        "local-only": {"sha": "c" * 9, "pin": "", "want": ""},
    }


def test_versions_skip_a_checkout_git_cannot_read(tmp_path):
    a = tmp_path / "x"
    a.mkdir()
    assert facts.versions([a], want={}, git=lambda p: None) == {}


# ---- facts: clients --------------------------------------------------------

def test_clients_fold_unit_states():
    units = {"wspr-recorder": ["wspr-recorder@a.service",
                               "wspr-recorder@b.service"],
             "hf-timestd": ["timestd-core-recorder.service"],
             "psk-recorder": ["psk-recorder@x.service"],
             "station-web": []}
    states = {"wspr-recorder@a.service": "active",
              "wspr-recorder@b.service": "failed",
              "timestd-core-recorder.service": "active",
              "psk-recorder@x.service": "inactive"}
    out = facts.clients(units, states=lambda us: {u: states[u] for u in us})
    assert out == {"wspr-recorder": "failed", "hf-timestd": "active",
                   "psk-recorder": "inactive", "station-web": "inactive"}


def test_clients_one_systemctl_call():
    calls = []

    def run(argv, **kw):
        calls.append(argv)

        class R:
            stdout = "active\nactivating\nunknown\n"
            returncode = 3
        return R()
    out = facts.unit_states(["a.service", "b.service", "c.service"], run=run)
    assert len(calls) == 1 and calls[0][:2] == ["systemctl", "is-active"]
    assert out == {"a.service": "active", "b.service": "active",
                   "c.service": "inactive"}
