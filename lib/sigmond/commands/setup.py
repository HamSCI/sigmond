"""`smd setup status|confirm` -- a new station's four steps in a terminal."""
from __future__ import annotations

import json
import os
import sys
import types

from .. import setup_status as ss
from ..ui import err, info, ok, warn
from . import check

STEPS = (('sensors', '2. Sensors'), ('data', '3. Data in the local store'))

# An image station's own screen stands outside the VM, where no smd exists.
HOST_NOTE = "At the station's own screen, type sigmond-vm before each smd command."


def cmd_setup(args, env=None) -> int:
    if (getattr(args, 'setup_command', None) or 'status') == 'confirm':
        return _confirm(args, env)
    doc = ss.build(env or ss.default_env())
    if getattr(args, 'json', False):
        print(json.dumps(doc))
    else:
        print(render(doc))
    return 0


def _facts(doc: dict) -> list:
    return [f'  {f["name"]:<17}{f["value"] or "not set"}' for f in doc['configure']['facts']]


def render(doc: dict) -> str:
    one, up = doc['configure'], doc['uploads']
    out = ['1. Configure', *_facts(doc)]
    if one.get('redo_on_host'):
        out.insert(0, f'{HOST_NOTE}\n')
    out += [f'  FIX: {p}' for p in one['problems']]
    if one['confirmed']:
        out.append(f'  confirmed {one["confirmed"].get("at")} by {one["confirmed"].get("by")}')
    elif doc['new_station'] and not one['problems']:
        out.append(f'  If this is right, {check.RUN}{one["command"]}')
    for key, title in STEPS:
        out += ['', title]
        out += [check.render_line(check.Line(
            ln['mark'], ln['label'], ln['text'] + (check.FIX_SEP + ln['fix'] if ln['fix'] else '')))
            for ln in doc[key]['lines']]
    out += ['', '4. Uploads']
    state = doc['switch']['state']
    out.append({'upload': '  on: this station stores and sends',
                'fill': '  storing; sending nothing',
                'off': '  off: spots are not stored and nothing is sent'}[state])
    for d in up['destinations']:
        got = f'; last arrived {d["arrived"]}' if d['arrived'] else ''
        out.append(f'  {d["what"]} -> {d["where"]}{got}')
    if state != 'upload':
        if up['blocked']:
            out += ['  Not ready to send:'] + [f'   - {b}' for b in up['blocked']]
        else:
            if up['doubts']:
                out.append('  Look again at: ' + ', '.join(up['doubts']))
            out.append(f'  To start sending, {check.RUN}{up["command"]}')
    return check._ascii('\n'.join(out))


def _confirm(args, env=None) -> int:
    doc = ss.build(env or ss.default_env())
    one = doc['configure']
    print('\n'.join(_facts(doc)))
    # A changed name is what a new confirmation settles, so it blocks nothing.
    problems = [p for p in one['problems'] if not p.endswith('Confirm again.')]
    if problems:
        for p in problems:
            err(p)
        err('fix that first; nothing changed')
        return 1
    if not getattr(args, 'yes', False):
        if not sys.stdin.isatty():
            err('smd setup confirm needs --yes when not run at a terminal')
            return 1
        try:
            answer = input('Is this right? [y/N] ')
        except EOFError:
            answer = ''
        if answer.strip().lower() not in ('y', 'yes'):
            info('not confirmed; nothing changed')
            return 1
    # The switch first: a confirmation on record must mean the station stores.
    if doc['switch']['state'] == 'off':
        if not doc['new_station']:
            warn(f'someone set uploads off on purpose ({doc["switch"]["reason"] or "no reason"}); '
                 f'that stays')
        else:
            from .sink import cmd_sink
            rc = cmd_sink(types.SimpleNamespace(sink_command='fill', reason=ss.CONFIRMED_REASON))
            if rc:
                err('the station could not start storing (see above); not confirmed')
                return rc
    ss.record_confirmation(one['identity'], os.environ.get('SUDO_USER') or check._user(),
                           ss.SETUP_FILE)
    ok('confirmed.  See the next steps with: smd setup')
    return 0
