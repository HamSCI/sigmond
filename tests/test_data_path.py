"""`smd path`: each step broken in turn is the step the table names."""
import json
import sqlite3
from types import SimpleNamespace as NS

import pytest

from tests.check_fakes import NOW, make_env, svc
from sigmond import data_path as dp
from sigmond import integrity_sources as src
from sigmond.commands import check, path as cmd
from sigmond.commands.check import ABSENT, FAIL, OK, WAIT, Line
from sigmond.coordination import Coordination, Uploads

WAV = 'INFO:x:Wrote 20261231T020000Z_7038600_usb_120.wav (1440000 samples, 120s, {}% complete)'
PIPES = {'wspr-wsprdaemon': 'wspr-recorder', 'grape-psws': 'hamsci-physics',
         'mag-psws': 'mag-recorder', 'chirp-sigmondb-arrival': 'chirp-recorder',
         'hfdl-sigmondb-arrival': 'hfdl-recorder'}
LINES = {'psk_line': 'PSK', 'wspr_line': 'WSPR', 'meteor_line': 'meteor scatter',
         'grape_line': 'GRAPE', 'mag_line': 'magnetometer'}
SENDERS = {'psk-recorder': 'wspr-wsprdaemon', 'meteor-scatter': 'wspr-wsprdaemon',
           'wspr-recorder': 'wspr-wsprdaemon', 'hf-timestd': 'grape-psws',
           'mag-recorder': 'mag-psws', 'chirp-recorder': 'chirp-sigmondb-arrival',
           'hfdl-recorder': 'hfdl-sigmondb-arrival'}


def quality(lost=0, age=10, **rec):
    r = {'description': 'SHARED_5000', 'stream_state': 'recording', 'uptime_seconds': 3600.0,
         'gaps_filled_total': lost, 'samples_delivered_total': 1000000, **rec}
    return {'captured_at': NOW - age, 'recorders': [r, {**r, 'description': 'X', 'gaps_filled_total': 0}]}


@pytest.fixture
def lines(monkeypatch):
    got = {}
    for fn, label in LINES.items():
        got[fn] = Line(OK, label, 'fine')
        monkeypatch.setattr(check, fn, lambda env, *a, fn=fn: got[fn])
    return got


def station(switch='upload', check_kw=None, sends=None, pipes=None, age=60, **kw):
    """A healthy station that heard, stored and sent everything a minute ago."""
    base_sends = {p: {'acked': NOW - age, 'day': 9, 'error': None, 'failing': None, 'confirmed': NOW - 3600,
                      'checked': NOW - 3000, 'unchecked': 2} for p in PIPES}
    for p, change in (sends or {}).items():
        base_sends[p].update(change)
    plist = [{'name': p, 'client': c, 'refused_reason': '', 'dead_letter_datasets': 0,
              'arrival': {'kind': 'listing' if 'psws' in p else 'receipt', 'unconfirmed': [],
                          'unconfirmed_count': 0}} for p, c in PIPES.items()]
    for p in plist:
        p.update((pipes or {}).get(p['name'], {}))
    ce = make_env(**{**dict(
        journal=lambda units, mins: [WAV.format('100.0')] * 3 if units == check.WSPR_UNITS
        else ['stats MSK144 rx=A: spots=1 decodes=40/40'],
        coordination=lambda: Coordination(uploads=Uploads(mode='upload')),
        coordination_age_s=lambda: 9e6,
        backlog=lambda: {'readable': True, 'pipelines': plist, 'cursors': []}), **(check_kw or {})})
    base = dict(check=ce, switch=switch if callable(switch) else lambda c: switch,
                sends=lambda: base_sends, newest=lambda db, t, p: NOW - 90,
                quality=lambda c: quality() if c == 'hf-timestd' else None,
                vtec=lambda: NOW - 60, machine=lambda: None, tally=list,
                chirp=lambda: {'at': NOW - 60, 'arrivals': 7},
                hfdl=lambda: {'at': NOW - 60, 'messages': 5}, finished=lambda c: NOW - 13 * 3600)
    return dp.PathEnv(**{**base, **kw})


