"""smd admin web-front: nginx on 8000, station-web behind it on 8001.

`Host` is a small stand-in for the machine: one process may hold a port, and
nginx serves only what the last good reload read."""
import shutil
import subprocess

import pytest

from sigmond import web_front as wf

CFG = '''[station]
callsign = "AC0G"

[web]
bind = "0.0.0.0"
port = 8000   # visitors know this one

[docs]
roots = [
  { name = "x", path = "/x" },
]
'''


class Host:
    def __init__(self, root, cfg=CFG, frc=True):
        self.root, self.calls, self.fail, self.dead = root, [], set(), set()
        self.nginx_installed = True
        self.fx = wf.Effects(run=self.run, write=self.write,
                             remove=lambda p: p.unlink(missing_ok=True),
                             link=self.link, page_ok=self.page_ok,
                             ensure_nginx=lambda: self.nginx_installed, root=root)
        for p in (wf.SITE, wf.LINK, wf.FRC_SNIPPET, wf.STATION_WEB_CONFIG, wf.STATE):
            self.fx.at(p).parent.mkdir(parents=True, exist_ok=True)
        self.cfg = self.fx.at(wf.STATION_WEB_CONFIG)
        if cfg is not None:
            self.cfg.write_text(cfg)
        if frc:
            self.fx.at(wf.FRC_SNIPPET).write_text("location /frc/ {}\n")
        self.ports = {8000: "station-web"} if cfg is not None else {}

    def write(self, p, text):
        p.write_text(text)

    def link(self, p, target):
        p.unlink(missing_ok=True)
        p.symlink_to(self.fx.at(target))

    def _take(self, who, port):
        self.ports = {k: v for k, v in self.ports.items() if v != who}
        if port is None:
            return 0
        if port in self.ports:
            return 1
        self.ports[port] = who
        return 0

    def run(self, argv):
        self.calls.append(" ".join(argv))
        if " ".join(argv) in self.fail:
            return 1
        if argv[:2] == ["systemctl", "restart"]:
            return self._take("station-web", wf.read_web(self.cfg.read_text())[1])
        if argv[1:] == ["reload-or-restart", "nginx"]:
            return self._take("nginx", 8000 if self.fx.at(wf.LINK).exists()
                              or self.fx.at(wf.HAND_LINK).exists() else None)
        if argv[1:] == ["stop", "nginx"]:
            return self._take("nginx", None)
        return 0

    def page_ok(self, port):
        return port in self.ports and port not in self.dead


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


def test_on_puts_nginx_in_front_and_keeps_the_address(host):
    assert wf.turn_on(host.fx) == "on"
    assert host.ports == {8000: "nginx", 8001: "station-web"}
    assert wf.read_web(host.cfg.read_text()) == ("127.0.0.1", 8001)
    assert f"include {wf.FRC_SNIPPET};" in host.fx.at(wf.SITE).read_text()


def test_on_twice_restarts_nothing(host):
    wf.turn_on(host.fx)
    host.calls.clear()
    assert wf.turn_on(host.fx) == "unchanged"
    assert host.calls == []


def test_off_restores_the_config_and_the_port(host):
    wf.turn_on(host.fx)
    assert wf.turn_off(host.fx) == "off"
    assert host.ports == {8000: "station-web"}
    assert wf.read_web(host.cfg.read_text()) == ("0.0.0.0", 8000)
    assert not wf.is_on(host.fx) and not host.fx.at(wf.STATE).exists()


def test_off_restores_the_operators_own_bind(tmp_path):
    h = Host(tmp_path, cfg='[web]\nbind = "192.168.1.5"\nport = 8000\n')
    wf.turn_on(h.fx)
    wf.turn_on(h.fx)            # a second run must not save 127.0.0.1 as "before"
    wf.turn_off(h.fx)
    assert wf.read_web(h.cfg.read_text()) == ("192.168.1.5", 8000)


@pytest.mark.parametrize("fail", [
    "nginx -t", f"systemctl restart {wf.STATION_WEB_UNIT}",
    "systemctl reload-or-restart nginx"])
def test_a_failed_step_puts_everything_back(host, fail):
    real, first = host.run, []

    def once(argv):                 # fails the first time, as on(); undo works
        if " ".join(argv) == fail and not first:
            first.append(1)
            host.calls.append(fail)
            return 1
        return real(argv)
    host.fx.run = once
    with pytest.raises(wf.WebFrontError, match="put back as it was$"):
        wf.turn_on(host.fx)
    assert host.cfg.read_text() == CFG
    assert host.ports == {8000: "station-web"}
    assert not wf.is_on(host.fx) and not host.fx.at(wf.SITE).exists()
    assert not host.fx.at(wf.STATE).exists()


