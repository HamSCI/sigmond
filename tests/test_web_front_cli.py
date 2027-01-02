"""How bin/smd uses sigmond.web_front: the hooks after install and at remove."""
import importlib.machinery
import importlib.util
import tomllib
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from sigmond import web_front as wf
from sigmond.cpu import AFFINITY_UNITS
from sigmond.topology import load_topology

REPO = Path(__file__).resolve().parents[1]


def load_smd():
    loader = importlib.machinery.SourceFileLoader('smd_web_front', str(REPO / 'bin/smd'))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(m)
    return m


@pytest.fixture
def smd(monkeypatch, tmp_path):
    m = load_smd()
    m.calls = []
    monkeypatch.setattr(m, '_web_front', lambda want: m.calls.append(want) or 0)
    monkeypatch.setattr(wf, 'FRC_SNIPPET', tmp_path / 'snippet')
    monkeypatch.setattr(wf, 'STATION_WEB_CONFIG', tmp_path / 'cfg')
    monkeypatch.setattr(m, '_RELEASE_BASE', tmp_path / 'suite')
    monkeypatch.setattr(m, '_ensure_nginx', lambda: True)
    return m


@pytest.mark.parametrize('name', ['frc-contesting', 'station-web'])
def test_on_once_both_are_there_whichever_came_second(smd, name):
    wf.FRC_SNIPPET.write_text('x')
    smd._web_front_after_install(name)
    assert smd.calls == []
    wf.STATION_WEB_CONFIG.write_text('x')
    smd._web_front_after_install(name)
    assert smd.calls == ['on']


def test_station_web_alone_keeps_its_port(smd):
    wf.STATION_WEB_CONFIG.write_text('x')
    smd._web_front_after_install('station-web')
    assert smd.calls == []


def test_other_clients_never_touch_it(smd):
    wf.FRC_SNIPPET.write_text('x')
    wf.STATION_WEB_CONFIG.write_text('x')
    smd._web_front_after_install('psk-recorder')
    assert smd.calls == []


def test_a_snippet_missing_for_want_of_nginx_is_rendered(smd, monkeypatch):
    wf.STATION_WEB_CONFIG.write_text('x')
    script = smd._RELEASE_BASE / 'frc-contesting/sigmond/frc-dashboard/scripts/install-nginx.sh'
    script.parent.mkdir(parents=True)
    script.write_text('')
    ran = []

    def run(argv, **kw):
        ran.append(argv)
        wf.FRC_SNIPPET.write_text('x')
        return NS(returncode=0, stdout='', stderr='')
    monkeypatch.setattr(smd, '_run', run)
    smd._web_front_after_install('frc-contesting')
    assert ran == [['bash', str(script)]] and smd.calls == ['on']


@pytest.mark.parametrize('name,want', [('frc-contesting', ['off']), ('hf-tec', [])])
def test_remove_gives_the_port_back(smd, monkeypatch, tmp_path, name, want):
    monkeypatch.setattr(smd, 'TOPOLOGY_PATH', tmp_path / 'topology.toml')
    monkeypatch.setattr(smd, '_need_root', lambda _c: False)
    monkeypatch.setattr(smd, '_stop_component_units', lambda _n: None)
    monkeypatch.setattr('sigmond.topology.remove_component', lambda *_a: True)
    assert smd.cmd_remove(NS(names=[name])) == 0
    assert smd.calls == want


@pytest.fixture
def align(smd, monkeypatch, tmp_path):
    """A station with station-web and psk-recorder on and the FRC checkout."""
    smd.ran = []
    monkeypatch.setattr(smd, 'TOPOLOGY_PATH', tmp_path / 'topology.toml')
    monkeypatch.setattr(smd, '_locally_managed', lambda: ())
    monkeypatch.setattr(smd, '_align_services', lambda: {
        'frc-contesting': ['frc-spot-store@default.service', 'frc-dashboard@default.service']})
    monkeypatch.setattr(smd, '_align_run', lambda argv, **kw: smd.ran.append(argv)
                        or NS(returncode=0, stdout='', stderr=''))
    monkeypatch.setattr('sigmond.catalog.load_catalog', lambda: {
        'frc-contesting': NS(standard_with=('station-web', 'psk-recorder'), description='d'),
        'hf-tec': NS(standard_with=(), description='')})
    (tmp_path / 'suite/frc-contesting/.git').mkdir(parents=True)
    (tmp_path / 'suite/frc-contesting/deploy.toml').write_text('x')
    wf.FRC_SNIPPET.write_text('x')
    wf.STATION_WEB_CONFIG.write_text('x')
    smd.topo = lambda **on: smd.TOPOLOGY_PATH.write_text(''.join(
        f'[component.{n.replace("_", "-")}]\nenabled = {str(v).lower()}\n' for n, v in on.items()))
    smd.go = lambda **kw: smd._align_standard_clients(
        **{'no_restart': False, 'base': tmp_path / 'suite', **kw})
    return smd


def test_align_enables_and_starts_what_became_standard(align):
    align.topo(station_web=True, psk_recorder=True)
    assert align.go() is False
    assert load_topology(align.TOPOLOGY_PATH).is_enabled('frc-contesting')
    assert [a[1] for a in align.ran] == ['enable', 'restart']
    assert align.calls == ['on']
    align.ran.clear()
    align.go()                          # the next align: page check only
    assert align.ran == [] and align.calls == ['on', 'on']


@pytest.mark.parametrize('built,rc,installs,enabled', [
    (False, 0, 1, True),        # K9TRV-2 2026-12-31: cloned by install.sh, never installed
    (False, 1, 1, False),       # a failed install enables nothing
    (True, 0, 0, True)])        # already built: no second install
