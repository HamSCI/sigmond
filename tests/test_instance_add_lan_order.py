"""`smd admin instance add` orders the new instance after lan.target.

The installer writes `10-smd-lan-order.conf` (sigmond.lan_order) only for
the units that exist at install time.  An instance added later ran without
it: the Geminids F32 variants on W2NAF, AB4EJ and WB6CXC (2026-11-29) could
start before a LAN that carries multicast, join a group that reaches nobody
and report perfect health.
"""
from __future__ import annotations

import importlib.util
import os
import types
from pathlib import Path
from unittest import mock

import pytest

import sigmond.instance as inst
from sigmond import lan_order


def _load_smd():
    spec = importlib.util.spec_from_loader('smd_mod_instance_add_lan', loader=None)
    smd = importlib.util.module_from_spec(spec)
    smd.__dict__['__file__'] = 'bin/smd'
    src = Path(__file__).resolve().parent.parent / 'bin' / 'smd'
    with mock.patch.dict(os.environ, {'SIGMOND_NO_VENV_REEXEC': '1'}):
        exec(compile(src.read_text(), str(src), 'exec'), smd.__dict__)
    return smd


@pytest.fixture(scope='module')
def smd():
    return _load_smd()


def _catalog(requires):
    return {'meteor-scatter': types.SimpleNamespace(requires=requires)}


def _order(smd, tmp_path, requires=('ka9q-radio',), dry_run=False):
    reloads = []
    with mock.patch('sigmond.catalog.load_catalog', return_value=_catalog(requires)), \
            mock.patch.object(lan_order, 'SYSTEMD_DIR', tmp_path), \
            mock.patch.object(smd.subprocess, 'run',
                              lambda argv, **kw: reloads.append(list(argv))):
        smd._instance_order_after_lan('meteor-scatter', 'meteor-scatter@W2NAF-F32.service',
                                      dry_run=dry_run, root=tmp_path)
    return reloads


def test_a_radiod_client_instance_gets_the_drop_in(smd, tmp_path):
    reloads = _order(smd, tmp_path)
    p = tmp_path / 'meteor-scatter@W2NAF-F32.service.d' / lan_order.DROP_IN_NAME
    assert p.read_text() == lan_order.CONTENT
    assert ['systemctl', 'daemon-reload'] in reloads


def test_a_client_without_radiod_gets_none(smd, tmp_path):
    reloads = _order(smd, tmp_path, requires=())
    assert not list(tmp_path.rglob(lan_order.DROP_IN_NAME))
    assert reloads == []


def test_dry_run_writes_nothing(smd, tmp_path):
    _order(smd, tmp_path, dry_run=True)
    assert not list(tmp_path.rglob(lan_order.DROP_IN_NAME))


def test_the_variant_add_orders_its_unit(smd, tmp_path):
    # mutation check: drop the call, and no unit is ordered
    seen = []
    cfg = tmp_path / 'W2NAF-F32.toml'
    with mock.patch.object(inst, 'create_variant', return_value=(cfg, tmp_path / 'e.env')), \
            mock.patch.object(smd, '_instance_order_after_lan',
                              lambda client, unit, *, dry_run, **kw: seen.append((client, unit))):
        rc = smd._instance_add_variant(inst, 'meteor-scatter', 'W2NAF', 'f32',
                                       force=False, dry_run=False)
    assert rc == 0
    assert seen == [('meteor-scatter', 'meteor-scatter@W2NAF-F32.service')]
