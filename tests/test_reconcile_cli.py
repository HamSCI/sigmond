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
    ci.apply(ci.plan(root=root, retired_radiods=['W3USR-004']), root=root,
             run=lambda a: 0)
    # Scranton's coordinates stay reported until someone gives a position.
    (root / 'etc/station-web/config.toml').write_text(
        '[station]\ncallsign = "N0AX"\ngrid_square = "EM47jw"\n'
        'latitude = 37.94\nlongitude = -91.21\n')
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
            mock.patch.object(rr, '_record_recorder_restart', lambda *a, **k: None), \
            mock.patch.object(rc_cmd, 'reconcile_after_change',
                              lambda **kw: recon.append(kw) or 0):
        rc, out = _out(lambda: rr.cmd_radiod_follow_host(args))
    assert rc == 0
    assert calls == [['admin', 'radiod', 'rename', 'W3USR-004', 'N0AX-S', '--yes']]
    assert recon == [{'restart': True, 'why': 'radiod follow-host',
                      'retired_radiods': ['W3USR-004']}]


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


def _run_relocation_block(tmp_path, *, radiod, follow_rc=0):
    """Run the wizard's block with the VM stubbed; return what it sent."""
    log = tmp_path / 'sent'
    script = f"""
LOG=/dev/null; OLD_VM_HOST=OLD-HOST
say() {{ :; }}
gexec() {{ echo "$2" >> "{log}"; case "$2" in "ls /etc/radio/"*) return {0 if radiod else 2} ;; esac; }}
gexec_unit() {{ echo "$3" >> "{log}"; case "$2" in radiod-follow-host) return {follow_rc} ;; esac; }}
{_relocation_block()}
"""
    subprocess.run(['bash', '-c', script], check=True)
    return log.read_text()


def test_wizard_reconciles_identity_on_a_station_with_no_radiod(tmp_path):
    # v3.98 candidate 2: a fresh install with no RX888 has no radiod conf, and
    # mag-recorder kept <YOUR_CALL> because reconcile sat behind that check.
    sent = _run_relocation_block(tmp_path, radiod=False)
    assert 'smd config reconcile --apply' in sent
    assert 'follow-host --from' not in sent
    assert 'sigmond-site-timing' not in sent


def test_wizard_with_a_radiod_renames_reconciles_then_times(tmp_path):
    sent = _run_relocation_block(tmp_path, radiod=True)
    assert (sent.index('follow-host --from') < sent.index('reconcile --apply')
            < sent.index('sigmond-site-timing'))


def test_wizard_failed_rename_sends_no_reconcile(tmp_path):
    sent = _run_relocation_block(tmp_path, radiod=True, follow_rc=1)
    assert 'reconcile --apply' not in sent
    assert 'sigmond-site-timing' in sent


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


# ================================================================ review fixes

def test_review4_config_identity_writes_the_site_profile_too(tmp_path):
    import sigmond.commands.config as cfg
    import sigmond.site_profile as sp
    prof = tmp_path / 'site-profile.toml'
    prof.write_text('# kept\n[station]\ncallsign = "W3USR"   # the call\n'
                    'grid_square = "FN21ej"\nlatitude = 41.39\nlongitude = -75.66\n'
                    '[reporters]\nreporter_id = "N0AX/S"\n')
    coord = tmp_path / 'coordination.toml'
    coord.write_text('[host]\ncall = "W3USR"\ngrid = "FN21ej"\n')
    seen = []
    with mock.patch.object(sp, 'SITE_PROFILE_PATH', prof), \
            mock.patch.object(cfg, 'SITE_PROFILE_PATH', prof), \
            mock.patch.object(cfg, 'COORDINATION_PATH', coord), \
            mock.patch.object(cfg, 'COORDINATION_ENV', tmp_path / 'c.env'), \
            mock.patch('sigmond.coordination.COORDINATION_PATH', coord), \
            mock.patch.object(cfg, '_identity_lock', contextlib.nullcontext), \
            mock.patch.object(rc_cmd, 'reconcile_after_change',
                              lambda **kw: seen.append(sp.load_site_profile(prof)) or 0):
        rc, _ = _out(lambda: cfg.cmd_config_identity(types.SimpleNamespace(
            json=False, call='N0AX', grid='EM47jw', lat=None, lon=None)))
    assert rc == 0
    st = tomllib.loads(prof.read_text())['station']
    assert st['callsign'] == 'N0AX' and st['grid_square'] == 'EM47jw'
    # Scranton's coordinates lie outside EM47jw: gone from both files.
    assert 'latitude' not in st
    assert '# the call' in prof.read_text() and prof.read_text().startswith('# kept\n')
    # The profile agreed before reconcile ran.
    assert seen[0].call == 'N0AX' and seen[0].grid == 'EM47jw'


def test_review4_identity_takes_the_lifecycle_lock():
    import sigmond.commands.config as cfg
    import inspect
    src = inspect.getsource(cfg.cmd_config_identity)
    assert '_identity_lock()' in src


