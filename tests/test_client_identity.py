"""Client identity: declarations, the station's identity, and reconcile.

N0AX-S, 2026-12-14: a box imaged at Scranton as W3USR-004 (FN21ej) was
re-run through the wizard at Steelville as N0AX/S, EM47jw.  The wizard
rewrote site-profile.toml and coordination.toml; every client config kept the
callsign and grid `smd config init` had copied once.  These tests build that
station under a temporary root and check what reconcile plans and writes.
"""
import os
import textwrap
import tomllib
from pathlib import Path

import pytest

from sigmond import client_identity as ci


# ---------------------------------------------------------------- fixtures

def _w(root: Path, rel: str, text: str) -> Path:
    p = root / rel.lstrip('/')
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(text).lstrip('\n'))
    return p


def n0ax_station(root: Path, *, radiod='N0AX-S') -> Path:
    """The N0AX-S station after the wizard re-run, before reconcile."""
    _w(root, '/etc/sigmond/site-profile.toml', '''
        schema_version = 1

        [station]
        callsign     = "N0AX"
        grid_square  = "EM47jw"
        description  = "DXE"

        [reporters]
        reporter_id = "N0AX/S"

        [host]
        hostname = "N0AX-S"
        ''')
    # render merges [host] lat/lon field by field, so Scranton's survive.
    _w(root, '/etc/sigmond/coordination.toml', f'''
        [host]
        call = "N0AX"
        grid = "EM47jw"
        lat  = 41.39
        lon  = -75.66

        [station]
        reporter_id = "N0AX/S"

        [radiod."{radiod}"]
        host       = "localhost"
        status_dns = "{radiod}-status.local"

        [[clients.psk-recorder]]
        instance  = "N0AX=S"
        radiod_id = "{radiod}"
        ''')
    _w(root, '/etc/psk-recorder/psk-recorder-config.toml', '''
        # psk-recorder configuration
        [station]
        callsign    = "W3USR/004"   # the reporter
        grid_square = "FN21ej"

        [[radiod]]
        # REQUIRED: the radiod
        status = "W3USR-004-status.local"

        [radiod.ft8]
        sample_rate = 12000
        ''')
    _w(root, '/etc/psk-recorder/N0AX-S.toml', '''
        # Per-instance config for psk-recorder@N0AX/S
        [instance]
        reporter_id = "N0AX/S"
        sources = []

        [station]
        callsign    = "W3USR/004"
        grid_square = "FN21ej"

        [[radiod]]
        status = "W3USR-004-status.local"
        ''')
    _w(root, '/etc/meteor-scatter/meteor-scatter-config.toml', '''
        [station]
        callsign    = "W3USR/004"
        grid_square = "FN21ej"

        [[radiod]]
        status = "W3USR-004-status.local"
        ''')
    _w(root, '/etc/hamsci-physics/config.toml', '''
        [station]
        # Amateur callsign and Maidenhead grid
        callsign         = "W3USR"
        grid_square      = "FN21ej"
        psws_station_id  = "S000512"
        ''')
    _w(root, '/etc/station-web/config.toml', '''
        [station]
        callsign = "W3USR"
        grid_square = "FN21ej"
        latitude = 41.39
        longitude = -75.66
        ''')
    # sigmond-site-timing already re-gridded hf-timestd; the callsign stayed.
    _w(root, '/etc/hf-timestd/timestd-config.toml', '''
        [station]
        callsign = "W3USR"           # e.g., W1ABC
        grid_square = "EM47jw"
        latitude = 37.9375000
        longitude = -91.2083333

        [ka9q]
        status = "W3USR-004-status.local"
        ''')
    _w(root, '/etc/mag-recorder/mag-recorder-config.toml', '''
        [station]
        callsign         = "<YOUR_CALL>"             # e.g. "AC0G"
        grid_square      = "<YOUR_GRID>"             # e.g. "EM38ww"
        latitude         = 0.0
        longitude        = 0.0
        ''')
    _w(root, '/etc/hfdl-recorder/hfdl-recorder-config.toml', '''
        [station]
        station_id  = "YOURCALL-1"
        grid_square = "AA00aa"

        [[radiod]]
        status = "<configure-via-config-init>"
        ''')
    return root


def _changes(plan, component=None):
    out = {}
    for f in plan.files:
        if component and f.component != component:
            continue
        for c in f.changes:
            out[(f.component, str(f.path), c.key)] = (c.old, c.new)
    return out


def _rel(root, p):
    return '/' + str(Path(p).relative_to(root))


# ---------------------------------------------------------------- grids

