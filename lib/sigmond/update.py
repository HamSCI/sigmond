"""Plan a component update from observed state — safe to re-run.

Updating DASI002 on 2026-08-15 took eight manual steps and hit six
traps, every one of them found only when a command failed partway
through.  At twenty units that is untenable, and it is where mistakes
get made.

This module turns that sequence into a plan derived from observed
state, so re-running is a no-op and each trap is a check rather than a
surprise.  The planner is deliberately pure — state in, ordered actions
out — so the ordering and, more importantly, the REFUSALS are testable
without a host.

The traps, and how each is encoded:

* **service-user ownership** — component checkouts belong to `timestd`,
  `wsprrec` and friends, and the login user has no sudo.  Every pull
  carries the owner to run as.  (Repairing the historic root-owned
  damage is `smd doctor --fix`; this planner assumes it has run.)
* **a dirty tree may be a real fix** — DASI002's was: StartLimit keys
  moved out of `[Service]`, where systemd silently ignores them.  The
  plan REFUSES that component and says to diff it against the incoming
  version.  It never discards, and it never blocks the other
  components.
* **`deploy.sh` does not re-resolve siblings** — it runs
  `pip install -e .` for the consumer alone, so a venv holding a private
  copy of ka9q-python stays stale through any number of pull+deploy
  cycles.  `install.sh` (uv sync, which honours `[tool.uv.sources]`) is
  the repair.
* **`config_paths.h` is not regenerated when HEAD moves** — rebuild
  without removing it and the new binary reports the OLD commit hash,
  quietly defeating the provenance it exists to provide.
* **wisdom coverage** — radiod plans `WISDOM_ONLY|PATIENT` and falls
  back to `FFTW_ESTIMATE` on a miss: fast to plan, suboptimal forever,
  invisible in startup time.  `fft.log` is written only on a miss.  A large
  forward transform (`rof<N>`, N >= 1000000) takes hours: the plan reports
  it (`state['wisdom_large_misses']`) and names `smd admin wisdom plan`,
  and never plans it itself.
* **restart order** — radiod first, recorders after it is stable; a
  recorder started against a restarting radiod picks up a bad anchor.
* **a pinned checkout stays pinned** — bring-up's image build and
  `smd align` both detach a component onto `.pin`, and that hold is the
  point: a fresh station runs the exact combination the nested test has
  seen.  The plan REFUSES a component that is still at its pin, and
  `smd update --unpin` is the only way off it.
* **a natively pinned source stays pinned** — wsjtx and ubersdr_wsprd
  carry no `.pin`: sigmond's own build checks their commit out.  The caller
  marks them `pin_source: 'native-build'`, the plan holds them like any pin,
  and `--unpin` does not release them.  A pull would move the source off
  the commit the installed binary was built from (first seen with onion,
  2026-10-07, before ka9q-web 2.91 dropped libonion).
* **a natively pinned source off its pin gets its build** — when sigmond
  moves a pin (ubersdr_wsprd 529ec5d → 8719788, 2026-11-09), the checkout
  still sits at the old commit and the installed binary was built from it.
  The caller marks the checkout `native_rebuild: {builder, head, pin}`, and
  the plan runs that builder once, after the installs (a pulled sigmond
  may be the one that moved the pin).  It never pulls the source.

* **a locally managed checkout is not ours** — a site may list checkouts
  it looks after by hand in site-profile.toml (`[components]
  locally_managed`; Phil's ka9q-radio at KFS).  The caller passes them as
  `state['locally_managed']`, and the plan neither pulls, installs, builds
  nor rebuilds them, nor holds them: they are not in the plan at all.  The
  wisdom step stays, since FFTW plans are not the checkout.

* **a pull is not a build** — station-web and hamsci-physics have no
  install.sh; their deploy.toml `[build]` makes the venv.  Each successful
  build records the HEAD it built (sigmond.build_stamp), and the plan builds
  whenever that record is absent or names another commit, even with nothing
  to pull: a v3.82 smd pulled station-web and built nothing.

Every action carries a `verify`, because today's failures were uniformly
of the form "looked fine, wasn't done" — a deploy that restarted
nothing, a checkout at the right commit whose venv imported something
else.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Action:
    """One step, with how to confirm it actually happened."""

    kind: str
    target: str
    detail: str = ''
    run_as: Optional[str] = None
    verify: str = ''


@dataclass
class Refusal:
    """A component deliberately left alone, and why."""

    target: str
    reason: str
    kind: str = 'refuse'


# Ordering is load-bearing, not cosmetic: sources land before they are
# installed, radiod is rebuilt before wisdom is planned against it, and
# everything settles before services are bounced.
_ORDER = ('pull', 'install', 'build', 'native-build', 'rebuild-radiod',
          'wisdom', 'restart')

#: Said on the pull, so a missing install step reads as a decision
#: rather than an oversight.
_NO_INSTALLER_NOTE = (
    'no install.sh and no deploy.toml [build], so the pull is the whole update')


def _has_installer(info: dict) -> bool:
    """Whether this component has an install script to run.

    ka9q-python has none — it is a library, and every consumer's venv
    already tracks its checkout. The planner emitted an install step for
    it regardless, and the executor then ran a path that does not exist
    (`install.sh exit 127` on DASI002, 2026-08-17), which is what made an
    otherwise successful `smd update --apply` return 1.

    ABSENT means UNKNOWN, and unknown assumes present. A skipped install
    leaves a venv holding stale code — silent, and lasting; a spurious
    127 is loud and harmless. Callers that predate this key keep their
    behaviour unchanged.
    """
    return info.get('installer', True) is not False


def _build_stale(info: dict) -> bool:
    """No successful deploy.toml build of this checkout's HEAD on record
    (sigmond.build_stamp).  ABSENT means current: only a caller that read
    the stamp can say the build is missing."""
    return info.get('build_stale') is True


def _has_build(info: dict) -> bool:
    """Whether deploy.toml declares `[build] steps` to run in place of an
    install script (station-web, hamsci-physics).

    ABSENT means NO build, the reverse of `_has_installer`: a build step
    run on a guess would be a root command nobody planned for.
    """
    return info.get('build') is True


def plan_update(state: dict) -> list:
    """Return ordered actions (and refusals) to bring a host current.

    An already-current host yields an empty plan — that is what makes
    the command safe to re-run and safe to schedule.
    """
    actions: list = []
    refusals: list = []
    needs_restart = False

    local = set(state.get('locally_managed') or ())
    repos = {n: v for n, v in (state.get('repos') or {}).items()
             if n not in local}
    skew = set(state.get('venv_skew') or []) - local
    to_install = set()
    native_builds: dict = {}

    for name in sorted(repos):
        info = repos[name] or {}
        dirty = info.get('dirty') or []
        # git only refuses a fast-forward when the incoming commits touch a
        # locally-modified file.  Holding on mere dirtiness blocks every box
        # carrying generated churn — wspr-recorder's uv.lock is rewritten by
        # install.sh on every host — and a tool that always says no gets
        # ignored.  `incoming` absent means we could not tell: hold, because
        # losing a real fix is worse than a spurious hold.
        incoming = info.get('incoming')
        if incoming is not None:
            dirty = [f for f in dirty if f in set(incoming)]
        if dirty:
            # Never discard: on DASI002 this was a real uncommitted fix.
            refusals.append(Refusal(
                name,
                f'{len(dirty)} modified file(s) ({", ".join(dirty[:3])}) — '
                f'diff against origin/main before discarding; the local '
                f'change may be a fix that never got committed'))
            continue
        rebuild = info.get('native_rebuild')
        if rebuild:
            # Off sigmond's native build pin: the builder fetches and checks
            # out the pin, then rebuilds.  A pull would only move the source
            # somewhere else again.  Two sources of one builder build once.
            native_builds.setdefault(rebuild['builder'], rebuild)
            continue
        pinned = info.get('pinned') or ''
        if pinned and info.get('at_pin'):
            # bring-up's image build and `smd align` both detach the
            # checkout onto `.pin` — deliberately, and that hold is the
            # point: a fresh station runs the exact combination the
            # nested test has seen.  `at_pin` (doctor.git_state) is what
            # tells this apart from a pin the operator already left
            # behind by moving HEAD by hand; that case falls through to
            # a normal pull below.
            if info.get('pin_source') == 'native-build':
                # sigmond's own build pinned this source (wsjtx,
                # ubersdr_wsprd):
                # `--unpin` does not release it, so the hint stays out.
                reason = (f"pinned by sigmond's native build to "
                          f"{pinned[:8]} (docs/native-binaries.md)")
            else:
                reason = (f'pinned by smd align to {pinned[:8]} — '
                          f'`smd update --unpin` releases it')
            refusals.append(Refusal(name, reason, kind='pin'))
            continue
        if info.get('behind'):
            detail = f'{info["behind"]} commit(s) behind upstream'
            if not _has_installer(info) and not _has_build(info):
                detail += f' — {_NO_INSTALLER_NOTE}'
            actions.append(Action(
                'pull', name,
                detail=detail,
                run_as=info.get('owner'),
                verify='git rev-parse HEAD == origin/main'))
            to_install.add(name)
            needs_restart = True
        elif (_build_stale(info) and not _has_installer(info)
                and _has_build(info)):
            # Current with upstream, but no build of this HEAD on record: a
            # v3.82 smd pulled it without building (v3.83 final review,
            # finding 1).  Build alone; there is nothing to pull.
            to_install.add(name)

    # A skewed venv needs install.sh even when the source is current.
    for name in sorted(skew | to_install):
        info = repos.get(name) or {}
        if not _has_installer(info) and _has_build(info):
            # No install.sh, but deploy.toml [build] makes the venv: the
            # same repair an install.sh would be, run by update_build.
            actions.append(Action(
                'build', name,
                detail='run deploy.toml [build] steps (no install.sh)',
                run_as='root',
                verify='the [build] produces artefacts exist and the '
                       'component imports from its rebuilt venv'))
            needs_restart = True
            continue
        if not _has_installer(info):
            # Nothing to run. For a library that is the correct outcome —
            # consumers' editable installs already track the checkout —
            # but a SKEWED venv is a real defect that install.sh is the
            # repair for, and staying silent would leave it unreported.
            if name in skew:
                refusals.append(Refusal(
                    name,
                    'venv skew, but this component has no install script to '
                    'repair it — rerun the CONSUMER\'s install.sh (uv sync '
                    'honours [tool.uv.sources])'))
            continue
        actions.append(Action(
            'install', name,
            detail='run scripts/install.sh (uv sync honours '
                   '[tool.uv.sources]); NOT deploy.sh, which re-installs '
                   'the consumer alone and leaves sibling copies stale',
            run_as='root',
            verify='<venv>/bin/python -c "import ka9q,os;'
                   'print(os.path.dirname(ka9q.__file__))" resolves to the '
                   'shared checkout, not the venv'))
        needs_restart = True

    for builder in sorted(native_builds):
        rb = native_builds[builder]
        actions.append(Action(
            'native-build', builder,
            detail=(f'rebuild {builder}: pin {(rb.get("head") or "?")[:7]} '
                    f'→ {(rb.get("pin") or "?")[:7]} — sigmond moved the '
                    f'pin; the build checks it out and rebuilds'),
            run_as='root',
            verify=(f'`smd update` holds the source at its pin, and '
                    f'/var/lib/sigmond/build-manifest/{builder}.toml '
                    f'records it')))
        # A ka9q-web build asks for no restart: 2.91 is socket-activated,
        # so its next worker runs the rebuilt binary.  (The old restart was
        # for a new libonion reaching a resident ka9q-web; 2.91 has none.)

    # A locally managed ka9q-radio is rebuilt by whoever manages it, and
    # neither its rebuild nor a refusal to guess about one belongs here.
    radiod = {} if 'ka9q-radio' in local else (state.get('radiod') or {})
    if radiod.get('pin') and radiod.get('running') is None:
        # A parse failure is not a finding.  B4 reported `running None`
        # because radiod prints its banner to STDERR, and that masqueraded
        # as "needs rebuild".  Say so instead of guessing.
        refusals.append(Refusal(
            'ka9q-radio',
            'could not read the running radiod version — refusing to guess '
            'whether a rebuild is needed (the banner goes to stderr)'))
    elif (radiod.get('pin') and radiod.get('running') != radiod.get('pin')
            and not radiod.get('contains_pin')):
        actions.append(Action(
            'rebuild-radiod', 'ka9q-radio',
            detail=f'running {radiod.get("running")} != pin '
                   f'{radiod["pin"]}; rm config_paths.h main.o first — it '
                   f'is not regenerated when HEAD moves, so the binary '
                   f'would embed a stale commit hash',
            run_as='root',
            verify='readlink -f /proc/<pid>/exe and radiod --version report '
                   'the pinned commit — check the RUNNING binary, not the '
                   'file installed (a drop-in may override ExecStart)'))
        needs_restart = True

    misses = state.get('wisdom_misses') or []
    if misses:
        actions.append(Action(
            'wisdom', 'ka9q-radio',
            detail=f'{len(misses)} plan(s) falling back to FFTW_ESTIMATE: '
                   f'{" ".join(misses)} — fft-gen --patient -T <fft-threads>',
            run_as='root',
            verify='wc -l /var/lib/ka9q-radio/fft.log == 0'))
        needs_restart = True

    # A large forward transform (rof<N>, N >= 1000000) takes hours; no
    # automatic run plans it.  Say so, and name the explicit fix.
    big = state.get('wisdom_large_misses') or []
    if big:
        actions.append(Action(
            'wisdom', 'ka9q-radio',
            detail=f'the main forward FFT ({" ".join(big)}) runs on '
                   f'FFTW_ESTIMATE; planning it takes hours, so no automatic '
                   f'run does it — to measure it, stop the station and run '
                   f'`smd admin wisdom plan`',
            run_as='root',
            verify='`smd admin wisdom status` reports no large forward miss'))

    if needs_restart:
        actions.append(Action(
            'restart', 'services',
            detail='radiod first, then the recorders once it is stable — a '
                   'recorder started against a restarting radiod picks up a '
                   'bad anchor',
            run_as='root',
            verify='systemctl is-active for each unit; journal free of '
                   'errors'))

    actions.sort(key=lambda a: _ORDER.index(a.kind))
    return refusals + actions
