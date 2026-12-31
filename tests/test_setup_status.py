"""`smd setup`: a new station's four steps (first-install pages, 2026-12-31)."""
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from tests.check_fakes import NOW, make_env, svc
from sigmond import setup_status as ss
from sigmond.commands import check, setup
from sigmond.commands.check import ABSENT, FAIL, OK, WAIT
from sigmond.coordination import Coordination, Uploads

NEW = 'new station: the site sink switch stays off until someone runs smd sink upload'
RX = [{'vid': '04b4', 'pid': '00f1', 'speed': '5000'}]


def iso(t):
    return check.datetime.fromtimestamp(t, tz=check.timezone.utc).isoformat()


def gps(**health):
    h = dict(gps_fix='3D', sats_used=9, antenna_ok=True, pll_locked=True, outputs_enabled=True,
             latitude=38.9187, longitude=-92.1277)
    return [{'written_utc': iso(NOW - 5), 'device': {'model': 'lbe'}, 'health': {**h, **health}}]


def spot(age=30, who='N0CALL/B', grid='EM38ww', mode='ft8'):
    return (NOW - age, {'reporter_id': who, 'host_grid': grid, 'mode': mode})


def env(mode='discard', reason=NEW, rows=None, confirmed=None, check_kw=None, **kw):
    ce = make_env(coordination=lambda: Coordination(uploads=Uploads(mode=mode, reason=reason)),
                  coordination_age_s=lambda: 600.0,
                  backlog=lambda: {'readable': True, 'cursors': []},
                  timestd_config=lambda: None, sdr_present=lambda: True,
                  mag_psws_id=lambda: '', **(check_kw or {}))
    rows = {'psk': [spot()], 'wspr': [spot(mode='F2')]} if rows is None else rows
    ident = NS(call='N0CALL', reporter_id='N0CALL/B', grid='EM38ww', location_source='gpsdo',
               reporters={'N0CALL/B'})
    base = dict(
        check=ce, profile=lambda: NS(psws_station_id='S000999', description='dipole',
                                     psws_instruments={'hf-timestd': '9'}),
        identity=lambda: ident, misfits=list,
        psws=lambda: {'key': True, 'verified': True}, confirmed=lambda: confirmed,
        usb=lambda: RX, gpsdo=gps,
        authority=lambda: {'utc_published': iso(NOW - 3), 't_level_active': 'T5', 'sigma_ns': 4200},
        rows=lambda db, t: rows.get(db), local_radiod=lambda: True,
        newest=lambda root, pat: NOW - 120,
        mag_samples=lambda: [{'x': 20000, 'y': 1000, 'z': 40000}], grape_gaps=lambda: None)
    return ss.SetupEnv(**{**base, **kw})


YES = {'reports_as': 'N0CALL/B', 'grid': 'EM38ww', 'at': 'x', 'by': 'op'}


def data(doc, label):
    return next(ln for ln in doc['data']['lines'] if ln['label'] == label)


# ---- step 1

def test_an_unconfirmed_new_station_stores_nothing_and_cannot_send():
    doc = ss.build(env())
    assert doc['new_station'] and doc['switch']['state'] == 'off'
    assert doc['configure']['state'] == WAIT
    assert data(doc, 'FT8 and FT4')['mark'] == WAIT and 'step 1' in data(doc, 'FT8 and FT4')['text']
    assert any('confirmed' in b for b in doc['uploads']['blocked'])


def test_a_confirmed_station_that_stores_may_send():
    doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed=YES))
    assert doc['configure']['state'] == OK and data(doc, 'WSPR')['mark'] == OK
    assert doc['uploads']['blocked'] == [] and doc['uploads']['command'] == 'smd sink upload'


def test_bare_metal_offers_the_command_that_corrects_a_typed_grid():
    def grid_cmd(source, appliance):
        ident = NS(call='N0CALL', reporter_id='N0CALL/B', grid='EM38ww', location_source=source,
                   reporters={'N0CALL/B'})
        doc = ss.build(env(identity=lambda: ident, appliance=lambda: appliance))
        return next(f['command'] for f in doc['configure']['facts'] if f['name'] == 'Grid square')
    assert grid_cmd('grid', False) == 'smd config identity --grid GRID'
    assert grid_cmd('grid', True) == 'sigmond-setup --reconfigure'
    assert grid_cmd('gpsdo', False) is None