def test_grid_bounds_and_centre():
    la0, la1, lo0, lo1 = ci.grid_bounds('EM47jw')
    assert la0 < 37.95 < la1 and lo0 < -91.2 < lo1
    lat, lon = ci.grid_centre('EM47jw')
    assert ci.grid6(lat, lon) == 'EM47jw'
    assert ci.grid6(37.97, -91.35) == 'EM47hx'
    assert ci.in_grid(37.94, -91.21, 'EM47')
    assert not ci.in_grid(41.39, -75.66, 'EM47jw')


# ---------------------------------------------------------------- station identity

def test_station_identity_reads_the_profile_and_drops_stale_coordinates(tmp_path):
    root = n0ax_station(tmp_path)
    st = ci.station_identity(root)
    assert st.call == 'N0AX'
    assert st.reporter_id == 'N0AX/S'
    assert st.grid == 'EM47jw'
    # coordination still holds Scranton's lat/lon: outside EM47jw, so unused.
    assert not st.precise
    assert ci.in_grid(st.lat, st.lon, 'EM47jw')
    assert st.radiod_for('N0AX/S') == 'N0AX-S-status.local'
    assert st.station_radiod == 'N0AX-S-status.local'


def test_gpsdo_position_is_precise_and_names_the_grid(tmp_path):
    root = n0ax_station(tmp_path)
    _w(root, '/etc/sigmond/site-profile.toml', '''
        [station]
        callsign = "N0AX"
        grid_square = "EM47hx"   # GPSDO location authority
        location_source = "gpsdo"
        latitude = 37.9712345
        longitude = -91.3498765
        [reporters]
        reporter_id = "N0AX/S"
        ''')
    st = ci.station_identity(root)
    assert st.precise and st.lat == pytest.approx(37.9712345)
    assert st.grid == 'EM47hx'


def test_gpsdo_wins_over_a_typed_grid_it_contradicts(tmp_path):
    root = n0ax_station(tmp_path)
    _w(root, '/etc/sigmond/site-profile.toml', '''
        [station]
        callsign = "N0AX"
        grid_square = "FN21ej"
        location_source = "gpsdo"
        latitude = 37.9712345
        longitude = -91.3498765
        ''')
    st = ci.station_identity(root)
    assert st.grid == 'EM47hx' and st.precise


def test_receivers_keep_their_own_radiods(tmp_path):
    root = n0ax_station(tmp_path)
    p = root / 'etc/sigmond/site-profile.toml'
    p.write_text(p.read_text() + textwrap.dedent('''
        [[receiver]]
        reporter_id = "N0AX/A"
        radiod = "n0ax-a-status.local"

        [[receiver]]
        reporter_id = "N0AX/B"
        radiod = "n0ax-b-status.local"
        '''))
    st = ci.station_identity(root)
    assert st.radiod_for('N0AX/A') == 'n0ax-a-status.local'
    assert st.radiod_for('N0AX/B') == 'n0ax-b-status.local'
    assert {'N0AX/A', 'N0AX/B', 'N0AX/S'} <= st.reporters


# ---------------------------------------------------------------- declarations

def test_deploy_toml_declaration_is_parsed(tmp_path):
    d = _w(tmp_path, '/opt/git/sigmond/foo/deploy.toml', '''
        [systemd]
        templated_units = ["foo@.service"]

        [[contract.identity]]
        file  = "/etc/foo/foo.toml"
        scope = "station"
        [contract.identity.keys]
        "station.callsign" = "call"
        "radiod[*].status" = "radiod_status"
        "station.tag"      = { role = "reporter_id", fill = "placeholder" }

        [[contract.identity]]
        file   = "/etc/foo/env/{instance}.env"
        scope  = "instance"
        format = "env"
        restart = []
        [contract.identity.keys]
        FOO_CALL = "reporter_id"
        ''')
    decls, source = ci.load_declarations('foo', base=d.parent.parent)
    assert source == 'deploy.toml'
    st, inst = decls
    assert st.scope == 'station' and st.fmt == 'toml'
    assert [(k.path, k.role, k.placeholder_only) for k in st.keys] == [
        ('station.callsign', 'call', False),
        ('radiod[*].status', 'radiod_status', False),
        ('station.tag', 'reporter_id', True)]
    assert st.restart == ('foo@*.service',)       # derived from [systemd]
    assert inst.fmt == 'env' and inst.restart == ()


def test_unknown_role_is_refused(tmp_path):
    d = _w(tmp_path, '/opt/git/sigmond/foo/deploy.toml', '''
        [[contract.identity]]
        file = "/etc/foo/foo.toml"
        [contract.identity.keys]
        "station.callsign" = "nickname"
        ''')
    with pytest.raises(ci.DeclarationError):
        ci.load_declarations('foo', base=d.parent.parent)