def row(env, client):
    return next(r for r in dp.build(env)['rows'] if r['client'] == client)


def states(r):
    return [r['cells'][s]['state'] for s in dp.STEPS]


# ---- a healthy station

def test_a_healthy_station_has_no_failed_step(lines):
    doc = dp.build(station())
    assert [r['client'] for r in doc['rows']] == [c for c, _l, _f in dp.ROWS]
    assert not any(r['stopped'] for r in doc['rows'])
    assert doc['sentence'] == 'No step has failed.'


def test_what_nobody_counts_never_reads_yes(lines):
    doc = dp.build(station())
    got = {r['client']: r['cells']['received']['state'] for r in doc['rows']}
    assert got == {'psk-recorder': 'unknown', 'wspr-recorder': 'yes', 'meteor-scatter': 'unknown',
                   'hf-timestd': 'yes', 'chirp-recorder': 'unknown', 'hfdl-recorder': 'unknown',
                   'mag-recorder': 'unknown', 'hamsci-physics': 'unknown'}


def test_a_client_that_starts_counting_needs_no_change_here(lines):
    got = row(station(quality=lambda c: quality(lost=5)), 'psk-recorder')['cells']['received']
    assert got['state'] == 'yes' and got['lost'] == 5 and '5 of 2,000,000' in got['text']


# ---- each step broken in turn names that step

def _line(fn, mark=FAIL):
    def go(lines, kw):
        lines[fn] = Line(mark, 'x', 'broken  Fix: smd start x')
    return go


def _kw(**new):
    return lambda lines, kw: kw.update(new)


BREAKS = [
    ('wspr-recorder', 'received', _kw(check_kw={'journal': lambda u, m: []})),
    ('hf-timestd', 'received', _kw(quality=lambda c: quality(stream_state='starting'))),
    ('mag-recorder', 'received', _line('mag_line')),
    ('psk-recorder', 'decoded', _line('psk_line')),
    ('wspr-recorder', 'decoded', _line('wspr_line')),
    ('meteor-scatter', 'decoded', _line('meteor_line')),
    ('chirp-recorder', 'decoded', _kw(chirp=lambda: {'at': NOW - 4000, 'arrivals': 0})),
    ('chirp-recorder', 'decoded', _kw(chirp=lambda: None)),
    ('hamsci-physics', 'decoded', _kw(vtec=lambda: NOW - 4000)),
    ('hf-timestd', 'stored', _line('grape_line')),
    *[(c, 'stored', _kw(newest=lambda db, t, p: NOW - 4000))
      for c in ('psk-recorder', 'wspr-recorder', 'meteor-scatter')],
    *[(c, 'sent', _kw(sends={p: {'acked': NOW - 3 * 86400, 'error': 'no route'}}))
      for c, p in SENDERS.items()],
    *[(c, 'arrived', _kw(pipes={p: {'arrival': {'kind': 'listing', 'unconfirmed': ['OBS1'],
                                                'unconfirmed_count': 1}}}))
      for c, p in SENDERS.items()],
]


@pytest.mark.parametrize('client,step,brk', BREAKS, ids=lambda x: x if isinstance(x, str) else '')
def test_the_table_names_the_broken_step_and_no_earlier_one(lines, client, step, brk):
    kw = {}
    brk(lines, kw)
    r = row(station(**kw), client)
    assert r['stopped'] == step
    after = dp.STEPS[dp.STEPS.index(step) + 1:]
    assert {r['cells'][s]['state'] for s in after} <= {'blocked', 'unused'}
    assert dp.NO not in [r['cells'][s]['state'] for s in dp.STEPS[:dp.STEPS.index(step)]]