def test_a_confirmation_lapses_when_the_name_changes():
    doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed={**YES, 'reports_as': 'W1AW'}))
    assert doc['configure']['confirmed'] is None and doc['uploads']['blocked']


def test_a_wrong_setting_blocks_sending():
    doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed=YES,
                       misfits=lambda: ['psk-recorder has the wrong grid']))
    assert doc['configure']['state'] == FAIL and doc['uploads']['blocked']


def test_only_a_running_senders_identity_counts():
    """AC0G-B4, 2026-12-31: blank templates of programs it never runs."""
    def f(comp, role='call', live=True, old='W1AW'):
        return NS(component=comp, live=live, changes=[NS(key='k', role=role, old=old)],
                  notes=[], unreadable=False, instance=None)
    plan = NS(station=NS(call='N0CALL', reporters={'N0CALL/B'}), files=[f('hf-tec'), f('station-web'), f('wspr-recorder', live=False),
                     f('hf-timestd', role='radiod_status'), f('psk-recorder'),
                     f('mag-recorder', role='lat', old=38.918763)])
    got = ss.misfits(plan, ['station-web', 'wspr-recorder', 'hf-timestd', 'psk-recorder',
                            'mag-recorder'])
    assert len(got) == 2 and 'position' in got[0] and '38.9' not in got[0] and 'W1AW' in got[1]


def test_no_exact_position_leaves_the_module():
    text = json.dumps(ss.build(env()))
    assert '38.9' not in text and '92.1' not in text and 'EM38ww' in text


def test_an_established_station_is_not_new():
    doc = ss.build(env('upload', ''))
    assert not doc['new_station'] and doc['uploads']['command'] is None
    assert not ss.build(env('hold', 'no HF antenna'))['new_station']


# ---- step 2

@pytest.mark.parametrize('kw,mark,word', [
    ({}, OK, 'fast'),
    ({'usb': lambda: [{**RX[0], 'speed': '480'}]}, FAIL, 'slow'),
    ({'local_radiod': lambda: False}, ABSENT, 'another computer'),
    ({'usb': list, 'check_kw': {}}, OK, 'found'),
])
def test_receiver(kw, mark, word):
    ln = ss.receiver_line(env(**kw))
    assert ln.mark == mark and word in ln.text


def test_receiver_missing_stopped_or_losing_samples():
    e = env(usb=list)
    e.check.sdr_present = lambda: False
    assert ss.receiver_line(e).mark == FAIL
    e = env()
    e.check.service = lambda p: svc('failed', None)
    assert 'not running' in ss.receiver_line(e).text
    e = env()
    e.check.journal = lambda units, minutes: ['rx888: SAMPLE LOSS 12']
    assert ss.receiver_line(e).mark == FAIL


def test_a_silent_antenna_waits_and_blames_nothing():
    assert ss.antenna_line(env()).mark == OK
    ln = ss.antenna_line(env(rows={'psk': [spot(3600)], 'wspr': []}))
    assert ln.mark == WAIT and 'quiet band' in ln.text


@pytest.mark.parametrize('health,mark', [
    ({}, OK), ({'antenna_ok': False}, FAIL), ({'gps_fix': 'none'}, WAIT),
    ({'pll_locked': False}, WAIT), ({'outputs_enabled': False}, FAIL),
    ({'gps_fix': None, 'gps_locked': True}, OK)])
def test_gps_clock(health, mark):
    assert ss.gps_lines(env(gpsdo=lambda: gps(**health)))[0].mark == mark


def test_a_gps_clock_that_stopped_answering_fails():
    old = gps()
    old[0]['written_utc'] = iso(NOW - 600)
    assert ss.gps_lines(env(gpsdo=lambda: old))[0].mark == FAIL
    assert ss.gps_lines(env(gpsdo=list))[0].mark == ABSENT


def test_timing():
    assert ss.timing_line(env()).text.endswith('good to about 4.2 microseconds')
    assert ss.timing_line(env(authority=lambda: None)).mark == WAIT
    stale = {'utc_published': iso(NOW - 900), 't_level_active': 'T5'}
    assert ss.timing_line(env(authority=lambda: stale)).mark == FAIL