def test_fallback_table_covers_components_without_a_declaration(tmp_path):
    decls, source = ci.load_declarations('psk-recorder', base=tmp_path)
    assert source == 'fallback'
    assert {d.scope for d in decls} == {'station', 'instance'}
    decls, source = ci.load_declarations('no-such-client', base=tmp_path)
    assert decls == [] and source is None


def test_every_fallback_component_is_named():
    assert set(ci.FALLBACK) >= {
        'psk-recorder', 'meteor-scatter', 'hamsci-physics', 'station-web',
        'hf-timestd', 'mag-recorder', 'hfdl-recorder', 'wspr-recorder',
        'codar-sounder', 'chirp-recorder', 'hf-tec', 'superdarn-sounder'}
    # The timing recorder is never restarted from here.
    assert all(d.restart == () for d in ci.FALLBACK['hf-timestd'])


SIBLINGS = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize('component', sorted(ci.FALLBACK))
def test_fallback_agrees_with_the_clients_own_declaration(component):
    """A client checkout beside this one that declares its identity keys
    must declare what the fallback table says, or the two drift."""
    deploy = SIBLINGS / component / 'deploy.toml'
    if not deploy.is_file():
        pytest.skip(f'no ../{component} checkout')
    with open(deploy, 'rb') as f:
        if 'identity' not in (tomllib.load(f).get('contract') or {}):
            pytest.skip(f'{component} declares no [[contract.identity]] yet')
    decls, source = ci.load_declarations(component, base=SIBLINGS)
    assert source == 'deploy.toml'
    shape = lambda ds: sorted((d.path, d.scope, d.fmt, d.restart,
                               tuple((k.path, k.role, k.placeholder_only)
                                     for k in d.keys)) for d in ds)
    assert shape(decls) == shape(ci.FALLBACK[component])


# ---------------------------------------------------------------- text edits

def test_set_toml_keeps_comments_and_layout():
    text = textwrap.dedent('''
        # head
        [station]
        callsign    = "W3USR"   # the call
        grid_square = 'FN21ej'
        latitude = 41.39 # deg

        [[radiod]]
        status = "a-status.local"
        [radiod.ft8]
        status = "not-this"
        [[radiod]]
        status = "b-status.local"
        ''')
    out = ci.set_toml_keys(text, {'station.callsign': 'N0AX',
                                  'station.grid_square': 'EM47jw',
                                  'station.latitude': 37.9375,
                                  'radiod[1].status': 'n0ax-s-status.local'})
    assert 'callsign    = "N0AX"   # the call\n' in out
    assert "grid_square = \"EM47jw\"\n" in out
    assert 'latitude = 37.937500 # deg\n' in out
    assert 'status = "a-status.local"' in out and 'status = "not-this"' in out
    assert 'status = "n0ax-s-status.local"' in out
    assert out.startswith('\n# head\n')
    doc = tomllib.loads(out)
    assert doc['radiod'][1]['status'] == 'n0ax-s-status.local'


def test_set_toml_plain_table_and_top_level():
    text = 'call = "X"\n[radiod]\nstatus = "old"\n[radiod.x]\nstatus = "keep"\n'
    out = ci.set_toml_keys(text, {'call': 'Y', 'radiod.status': 'new'})
    assert out == 'call = "Y"\n[radiod]\nstatus = "new"\n[radiod.x]\nstatus = "keep"\n'


def test_set_toml_refuses_a_shape_it_cannot_edit_by_line():
    text = '[station]\ncallsign = """W3USR"""\n'
    with pytest.raises(ci.EditError):
        ci.set_toml_keys(text, {'station.callsign': 'N0AX'})
    text = 'station = { callsign = "W3USR" }\n'
    with pytest.raises(ci.EditError):
        ci.set_toml_keys(text, {'station.callsign': 'N0AX'})


def test_set_toml_never_adds_a_key():
    with pytest.raises(ci.EditError):
        ci.set_toml_keys('[station]\n', {'station.callsign': 'N0AX'})


def test_set_env_keys():
    text = '# env\nWD_DECODE_VIA_DB=1\nWD_RECEIVER_CALL=W3USR/004  \n'
    out = ci.set_env_keys(text, {'WD_RECEIVER_CALL': 'N0AX/S'})
    assert out == '# env\nWD_DECODE_VIA_DB=1\nWD_RECEIVER_CALL=N0AX/S\n'
    with pytest.raises(ci.EditError):
        ci.set_env_keys(text, {'WD_RECEIVER_CALL': 'a"b'})


# ---------------------------------------------------------------- the plan

