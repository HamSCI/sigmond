"""The machine row: every machine names its role each minute."""
from pathlib import Path

from sigmond import integrity_machine as im
from sigmond import integrity_sources as src
from test_integrity_sampler import NOW, Fake

REPO = Path(__file__).resolve().parent.parent


class Sources(Fake):
    def __init__(self, radiods=(), clients=(), station=None):
        super().__init__(radiods=list(radiods))
        self._clients = list(clients)
        self._station = station

    def client_lines(self, now, since):
        return list(self._clients)

    def station_name(self):
        return self._station


def test_role_from_what_runs():
    assert im.role([], []) == "none"
    assert im.role([("b4", "b4-status.local", True)], []) == "receiver"
    assert im.role([], [{"client": "wspr-recorder@x.service", "active": True}]) == "client"
    assert im.role([("b4", "a", True)], [{"client": "c", "active": True}]) == "both"
    assert im.role([], [{"client": "c", "active": False}]) == "none"


def test_stages_by_role():
    assert im.STAGES_BY_ROLE["receiver"] == ("usb", "fft", "sending")
    assert im.STAGES_BY_ROLE["client"] == ("wire", "receive_queue", "client")
    assert im.STAGES_BY_ROLE["both"] == (im.STAGES_BY_ROLE["receiver"]
                                         + im.STAGES_BY_ROLE["client"])
    assert im.STAGES_BY_ROLE["none"] == ()


def test_machine_row_names_station_or_hostname(monkeypatch):
    monkeypatch.setattr(im.socket, "gethostname", lambda: "ac0g-b2.local")
    row = im.machine_row(NOW, "client", [], [{"client": "c.service", "active": True}],
                         {}, [])
    assert row["machine"] == "AC0G-B2"
    assert row["kind"] == "machine" and row["role"] == "client"
    assert row["clients"] == ["c.service"] and row["radiods"] == []
    assert row["stages"] == {} and row["not_counted"] == []
    assert row["utc"] == "2026-12-12T18:01:30Z"
    named = im.machine_row(NOW, "none", [], [], {}, [], name="KFS-B4")
    assert named["machine"] == "KFS-B4"


def test_sample_once_writes_a_machine_row_with_no_radiod(tmp_path):
    lines = src.sample_once(NOW, {"integrity_dir": str(tmp_path)},
                            Sources(radiods=[], clients=[]))
    m = [l for l in lines if l["kind"] == "machine"]
    assert len(m) == 1 and m[0]["role"] == "none" and m[0]["not_counted"] == []
    assert lines.index(m[0]) < [l["kind"] for l in lines].index("sampler")


def test_sample_once_uses_station_name_and_radiods(tmp_path):
    s = Sources(radiods=[("b4", "b4-status.local")], station="AC0G-B4",
                clients=[{"kind": "client", "client": "c.service", "active": True}])
    lines = src.sample_once(NOW, {"integrity_dir": str(tmp_path)}, s)
    m = [l for l in lines if l["kind"] == "machine"][0]
    assert m["machine"] == "AC0G-B4" and m["role"] == "both"
    assert m["radiods"] == ["b4"]


def test_service_runs_without_a_radiod_conf():
    text = (REPO / "systemd/sigmond-integrity.service").read_text()
    assert "ConditionPathExistsGlob" not in text