def _follow(tmp_path, rename_rc, recon):
    from sigmond.commands import radiod_rename as rr
    _radio(tmp_path, 'W3USR-004')
    args = types.SimpleNamespace(from_name='W3USR-004', to_name='N0AX-S',
                                 dry_run=False, yes=True)
    with mock.patch.object(rr, 'ROOT', tmp_path), \
            mock.patch.object(rr, 'run_smd', lambda argv: rename_rc), \
            mock.patch.object(rr, '_record_recorder_restart', lambda *a, **k: None), \
            mock.patch.object(rc_cmd, 'reconcile_after_change',
                              lambda **kw: recon.append(kw) or 0):
        return _out(lambda: rr.cmd_radiod_follow_host(args))


def test_review5_a_failed_rename_skips_reconcile_and_says_what_stopped(tmp_path):
    recon = []
    rc, out = _follow(tmp_path, 4, recon)
    assert rc != 0 and recon == []
    assert 'radiod@W3USR-004' in out and 'stopped' in out
    assert 'smd config reconcile' in out      # how to finish


def test_review5_a_refused_rename_changes_nothing(tmp_path):
    recon = []
    rc, out = _follow(tmp_path, 1, recon)
    assert rc != 0 and recon == []
    assert 'nothing changed' in out


def test_review5_a_good_rename_reconciles_with_the_retired_name(tmp_path):
    recon = []
    rc, out = _follow(tmp_path, 0, recon)
    assert rc == 0
    assert recon == [{'restart': True, 'why': 'radiod follow-host',
                      'retired_radiods': ['W3USR-004']}]


def test_review5_rename_restart_of_the_recorder_reaches_the_ledger(tmp_path):
    from sigmond.commands import radiod_rename as rr
    ledger = tmp_path / 'ledger.jsonl'
    starts = iter([100.0, 250.0])
    rr._record_recorder_restart('W3USR-004', 'N0AX-S', ledger=ledger,
                                started=lambda unit: next(starts), before=True)
    rr._record_recorder_restart('W3USR-004', 'N0AX-S', ledger=ledger,
                                started=lambda unit: next(starts), before=False)
    rows = [json.loads(l) for l in ledger.read_text().splitlines()]
    assert len(rows) == 1
    assert rows[0]['agent'] == 'smd admin radiod follow-host'
    assert 'W3USR-004' in rows[0]['cause']


def test_review5_wizard_skips_reconcile_after_a_failed_rename():
    b = _relocation_block()
    assert 'IDENTITY_OK=0' in b
    i = b.index('smd config reconcile --apply')
    assert '[ "$IDENTITY_OK" = 1 ]' in b[b.rfind('\n', 0, b.rfind('if ', 0, i)):i]


def test_review6_the_rename_moves_the_receiver_list_too(tmp_path):
    from sigmond import radiod_rename as planner
    (tmp_path / 'etc/radio').mkdir(parents=True)
    (tmp_path / 'etc/sigmond').mkdir(parents=True)
    (tmp_path / 'etc/radio/radiod@W3USR-004.conf').write_text(
        '[global]\nhardware = rx888\nstatus = W3USR-004-status.local\n')
    (tmp_path / 'etc/sigmond/site-profile.toml').write_text(
        '[[receiver]]\nreporter_id = "N0AX/S"\nradiod = "W3USR-004-status.local"\n')
    p = planner.plan('W3USR-004', 'N0AX-S', root=tmp_path, components=[])
    (e,) = [e for e in p.edits if e.path.name == 'site-profile.toml']
    assert 'radiod = "N0AX-S-status.local"' in e.after


SITE_TIMING = (REPO / 'bin/sigmond-site-timing').read_text()


def test_review7_site_timing_leaves_positions_to_reconcile():
    s = SITE_TIMING
    assert 'sed -i -e "s|^latitude' not in s
    assert 'grid_square      = \\"$G\\"' not in s
    assert 'smd config reconcile --apply --component hf-timestd --component mag-recorder' in s
    # The metrology envs restart when their content changed, nothing else.
    assert 'rm -rf /etc/hf-timestd/metrology-channels' not in s


def test_review7_metrology_restarts_only_when_the_envs_changed():
    s = SITE_TIMING
    gen = s.index('case "$GEN" in')
    assert 'RESTART_METROLOGY=1' in s[gen:s.index('esac', gen)]


def test_validate_rule_never_prints_the_position(tmp_path):
    """The station's web page shows this message to anyone (AC0G-B4,
    2026-12-30); `smd config reconcile` still shows the numbers."""
    root = n0ax_station(tmp_path)
    (root / 'etc/sigmond/coordination.toml').write_text(
        '[host]\ncall = "N0AX"\ngrid = "EM47jw"\nlat = 41.3912345\nlon = -75.6612345\n')
    d = ci.drift(root=root)
    said = ' '.join(d.items + d.placeholders + d.notes + d.station_notes)
    assert 'lat' in said                     # it still says which keys are wrong
    import re
    assert not re.search(r'[1-9]\d?\.\d\d', said), said