def test_n0ax_plan(tmp_path):
    root = n0ax_station(tmp_path)
    # follow-host passes the name the radiod rename retired.
    plan = ci.plan(root=root, retired_radiods=['W3USR-004'])
    ch = {(c, _rel(root, p), k): v for (c, p, k), v in _changes(plan).items()}

    # Shared and per-instance psk configs: callsign = the reporter id.
    assert ch[('psk-recorder', '/etc/psk-recorder/psk-recorder-config.toml',
               'station.callsign')] == ('W3USR/004', 'N0AX/S')
    assert ch[('psk-recorder', '/etc/psk-recorder/N0AX-S.toml',
               'station.callsign')] == ('W3USR/004', 'N0AX/S')
    assert ch[('psk-recorder', '/etc/psk-recorder/N0AX-S.toml',
               'station.grid_square')] == ('FN21ej', 'EM47jw')
    assert ch[('psk-recorder', '/etc/psk-recorder/N0AX-S.toml',
               'radiod[0].status')] == ('W3USR-004-status.local',
                                        'N0AX-S-status.local')
    assert ch[('meteor-scatter', '/etc/meteor-scatter/meteor-scatter-config.toml',
               'station.callsign')] == ('W3USR/004', 'N0AX/S')
    # Station-wide clients carry the bare call.
    assert ch[('hamsci-physics', '/etc/hamsci-physics/config.toml',
               'station.callsign')] == ('W3USR', 'N0AX')
    assert ch[('hf-timestd', '/etc/hf-timestd/timestd-config.toml',
               'station.callsign')] == ('W3USR', 'N0AX')
    # The station knows only its typed grid, so Scranton's coordinates in
    # station-web are reported, never traded for a grid centre (review 2)...
    assert ('station-web', '/etc/station-web/config.toml', 'station.latitude') not in ch
    sw = next(f for f in plan.files if f.component == 'station-web')
    assert any('outside the station grid EM47jw' in n for n in sw.notes)
    # ...and hf-timestd's position already lies inside EM47jw: kept.
    assert not any(k[2] in ('station.latitude', 'station.longitude',
                            'station.grid_square')
                   for k in ch if k[0] == 'hf-timestd')
    # Placeholders get filled.
    assert ch[('mag-recorder', '/etc/mag-recorder/mag-recorder-config.toml',
               'station.callsign')] == ('<YOUR_CALL>', 'N0AX')
    assert ch[('mag-recorder', '/etc/mag-recorder/mag-recorder-config.toml',
               'station.latitude')][0] == 0.0
    assert ch[('hfdl-recorder', '/etc/hfdl-recorder/hfdl-recorder-config.toml',
               'station.station_id')] == ('YOURCALL-1', 'N0AX/S')
    assert ch[('hfdl-recorder', '/etc/hfdl-recorder/hfdl-recorder-config.toml',
               'station.grid_square')] == ('AA00aa', 'EM47jw')


def test_precise_position_replaces_a_client_more_than_50_m_away(tmp_path):
    root = n0ax_station(tmp_path)
    _w(root, '/etc/sigmond/site-profile.toml', '''
        [station]
        callsign = "N0AX"
        grid_square = "EM47jw"
        location_source = "gpsdo"
        latitude = 37.9400000
        longitude = -91.2100000
        [reporters]
        reporter_id = "N0AX/S"
        ''')
    ch = _changes(ci.plan(root=root), 'hf-timestd')
    keys = {k[2]: v for k, v in ch.items()}
    assert keys['station.latitude'] == (37.9375, 37.94)
    assert keys['station.longitude'] == (pytest.approx(-91.2083333), -91.21)
    # Within 50 m: left alone.
    _w(root, '/etc/hf-timestd/timestd-config.toml', '''
        [station]
        callsign = "N0AX"
        grid_square = "EM47jw"
        latitude = 37.9401
        longitude = -91.2101
        ''')
    assert _changes(ci.plan(root=root), 'hf-timestd') == {}


def test_a_longer_grid_that_agrees_is_kept(tmp_path):
    root = n0ax_station(tmp_path)
    _w(root, '/etc/hf-timestd/timestd-config.toml', '''
        [station]
        callsign = "N0AX"
        grid_square = "EM47jw42ab"
        latitude = 37.94
        longitude = -91.21
        ''')
    assert _changes(ci.plan(root=root), 'hf-timestd') == {}


def test_unknown_instance_is_reported_and_left_alone(tmp_path):
    root = n0ax_station(tmp_path)
    p = _w(root, '/etc/psk-recorder/W3USR-004.toml', '''
        [instance]
        reporter_id = "W3USR/004"

        [station]
        callsign    = "W3USR/004"
        grid_square = "FN21ej"
        ''')
    plan = ci.plan(root=root)
    f = next(f for f in plan.files if f.path == p)
    assert f.changes == []
    assert any('W3USR/004' in n and 'not one of' in n for n in f.notes)