def test_a_dead_radio_stops_every_radio_client_at_the_first_step(lines):
    env = station(check_kw={'service': lambda p: svc('failed' if p == check.RADIOD_UNITS else 'active')})
    doc = dp.build(env)
    assert {r['client'] for r in doc['rows'] if r['stopped'] == 'received'} == {
        'psk-recorder', 'wspr-recorder', 'meteor-scatter', 'hf-timestd', 'chirp-recorder',
        'hfdl-recorder'}


def test_a_stopped_program_stops_at_decoded_with_its_fix(lines):
    env = station(check_kw={'service': lambda p: svc('inactive' if 'chirp' in p else 'active')})
    r = row(env, 'chirp-recorder')
    assert r['stopped'] == 'decoded' and r['cells']['decoded']['fix'] == 'smd start chirp-recorder'


# ---- what is no fault

@pytest.mark.parametrize('state', ['fill', 'off'])
def test_uploads_off_show_no_failure(lines, state):
    for r in dp.build(station(switch=state))['rows']:
        assert not r['stopped'], r
        if r['client'] != 'hamsci-physics':
            assert states(r)[3:] == ['unused', 'unused']
        if state == 'off' and r['client'] in ('psk-recorder', 'wspr-recorder', 'meteor-scatter'):
            assert states(r)[2] == 'unused'


def test_an_unreadable_switch_is_unknown(lines):
    assert states(row(station(switch=lambda c: None), 'wspr-recorder'))[3:] == ['unknown'] * 2


def test_wspr_switched_off_strands_the_spots_that_ride_with_it(lines):
    env = station(switch=lambda c: 'fill' if c == 'wspr-recorder' else 'upload')
    assert row(env, 'psk-recorder')['stopped'] == 'sent'
    assert not row(env, 'wspr-recorder')['stopped']


def test_a_quiet_meteor_night_waits(lines):
    env = station(newest=lambda *k: None, check_kw={'journal': lambda u, m: [
        'stats MSK144 rx=A: spots=0 decodes=40/40']})
    r = row(env, 'meteor-scatter')
    assert not r['stopped'] and r['cells']['stored']['state'] == 'wait'


def test_a_quiet_hfdl_hour_waits(lines):
    r = row(station(hfdl=lambda: {'at': NOW - 9000, 'messages': 0}, newest=lambda *k: NOW - 9000,
                    sends={'hfdl-sigmondb-arrival': {'acked': NOW - 8000}}), 'hfdl-recorder')
    assert not r['stopped'] and states(r)[1:4] == ['wait', 'wait', 'wait']


def test_uploads_just_switched_on_wait(lines):
    env = station(age=9e5, check_kw={'coordination_age_s': lambda: 300.0})
    assert row(env, 'wspr-recorder')['cells']['sent']['state'] == 'wait'


def test_an_ack_older_than_the_switch_proves_nothing(lines):
    env = station(age=600, check_kw={'coordination_age_s': lambda: 300.0})
    assert row(env, 'wspr-recorder')['cells']['sent']['state'] == 'wait'


def test_an_unreadable_upload_record_is_unknown_not_a_pass(lines):
    env = dp.dataclasses.replace(station(), sends=lambda: None)
    assert states(row(env, 'wspr-recorder'))[3:] == ['unknown'] * 2


def test_a_check_that_stopped_or_never_was_is_unknown(lines):
    p = 'grape-psws'
    old = station(sends={p: {'checked': NOW - 5 * 86400}})
    never = station(sends={p: {'checked': None, 'confirmed': None, 'unchecked': 0}})
    first = station(sends={p: {'checked': None, 'confirmed': None, 'unchecked': 1}})
    none = station(sends={p: {'checked': None, 'confirmed': None, 'unchecked': 1}},
                   pipes={p: {'arrival': {'kind': 'none'}}})
    assert [row(e, 'hf-timestd')['cells']['arrived']['state'] for e in (old, never, first, none)] == [
        'unknown', 'unknown', 'wait', 'unknown']