def test_a_refused_site_never_restarts_station_web(host):
    host.fail.add("nginx -t")
    with pytest.raises(wf.WebFrontError):
        wf.turn_on(host.fx)
    assert not [c for c in host.calls if "station-web" in c]


def test_the_error_says_when_station_web_stays_down(host):
    host.fail.add(f"systemctl restart {wf.STATION_WEB_UNIT}")
    host.dead.add(8000)
    with pytest.raises(wf.WebFrontError, match="does not answer on port 8000"):
        wf.turn_on(host.fx)


def test_another_site_on_8000_is_left_alone(host):
    mine = host.fx.at(wf.LINK).parent / "station.conf"
    mine.write_text("server {\n  listen 8000 default_server;\n}\n")
    with pytest.raises(wf.WebFrontError, match="station.conf already listens"):
        wf.turn_on(host.fx)
    assert host.cfg.read_text() == CFG and host.calls == []


@pytest.mark.parametrize("text,hit", [
    ("listen 8000;", True), ("listen [::]:8000;", True),
    ("listen 127.0.0.1:8000;", True), ("listen 80000;", False),
    ("listen 18000;", False), ("# listen 8000;", False)])
def test_which_listen_lines_count(tmp_path, text, hit):
    (tmp_path / "a").write_text(text + "\n")
    assert (wf.other_site_on_port(tmp_path) is not None) is hit


def test_an_operators_own_port_is_left_alone(tmp_path):
    h = Host(tmp_path, cfg='[web]\nport = 9000\n')
    with pytest.raises(wf.WebFrontError, match="operator's choice"):
        wf.turn_on(h.fx)
    assert h.calls == []


def test_no_station_web_or_no_nginx_changes_nothing(tmp_path, host):
    with pytest.raises(wf.WebFrontError, match="install station-web first"):
        wf.turn_on(Host(tmp_path / "b", cfg=None).fx)
    host.nginx_installed = False
    with pytest.raises(wf.WebFrontError, match="nothing changed"):
        wf.turn_on(host.fx)
    assert host.cfg.read_text() == CFG


def test_no_snippet_no_include(tmp_path):
    h = Host(tmp_path, frc=False)
    wf.turn_on(h.fx)
    assert "include" not in h.fx.at(wf.SITE).read_text()
    # The dashboard arrives later: the next run adds it.
    h.fx.at(wf.FRC_SNIPPET).write_text("location /frc/ {}\n")
    assert wf.turn_on(h.fx) == "on"
    assert "include" in h.fx.at(wf.SITE).read_text()


def test_off_when_never_on(host):
    assert wf.turn_off(host.fx) == "unchanged" and host.calls == []


def test_off_frees_the_port_when_nginx_config_is_broken(host):
    wf.turn_on(host.fx)
    host.fail.add("nginx -t")
    wf.turn_off(host.fx)
    assert host.ports == {8000: "station-web"}


@pytest.mark.parametrize("text", [
    CFG, "", '[station]\ncallsign = "x"', "[web]\n", '[web]\nport = 8000\n\n[docs]\nroots = []\n',
    '[ web ]  # page\nbind="::"\n[[thing]]\na = 1\n',
    '[docs]\nport = 5\n'])
def test_set_web_changes_only_bind_and_port(text):
    import tomllib
    new = wf.set_web(text, "127.0.0.1", 8001)
    a, b = tomllib.loads(text), tomllib.loads(new)
    assert b.pop("web") | {"bind": 0, "port": 0} == (a.pop("web", {}) | {"bind": 0, "port": 0})
    assert a == b and wf.read_web(new) == ("127.0.0.1", 8001)


def test_set_web_refuses_what_it_cannot_edit():
    with pytest.raises((wf.WebFrontError, ValueError)):
        wf.set_web('web = { port = 8000 }\n', "127.0.0.1", 8001)


@pytest.mark.skipif(not shutil.which("nginx", path="/usr/sbin:/usr/bin"),
                    reason="no nginx here")