def test_an_impossible_field_fails(monkeypatch):
    monkeypatch.setattr(check, 'mag_line', lambda e: check.Line(OK, 'magnetometer', 'samples'))
    assert ss.magnetometer_line(env()).mark == OK
    assert ss.magnetometer_line(env(mag_samples=lambda: [{'x': 1, 'y': 2, 'z': 3}])).mark == FAIL


# ---- step 3

def test_spots_under_another_name_or_place_block_sending():
    for bad in (spot(who='W1AW'), spot(grid='FN31pr')):
        doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed=YES,
                           rows={'psk': [bad], 'wspr': []}))
        assert data(doc, 'FT8 and FT4')['mark'] == FAIL and doc['uploads']['blocked']


def test_a_running_recorder_with_an_empty_store_never_passes():
    doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed=YES, rows={'psk': [], 'wspr': []}))
    assert data(doc, 'FT8 and FT4')['mark'] == WAIT and data(doc, 'WSPR')['mark'] == WAIT
    assert doc['uploads']['blocked'] == [] and 'WSPR' in doc['uploads']['doubts']


def test_meteor_spots_do_not_count_as_ft8():
    ln = ss.spots_line(env(rows={'psk': [spot(mode='msk144')]}), 'x', 'psk-recorder', 'psk', True)
    assert ln.mark == WAIT


def test_grape_says_how_many_samples_are_missing(monkeypatch):
    monkeypatch.setattr(check, 'grape_line', lambda e: check.Line(OK, 'GRAPE', 'all 6'))
    e = env(grape_gaps=lambda: {'channels': 6, 'of': 6, 'missing': 1200, 'expected': 86400000})
    assert '1,200 of 86,400,000' in ss.grape_line(e).text
    assert 'not counted' in ss.grape_line(env()).text


def test_grape_gaps_reads_the_note_beside_the_newest_file(tmp_path, monkeypatch):
    monkeypatch.setattr(check, 'grape_channels', lambda c: ['A', 'B'])
    monkeypatch.setattr(check, 'grape_roots', lambda c: [tmp_path])
    for ch, have, gap in (('A', 100, 0), ('B', 90, 5)):
        d = tmp_path / ch / '20251014'
        d.mkdir(parents=True)
        (d / '1.json').write_text(json.dumps({'samples_expected': 1, 'samples_written': 0}))
        (d / '2.json').write_text(json.dumps({'samples_expected': 100, 'samples_written': have,
                                              'gap_samples': gap}))
    got = ss.grape_gaps(make_env(timestd_config=lambda: {'x': 1}))
    assert got == {'channels': 2, 'of': 2, 'missing': 15, 'expected': 200}


def test_tail_rows_reads_only_the_newest(tmp_path):
    db = tmp_path / 'sink.db'
    c = sqlite3.connect(db)
    c.execute('CREATE TABLE pending_uploads (id INTEGER PRIMARY KEY, target_db TEXT, '
              'target_table TEXT, payload_json TEXT, queued_at TEXT)')
    c.executemany('INSERT INTO pending_uploads (target_db, target_table, payload_json, queued_at) '
                  'VALUES (?,?,?,?)', [('psk', 'spots', json.dumps({'n': i}), iso(NOW + i))
                                       for i in range(9)] + [('wspr', 'spots', '{}', iso(NOW))])
    c.commit()
    assert [p['n'] for _t, p in ss.tail_rows(str(db), 'psk', 'spots', 3)] == [8, 7, 6]
    assert ss.tail_rows(str(tmp_path / 'none'), 'psk', 'spots') is None


def test_tail_rows_on_the_empty_file_an_install_makes(tmp_path):
    (tmp_path / 'sink.db').touch()
    assert ss.tail_rows(str(tmp_path / 'sink.db'), 'psk', 'spots') == []
    (tmp_path / 'bad.db').write_text('not a database at all' * 100)
    with pytest.raises(sqlite3.DatabaseError):
        ss.tail_rows(str(tmp_path / 'bad.db'), 'psk', 'spots')


def test_a_check_that_crashes_fails_and_keeps_the_rest():
    def boom():
        raise RuntimeError('38.918763')
    doc = ss.build(env(gpsdo=boom))
    ln = next(x for x in doc['sensors']['lines'] if x['label'] == 'GPS clock')
    assert ln['mark'] == FAIL and '38.9' not in ln['text'] and len(doc['sensors']['lines']) == 5