def test_a_refused_upload_says_why(lines):
    r = row(station(pipes={'grape-psws': {'refused_reason': 'no instrument id'}}), 'hf-timestd')
    assert r['stopped'] == 'sent' and 'no instrument id' in r['cells']['sent']['text']


def test_no_upload_set_up_is_a_failure(lines):
    env = station(check_kw={'backlog': lambda: {'readable': True, 'pipelines': []}})
    assert row(env, 'mag-recorder')['stopped'] == row(env, 'psk-recorder')['stopped'] == 'sent'


def test_a_stale_quality_file_is_unknown(lines):
    env = station(quality=lambda c: quality(age=900))
    assert row(env, 'hf-timestd')['cells']['received']['state'] == 'unknown'


def test_incomplete_recordings_are_counted_not_judged(lines):
    env = station(check_kw={'journal': lambda u, m: [WAV.format('100.0'), WAV.format('97.2')]})
    got = row(env, 'wspr-recorder')['cells']['received']
    assert got['state'] == 'yes' and got['lost'] == 1 and '97.2 %' in got['text']


def test_a_crash_or_a_refusal_reads_unknown(lines):
    def boom(*k):
        raise RuntimeError('38.9187')
    r = row(station(newest=boom), 'psk-recorder')
    assert states(r) == ['unknown'] * 5 and '38.9187' not in json.dumps(r)


def test_absent_clients_and_sensors_have_no_row(lines):
    lines['mag_line'] = Line(OK, 'magnetometer', 'no magnetometer; dormant')
    env = station(check_kw={'installed': lambda n: n != 'hfdl-recorder',
                            'service': lambda p: svc(enabled=p != dp.VTEC_UNIT)})
    got = {r['client'] for r in dp.build(env)['rows']}
    assert not got & {'mag-recorder', 'hfdl-recorder', 'hamsci-physics'}


# ---- a client that cannot have produced anything yet, or was switched off

RADIO = ('psk-recorder', 'wspr-recorder', 'meteor-scatter', 'hf-timestd', 'chirp-recorder',
         'hfdl-recorder')


def empty(**check_kw):
    """Nothing recorded and nothing stored."""
    return station(newest=lambda *k: None, chirp=lambda: None, hfdl=lambda: None, vtec=lambda: None,
                   quality=lambda c: quality(stream_state='starting') if c == 'hf-timestd' else None,
                   check_kw={'journal': lambda u, m: [], **check_kw})


def test_a_station_just_started_waits_and_an_hour_later_it_fails(lines):
    young = dp.build(empty(service=lambda p: svc(age_s=60 if p != check.RADIOD_UNITS else 9e5)))
    assert [r['client'] for r in young['rows'] if r['stopped']] == []
    old = {r['client']: r['stopped'] for r in dp.build(empty())['rows']}
    assert old['wspr-recorder'] == old['hf-timestd'] == 'received'
    assert old['psk-recorder'] == 'stored' and old['chirp-recorder'] == 'decoded'


def test_no_sdr_plugged_in_is_no_fault(lines):
    for fn in ('psk_line', 'wspr_line', 'meteor_line', 'grape_line'):
        lines[fn] = Line(WAIT, 'x', check.RADIOD_DORMANT)
    env = empty(service=lambda p: svc('inactive' if '@' in p or 'timestd' in p else 'active'),
                sdr_present=lambda: False)
    got = {r['client']: r for r in dp.build(env)['rows']}
    for c in RADIO:
        assert not got[c]['stopped'], got[c]
        assert got[c]['cells']['received']['state'] == 'wait'


def test_bring_up_that_has_not_started_a_client_is_no_fault(lines, monkeypatch):
    monkeypatch.setattr(check, 'bringup_hold', lambda env, radio=True: 'bring-up has not started it yet')
    lines['wspr_line'] = Line(WAIT, 'WSPR', 'bring-up has not started it yet')
    r = row(empty(service=lambda p: svc('inactive' if 'wspr' in p else 'active', None)), 'wspr-recorder')
    assert not r['stopped'] and states(r)[:3] == ['wait'] * 3