def test_nginx_accepts_the_site(tmp_path):
    (tmp_path / "s").write_text(wf.site_text(frc=False, port=18000))
    (tmp_path / "n").write_text(
        f"pid {tmp_path}/p;\nevents {{}}\nhttp {{ access_log off; include {tmp_path}/s; }}\n")
    r = subprocess.run(["/usr/sbin/nginx", "-t", "-c", str(tmp_path / "n"),
                        "-e", "stderr"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# The directives of the site on AC0G-ND and W2NAF, 2026-12-24.
HAND = open(__file__.rsplit("/", 1)[0] + "/fixtures/hand-made-station-web.conf").read()


@pytest.fixture
def hand(tmp_path):
    h = Host(tmp_path, cfg='[web]\nbind = "127.0.0.1"\nport = 8001\n')
    for p in (wf.HAND_SITE, wf.HAND_LINK):
        h.fx.at(p).parent.mkdir(parents=True, exist_ok=True)
    h.fx.at(wf.HAND_SITE).write_text(HAND)
    h.link(h.fx.at(wf.HAND_LINK), wf.HAND_SITE)
    h.ports = {8000: "nginx", 8001: "station-web"}
    return h


def test_the_hand_made_site_is_taken_over(hand):
    assert wf.turn_on(hand.fx) == "on"
    assert not hand.fx.at(wf.HAND_LINK).is_symlink() and wf.is_on(hand.fx)
    assert hand.fx.at(wf.HAND_SITE).read_text() == HAND
    assert not [c for c in hand.calls if "station-web" in c]      # never restarted
    assert "listen 80 default_server;" in hand.fx.at(wf.SITE).read_text()
    # Port 80 stays on every later run, and nothing changes again.
    assert wf.turn_on(hand.fx) == "unchanged"
    wf.turn_off(hand.fx)
    assert hand.ports == {8000: "station-web"}


def test_a_takeover_that_fails_leaves_the_hand_made_site(hand):
    real, first = hand.run, []

    def once(argv):
        if argv[:2] == ["nginx", "-t"] and not first:
            first.append(1)
            return 1
        return real(argv)
    hand.fx.run = once
    with pytest.raises(wf.WebFrontError, match="put back as it was"):
        wf.turn_on(hand.fx)
    assert hand.fx.at(wf.HAND_LINK).read_text() == HAND
    assert not wf.is_on(hand.fx)


def test_an_edited_hand_made_site_is_the_operators(hand):
    hand.fx.at(wf.HAND_SITE).write_text(HAND.replace("1h", "2h"))
    with pytest.raises(wf.WebFrontError, match="already listens"):
        wf.turn_on(hand.fx)
    assert hand.fx.at(wf.HAND_LINK).is_symlink()


def test_a_takeover_cut_short_is_finished_later(hand):
    wf.turn_on(hand.fx)
    hand.link(hand.fx.at(wf.HAND_LINK), wf.HAND_SITE)     # both linked: it died between
    assert wf.turn_on(hand.fx) == "on"
    assert not hand.fx.at(wf.HAND_LINK).is_symlink()


def test_a_link_to_some_other_file_is_the_operators(hand, tmp_path):
    (tmp_path / "mine.conf").write_text(HAND)
    hand.fx.at(wf.HAND_SITE).unlink()
    hand.fx.at(wf.HAND_LINK).unlink()
    hand.fx.at(wf.HAND_LINK).symlink_to(tmp_path / "mine.conf")
    with pytest.raises(wf.WebFrontError, match="already listens"):
        wf.turn_on(hand.fx)


def test_a_plain_station_gets_no_port_80(host):
    wf.turn_on(host.fx)
    assert "listen 80 " not in host.fx.at(wf.SITE).read_text()


def test_viewers_keep_their_websockets():
    text = wf.site_text(frc=False)
    root, viewer = text.split("location /viewer/ {")
    for block in (root, viewer):
        assert "proxy_set_header Upgrade $http_upgrade;" in block
        assert "proxy_set_header Connection $sigmond_front_connection;" in block
    assert "proxy_buffering off;" in viewer


def test_no_page_through_nginx_puts_everything_back(host):
    real = host.page_ok
    host.fx.page_ok = lambda p: real(p) and host.ports.get(p) != "nginx"
    with pytest.raises(wf.WebFrontError, match="no page on port 8000.*put back as it was$"):
        wf.turn_on(host.fx)
    assert host.ports == {8000: "station-web"} and host.cfg.read_text() == CFG


def test_a_later_change_to_the_site_keeps_the_saved_bind(tmp_path):
    h = Host(tmp_path, cfg='[web]\nbind = "192.168.1.5"\nport = 8000\n', frc=False)
    wf.turn_on(h.fx)
    h.fx.at(wf.FRC_SNIPPET).write_text("location /frc/ {}\n")
    assert wf.turn_on(h.fx) == "on"
    wf.turn_off(h.fx)
    assert wf.read_web(h.cfg.read_text()) == ("192.168.1.5", 8000)


@pytest.mark.parametrize("lost", ["nginx", "station-web"])
def test_on_repairs_a_page_that_stopped_answering(host, lost):
    wf.turn_on(host.fx)
    host._take(lost, None)
    assert wf.turn_on(host.fx) == "on"
    assert host.ports == {8000: "nginx", 8001: "station-web"}


def test_a_config_write_that_dies_halfway_is_put_back(host):
    def write(p, text):
        p.write_text(text)
        if p == host.cfg and "8001" in text:
            host._take("station-web", None)     # it reread the file and left
            raise KeyboardInterrupt
    host.fx.write = write
    with pytest.raises(KeyboardInterrupt):
        wf.turn_on(host.fx)
    assert host.cfg.read_text() == CFG and host.ports == {8000: "station-web"}
