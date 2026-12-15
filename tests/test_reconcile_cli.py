"""`smd config reconcile`, its triggers, and the read-only drift checks."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import textwrap
import tomllib
import types
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_align_cli import smd  # noqa: E402  (loads bin/smd once)
from test_client_identity import n0ax_station  # noqa: E402

from sigmond import client_identity as ci  # noqa: E402
from sigmond import harmonize  # noqa: E402
from sigmond.commands import reconcile as rc_cmd  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
WIZ = (REPO / 'scripts/proxmox/sigmond-wizard.sh').read_text()
APPLIANCE = REPO.parent / 'sigmond-appliance' / 'sigmond-location-check'


def _args(**kw):
    base = dict(apply=False, no_restart=False, component=None)
    base.update(kw)
    return types.SimpleNamespace(**base)


def _out(fn):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = fn()
    return rc, buf.getvalue()


# ---------------------------------------------------------------- the verb

def test_dry_run_changes_nothing_and_exits_1(tmp_path):
    root = n0ax_station(tmp_path)
    snap = {p: p.read_text() for p in root.rglob('*') if p.is_file()}
    with mock.patch.object(rc_cmd, 'ROOT', root):
        rc, out = _out(lambda: rc_cmd.cmd_config_reconcile(_args()))
    assert rc == 1
    assert 'dry run' in out and '+callsign    = "N0AX/S"' in out
    assert {p: p.read_text() for p in root.rglob('*') if p.is_file()} == snap


def test_apply_writes_and_restarts_then_settles(tmp_path):
    root = n0ax_station(tmp_path)
    calls = []
    with mock.patch.object(rc_cmd, 'ROOT', root), \
            mock.patch.object(rc_cmd, 'RUN', lambda argv: calls.append(argv) or 0):
        rc, out = _out(lambda: rc_cmd.cmd_config_reconcile(_args(apply=True)))
        assert rc == 0, out
        assert calls and calls[0][:2] == ['systemctl', 'try-restart']
        rc2, out2 = _out(lambda: rc_cmd.cmd_config_reconcile(_args()))
    assert rc2 == 0 and 'agrees with the station' in out2
    doc = tomllib.loads((root / 'etc/station-web/config.toml').read_text())
    assert doc['station']['callsign'] == 'N0AX'


def test_apply_no_restart(tmp_path):
    root = n0ax_station(tmp_path)
    calls = []
    with mock.patch.object(rc_cmd, 'ROOT', root), \
            mock.patch.object(rc_cmd, 'RUN', calls.append):
        rc, _ = _out(lambda: rc_cmd.cmd_config_reconcile(
            _args(apply=True, no_restart=True)))
    assert rc == 0 and calls == []


def test_component_filter(tmp_path):
    root = n0ax_station(tmp_path)
    with mock.patch.object(rc_cmd, 'ROOT', root):
        rc, out = _out(lambda: rc_cmd.cmd_config_reconcile(
            _args(component=['mag-recorder'])))
    assert 'mag-recorder' in out and 'psk-recorder' not in out


def test_needs_root_when_a_declared_file_is_unreadable(tmp_path):
    root = n0ax_station(tmp_path)
    with mock.patch.object(rc_cmd, 'ROOT', root):
        assert rc_cmd.needs_root(apply=True)
        assert not rc_cmd.needs_root(apply=False)
        f = root / 'etc/mag-recorder/mag-recorder-config.toml'
        f.chmod(0)
        try:
            if os.access(f, os.R_OK):
                pytest.skip('running as root')
            assert rc_cmd.needs_root(apply=False)
        finally:
            f.chmod(0o644)


def test_cli_parser_knows_the_verbs():
    p = smd._build_parser()
    a = p.parse_args(['config', 'reconcile', '--apply', '--no-restart',
                      '--component', 'psk-recorder'])
    assert a.config_command == 'reconcile' and a.apply and a.no_restart
    assert a.component == ['psk-recorder']
    a = p.parse_args(['admin', 'radiod', 'follow-host', '--from', 'W3USR-004',
                      '--dry-run'])
    assert a.from_name == 'W3USR-004' and a.dry_run


# ---------------------------------------------------------------- triggers

def test_config_location_reconciles(tmp_path):
    import sigmond.commands.config as cfg
    import sigmond.site_profile as sp
    prof = tmp_path / 'site-profile.toml'
    prof.write_text('[station]\ncallsign = "N0AX"\ngrid_square = "EM47jw"\n')
    coord = tmp_path / 'coordination.toml'
    coord.write_text('[host]\ncall = "N0AX"\ngrid = "EM47jw"\n')
    seen = []
    loc = {'fix': '3D', 'grid': 'EM47hx', 'lat': 37.97, 'lon': -91.35,
           'altitude_m': 300.0}
    with mock.patch.object(sp, 'SITE_PROFILE_PATH', prof), \
            mock.patch.object(cfg, 'SITE_PROFILE_PATH', prof), \
            mock.patch.object(cfg, 'COORDINATION_PATH', coord), \
            mock.patch.object(cfg, 'COORDINATION_ENV', tmp_path / 'c.env'), \
            mock.patch('sigmond.coordination.COORDINATION_PATH', coord), \
            mock.patch.object(cfg, '_gpsdo_location', lambda: loc), \
            mock.patch.object(rc_cmd, 'reconcile_after_change',
                              lambda **kw: seen.append(kw) or 0):
        rc, _ = _out(lambda: cfg.cmd_config_location(
            types.SimpleNamespace(dry_run=False, restart=False)))
    assert rc == 0
    assert seen == [{'restart': False, 'why': 'config location'}]


def test_config_identity_reconciles(tmp_path):
    import sigmond.commands.config as cfg
    import sigmond.site_profile as sp
    prof = tmp_path / 'site-profile.toml'
    coord = tmp_path / 'coordination.toml'
    coord.write_text('[host]\ncall = "W3USR"\ngrid = "FN21ej"\n')
    seen = []
    with mock.patch.object(sp, 'SITE_PROFILE_PATH', prof), \
            mock.patch.object(cfg, 'SITE_PROFILE_PATH', prof), \
            mock.patch.object(cfg, 'COORDINATION_PATH', coord), \
            mock.patch.object(cfg, 'COORDINATION_ENV', tmp_path / 'c.env'), \
            mock.patch('sigmond.coordination.COORDINATION_PATH', coord), \
            mock.patch.object(rc_cmd, 'reconcile_after_change',
                              lambda **kw: seen.append(kw) or 0):
        rc, _ = _out(lambda: cfg.cmd_config_identity(types.SimpleNamespace(
            json=False, call='N0AX', grid='EM47jw', lat=None, lon=None)))
    assert rc == 0 and seen and seen[0]['why'] == 'config identity'


def test_render_drops_coordinates_left_from_an_earlier_site(tmp_path):
    """render merged [host] field by field, so Scranton's lat/lon stayed in
    coordination.toml (and STATION_LAT/LON) after the move to EM47jw."""
    from sigmond.coordination import load_coordination, write_host_identity
    coord = tmp_path / 'coordination.toml'
    coord.write_text('[host]\ncall = "W3USR"\ngrid = "FN21ej"\n'
                     'lat = 41.39\nlon = -75.66\n\n[radiod."x"]\nhost = "localhost"\n')
    write_host_identity(call='N0AX', grid='EM47jw', path=coord)
    h = load_coordination(coord).host
    assert (h.call, h.grid, h.lat, h.lon) == ('N0AX', 'EM47jw', 0.0, 0.0)
    assert '[radiod."x"]' in coord.read_text()
    # Coordinates inside the new grid stay.
    coord.write_text('[host]\ncall = "N0AX"\ngrid = "EM47jw"\n'
                     'lat = 37.94\nlon = -91.21\n')
    write_host_identity(call='N0AX', grid='EM47jw', path=coord)
    assert load_coordination(coord).host.lat == 37.94


# ---------------------------------------------------------------- validate

def test_validate_rule_warns_on_drift(tmp_path):
    root = n0ax_station(tmp_path)
    with mock.patch.object(harmonize, 'IDENTITY_ROOT', root):
        r = harmonize.rule_client_identity(None)
    assert r.severity == 'warn'
    assert 'smd config reconcile' in r.message
    assert 'mag-recorder' in r.affected


def test_validate_rule_passes_when_in_step(tmp_path):
    root = n0ax_station(tmp_path)
    ci.apply(ci.plan(root=root), root=root, run=lambda a: 0)
    (root / 'etc/sigmond/coordination.toml').write_text(
        '[host]\ncall = "N0AX"\ngrid = "EM47jw"\n[station]\nreporter_id = "N0AX/S"\n'
        '[radiod."N0AX-S"]\nhost = "localhost"\nstatus_dns = "N0AX-S-status.local"\n'
        '[[clients.psk-recorder]]\ninstance = "N0AX=S"\nradiod_id = "N0AX-S"\n')
    with mock.patch.object(harmonize, 'IDENTITY_ROOT', root):
        r = harmonize.rule_client_identity(None)
    assert r.severity == 'pass', r.message


def test_validate_rule_is_a_runtime_rule():
    assert harmonize.rule_client_identity in harmonize.ALL_RUNTIME_RULES


def test_align_prints_identity_drift(tmp_path):
    root = n0ax_station(tmp_path)
    with mock.patch.object(rc_cmd, 'ROOT', root):
        lines = smd._align_identity_lines()
    text = '\n'.join(lines)
    assert 'client identity' in text
    assert 'smd config reconcile' in text
    assert 'mag-recorder' in text


# ---------------------------------------------------------------- radiod follows the host

def _radio(root, *ids):
    for i in ids:
        p = root / f'etc/radio/radiod@{i}.conf'
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text('[global]\nhardware = rx888\n')


def test_follow_host_pairs(tmp_path):
    from sigmond.commands import radiod_rename as rr
    _radio(tmp_path, 'W3USR-004')
    assert rr.follow_host_pairs('W3USR-004', 'N0AX-S', root=tmp_path) == [
        ('W3USR-004', 'N0AX-S')]
    _radio(tmp_path, 'W3USR-004-rx888-1', 'other')
    assert rr.follow_host_pairs('w3usr-004', 'N0AX-S', root=tmp_path) == [
        ('W3USR-004', 'N0AX-S'), ('W3USR-004-rx888-1', 'N0AX-S-rx888-1')]
    assert rr.follow_host_pairs('N0AX-S', 'N0AX-S', root=tmp_path) == []
    # A radiod already named for the new host blocks the rename.
    _radio(tmp_path, 'N0AX-S')
    assert ('W3USR-004', 'N0AX-S') not in rr.follow_host_pairs(
        'W3USR-004', 'N0AX-S', root=tmp_path)


def test_follow_host_renames_then_reconciles(tmp_path):
    from sigmond.commands import radiod_rename as rr
    _radio(tmp_path, 'W3USR-004')
    calls, recon = [], []
    args = types.SimpleNamespace(from_name='W3USR-004', to_name='N0AX-S',
                                 dry_run=False, yes=True)
    with mock.patch.object(rr, 'ROOT', tmp_path), \
            mock.patch.object(rr, 'run_smd', lambda argv: calls.append(argv) or 0), \
            mock.patch.object(rc_cmd, 'reconcile_after_change',
                              lambda **kw: recon.append(kw) or 0):
        rc, out = _out(lambda: rr.cmd_radiod_follow_host(args))
    assert rc == 0
    assert calls == [['admin', 'radiod', 'rename', 'W3USR-004', 'N0AX-S', '--yes']]
    assert recon == [{'restart': True, 'why': 'radiod follow-host'}]


def test_follow_host_dry_run_writes_nothing(tmp_path):
    from sigmond.commands import radiod_rename as rr
    _radio(tmp_path, 'W3USR-004')
    calls = []
    args = types.SimpleNamespace(from_name='W3USR-004', to_name='N0AX-S',
                                 dry_run=True, yes=False)
    with mock.patch.object(rr, 'ROOT', tmp_path), \
            mock.patch.object(rr, 'run_smd', lambda argv: calls.append(argv) or 0):
        rc, out = _out(lambda: rr.cmd_radiod_follow_host(args))
    assert rc == 0
    assert calls == [['admin', 'radiod', 'rename', 'W3USR-004', 'N0AX-S', '--dry-run']]


def test_follow_host_nothing_to_do(tmp_path):
    from sigmond.commands import radiod_rename as rr
    _radio(tmp_path, 'N0AX-S')
    calls = []
    args = types.SimpleNamespace(from_name='W3USR-004', to_name='N0AX-S',
                                 dry_run=False, yes=True)
    with mock.patch.object(rr, 'ROOT', tmp_path), \
            mock.patch.object(rr, 'run_smd', lambda argv: calls.append(argv) or 0), \
            mock.patch.object(rc_cmd, 'reconcile_after_change', lambda **kw: 0):
        rc, out = _out(lambda: rr.cmd_radiod_follow_host(args))
    assert rc == 0 and calls == []
    assert 'no radiod named for W3USR-004' in out


# ---------------------------------------------------------------- the wizard

def _relocation_block():
    start = WIZ.index('# ── relocation / reconfigure propagation')
    return WIZ[start:WIZ.index('# ── site-keys restore', start)]


def test_wizard_reads_the_old_vm_hostname_before_personalize():
    i = WIZ.index('OLD_VM_HOST=')
    assert i < WIZ.index('smd admin personalize --reset-identity --yes')
    assert 'guest_out' in WIZ[i:i + 200]


def test_wizard_renames_the_radiod_then_reconciles_before_site_timing():
    b = _relocation_block()
    follow = b.index('smd admin radiod follow-host --from')
    recon = b.index('smd config reconcile --apply')
    timing = b.index('/usr/local/sbin/sigmond-site-timing')
    assert follow < recon < timing
    # Each guarded on an smd that knows the verb.
    assert 'smd admin radiod follow-host --help' in b
    assert 'smd config reconcile --help' in b
    # smd in the VM runs in its own unit (the guest agent's memory cap).
    assert 'gexec_unit 600 radiod-follow-host' in b
    assert 'gexec_unit 300 reconcile' in b


def test_wizard_no_longer_seds_mag_recorder_identity():
    # reconcile fills mag-recorder's callsign and grid from the station.
    assert '<YOUR_CALL>' not in WIZ and '<YOUR_GRID>' not in WIZ


# ---------------------------------------------------------------- location check

def _check(tmp_path, lat):
    g = tmp_path / 'gpsdo'
    g.mkdir()
    (g / 'a.json').write_text(json.dumps({'health': {
        'latitude': 10.5, 'longitude': 20.25, 'gps_fix': '3D',
        'sats_used': 8, 'fix_age_sec': 5}}))
    prof = tmp_path / 'site-profile.toml'
    prof.write_text(f'[station]\ncallsign = "N0CALL"\nlatitude = {lat}\n'
                    'longitude = 20.25\ngrid_square = "KK00dm"\n'
                    'location_source = "operator"\n')
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    log = tmp_path / 'calls'
    for n, body in (('smd', f'echo "smd $*" >> {log}\n'),
                    ('systemd-cat', 'cat >/dev/null\n'),
                    ('systemctl', f'echo "systemctl $*" >> {log}\n')):
        p = bindir / n
        p.write_text('#!/bin/bash\n' + body)
        p.chmod(0o755)
    env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}',
               SIGMOND_SITE_PROFILE=str(prof), SIGMOND_GPSDO_DIR=str(g),
               SIGMOND_LIFECYCLE_LOCK=str(tmp_path / 'lifecycle.lock'))
    subprocess.run(['bash', str(APPLIANCE)], env=env, check=True)
    return log.read_text() if log.exists() else ''


@pytest.mark.skipif(not APPLIANCE.exists(), reason='sigmond-appliance absent')
def test_location_check_reconciles_after_a_move(tmp_path):
    calls = _check(tmp_path, 11.0)
    lines = calls.splitlines()
    render = lines.index('smd config render')
    recon = lines.index('smd config reconcile --apply')
    assert render < recon


@pytest.mark.skipif(not APPLIANCE.exists(), reason='sigmond-appliance absent')
def test_location_check_relabel_does_not_reconcile(tmp_path):
    calls = _check(tmp_path, 10.5)
    assert 'reconcile' not in calls