def test_disabled_reads_unused_and_stopped_reads_no(lines):
    lines['psk_line'] = Line(FAIL, 'PSK', 'psk-recorder is inactive.  Fix: smd start psk-recorder')
    kw = dict(check_kw={'service': lambda p: svc('inactive' if 'psk' in p else 'active')})
    off = row(station(enabled=lambda c: c != 'psk-recorder', **kw), 'psk-recorder')
    assert states(off) == ['unused'] * 5 and not off['stopped']
    for said in (True, None):
        assert row(station(enabled=lambda c: said, **kw), 'psk-recorder')['stopped'] == 'decoded'
    # A client that runs all the same is judged as any other.
    assert row(station(enabled=lambda c: False), 'wspr-recorder')['cells']['stored']['state'] == 'yes'


def test_one_failing_part_does_not_hide_behind_another(lines):
    more = {'name': 'chirp-sigmondb-capture', 'client': 'chirp-recorder', 'refused_reason': ''}

    def env(failing, age=9e6):
        e = station(check_kw={'coordination_age_s': lambda: age})
        both = e.check.backlog()['pipelines'] + [more]
        sends = {**e.sends(), more['name']: {**e.sends()['chirp-sigmondb-arrival'],
                                             'acked': NOW - 9e4, 'error': 'refused', 'failing': failing}}
        return dp.dataclasses.replace(e, sends=lambda: sends, check=dp.dataclasses.replace(
            e.check, backlog=lambda: {'readable': True, 'pipelines': both}))
    r = row(env(NOW - 9000), 'chirp-recorder')
    assert r['stopped'] == 'sent' and 'chirp-sigmondb-capture has failed since' in r['cells']['sent']['text']
    assert row(env(NOW - 60), 'chirp-recorder')['cells']['sent']['state'] == 'yes'      # it tries again
    assert row(env(NOW - 9000, age=600.0), 'chirp-recorder')['cells']['sent']['state'] == 'yes'
    assert row(env(None), 'chirp-recorder')['cells']['sent']['state'] == 'yes'          # merely quiet


def test_a_rider_with_nothing_stored_claims_no_send(lines):
    env = station(newest=lambda db, t, p: None if p == 'meteor-scatter' else NOW - 90,
                  check_kw={'journal': lambda u, m: ['stats MSK144 rx=A: spots=0 decodes=40/40']})
    assert states(row(env, 'meteor-scatter'))[2:] == ['wait'] * 3


def test_a_daily_upload_gets_the_night_to_go(lines):
    late = {'mag-psws': {'acked': NOW - 5 * 86400}}
    for finished, want in ((None, 'wait'), (NOW - 3600, 'wait'), (NOW - 13 * 3600, 'no')):
        r = row(station(sends=late, finished=lambda c: finished), 'mag-recorder')
        assert r['cells']['sent']['state'] == want, finished


# ---- the readers

def test_finished_day(tmp_path, monkeypatch):
    monkeypatch.setattr(check, 'MAG_DIR', tmp_path / 'm')
    cfg = {'recorder': {'production_data_root': str(tmp_path / 't')}}
    monkeypatch.setattr(check, 'grape_channels', lambda c: ['WWV_5000'])
    ce = make_env(timestd_config=lambda: cfg)
    midnight = NOW - NOW % 86400
    assert dp.finished_day(ce, 'mag-recorder') is dp.finished_day(ce, 'hf-timestd') is None
    (tmp_path / 'm').mkdir()
    (tmp_path / 'm' / 'samples-2025-10-14.jsonl').write_text('')          # today's is not finished
    assert dp.finished_day(ce, 'mag-recorder') is None
    (tmp_path / 'm' / 'samples-2025-10-12.jsonl').write_text('')
    assert dp.finished_day(ce, 'mag-recorder') == midnight - 86400
    day = tmp_path / 't' / 'raw_buffer' / 'WWV_5000' / '20251013'
    day.mkdir(parents=True)
    assert dp.finished_day(ce, 'hf-timestd') is None
    (day / 'x.bin.zst').write_text('')
    assert dp.finished_day(ce, 'hf-timestd') == midnight