def test_multi_receiver_station_is_not_flattened(tmp_path):
    root = n0ax_station(tmp_path)
    p = root / 'etc/sigmond/site-profile.toml'
    p.write_text(p.read_text() + textwrap.dedent('''
        [[receiver]]
        reporter_id = "N0AX/A"
        radiod = "n0ax-a-status.local"

        [[receiver]]
        reporter_id = "N0AX/B"
        radiod = "n0ax-b-status.local"
        '''))
    c = root / 'etc/sigmond/coordination.toml'
    c.write_text(c.read_text() + textwrap.dedent('''
        [radiod."n0ax-a"]
        status_dns = "n0ax-a-status.local"
        [radiod."n0ax-b"]
        status_dns = "n0ax-b-status.local"
        '''))
    for x in 'AB':
        _w(root, f'/etc/psk-recorder/N0AX-{x}.toml', f'''
            [instance]
            reporter_id = "N0AX/{x}"
            [station]
            callsign    = "W3USR/004"
            grid_square = "FN21ej"
            [[radiod]]
            status = "W3USR-004-status.local"
            ''')
    ch = {(_rel(root, p), k): v for (_c, p, k), v in
          _changes(ci.plan(root=root, retired_radiods=['W3USR-004']),
                   'psk-recorder').items()}
    assert ch[('/etc/psk-recorder/N0AX-A.toml', 'station.callsign')][1] == 'N0AX/A'
    assert ch[('/etc/psk-recorder/N0AX-B.toml', 'station.callsign')][1] == 'N0AX/B'
    assert ch[('/etc/psk-recorder/N0AX-A.toml', 'radiod[0].status')][1] == 'n0ax-a-status.local'
    assert ch[('/etc/psk-recorder/N0AX-B.toml', 'radiod[0].status')][1] == 'n0ax-b-status.local'


def test_a_radiod_the_station_knows_is_never_rewritten(tmp_path):
    """codar lists one [[radiod]] block per centre, on several radiods: a
    block naming another declared radiod is a choice, not drift."""
    root = n0ax_station(tmp_path)
    c = root / 'etc/sigmond/coordination.toml'
    c.write_text(c.read_text() + '\n[radiod."bee1"]\nhost = "bee1"\n'
                 'status_dns = "bee1-status.local"\n')
    _w(root, '/etc/codar-sounder/codar-sounder-config.toml', '''
        [station]
        callsign = "N0AX"
        grid_square = "EM47jw"
        [[radiod]]
        status = "bee1-status.local"
        [[radiod]]
        status = "W3USR-004-status.local"
        ''')
    ch = {k[2]: v for k, v in _changes(
        ci.plan(root=root, retired_radiods=['W3USR-004']), 'codar-sounder').items()}
    assert 'radiod[0].status' not in ch
    assert ch['radiod[1].status'] == ('W3USR-004-status.local', 'N0AX-S-status.local')


def test_wspr_env_carries_the_reporter_call(tmp_path):
    root = n0ax_station(tmp_path)
    _w(root, '/etc/wspr-recorder/N0AX-S.toml', '''
        [instance]
        reporter_id = "N0AX/S"
        [radiod]
        status = "W3USR-004-status.local"
        ''')
    _w(root, '/etc/wspr-recorder/env/N0AX-S.env',
       'WD_DECODE_VIA_DB=1\nWD_RECEIVER_CALL=W3USR/004\n')
    ch = {(_rel(root, p), k): v for (_c, p, k), v in
          _changes(ci.plan(root=root, retired_radiods=['W3USR-004']),
                   'wspr-recorder').items()}
    assert ch[('/etc/wspr-recorder/env/N0AX-S.env', 'WD_RECEIVER_CALL')] == (
        'W3USR/004', 'N0AX/S')
    assert ch[('/etc/wspr-recorder/N0AX-S.toml', 'radiod.status')][1] == 'N0AX-S-status.local'


def test_restart_units_name_only_what_changed(tmp_path):
    root = n0ax_station(tmp_path)
    plan = ci.plan(root=root)
    units = plan.restart_units()
    assert 'psk-recorder@N0AX-S.service' in units
    # psk has per-instance files: its shared file is a seed, read by no unit.
    assert 'psk-recorder@*.service' not in units
    # meteor has no per-instance file: its shared file is live.
    assert 'meteor-scatter@*.service' in units
    assert 'mag-recorder.service' in units
    assert not any(u.startswith('timestd') for u in units)


def test_clean_station_plans_nothing(tmp_path):
    root = n0ax_station(tmp_path)
    ci.apply(ci.plan(root=root), root=root, run=lambda *a, **k: 0)
    again = ci.plan(root=root)
    assert again.changed_files() == []


# ---------------------------------------------------------------- apply