# ---- step 4

def test_only_an_arrival_after_the_switch_counts():
    def cursors(age):
        return lambda: {'readable': True, 'cursors': [
            {'source_id': 'sqlite:wspr.cycle', 'dest_id': 'd', 'table_name': 'wspr.cycle',
             'last_ack': iso(NOW - age)}]}
    for age, arrived in ((60, True), (3600, False)):
        e = env('upload', '')
        e.check.backlog = cursors(age)
        wspr = ss.build(e)['uploads']['destinations'][0]
        assert bool(wspr['arrived']) is arrived


# ---- the command

@pytest.fixture
def switch(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr('sigmond.commands.sink.cmd_sink', lambda a: calls.append(a) or 0)
    monkeypatch.setattr(ss, 'SETUP_FILE', tmp_path / 'setup.json')
    return calls


def confirm(e, yes=True):
    return setup.cmd_setup(NS(setup_command='confirm', yes=yes), e)


def test_confirm_starts_storing_and_never_sending(switch):
    assert confirm(env()) == 0
    assert [(a.sink_command, a.reason) for a in switch] == [('fill', ss.CONFIRMED_REASON)]
    assert ss.read_confirmed(ss.SETUP_FILE)['reports_as'] == 'N0CALL/B'


def test_confirm_leaves_a_switch_someone_set_and_one_already_storing(switch):
    assert confirm(env('discard', 'bench checkout')) == 0
    assert confirm(env('hold', check.FIRST_INSTALL_HOLD)) == 0
    assert confirm(env('upload', '')) == 0
    assert switch == []


def test_confirm_refuses_a_station_without_a_name(switch):
    e = env()
    e.identity = lambda: NS(call='', reporter_id='', grid='', location_source='', reporters=set())
    assert confirm(e) == 1 and switch == [] and not ss.SETUP_FILE.exists()


def test_confirm_records_nothing_when_the_switch_fails(switch, monkeypatch):
    monkeypatch.setattr('sigmond.commands.sink.cmd_sink', lambda a: 1)
    assert confirm(env()) == 1 and not ss.SETUP_FILE.exists()


def test_confirm_asks_first(switch, monkeypatch):
    monkeypatch.setattr('sys.stdin', NS(isatty=lambda: False))
    assert confirm(env(), yes=False) == 1 and switch == []


def test_the_printed_page_is_ascii_and_names_the_next_command():
    text = setup.render(ss.build(env()))
    assert text.isascii() and 'run: smd setup confirm' in text
    text = setup.render(ss.build(env('hold', ss.CONFIRMED_REASON, confirmed=YES)))
    assert 'run: smd sink upload' in text


@pytest.mark.parametrize('image', [True, False])
def test_only_an_image_station_says_to_type_sigmond_vm(image):
    doc = ss.build(env())
    doc['configure']['redo_on_host'] = image
    assert setup.render(doc).startswith(setup.HOST_NOTE) is image


# ---- the independent review, 2026-12-31

def test_a_real_plan_reports_a_wrong_reporter_an_instance_of_another_station_and_damage(tmp_path):
    """The roles and notes come from client_identity itself, so a renamed one fails here."""
    from sigmond import client_identity as ci
    roles = set(ci.ROLES)
    assert set(ss.IDENTITY_ROLES) <= roles
    st = ci.StationIdentity(call='N0CALL', reporter_id='N0CALL/B', grid='EM38ww',
                            reporters={'N0CALL/B'})
    bad = ci.FilePlan('wspr-recorder', tmp_path, '/x', 'instance', 'env', instance='N0CALL/B')
    ci._decide(bad, ci.KeySpec('WD_RECEIVER_CALL', 'reporter_id', False), 'WD_RECEIVER_CALL',
               'W3USR/004', st)
    other = ci.FilePlan('psk-recorder', tmp_path, '/x', 'instance', 'toml', instance='W3USR/004')
    broken = tmp_path / 'b.toml'
    broken.write_text('[station\nlat = 38.918763')
    torn = ci.FilePlan('hf-timestd', broken, '/x', 'station', 'toml')
    ci._plan_file(torn, ci.FileDecl('hf-timestd', '/x', ()), st)
    shut = ci.FilePlan('mag-recorder', tmp_path, '/x', 'station', 'toml', unreadable=True)
    got = ss.misfits(ci.Plan(st, [bad, other, torn, shut]),
                     ['wspr-recorder', 'psk-recorder', 'hf-timestd', 'mag-recorder'])
    text = ' '.join(got)
    assert len(got) == 4 and 'WD_RECEIVER_CALL = W3USR/004' in text and '38.9' not in text
    assert 'psk-recorder is set up for W3USR/004' in text and 'damaged' in text


@pytest.mark.parametrize('key,old,fine', [
    ('station.callsign', 'AC0G', True), ('station.callsign', 'W3USR', False),
    ('WD_RECEIVER_CALL', 'AC0G', False)])
def test_only_the_station_callsign_key_may_hold_the_bare_callsign(key, old, fine):
    """AC0G-B4's meteor-scatter, 2026-12-31: a new install writes it so."""
    from sigmond import client_identity as ci
    st = ci.StationIdentity(call='AC0G', reporter_id='AC0G/B4', reporters={'AC0G/B4'})
    f = ci.FilePlan('meteor-scatter', Path('/x'), '/x', 'instance', 'toml', instance='AC0G/B4')
    ci._decide(f, ci.KeySpec(key, 'reporter_id', False), key, old, st)
    assert f.changes and (ss.misfits(ci.Plan(st, [f]), ['meteor-scatter']) == []) is fine


def test_a_wspr_spot_goes_out_under_its_rx_call():
    t, p = spot(mode='F2')
    line = lambda e, db: ss.spots_line(e, 'x', f'{db}-recorder', db, True)     # noqa: E731
    wrong = env(rows={'wspr': [(t, {**p, 'rx_call': 'W3USR/004'})]})
    assert line(wrong, 'wspr').mark == FAIL
    # In an FT8 row rx_call is the station being called, host_call the bare callsign.
    t, p = spot()
    fine = env(rows={'psk': [(t, {**p, 'rx_call': 'W1AW', 'host_call': 'N0CALL'})]})
    assert line(fine, 'psk').mark == OK


def test_old_spots_under_another_name_block_a_new_station_only():
    kw = dict(oldest=lambda db, t: [spot(1500, who='W3USR/004')])
    doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed=YES, **kw))
    assert doc['uploads']['blocked']
    assert data(ss.build(env('upload', '', **kw)), 'FT8 and FT4')['mark'] == OK