def test_enabled_reads_the_topology(tmp_path, monkeypatch):
    from sigmond import topology
    f = tmp_path / 'topology.toml'
    monkeypatch.setattr(topology, 'TOPOLOGY_PATH', f)
    monkeypatch.setattr(topology.load_topology, '__defaults__', (f, None))
    assert dp._enabled('psk-recorder') is None
    f.write_text('[component.psk-recorder]\nenabled = false\n[component.hfdl-recorder]\nenabled = true\n')
    assert (dp._enabled('psk-recorder'), dp._enabled('hfdl-recorder'), dp._enabled('nobody')) == (
        False, True, None)
    f.write_text('broken [')
    assert dp._enabled('psk-recorder') is None


def test_read_sends(tmp_path):
    db = tmp_path / 'w.db'
    c = sqlite3.connect(db)
    c.executescript('''CREATE TABLE last_send(client, pipeline, outcome, ts, records);
      CREATE TABLE attempts(ts, pipeline, outcome, error);
      CREATE TABLE deliveries(pipeline, sent_at, checked_at, check_verdict);''')
    c.executemany('INSERT INTO last_send VALUES("c",?,"acked",?,1)',
                  [('old', dp.iso(NOW - 9 * 86400)), ('a', dp.iso(NOW - 500))])
    c.executemany('INSERT INTO attempts VALUES(?,?,?,?)', [
        (dp.iso(NOW - 2 * 86400), 'a', 'acked', ''), (dp.iso(NOW - 500), 'a', 'acked', ''),
        (dp.iso(NOW - 900), 'a', 'transient', 'earlier'),
        (dp.iso(NOW - 900), 'b', 'acked', ''), (dp.iso(NOW - 1000), 'b', 'transient', 'an old one'),
        (dp.iso(NOW - 100), 'b', 'transient', 'no route\nx'), (dp.iso(NOW - 50), 'b', 'partial_ack', '')])
    c.executemany('INSERT INTO deliveries VALUES("a",?,?,?)', [
        (dp.iso(NOW - 5000), dp.iso(NOW - 4000), 'arrived'),
        (dp.iso(NOW - 4500), dp.iso(NOW - 4000), 'missing'), (dp.iso(NOW - 500), '', '')])
    c.commit()
    got = dp.read_sends(db, NOW)
    assert got['a'] == {'acked': NOW - 500, 'day': 1, 'error': None, 'failing': None, 'confirmed': NOW - 5000,
                        'checked': NOW - 4000, 'unchecked': 1}
    assert got['b']['error'] == 'no route' and got['b']['failing'] == NOW - 100
    assert got['old']['acked'] == NOW - 9 * 86400
    c.execute('DROP TABLE deliveries')
    c.commit()
    assert dp.read_sends(db, NOW)['a']['checked'] is None
    assert dp.read_sends(tmp_path / 'absent.db', NOW) is None