def test_apply_writes_keeps_backup_and_restarts(tmp_path):
    root = n0ax_station(tmp_path)
    shared = root / 'etc/psk-recorder/psk-recorder-config.toml'
    before = shared.read_text()
    os.chmod(shared, 0o640)
    calls = []
    plan = ci.plan(root=root)
    res = ci.apply(plan, root=root, run=lambda argv: calls.append(argv) or 0,
                   stamp='20261215T000000Z')
    after = shared.read_text()
    assert 'callsign    = "N0AX/S"   # the reporter' in after
    assert '# REQUIRED: the radiod' in after
    assert oct(shared.stat().st_mode & 0o777) == '0o640'
    backup = (root / 'var/lib/sigmond/reconcile-backup/20261215T000000Z'
              / 'etc/psk-recorder/psk-recorder-config.toml')
    assert backup.read_text() == before
    assert res.backup_dir == backup.parents[2]
    assert calls and calls[0][:2] == ['systemctl', 'try-restart']
    assert 'psk-recorder@N0AX-S.service' in calls[0]


def test_apply_no_restart(tmp_path):
    root = n0ax_station(tmp_path)
    calls = []
    ci.apply(ci.plan(root=root), root=root, run=calls.append, restart=False)
    assert calls == []


def test_apply_with_nothing_to_do_writes_nothing(tmp_path):
    root = n0ax_station(tmp_path)
    ci.apply(ci.plan(root=root), root=root, run=lambda a: 0, stamp='A')
    calls = []
    res = ci.apply(ci.plan(root=root), root=root, run=calls.append, stamp='B')
    assert calls == [] and res.written == []
    assert not (root / 'var/lib/sigmond/reconcile-backup/B').exists()


# ---------------------------------------------------------------- read-only drift

def test_drift_summary_is_read_only(tmp_path):
    root = n0ax_station(tmp_path)
    snap = {p: p.read_text() for p in root.rglob('*') if p.is_file()}
    d = ci.drift(root=root)
    assert d.files_out_of_step >= 6
    assert any('<YOUR_CALL>' in s for s in d.placeholders)
    assert {p: p.read_text() for p in root.rglob('*') if p.is_file()} == snap


def test_coordination_coordinates_outside_the_grid_are_flagged(tmp_path):
    root = n0ax_station(tmp_path)
    d = ci.drift(root=root)
    assert any('coordination.toml' in n and 'outside' in n for n in d.station_notes)


def test_render_text_shows_a_diff(tmp_path):
    root = n0ax_station(tmp_path)
    text = ci.render_plan(ci.plan(root=root), root=root)
    assert '-callsign    = "W3USR/004"   # the reporter' in text
    assert '+callsign    = "N0AX/S"   # the reporter' in text
    assert 'would restart' in text


# ================================================================ review fixes
# (independent review, 2026-12-15; probes probe1.py / probe2.py)

def _probe_wspr_bee1(root):
    _w(root, '/etc/sigmond/site-profile.toml', '''
        [station]
        callsign="AC0G"
        grid_square="EM38ww"
        [reporters]
        reporter_id="AC0G/B4"
        ''')
    _w(root, '/etc/sigmond/coordination.toml', '''
        [host]
        call="AC0G"
        grid="EM38ww"
        [radiod."b4-status.local"]
        host="localhost"
        [[clients.wspr-recorder]]
        instance="BEE1"
        [[clients.wspr-recorder]]
        instance="AC0G=B4"
        radiod_id="b4-status.local"
        ''')
    _w(root, '/etc/wspr-recorder/BEE1.toml',
       '[instance]\nreporter_id="BEE1"\n[radiod]\nstatus="bee1-status.local"\n')
    _w(root, '/etc/wspr-recorder/env/BEE1.env', 'WD_RECEIVER_CALL=BEE1\n')
    return root


def test_review1_an_undeclared_radiod_in_an_instance_file_is_left(tmp_path):
    """BEE1 records bee1's radio; rewriting it to B4's would record B4's radio
    under BEE1's reporter id."""
    root = _probe_wspr_bee1(tmp_path)
    pl = ci.plan(root=root, components=['wspr-recorder'])
    f = next(f for f in pl.files if f.shown == '/etc/wspr-recorder/BEE1.toml')
    assert f.changes == []
    assert any('bee1-status.local' in n for n in f.notes)
    assert not any('BEE1' in u for u in pl.restart_units())


def test_review1_a_retired_radiod_name_is_rewritten(tmp_path):
    root = _probe_wspr_bee1(tmp_path)
    pl = ci.plan(root=root, components=['wspr-recorder'],
                 retired_radiods=['bee1'])
    f = next(f for f in pl.files if f.shown == '/etc/wspr-recorder/BEE1.toml')
    # BEE1 names no radiod in coordination: the station's sole radiod.
    assert [(c.key, c.new) for c in f.changes] == [('radiod.status',
                                                    'b4-status.local')]


