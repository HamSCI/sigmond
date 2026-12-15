"""`smd config reconcile [--apply]`: bring client configs in step with the
station identity.  See sigmond.client_identity for what it reads and writes.

A dry run (the default) prints, per file, the keys that differ and a diff,
and changes nothing; it exits 1 when something would change.  `--apply`
backs each file up under /var/lib/sigmond/reconcile-backup/<UTC>/, rewrites
the declared keys in place and try-restarts the units whose files changed.

`reconcile_after_change` is the trigger the identity setters call
(`smd config location`, `smd config identity`, `smd admin radiod
follow-host`).  The wizard and sigmond-location-check run the verb itself.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .. import client_identity as ci
from ..ui import err, info, ok, warn

#: Re-rooted by tests.
ROOT = Path('/')


def _run(argv) -> int:
    return subprocess.run(argv, check=False).returncode


RUN = _run


def _plan(components=None, retired=()):
    return ci.plan(root=ROOT, components=components or None,
                   retired_radiods=retired or ())


def needs_root(apply: bool) -> bool:
    """True when this run cannot work as the login user: it writes, or a
    declared file stands that this user cannot read."""
    if apply:
        return os.geteuid() != 0
    if os.geteuid() == 0:
        return False
    return any(f.unreadable for f in _plan().files)


def cmd_config_reconcile(args) -> int:
    comps = getattr(args, 'component', None)
    pl = _plan(comps, getattr(args, 'retired_radiod', None))
    if not getattr(args, 'apply', False):
        print(ci.render_plan(pl, root=ROOT), end='')
        _say_unreadable(pl)
        return 1 if pl.changed_files() else 0
    res = ci.apply(pl, root=ROOT, run=RUN,
                   restart=not getattr(args, 'no_restart', False))
    print(ci.render_plan(pl, root=ROOT, applied=res), end='')
    _say_unreadable(pl)
    _say_not_restarted(pl, res, getattr(args, 'no_restart', False))
    if res.restart_rc:
        err('some units did not restart; check: smd status')
    return 1 if (res.errors or res.restart_rc) else 0


def _say_unreadable(pl) -> None:
    bad = [f.shown for f in pl.files if f.unreadable]
    if bad:
        warn(f'could not read {", ".join(bad)} as this user; '
             f'smd elevates for --apply')


def _say_not_restarted(pl, res, no_restart: bool) -> None:
    """Name the changed clients that no restart reached."""
    written = set(res.written)
    quiet = sorted({f.component for f in pl.changed_files()
                    if f.shown in written and f.live and not f.restart})
    if quiet:
        info(f'{", ".join(quiet)}: changed; reconcile does not restart '
             f'{"them" if len(quiet) > 1 else "it"} (hf-timestd: the timing '
             f'recorder restarts only through its own paths); the change '
             f'counts from the next restart')
    if no_restart and res.written:
        info('--no-restart: running clients keep the old identity until '
             'they restart')


def reconcile_after_change(*, restart: bool = True, why: str = '',
                           retired_radiods=()) -> int:
    """Run after the station identity changed.  Applies, prints a short
    summary, and never fails the caller: a client that cannot be brought in
    step is reported, and `smd admin validate` keeps reporting it."""
    if ROOT == Path('/') and os.environ.get('SIGMOND_TEST_NO_ELEVATE') == '1':
        # The test suite never touches the host's client configs (the same
        # wall as bin/smd's _need_root).
        info('client identity reconcile skipped under the test suite')
        return 0
    try:
        pl = _plan(retired=retired_radiods)
        if not pl.changed_files():
            info('client configs already agree with the station identity')
            return 0
        res = ci.apply(pl, root=ROOT, run=RUN, restart=restart)
    except Exception as e:                       # noqa: BLE001
        warn(f'client identity reconcile failed ({e}); run: '
             f'smd config reconcile')
        return 1
    for f in res.written:
        ok(f'client identity: {f}')
    for e in res.errors:
        err(f'client identity: {e}')
    if res.restarted:
        info('restarted (if running): ' + ' '.join(res.restarted))
    elif res.written and not restart:
        info('clients take the new identity at their next restart')
    if res.backup_dir:
        info(f'backup: /{res.backup_dir.relative_to(ROOT)}')
    return 1 if res.errors else 0