def test_chirp_and_hfdl_files(tmp_path):
    rd = check.Reader(euid=lambda: 0)
    rows = tmp_path / 'c' / 'AC0G-B4' / 'rows'
    rows.mkdir(parents=True)
    (tmp_path / 'c' / 'stray.txt').write_text('x')
    (rows / '2025-10-14.jsonl').write_text('half a line"}\n' + ''.join(
        json.dumps({'table': t, 'time': dp.iso(NOW - a)}) + '\n'
        for t, a in (('arrival', 5000), ('arrival', 50), ('capture', 20))))
    assert dp.chirp_rows(rd, NOW, tmp_path / 'c') == {'at': NOW - 20, 'arrivals': 1}
    h = tmp_path / 'h' / 'rx'
    h.mkdir(parents=True)
    (tmp_path / 'h' / 'systable.conf').write_text('x')
    (h / 'HFDL5.json').write_text(json.dumps({'hfdl': {'t': {'sec': NOW - 30}}}) + '\n')
    (h / 'HFDL5.json.20251013.gz').write_bytes(b'x')
    assert dp.hfdl_rows(rd, NOW, tmp_path / 'h') == {'at': NOW - 30, 'messages': 1}
    assert dp.chirp_rows(rd, NOW, tmp_path / 'none') is None


def test_machine_loss_sums_the_last_hour_across_midnight(tmp_path):
    mid = NOW - NOW % 86400 + 600
    def m(t, n):
        return json.dumps({'kind': 'machine', 'utc': dp.iso(t), 'stages': {'usb': {'failed_samples': n}}})
    (tmp_path / '20251013.jsonl').write_text('\n'.join([m(mid - 5000, 99), m(mid - 1200, 3)]) + '\n')
    (tmp_path / '20251014.jsonl').write_text(m(mid - 60, 4) + '\n')
    got = dp.machine_loss(check.Reader(euid=lambda: 0), mid, tmp_path)
    assert got == {'minutes': 2, 'lost': [{'what': 'samples lost on USB', 'count': 7}]}
    assert dp.machine_loss(check.Reader(euid=lambda: 0), mid, tmp_path / 'no') is None


# ---- the tally

H = 3600.0


def sink(path):
    c = sqlite3.connect(path)
    c.execute('CREATE TABLE pending_uploads(id INTEGER PRIMARY KEY AUTOINCREMENT, target_db, '
              'target_table, producer, queued_at)')
    return c


def put(c, n, key):
    c.executemany('INSERT INTO pending_uploads(target_db, target_table, producer) VALUES(?,?,?)', [key] * n)
    c.commit()


def test_the_tally_counts_only_what_is_new(tmp_path):
    c, out = sink(tmp_path / 's.db'), tmp_path / 't.jsonl'
    psk, wspr = dp.TALLY_KEYS['psk-recorder'], dp.TALLY_KEYS['wspr-recorder']
    top = NOW - NOW % H + 30
    put(c, 5, psk)
    assert dp.write_tally(str(tmp_path / 's.db'), top, out)['n'] == {}
    put(c, 3, psk); put(c, 2, wspr)
    c.execute('DELETE FROM pending_uploads WHERE id <= 2'); c.commit()     # the daily trim
    got = dp.write_tally(str(tmp_path / 's.db'), top + H, out)
    assert got['n']['psk-recorder'] == 3 and got['n']['wspr-recorder'] == 2
    assert dp.usual(dp.read_tally(out), 'psk-recorder', top + H + 60)['count'] == 3
    # A store made anew counts from there, never backwards.
    (tmp_path / 's.db').unlink()
    put(sink(tmp_path / 's.db'), 1, psk)
    assert dp.write_tally(str(tmp_path / 's.db'), top + 2 * H, out)['n'] == {}
    assert dp.write_tally(None, NOW, out) is None


def test_a_new_stations_empty_store(tmp_path):
    """The install makes the file; the first row stored makes the table."""
    db, out = tmp_path / 's.db', tmp_path / 't.jsonl'
    db.touch()
    key = dp.TALLY_KEYS['psk-recorder']
    assert dp.newest_row(str(db), *key) is None
    assert dp.write_tally(str(db), NOW, out)['max_id'] == 0
    put(sink(db), 4, key)
    assert dp.write_tally(str(db), NOW + H, out)['n']['psk-recorder'] == 4


def hours(**by_offset):
    base = NOW - NOW % H + 30
    return [{'from': base + (o - 1) * H, 'to': base + o * H, 'max_id': 1, 'n': {'psk-recorder': n}}
            for o, n in by_offset['h']]