def test_review1_station_file_radiod_follows_the_same_rule(tmp_path):
    root = n0ax_station(tmp_path)
    ch = _changes(ci.plan(root=root), 'hf-timestd')
    assert not any(k[2] == 'ka9q.status' for k in ch)
    ch = _changes(ci.plan(root=root, retired_radiods=['W3USR-004']), 'hf-timestd')
    assert any(k[2] == 'ka9q.status' for k in ch)


def test_review2_typed_grid_never_moves_a_numeric_position(tmp_path):
    la0, la1, lo0, lo1 = ci.grid_bounds('EM38ww')
    _w(tmp_path, '/etc/sigmond/site-profile.toml',
       '[station]\ncallsign="AC0G"\ngrid_square="EM38ww"\n')
    _w(tmp_path, '/etc/hf-timestd/timestd-config.toml',
       f'[station]\ncallsign="AC0G"\ngrid_square="EM38wx"\n'
       f'latitude = {la1 + 0.0004:.7f}\nlongitude = {lo0 + 0.05:.7f}\n')
    pl = ci.plan(root=tmp_path, components=['hf-timestd'])
    (f,) = pl.files
    # Neither the position nor the grid that agrees with it moves: no hybrid.
    assert f.changes == []
    assert any('outside' in n and 'EM38ww' in n for n in f.notes)


@pytest.mark.parametrize('chars', [4, 6])
def test_a_position_an_earlier_grid_wrote_follows_the_new_grid(tmp_path, chars):
    """A mistyped grid was written as its square's centre.  Correcting the
    grid moves it (fresh-install trial, 2026-12-31)."""
    lat, lon = ci.grid_centre('FN20aa'[:chars])
    _w(tmp_path, '/etc/sigmond/site-profile.toml',
       '[station]\ncallsign="AC0G"\ngrid_square="EM38ww"\n')
    _w(tmp_path, '/etc/hf-timestd/timestd-config.toml',
       f'[station]\ncallsign="AC0G"\ngrid_square="FN20aa"\n'
       f'latitude = {lat:.6f}\nlongitude = {lon:.6f}\n')
    (f,) = ci.plan(root=tmp_path, components=['hf-timestd']).files
    new = {c.role: c.new for c in f.changes}
    assert new['grid'] == 'EM38ww'
    assert (new['lat'], new['lon']) == pytest.approx(ci.grid_centre('EM38ww'), abs=1e-5)
    assert not any('outside' in n for n in f.notes)


def test_is_grid_centre():
    lat, lon = ci.grid_centre('EM38ww')
    assert ci.is_grid_centre(round(lat, 6), round(lon, 6))
    assert not ci.is_grid_centre(lat + 0.0001, lon)
    assert not ci.is_grid_centre(lat, lon - 0.0001)
    assert not ci.is_grid_centre(None, lon) and not ci.is_grid_centre('x', lon)


def test_review2_precise_station_moves_lat_and_lon_together(tmp_path):
    root = n0ax_station(tmp_path)
    _w(root, '/etc/sigmond/site-profile.toml', '''
        [station]
        callsign = "N0AX"
        grid_square = "EM47jw"
        location_source = "gpsdo"
        latitude = 37.9375
        longitude = -91.2100000
        [reporters]
        reporter_id = "N0AX/S"
        ''')
    keys = {k[2]: v for k, v in _changes(ci.plan(root=root), 'hf-timestd').items()}
    # Only the longitude was off, but the pair moves as one position.
    assert keys['station.latitude'][1] == 37.9375
    assert keys['station.longitude'][1] == -91.21


def test_review3_a_receivers_own_id_in_a_station_file_stays(tmp_path):
    _w(tmp_path, '/etc/sigmond/site-profile.toml', '''
        [station]
        callsign="AC0G"
        grid_square="EM38ww"
        [reporters]
        reporter_id="AC0G/B1"
        [[receiver]]
        reporter_id="AC0G/B1A"
        radiod="b1a-status.local"
        [[receiver]]
        reporter_id="AC0G/B1B"
        radiod="b1b-status.local"
        ''')
    _w(tmp_path, '/etc/psk-recorder/psk-recorder-config.toml',
       '[station]\ncallsign="AC0G/B1B"\ngrid_square="EM38ww"\n'
       '[[radiod]]\nstatus="b1b-status.local"\n')
    pl = ci.plan(root=tmp_path, components=['psk-recorder'])
    assert pl.changed_files() == []


