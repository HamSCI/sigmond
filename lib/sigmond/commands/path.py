"""`smd path [client]` -- each client's data, step by step, in a terminal."""
from __future__ import annotations

import json

from .. import data_path as dp
from ..ui import err
from . import check

WORDS = {dp.YES: 'yes', dp.NO: 'NO', dp.WAITING: 'wait', dp.UNKNOWN: 'not known',
         dp.UNUSED: 'not used', dp.BLOCKED: '-'}
FOOT = ('"arrived" means at the PSWS upload directory or the wsprdaemon.org gateway.  '
        'What the archives hold beyond that, nobody tells us.')


def cmd_path(args, env=None) -> int:
    verb = getattr(args, 'client', None)
    doc = dp.build(env or dp.default_env())
    if verb:
        doc['rows'] = [r for r in doc['rows'] if r['client'] == verb]
        if not doc['rows']:
            err(f'no data path for {verb} on this station.  See: smd path')
            return 1
    if getattr(args, 'json', False):
        print(json.dumps(doc))
    else:
        print(detail(doc['rows'][0]) if verb else render(doc))
    return 1 if any(r['stopped'] for r in doc['rows']) else 0


def tally() -> int:
    """`smd path --tally`, the hourly timer's half."""
    from ..hamsci_sink import writer as sink_writer
    dp.write_tally(sink_writer.sink_path())
    return 0


def _say(c: dict) -> str:
    return c['text'] + (f'  {check.FIX}{c["fix"]}' if c['fix'] else '')


def render(doc: dict) -> str:
    wide = max([len(r['label']) for r in doc['rows']], default=0) + 2
    out = [doc['sentence'], '',
           ' ' * wide + ''.join(s.ljust(11) for s in doc['steps']).rstrip()]
    for r in doc['rows']:
        out.append((r['label'].ljust(wide)
                    + ''.join(WORDS[r['cells'][s]['state']].ljust(11) for s in doc['steps'])).rstrip())
    notes = [f'  {r["label"]}, {s}: {_say(c)}' for r in doc['rows'] for s, c in r['cells'].items()
             if c['state'] in (dp.NO, dp.WAITING) or c.get('lost')]
    if notes:
        out += ['', *notes]
    if doc['machine']:
        m = doc['machine']
        lost = '; '.join(f'{x["count"]:,} {x["what"]}' for x in m['lost']) or 'nothing lost'
        out += ['', f'This computer in the last hour ({m["minutes"]} minutes on record): {lost}.']
    for g in doc['given_up'] or []:
        out.append(f'{g["label"]}: the uploader gave up on {check.plural(g["uploads"], "upload")}, '
                   f'the last on {str(g["newest"])[:10]}.')
    out += ['', FOOT, 'For one client, with its evidence: smd path CLIENT']
    return check._ascii('\n'.join(out))


def detail(r: dict) -> str:
    out = [f'{r["label"]} ({r["client"]})']
    out += [f'  {s.ljust(10)}{WORDS[c["state"]].ljust(11)}{_say(c)}' for s, c in r['cells'].items()]
    if r['usual']:
        out.append(f'  {r["usual"]["text"]}')
    return check._ascii('\n'.join([*out, '', FOOT]))
