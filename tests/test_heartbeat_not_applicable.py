"""A block with nothing to measure on this station is left out, not
INDETERMINATE (v3.100): gaps where hf-timestd is not installed, integrity
where no radiod runs.  The envelope says why under ``not_applicable``."""
from datetime import datetime, timezone

from sigmond import heartbeat, heartbeat_schema
from sigmond.heartbeat import HeartbeatPaths, NotApplicable, assemble

NOW = datetime(2026, 12, 21, 16, 0, 0, tzinfo=timezone.utc)
CONFIG = {"station": "AC0G-TEST", "interval_sec": 300}


def valid_readers(**over):
    r = {n: (lambda: None) for n in heartbeat_schema.BLOCK_NAMES}
    r.update(over)
    return r


def test_not_applicable_block_is_omitted_and_explained():
    def na():
        raise NotApplicable("no hf-timestd on this station")

    env = assemble(NOW, CONFIG, valid_readers(gaps=na))
    assert "gaps" not in env["blocks"]
    assert env["not_applicable"] == {"gaps": "no hf-timestd on this station"}
    assert heartbeat_schema.validate(env) == []
    assert not env["rollup"]["reason"].startswith("gaps:")


def test_envelope_has_no_not_applicable_key_when_every_block_applies():
    env = assemble(NOW, CONFIG, valid_readers())
    assert "not_applicable" not in env


def _paths(tmp_path, timestd=True, radiod=True):
    git = tmp_path / "git"
    git.mkdir()
    if timestd:
        (git / "hf-timestd").mkdir()
    radio = tmp_path / "radio"
    radio.mkdir()
    if radiod:
        (radio / "radiod@b4.conf").write_text("[global]\n")
    return HeartbeatPaths(hf_timestd_dir=str(git / "hf-timestd"),
                          radio_conf_dir=str(radio),
                          gap_tsv=str(tmp_path / "gap.tsv"),
                          integrity_dir=str(tmp_path / "integrity"))


def test_gaps_not_applicable_without_hf_timestd(tmp_path):
    paths = _paths(tmp_path, timestd=False)
    assert heartbeat.gaps_not_applicable(paths) == "no hf-timestd on this station"
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert "gaps" not in env["blocks"]
    assert env["not_applicable"]["gaps"] == "no hf-timestd on this station"


def test_gaps_still_measured_with_hf_timestd(tmp_path):
    paths = _paths(tmp_path)
    assert heartbeat.gaps_not_applicable(paths) is None
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    # No TSV yet: the sampler never ran.  That stays INDETERMINATE.
    assert env["blocks"]["gaps"]["verdict"] == "INDETERMINATE"
    assert "gaps" not in env.get("not_applicable", {})


def test_integrity_not_applicable_without_radiod(tmp_path):
    paths = _paths(tmp_path, radiod=False)
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert "integrity" not in env["blocks"]
    assert env["not_applicable"]["integrity"] == "no radiod on this station"


def test_integrity_still_measured_with_radiod(tmp_path):
    paths = _paths(tmp_path)
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert env["blocks"]["integrity"]["verdict"] == "INDETERMINATE"


def test_unreadable_radio_dir_is_measured_not_called_not_applicable(tmp_path, monkeypatch):
    paths = _paths(tmp_path)
    real = heartbeat.os.listdir

    def denied(p):
        if p == paths.radio_conf_dir:
            raise PermissionError(p)
        return real(p)

    monkeypatch.setattr(heartbeat.os, "listdir", denied)
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert "integrity" in env["blocks"]
    assert "integrity" not in env.get("not_applicable", {})


def test_missing_radio_dir_is_not_applicable(tmp_path):
    paths = _paths(tmp_path)
    paths.radio_conf_dir = str(tmp_path / "absent")
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert env["not_applicable"]["integrity"] == "no radiod on this station"


def _write_machine(paths, role, utc="2026-12-21T15:59:30Z"):
    import json
    import os
    os.makedirs(paths.integrity_dir, exist_ok=True)
    row = {"kind": "machine", "utc": utc, "machine": "AC0G-B2", "role": role,
           "radiods": [], "clients": [], "stages": {
               "wire": {"reasm_fails": 0}, "receive_queue": {"rcvbuf_errors": 0},
               "client": {}},
           "not_counted": [], "cause_evidence": {}}
    with open(os.path.join(paths.integrity_dir, "20261221.jsonl"), "w") as fh:
        fh.write(json.dumps(row) + "\n")


def test_client_only_machine_with_rows_gets_a_block(tmp_path, monkeypatch):
    monkeypatch.setattr(heartbeat.time, "time", lambda: NOW.timestamp())
    paths = _paths(tmp_path, radiod=False)
    _write_machine(paths, "client")
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert env["blocks"]["integrity"]["verdict"] == "VALID"
    assert env["blocks"]["integrity"]["data"]["role"] == "client"
    assert "integrity" not in env.get("not_applicable", {})
    assert heartbeat_schema.validate(env) == []


def test_role_none_is_not_applicable(tmp_path, monkeypatch):
    monkeypatch.setattr(heartbeat.time, "time", lambda: NOW.timestamp())
    paths = _paths(tmp_path)          # even with a radiod conf present
    _write_machine(paths, "none")
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert "integrity" not in env["blocks"]
    assert env["not_applicable"]["integrity"] == "no role on this machine"
    assert heartbeat_schema.validate(env) == []


def test_role_none_with_events_in_the_hour_is_judged_not_hidden(tmp_path, monkeypatch):
    """C7: a machine that lost its role still lost data this hour; its events
    turn the block INVALID instead of n/a."""
    import json
    import os
    monkeypatch.setattr(heartbeat.time, "time", lambda: NOW.timestamp())
    paths = _paths(tmp_path, radiod=False)
    _write_machine(paths, "none")
    e = {"id": "B2-20261221T153012Z-receive_queue-1", "t": "2026-12-21T15:30:12Z",
         "end": "2026-12-21T15:31:12Z", "machine": "AC0G-B2", "stage": "receive_queue",
         "counter": "socket_drops", "amount": 4, "unit": "packets", "client": "hfdl",
         "stream": None, "cause": "unknown", "causes": [], "evidence": {}, "note": None}
    with open(os.path.join(paths.integrity_dir, "events-20261221.jsonl"), "w") as fh:
        fh.write(json.dumps(e) + "\n")
    env = assemble(NOW, CONFIG, heartbeat.default_readers(paths=paths))
    assert "integrity" not in env.get("not_applicable", {})
    assert env["blocks"]["integrity"]["verdict"] == "INVALID"
    assert heartbeat_schema.validate(env) == []