def test_usual_compares_the_same_hour_and_skips_odd_spans():
    now = NOW - NOW % H + 120
    rows = hours(h=[(-48, 90), (-24, 210), (-23, 7), (0, 142)])
    got = dp.usual(rows, 'psk-recorder', now)
    assert (got['count'], got['low'], got['high'], got['days']) == (142, 90, 210, 2)
    assert '142 stored in the hour to 12:00Z; 90 to 210 at that hour on 2 earlier days' == got['text']
    rows[0]['from'] -= H                     # it covers two hours
    assert dp.usual(rows, 'psk-recorder', now)['days'] == 1
    assert 'no earlier day' in dp.usual(hours(h=[(0, 5)]), 'psk-recorder', now)['text']
    assert dp.usual(hours(h=[(-5, 5)]), 'psk-recorder', now) is None
    assert dp.usual([], 'psk-recorder', now) is None


# ---- the terminal

def test_the_table_and_the_exit_code(lines, capsys):
    assert cmd.cmd_path(NS(client=None, json=False), station()) == 0
    lines['psk_line'] = Line(FAIL, 'PSK', 'no spot  Fix: smd start psk-recorder')
    assert cmd.cmd_path(NS(client=None, json=False), station()) == 1
    out = capsys.readouterr().out
    assert 'Data stopped: FT8 and FT4 at Decoded.' in out and 'FT8 and FT4, decoded: no spot  Fix: smd start' in out
    assert out.isascii()


def test_one_client_and_json(lines, capsys):
    assert cmd.cmd_path(NS(client='wspr-recorder', json=False), station()) == 0
    assert 'all 100.0 % complete' in capsys.readouterr().out
    assert cmd.cmd_path(NS(client='nobody', json=False), station()) == 1
    capsys.readouterr()
    cmd.cmd_path(NS(client=None, json=True), station())
    assert json.loads(capsys.readouterr().out)['schema'] == 1


# ---- the loss record reads hf-timestd's own count

def qdoc(n, at, up=5000.0):
    return {'captured_at': at, 'recorders': [
        {'description': 'A', 'gaps_filled_total': n, 'uptime_seconds': up}]}


def test_quality_fill():
    first, st = src.quality_fill(qdoc(10, NOW), None, NOW + 1)
    assert first is None
    assert src.quality_fill(qdoc(10, NOW + 60, 5060), st, NOW + 61)[0] == 0
    assert src.quality_fill(qdoc(25, NOW + 60, 5060), st, NOW + 61)[0] == 15
    assert src.quality_fill(qdoc(12, NOW + 60, 30.0), st, NOW + 61)[0] == 12      # it restarted
    assert src.quality_fill(qdoc(10, NOW), st, NOW + 61) == (0, st)               # same file again
    assert src.quality_fill(qdoc(25, NOW + 60), st, NOW + 9000) == (None, None)   # stale
    assert src.quality_fill(qdoc(25, NOW + 5000), st, NOW + 5001)[0] is None      # a gap in ours
    assert src.quality_fill(None, st, NOW) == (None, None)


def test_spots_in_the_log_rotated_a_moment_ago_still_count(tmp_path):
    def spot(age):
        t = check.datetime.fromtimestamp(NOW - age, check.timezone.utc)
        return t.strftime('%y%m%d %H%M%S') + ' 14074000 0 -11 0.2 1592 ~ CQ K1ABC FN42 FT8\n'
    (tmp_path / 'r-ft8.log').write_text('')
    (tmp_path / 'r-ft8.log.1').write_text(spot(9000) + spot(60) + spot(30))
    (tmp_path / 'r-ft8.log.2').write_text(spot(60))
    assert check.count_psk_spots(check.Reader(euid=lambda: 0), tmp_path, NOW) == {'ft8': 2, 'ft4': 0}