def test_align_installs_a_bare_clone_before_it_enables_it(
        align, monkeypatch, tmp_path, built, rc, installs, enabled):
    repo = tmp_path / 'suite/frc-contesting'
    prog = repo / 'venv/bin/frc-dashboard'
    (repo / 'deploy.toml').write_text(f'[build]\nproduces = ["{prog}"]\n')
    if built:
        prog.parent.mkdir(parents=True)
        prog.write_text('')
    seen = []
    monkeypatch.setattr(align, '_align_install_and_repair', lambda r, b: seen.append(r) or rc)
    align.topo(station_web=True, psk_recorder=True)
    assert align.go() is bool(rc)
    assert seen == [repo] * installs
    assert load_topology(align.TOPOLOGY_PATH).is_enabled('frc-contesting') is enabled
    assert bool(align.ran) is enabled


@pytest.mark.parametrize('topo', [
    dict(station_web=True, psk_recorder=True, frc_contesting=False),
    dict(station_web=True, psk_recorder=False), dict(psk_recorder=True)])
def test_align_leaves_other_stations_alone(align, topo):
    align.topo(**topo)
    before = align.TOPOLOGY_PATH.read_text()
    assert align.go() is False
    assert align.ran == [] and align.calls == []
    assert align.TOPOLOGY_PATH.read_text() == before


def test_a_component_managed_by_hand_stays_out(align, monkeypatch):
    align.topo(station_web=True, psk_recorder=True)
    monkeypatch.setattr(align, '_locally_managed', lambda: ('frc-contesting',))
    assert align.go() is False and align.ran == []


def test_no_restart_changes_nothing(align):
    align.topo(station_web=True, psk_recorder=True)
    assert align.go(no_restart=True) is False
    assert align.ran == [] and align.calls == []
    assert not load_topology(align.TOPOLOGY_PATH).is_enabled('frc-contesting')


def test_no_checkout_yet_enables_nothing(align, tmp_path):
    align.topo(station_web=True, psk_recorder=True)
    assert align.go(base=tmp_path / 'elsewhere') is False
    assert align.ran == []


def test_a_checkout_without_units_is_left_off(align, tmp_path, capsys):
    """K9TRV, 2026-12-28: frc-contesting stood on main, which has no
    deploy.toml; align ran `systemctl enable` with no unit."""
    (tmp_path / 'suite/frc-contesting/deploy.toml').unlink()
    align.topo(station_web=True, psk_recorder=True)
    assert align.go() is False
    assert align.ran == [] and align.calls == []
    assert not load_topology(align.TOPOLOGY_PATH).is_enabled('frc-contesting')
    assert 'no deploy.toml' in capsys.readouterr().out


def test_a_client_that_names_no_services_never_reaches_systemctl(align, monkeypatch, capsys):
    monkeypatch.setattr(align, '_align_services', lambda: {})
    align.topo(station_web=True, psk_recorder=True)
    assert align.go() is True
    assert align.ran == []
    assert 'names no services' in capsys.readouterr().out


@pytest.mark.parametrize('what', ['units', 'page'])
def test_a_failure_is_reported(align, monkeypatch, what):
    align.topo(station_web=True, psk_recorder=True)
    if what == 'units':
        monkeypatch.setattr(align, '_align_run',
                            lambda argv, **kw: NS(returncode=1, stdout='', stderr='no'))
    else:
        monkeypatch.setattr(align, '_web_front', lambda want: 1)
    assert align.go() is True


def test_a_removed_dashboard_stays_removed(align, monkeypatch):
    monkeypatch.setattr(align, '_need_root', lambda _c: False)
    monkeypatch.setattr(align, '_stop_component_units', lambda _n: None)
    align.topo(station_web=True, psk_recorder=True, frc_contesting=True)
    assert align.cmd_remove(NS(names=['frc-contesting'])) == 0
    topo = load_topology(align.TOPOLOGY_PATH)
    assert 'frc-contesting' in topo.components and not topo.is_enabled('frc-contesting')
    align.calls.clear()
    assert align.go() is False and align.ran == [] and align.calls == []


def test_the_plan_says_what_align_will_do(align):
    from sigmond.align import Item
    align.topo(station_web=True, psk_recorder=True)
    plan, skip = align._align_missing_notes(
        [Item('frc-contesting', 'missing', None, 'a' * 40),
         Item('hf-tec', 'missing', None, 'b' * 40)], NS(install_missing=False))
    assert skip == {'hf-tec'}
    assert plan[0].note == ('would install and enable (standard beside '
                            'station-web and psk-recorder)')
    plan, _ = align._align_missing_notes(
        [Item('frc-contesting', 'move', 'c' * 40, 'a' * 40)], NS(install_missing=False))
    assert plan[0].note == 'would enable in topology'


def test_both_services_stay_off_radiods_cores():
    assert AFFINITY_UNITS['frc-spot-store@.service'] == 'other'
    assert AFFINITY_UNITS['frc-dashboard@.service'] == 'other'


def test_catalog_entry():
    c = tomllib.loads((REPO / 'etc/catalog.toml').read_text())['client']['frc-contesting']
    assert c['repo'] == 'https://github.com/HamSCI/frc_contesting'
    assert 'station-web' in c['requires']
    assert c['standard_with'] == ['station-web', 'psk-recorder']
    assert c['replaces'] == ['https://github.com/mijahauan/frc_contesting']


def test_uninstall_knows_the_site():
    from sigmond import uninstall as un
    assert (un.WEB_FRONT_SITE, un.WEB_FRONT_LINK) == (wf.SITE, wf.LINK)