def test_a_spot_without_a_name_makes_no_claim():
    ln = ss.spots_line(env(rows={'psk': [(NOW - 5, {'mode': 'ft8'})]}), 'x', 'psk-recorder',
                       'psk', True)
    assert ln.mark == WAIT and 'no station name' in ln.text


def test_grape_counts_holes_and_says_which_channels_it_could_not_count(tmp_path, monkeypatch):
    monkeypatch.setattr(check, 'grape_channels', lambda c: ['A', 'B', 'C'])
    monkeypatch.setattr(check, 'grape_roots', lambda c: [tmp_path])
    monkeypatch.setattr(check, 'grape_line', lambda e: check.Line(OK, 'GRAPE', 'all 3'))
    d = tmp_path / 'A' / '20251014'
    d.mkdir(parents=True)
    (d / '1.json').write_text(json.dumps({'samples_expected': 100, 'samples_written': 100,
                                          'hole_samples': 60}))
    got = ss.grape_gaps(make_env(timestd_config=lambda: {'x': 1}))
    assert got == {'channels': 1, 'of': 3, 'missing': 60, 'expected': 100}
    text = ss.grape_line(env(grape_gaps=lambda: got)).text
    assert '60 samples' in text and '2 not counted' in text


def test_an_emptied_file_is_not_something_heard(tmp_path):
    (tmp_path / 'a.json').write_text('')
    assert ss.newest_under(tmp_path, '*.json') is None
    (tmp_path / 'b.json').write_text('x')
    assert ss.newest_under(tmp_path, '*.json') is not None


def test_an_unknown_usb_speed_is_not_called_fast():
    ln = ss.receiver_line(env(usb=lambda: [{**RX[0], 'speed': 'unknown'}]))
    assert ln.mark == OK and 'fast' not in ln.text