def test_review8_one_location_rule():
    # A GPSDO position wins over a typed grid that disagrees; grid6 from it.
    loc = ci.resolve_location('FN21ej', 37.97, -91.35, 'gpsdo')
    assert loc.precise and loc.grid == 'EM47hx' and loc.warning
    # No GPSDO: coordinates outside the typed grid are dropped.
    loc = ci.resolve_location('EM47jw', 41.39, -75.66, 'operator')
    assert not loc.precise and loc.lat is None and loc.grid == 'EM47jw'
    # Inside the typed grid: precise, the typed grid kept.
    loc = ci.resolve_location('EM47jw', 37.94, -91.21, '')
    assert loc.precise and loc.grid == 'EM47jw'
    # A live GPSDO fix beats everything recorded.
    loc = ci.resolve_location('FN21ej', 41.39, -75.66, 'gpsdo', live=(37.97, -91.35))
    assert (loc.lat, loc.lon, loc.grid) == (37.97, -91.35, 'EM47hx')


def test_review8_write_host_identity_keeps_a_gpsdo_position(tmp_path, capsys):
    from sigmond.coordination import load_coordination, write_host_identity
    coord = tmp_path / 'coordination.toml'
    coord.write_text('[host]\ncall = "N0AX"\ngrid = "EM47hx"\nlat = 37.97\n'
                     'lon = -91.35\nlocation_source = "gpsdo"\n')
    write_host_identity(call='N0AX', grid='FN21ej', path=coord,
                        gpsdo_dir=tmp_path / 'no-gpsdo')
    h = load_coordination(coord).host
    assert (h.lat, h.lon, h.grid, h.location_source) == (37.97, -91.35,
                                                         'EM47hx', 'gpsdo')
    assert 'FN21ej' in capsys.readouterr().err
    # station_identity reads the same answer from the same file.
    (tmp_path / 'etc/sigmond').mkdir(parents=True)
    (tmp_path / 'etc/sigmond/coordination.toml').write_text(coord.read_text())
    st = ci.station_identity(tmp_path)
    assert (st.grid, st.lat, st.precise) == ('EM47hx', 37.97, True)


def test_review8_a_live_gpsdo_fix_sets_the_station(tmp_path):
    import json
    root = n0ax_station(tmp_path)
    g = root / 'run/gpsdo'
    g.mkdir(parents=True)
    (g / 'lbe.json').write_text(json.dumps({'health': {
        'latitude': 37.9712, 'longitude': -91.3499, 'gps_fix': '3D',
        'sats_used': 9, 'fix_age_sec': 3}}))
    st = ci.station_identity(root)
    assert st.precise and st.grid == 'EM47hx' and st.lat == 37.9712


def test_review9_wspr_env_grid_is_declared_but_never_added(tmp_path):
    root = n0ax_station(tmp_path)
    _w(root, '/etc/wspr-recorder/N0AX-S.toml',
       '[instance]\nreporter_id = "N0AX/S"\n[radiod]\nstatus = "N0AX-S-status.local"\n')
    env = _w(root, '/etc/wspr-recorder/env/N0AX-S.env',
             'WD_RECEIVER_CALL=N0AX/S\nWD_RECEIVER_GRID=FN21ej\n')
    ch = {k[2]: v for k, v in _changes(ci.plan(root=root), 'wspr-recorder').items()}
    assert ch['WD_RECEIVER_GRID'] == ('FN21ej', 'EM47jw')
    env.write_text('WD_RECEIVER_CALL=N0AX/S\n')
    pl = ci.plan(root=root)
    ci.apply(pl, root=root, run=lambda a: 0)
    assert 'WD_RECEIVER_GRID' not in env.read_text()


def test_review10_backup_refuses_a_symlinked_component(tmp_path):
    root = n0ax_station(tmp_path)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    (root / 'var/lib/sigmond').mkdir(parents=True)
    (root / 'var/lib/sigmond/reconcile-backup').symlink_to(elsewhere)
    before = (root / 'etc/mag-recorder/mag-recorder-config.toml').read_text()
    res = ci.apply(ci.plan(root=root), root=root, run=lambda a: 0, stamp='S')
    assert res.errors and res.written == []
    assert list(elsewhere.iterdir()) == []
    assert (root / 'etc/mag-recorder/mag-recorder-config.toml').read_text() == before


def test_review10_backup_dirs_are_private(tmp_path):
    root = n0ax_station(tmp_path)
    ci.apply(ci.plan(root=root), root=root, run=lambda a: 0, stamp='S')
    d = root / 'var/lib/sigmond/reconcile-backup'
    for p in (d, d / 'S', d / 'S/etc', d / 'S/etc/mag-recorder'):
        assert oct(p.stat().st_mode & 0o777) == '0o700', p
