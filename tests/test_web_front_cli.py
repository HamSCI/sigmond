"""How bin/smd uses sigmond.web_front: the hooks after install and at remove."""
import importlib.machinery
import importlib.util
import tomllib
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from sigmond import web_front as wf
from sigmond.cpu import AFFINITY_UNITS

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
def test_remove_gives_the_port_back(smd, monkeypatch, name, want):
    monkeypatch.setattr(smd, '_need_root', lambda _c: False)
    monkeypatch.setattr(smd, '_stop_component_units', lambda _n: None)
    monkeypatch.setattr('sigmond.topology.remove_component', lambda *_a: True)
    assert smd.cmd_remove(NS(names=[name])) == 0
    assert smd.calls == want


def test_both_services_stay_off_radiods_cores():
    assert AFFINITY_UNITS['frc-spot-store@.service'] == 'other'
    assert AFFINITY_UNITS['frc-dashboard@.service'] == 'other'


def test_catalog_entry():
    c = tomllib.loads((REPO / 'etc/catalog.toml').read_text())['client']['frc-contesting']
    assert c['repo'] == 'https://github.com/HamSCI/frc_contesting'
    assert 'station-web' in c['requires']


def test_uninstall_knows_the_site():
    from sigmond import uninstall as un
    assert (un.WEB_FRONT_SITE, un.WEB_FRONT_LINK) == (wf.SITE, wf.LINK)