@pytest.mark.parametrize('probe', ['profile', 'identity', 'misfits', 'psws'])
def test_unreadable_settings_block_and_keep_the_sensor_lines(probe):
    def boom():
        raise ValueError('38.918763N')
    doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed=YES, **{probe: boom}))
    assert doc['configure']['state'] == FAIL and doc['uploads']['blocked']
    assert len(doc['sensors']['lines']) == 5 and '38.9' not in json.dumps(doc)
    assert setup.render(doc)


def test_the_page_never_names_a_login():
    doc = ss.build(env('hold', ss.CONFIRMED_REASON, confirmed={**YES, 'by': 'someones-login'}))
    assert doc['configure']['confirmed'] and 'someones-login' not in json.dumps(doc)


@pytest.mark.parametrize('mode', ['discard', 'hold'])
def test_a_bench_reason_that_only_sounds_new_stays_deliberate(switch, mode):
    e = env(mode, 'new station bench: keep off until Rob says')
    assert not ss.build(e)['new_station'] and check.uploads_line(e.check).mark == FAIL
    assert confirm(e) == 0 and switch == []


def test_check_and_setup_agree_on_a_carried_over_hold():
    e = env('hold', check.FIRST_INSTALL_HOLD + ' (carried over from [uploads] mode = hold)')
    assert ss.build(e)['new_station'] and check.uploads_line(e.check).mark == WAIT


def test_a_confirmed_station_still_off_offers_the_confirm_again():
    doc = ss.build(env(confirmed=YES))
    assert doc['configure']['state'] == WAIT and doc['uploads']['blocked']
    assert 'run: smd setup confirm' in setup.render(doc)


def test_a_change_during_the_question_voids_the_answer(switch, monkeypatch):
    e, up = env(), [Uploads(mode='discard', reason=NEW)]
    e.check.coordination = lambda: Coordination(uploads=up[0])
    monkeypatch.setattr('sys.stdin', NS(isatty=lambda: True))
    for now in (Uploads(mode='upload', reason=''), Uploads(mode='discard', reason='bench')):
        up[0] = Uploads(mode='discard', reason=NEW)

        def answer(_prompt, now=now):
            up[0] = now
            return 'y'
        monkeypatch.setattr('builtins.input', answer)
        assert confirm(e, yes=False) == 1 and switch == [] and not ss.SETUP_FILE.exists()


def test_a_confirm_that_stopped_halfway_sets_the_switch_again(switch):
    assert confirm(env('hold', ss.CONFIRMED_REASON)) == 0
    assert [a.sink_command for a in switch] == ['fill']


def test_the_file_the_uploader_obeys_must_agree(switch):
    def site(state, reason=''):
        return lambda: NS(state=state, reason=reason)
    # Halfway: [uploads] says hold, site.toml still the wizard's off.
    e = env('hold', ss.CONFIRMED_REASON, site=site('off', NEW))
    assert ss.build(e)['switch']['state'] == 'off'
    assert confirm(e) == 0 and len(switch) == 1
    for other in (site('upload'), site('off', 'bench checkout'), site('error')):
        e = env('hold', ss.CONFIRMED_REASON, confirmed=YES, site=other)
        assert any('disagree' in b for b in ss.build(e)['uploads']['blocked'])
        assert confirm(e) == 1 and len(switch) == 1


def test_confirm_says_so_when_it_cannot_write_its_record(switch, monkeypatch, capsys):
    def full(*a, **k):
        raise OSError(28, 'No space left on device')
    monkeypatch.setattr(ss, 'record_confirmation', full)
    assert confirm(env()) == 1 and 'No space left' in ''.join(capsys.readouterr())


def test_tail_rows_reads_the_oldest_too(tmp_path):
    db = tmp_path / 'sink.db'
    c = sqlite3.connect(db)
    c.execute('CREATE TABLE pending_uploads (id INTEGER PRIMARY KEY, target_db TEXT, '
              'target_table TEXT, payload_json TEXT, queued_at TEXT)')
    c.executemany('INSERT INTO pending_uploads (target_db, target_table, payload_json, queued_at) '
                  'VALUES (?,?,?,?)', [('psk', 'spots', json.dumps({'n': i}), iso(NOW + i))
                                       for i in range(9)])
    c.commit()
    assert [p['n'] for _t, p in ss.tail_rows(str(db), 'psk', 'spots', 2, oldest=True)] == [0, 1]
