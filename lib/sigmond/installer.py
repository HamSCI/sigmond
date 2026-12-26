"""Sigmond catalog-driven client installer.

Clones a client repo to /opt/git/sigmond/<name> and runs its canonical install.sh.
Each client's install.sh is authoritative — sigmond delegates, not duplicates.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Optional

from . import build_stamp, gitowner
from .catalog import CatalogEntry

GIT_BASE = Path('/opt/git/sigmond')


def _apply_canonical_perms(repo_dir: Path) -> None:
    """Chown a freshly-cloned repo to sigmond:sigmond + setgid on dirs.

    `git clone` invoked as root (the smd install case) leaves the repo
    owned root:root, which means human users in the sigmond group can't
    edit sources without sudo.  Sigmond's own install.sh applies the same
    treatment to /opt/git/sigmond/* once at install time; mirror that
    here so newly-installed clients are immediately group-writable.

    Also adds a system-wide git safe.directory entry so any user can run
    plain `git` against the new repo without per-user config.

    Best-effort: missing `sigmond` user, missing tools, or non-root
    invocations are logged and skipped rather than failing the install.
    """
    if not repo_dir.exists():
        return

    # chown -R sigmond:sigmond
    if shutil.which('chown'):
        r = subprocess.run(
            ['chown', '-R', 'sigmond:sigmond', str(repo_dir)],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            print(
                f"[warn] chown sigmond:sigmond {repo_dir} failed: "
                f"{r.stderr.strip()}",
                file=sys.stderr,
            )
            return

    # chmod -R g+rwX  (group read/write, exec only on dirs/already-exec)
    subprocess.run(
        ['chmod', '-R', 'g+rwX', str(repo_dir)],
        capture_output=True, text=True,
    )

    # setgid on directories so new files inherit the sigmond group
    subprocess.run(
        ['find', str(repo_dir), '-type', 'd', '-exec', 'chmod', 'g+s', '{}', '+'],
        capture_output=True, text=True,
    )

    # System-wide safe.directory so plain `git` works for any user.
    existing = subprocess.run(
        ['git', 'config', '--system', '--get-all', 'safe.directory'],
        capture_output=True, text=True,
    )
    if str(repo_dir) not in existing.stdout.splitlines():
        subprocess.run(
            ['git', 'config', '--system', '--add',
             'safe.directory', str(repo_dir)],
            capture_output=True, text=True,
        )


def _git(repo_dir: Path, *git_args: str) -> subprocess.CompletedProcess:
    """Run a `git -C <repo_dir>` command with safe.directory pre-set.

    Sigmond often invokes git as root over repos owned by the `sigmond`
    system user — that trips git's dubious-ownership check.  Passing
    `-c safe.directory=<repo_dir>` per call avoids the need for any
    /etc/gitconfig edit and works regardless of who's running.

    Reads still run as root (they write nothing, and inspection has to keep
    working on the very hosts whose checkouts are already root-owned).
    Mutating commands drop to the checkout's owner, or are declined — this
    helper used to run everything as root, which is what left root-owned
    `config`/`FETCH_HEAD`/`HEAD`/`index` across component checkouts on the
    v3.19 B4 install.  On the clone path the closing chown swept up after
    it; on any later update there is no such chown, so the damage stuck.
    See sigmond#43/#44 and `sigmond.gitowner`.
    """
    return gitowner.run_git(repo_dir, *git_args)


def _normalize_remote_url(repo_dir: Path, https_url: str) -> None:
    """Switch the origin remote to HTTPS if it's currently SSH.

    Root typically has no SSH host keys, so HTTPS is safer for automated pulls.
    """
    cur = _git(repo_dir, 'remote', 'get-url', 'origin')
    if cur.stdout.strip().startswith('git@'):
        normalized = https_url.rstrip('/')
        if not normalized.endswith('.git'):
            normalized += '.git'
        _git(repo_dir, 'remote', 'set-url', 'origin', normalized)


def git_head_ref(repo_dir: Path) -> str:
    """Return a short human-readable ref for the current HEAD (e.g. 'main@abc1234')."""
    branch = _git(repo_dir, 'rev-parse', '--abbrev-ref', 'HEAD')
    sha    = _git(repo_dir, 'rev-parse', '--short', 'HEAD')
    b = branch.stdout.strip()
    s = sha.stdout.strip()
    if b and b != 'HEAD' and s:
        return f'{b}@{s}'
    return s or '?'


def _checkout_ref(repo_dir: Path, ref: str) -> None:
    """Check out ``ref``, deepening a shallow clone if the ref isn't reachable.

    sigmond#13: install.sh pre-clones every catalog repo with ``--depth 1`` for
    a fast switch-on later.  But a pinned ref older than that single commit —
    e.g. ka9q-radio's ka9q-python-compat pin — isn't in the shallow history, so
    a plain ``git fetch origin`` doesn't bring it and ``git checkout <pin>``
    fails with "fatal: reference is not a tree" / "unable to read tree".  That
    aborts the whole install; pre-fix it bricked the first greenfield bring-up.

    Building the EXACT pin matters: ka9q-radio's wire-protocol headers are what
    ka9q-web and ka9q-python adapt to, so we must never silently settle for the
    shallow HEAD.  When the ref is missing we deepen (``fetch --unshallow``) and
    only then check it out — or fail loudly if the pin genuinely doesn't exist.
    """
    reachable = _git(repo_dir, 'rev-parse', '--verify', '--quiet',
                     f'{ref}^{{commit}}')
    if reachable.returncode != 0:
        shallow = _git(repo_dir, 'rev-parse', '--is-shallow-repository')
        if shallow.stdout.strip() == 'true':
            un = _git(repo_dir, 'fetch', '--unshallow', 'origin')
            if un.returncode != 0:
                raise RuntimeError(
                    f"git fetch --unshallow failed in {repo_dir} (needed to "
                    f"reach pinned ref {ref!r}): {un.stderr.strip()}"
                )
    r = _git(repo_dir, 'checkout', ref)
    if r.returncode != 0:
        raise RuntimeError(
            f"git checkout {ref!r} failed in {repo_dir}: {r.stderr.strip()}"
        )


def _warn_offline(repo_dir: Path, r, action: str) -> None:
    """Report a failed refresh that we are deliberately continuing past.

    Must be LOUD: the station is now running code that may be older than the
    catalog says, and the only evidence is this line.  Keep the git error --
    "Could not connect to server" and "Could not resolve host" want different
    fixes, and on this fleet the first one usually means the host's NAT64/CLAT
    translation is down rather than the internet being out.
    """
    # git's stderr is several lines and the LAST one is often a fragment of its
    # stock advice ("and the repository exists."), which tells the operator
    # nothing.  The first fatal:/error: line is the one that names the cause.
    err = [ln.strip() for ln in (r.stderr or '').splitlines() if ln.strip()]
    detail = next((ln for ln in err
                   if ln.startswith(('fatal:', 'error:'))),
                  err[0] if err else 'no error output')
    print(f"  warning: could not refresh {repo_dir.name} from its remote — "
          f"{action}.\n"
          f"           git said: {detail}\n"
          f"           the checkout on disk is used as-is; re-run "
          f"`smd component update` once the network is back.",
          file=sys.stderr)


def _locally_managed():
    """site-profile.toml's `[components] locally_managed`, read at call time."""
    from .site_profile import locally_managed_components
    return locally_managed_components()


def _short_head(repo_dir: Path) -> Optional[str]:
    """``repo_dir``'s HEAD, abbreviated; None when git cannot say."""
    r = _git(repo_dir, 'rev-parse', '--short', 'HEAD')
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def clone_repo(
    entry: CatalogEntry,
    *,
    base: Path = GIT_BASE,
    pull_if_exists: bool = False,
    ref: Optional[str] = None,
    fetch: bool = True,
) -> Path:
    """Clone or update a client repo.

    If *ref* is given, fetch origin then check out that commit/branch/tag.
    Otherwise pull --ff-only to advance to the latest upstream HEAD.
    Returns the repo directory path.
    Raises RuntimeError on clone/pull/checkout failure.

    ``fetch=False`` installs what sits on disk (`smd install --no-pull`, which
    bring-up passes: the appliance image ships each checkout at its manifest
    pin).  An existing checkout then sees no git network command at all.  With
    no *ref* it stays as it stands, whatever *pull_if_exists* says; a *ref*
    the checkout already holds gets checked out; a *ref* it lacks raises, since
    building whatever happens to be checked out would ship the wrong code.  A
    missing checkout still clones -- there is nothing on disk to install.
    """
    repo_dir = base / entry.name
    local = _locally_managed()
    if entry.name in local:
        # site-profile [components] locally_managed: whoever manages this
        # checkout moves it; no fetch, pull, checkout -B or pinned ref here.
        if repo_dir.exists():
            print(f"  {local.note(entry.name, _short_head(repo_dir))}")
            return repo_dir
        raise RuntimeError(
            f"{entry.name} is {local.label()}, and there is no checkout at "
            f"{repo_dir}: sigmond does not clone it.  Put the checkout there, "
            f"or drop {entry.name} from [components] locally_managed in "
            f"site-profile.toml")
    if repo_dir.exists() and not fetch:
        if ref is not None:
            have = _git(repo_dir, 'rev-parse', '--verify', '--quiet',
                        f'{ref}^{{commit}}')
            if have.returncode != 0:
                raise RuntimeError(
                    f"pinned ref {ref!r} is not in the local checkout "
                    f"{repo_dir}, and no fetch ran (--no-pull installs only "
                    f"what sits on disk)"
                )
            _checkout_ref(repo_dir, ref)
        return repo_dir
    if repo_dir.exists():
        if pull_if_exists or ref is not None:
            if entry.repo and entry.repo.startswith('https://'):
                _normalize_remote_url(repo_dir, entry.repo)
            if ref is not None:
                r = _git(repo_dir, 'fetch', 'origin')
                if r.returncode != 0:
                    # Offline/degraded network.  The checkout is ALREADY here —
                    # a failed *refresh* must not destroy an install we can
                    # complete from disk.  Only a ref we don't actually have is
                    # fatal.  See the note in the `else` branch below.
                    have = _git(repo_dir, 'rev-parse', '--verify', '--quiet',
                                f'{ref}^{{commit}}')
                    if have.returncode != 0:
                        raise RuntimeError(
                            f"git fetch failed in {repo_dir} and pinned ref "
                            f"{ref!r} is not in the local checkout: "
                            f"{r.stderr.strip()}"
                        )
                    _warn_offline(repo_dir, r, f'staying on pinned ref {ref}')
                # Shallow-aware: deepen the clone if `ref` (e.g. ka9q-radio's
                # compat pin) isn't in the --depth 1 history (sigmond#13).
                _checkout_ref(repo_dir, ref)
            else:
                # Fetch first, then reset to the catalog's `branch`, else to
                # origin's default branch.
                # git pull --ff-only fails when HEAD is detached (e.g. after
                # a previous pinned-ref checkout), so we use fetch + checkout -B.
                r = _git(repo_dir, 'fetch', 'origin')
                if r.returncode != 0:
                    # ⛔ A FAILED REFRESH IS NOT A FAILED INSTALL.  The appliance
                    # image ships every client checkout precisely so bring-up
                    # needs no internet; raising here threw that away and turned
                    # a transient network outage into a half-installed station.
                    #
                    # AI6VN, 2026-09-29: the host's CLAT had not come up, so the
                    # IPv4-only decoder VM had no egress for the first minutes of
                    # first-boot.  Five components -- igmp-querier, gpsdo-monitor,
                    # gmag-webui, ka9q-radio and ka9q-web -- aborted here with
                    # "Failed to connect to github.com port 443 after 2 ms" even
                    # though their source was sitting on disk, fully usable.  For
                    # ka9q-web the knock-on was worse than a missed update: the
                    # install returns before `_write_ka9q_web_unit`, so the
                    # station got no ka9q-web.service at all and bring-up failed
                    # four times with "Unit ka9q-web.service not found".
                    #
                    # So: warn loudly, keep what we have, and let the install
                    # finish.  The operator gets a working station running
                    # slightly older code, which is strictly better than a
                    # broken one, and `smd component update` fixes it later.
                    _warn_offline(repo_dir, r, 'keeping the on-disk checkout')
                    return repo_dir
                if entry.branch:
                    local_branch  = entry.branch
                    remote_branch = f'origin/{entry.branch}'
                else:
                    # Discover the remote's default branch (usually main).
                    sym = _git(repo_dir, 'symbolic-ref',
                               '--short', 'refs/remotes/origin/HEAD')
                    if sym.returncode == 0 and sym.stdout.strip():
                        remote_branch = sym.stdout.strip()       # e.g. origin/main
                        local_branch  = remote_branch.split('/', 1)[-1]
                    else:
                        remote_branch = 'origin/main'
                        local_branch  = 'main'
                # checkout -B resets the local branch to match origin whether
                # we're currently on a branch or in detached HEAD.
                r = _git(repo_dir, 'checkout', '-B',
                         local_branch, remote_branch)
                if r.returncode != 0:
                    raise RuntimeError(
                        f"git checkout {local_branch} failed in {repo_dir}: "
                        f"{r.stderr.strip()}"
                    )
        return repo_dir

    if not entry.repo:
        raise RuntimeError(f"{entry.name}: no repo URL in catalog")

    base.mkdir(parents=True, exist_ok=True)
    # `git clone` itself doesn't trip dubious-ownership (it creates the
    # repo so it owns the just-made .git/), so no safe.directory needed.
    r = subprocess.run(
        ['git', 'clone', *(['--branch', entry.branch] if entry.branch else []),
         entry.repo, str(repo_dir)],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(
            f"git clone {entry.repo} failed: {r.stderr.strip()}"
        )
    if ref is not None:
        # A fresh clone here is full-depth, but route through the same helper so
        # a future shallow clone path stays correct (sigmond#13).
        _checkout_ref(repo_dir, ref)
    _apply_canonical_perms(repo_dir)
    return repo_dir


# sigmond's published identity bag (CLIENT-CONTRACT §14.3).  Named here so
# the preserve-list can be derived from it rather than retyped.
COORDINATION_ENV = Path('/etc/sigmond/coordination.env')


def find_install_script(entry: CatalogEntry, repo_dir: Path) -> Optional[Path]:
    """Locate the install script, preferring the actual repo over the catalog path.

    When the catalog entry has no ``install_script`` (clients like
    mag-recorder rely on convention rather than an explicit catalog pin),
    fall back to the standard in-repo locations.  This lets the installer
    clone a repo first and discover its install.sh post-clone.
    """
    if entry.install_script:
        catalog_path = Path(entry.install_script)
        if catalog_path.exists():
            return catalog_path
        relative = catalog_path.name
    else:
        relative = 'install.sh'
    for candidate in (
        repo_dir / 'scripts' / relative,
        repo_dir / 'scripts' / 'install.sh',
        repo_dir / 'install.sh',
    ):
        if candidate.exists():
            return candidate
    return None


def run_install_script(
    entry: CatalogEntry,
    repo_dir: Path,
    *,
    dry_run: bool = False,
    yes: bool = False,
) -> bool:
    """Run a client's install.sh via sudo.

    Returns True on success, False on failure.
    """
    script = find_install_script(entry, repo_dir)
    if script is None:
        return False

    # Pull sigmond's identity bag (STATION_*, SIGMOND_RADIOD_*) into the
    # env so the client's install.sh and any wizard it spawns see the
    # CLIENT-CONTRACT v0.5 §14.2 vars.  Without this, install.sh's wizards
    # (e.g. hf-timestd's setup-station.sh) re-prompt for callsign / grid
    # / multicast on every fresh install — sudo's env_reset would have
    # stripped them even if smd's caller had them in its shell.
    env = dict(os.environ)
    station_keys = []
    try:
        with open(COORDINATION_ENV) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#') or '=' not in line:
                    continue
                k, v = line.split('=', 1)
                k, v = k.strip(), v.strip()
                if k:
                    env.setdefault(k, v)
                    if k.startswith('STATION_'):
                        station_keys.append(k)
    except OSError:
        pass

    # sudo's default env_reset drops everything not on secure_path, so the
    # contract bag has to be named explicitly.  Blanket `--preserve-env` would
    # forward the invoking operator's WHOLE shell to a root install script, so
    # this stays an allowlist -- but it is derived, not typed.
    #
    # ⛔ It used to be a hand-written list of four STATION_ names, and it
    # drifted.  AC0G-ND is enrolled with PSWS (S000111, instrument 115) and
    # coordination.env carried STATION_PSWS_STATION_ID,
    # STATION_PSWS_INSTRUMENT_ID and STATION_CALLSIGN -- none of which were on
    # the list, so sudo stripped all three and `smd config init
    # hamsci-physics` wrote an empty callsign and empty PSWS ids.  Only
    # grid_square landed, because STATION_GRID happened to be one of the four.
    # The station then computed GRAPE it could never upload, and said so in a
    # line that reads like a choice: "no PSWS station id -- science runs
    # locally, GRAPE upload is skipped."
    #
    # coordination.py already emits STATION_CALLSIGN beside STATION_CALL "so
    # every client auto-seeds the callsign regardless of which name it
    # expects".  That intent died here.  Deriving the list from the bag keeps
    # a new coordination.py field working without a second edit in this file,
    # while preserving the safety property: only names sigmond itself
    # published in a root-owned file cross the boundary.
    preserve = ','.join(sorted(set(station_keys)) + [
        'SIGMOND_INSTANCE', 'SIGMOND_RADIOD_COUNT',
        'SIGMOND_RADIOD_INDEX', 'SIGMOND_RADIOD_STATUS',
        'SIGMOND_TIME_SOURCE', 'SIGMOND_GNSS_VTEC',
        # The image build's track-main mode reaches pins a client installer
        # owns (psk-recorder's ft8_lib) the same way it reaches smd's own.
        'SIGMOND_TRACK_MAIN',
    ])

    cmd = ['sudo', f'--preserve-env={preserve}', 'bash', str(script)]
    if yes:
        cmd.append('--yes')

    if dry_run:
        return True

    r = subprocess.run(cmd, env=env, capture_output=False)
    return r.returncode == 0


def _user_exists(name: str) -> bool:
    import pwd
    try:
        pwd.getpwnam(name)
        return True
    except KeyError:
        return False


def _path_exists(path: str) -> bool:
    # exists() follows links: a /usr/local/bin link into a venv that was
    # never built reads as missing, which is the point.
    return Path(path).exists()


def unit_prereqs_missing(unit_text: str) -> list[str]:
    """What a unit needs before it can run and does not have yet, read from
    its `systemctl cat` text: the service user (User=) and the executable
    (ExecStart=).  Empty when nothing is missing or nothing can be judged.

    WWV-2, 2026-11-16: station-web.service enabled with no `stationweb`
    user and no venv crash-looped 217/USER then 203/EXEC; mag-recorder
    enabled on a host whose install created no `magrec` user, 217/USER.

    Values with a specifier (%i, %h) or a variable are not judged, nor is
    User= under DynamicUser=yes; only absolute ExecStart paths are checked.
    A drop-in's empty `ExecStart=` resets the list, as systemd does."""
    user, dynamic, execs = '', False, []
    section = ''
    for raw in unit_text.splitlines():
        line = raw.strip()
        if not line or line.startswith(('#', ';')):
            continue
        if line.startswith('[') and line.endswith(']'):
            section = line
            continue
        if section != '[Service]' or '=' not in line:
            continue
        key, _, val = line.partition('=')
        key, val = key.strip(), val.strip()
        if key == 'User':
            user = val
        elif key == 'DynamicUser':
            dynamic = val.lower() in ('yes', 'true', '1', 'on')
        elif key == 'ExecStart':
            if not val:
                execs = []
            else:
                execs.append(val)
    missing = []
    if user and not dynamic and '%' not in user and '$' not in user \
            and not user.isdigit() and not _user_exists(user):
        missing.append(f'user {user} does not exist yet')
    for val in execs:
        path = val.lstrip('@-:+!|').split(None, 1)[0] if val.lstrip('@-:+!|') else ''
        if not path.startswith('/') or '%' in path or '$' in path:
            continue
        if not _path_exists(path):
            missing.append(f'{path} is not there yet')
    return missing


def _timer_service(timer_text: str, timer: str) -> str:
    """The unit a timer triggers: [Timer] Unit=, else <name>.service."""
    section = ''
    for raw in timer_text.splitlines():
        line = raw.strip()
        if line.startswith('[') and line.endswith(']'):
            section = line
        elif section == '[Timer]' and line.startswith('Unit='):
            return line.partition('=')[2].strip()
    return timer[:-len('.timer')] + '.service'


def unit_not_ready(unit: str, run=None, unit_text: Optional[str] = None) -> list[str]:
    """unit_prereqs_missing for a unit by name; for a timer, for the service
    it triggers.  ``run`` takes an argv and returns a CompletedProcess-like
    object (smd passes its _run).  A unit systemctl cannot show is not
    judged: enabling it fails or no-ops on its own terms."""
    if run is None:
        def run(argv):
            return subprocess.run(argv, capture_output=True, text=True, check=False)
    if unit_text is None:
        r = run(['systemctl', 'cat', unit])
        if getattr(r, 'returncode', 1) != 0:
            return []
        unit_text = getattr(r, 'stdout', '') or ''
    missing = unit_prereqs_missing(unit_text)
    if unit.endswith('.timer'):
        svc = _timer_service(unit_text, unit)
        r = run(['systemctl', 'cat', svc])
        if getattr(r, 'returncode', 1) == 0:
            missing += [f'{svc}: {m}' for m in
                        unit_prereqs_missing(getattr(r, 'stdout', '') or '')]
    return missing


def apply_systemd_enables(repo_dir: Path, dry_run: bool = False,
                          *, start_timers: bool = True,
                          elevate=None, skip=()) -> list[str]:
    """Ensure every non-template unit in `[systemd] units` is enabled.

    A unit can be installed (link/copy step in deploy.toml writes the file
    into /etc/systemd/system/) yet still not be wanted by multi-user.target
    at boot — because nothing ever ran `systemctl enable`.  That is exactly
    the failure mode that left B4-100's wsprdaemon.target sitting linked
    but inactive after the 2026-05-16 power outage.

    Reads `[systemd] units = [...]` from the client's deploy.toml and, for
    each *non-template* entry (templates can't be enabled directly; their
    instances are wanted by a parent target instead), runs
    `systemctl is-enabled <unit>` and, if the state is `linked`,
    `disabled`, or `indirect`, runs `systemctl enable <unit>` to create
    the missing `*.wants/<unit>` symlink.

    Idempotent — already-enabled units are skipped.  Static / masked /
    alias / generated / transient units are left alone (no [Install]
    section to act on, or operator-locked).

    A ``.timer`` it enables is also started (``start_timers``): enabling
    adds the ``timers.target`` want, which only acts at the next boot, so
    the timer would otherwise sit inactive until a reboot (KJ6MKI,
    2026-11-12: grape-daily.timer linked, never enabled or started after
    `smd install hamsci-physics` — no GRAPE dataset, no PSWS upload).  A
    timer only schedules its service; services are never started here.

    ``elevate`` wraps the mutating ``systemctl`` calls (enable, start) for
    a caller that is not root, e.g. ``smd config init``'s sudo wrapper.

    A unit whose service user or executable does not exist yet is not
    enabled, and says why (unit_not_ready; WWV-2, 2026-11-16).

    A unit named in ``skip`` is left as it is, silently: the caller says
    why (smd align passes the units a drift exception covers).
    """
    elevate = elevate or (lambda argv: argv)
    deploy_toml = repo_dir / 'deploy.toml'
    if not deploy_toml.exists():
        return []
    try:
        with open(deploy_toml, 'rb') as f:
            config = tomllib.load(f)
    except Exception as exc:
        return [f"warning: could not read {deploy_toml}: {exc}"]

    units = config.get('systemd', {}).get('units', [])
    msgs: list[str] = []
    for unit in units:
        # Template units (`foo@.service`) can't be enabled directly;
        # their instances are wanted by a parent target.
        if '@.' in unit or unit in skip:
            continue
        r = subprocess.run(
            ['systemctl', 'is-enabled', unit],
            capture_output=True, text=True, check=False,
        )
        state = (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr) else ''
        if state in ('enabled', 'enabled-runtime', 'static',
                     'masked', 'alias', 'generated', 'transient'):
            continue
        if state not in ('linked', 'disabled', 'indirect'):
            # Unknown state — surface it, don't try to fix.
            msgs.append(f"  warning: {unit}: is-enabled returned {state!r} (skipped)")
            continue
        # Skip units that have no [Install] section — systemctl reports
        # them as `linked` (because the file under /etc/systemd/system is
        # itself a symlink into the repo), but `systemctl enable` is a
        # no-op and just emits a stderr explanation.  Such units are
        # typically helpers pulled in by another unit's wants/, not boot-
        # time entry points.  Detect by parsing the unit text rather than
        # trusting systemctl's exit code post-enable.
        cat = subprocess.run(
            ['systemctl', 'cat', unit],
            capture_output=True, text=True, check=False,
        )
        if cat.returncode == 0:
            install_section = False
            in_install = False
            for line in cat.stdout.splitlines():
                stripped = line.strip()
                if stripped.startswith('[') and stripped.endswith(']'):
                    in_install = (stripped == '[Install]')
                    continue
                if in_install and stripped.startswith((
                    'WantedBy=', 'RequiredBy=', 'UpheldBy=', 'Also=',
                    'Alias=', 'DefaultInstance=',
                )):
                    install_section = True
                    break
            if not install_section:
                continue  # no [Install] keys → can't be enabled, skip silently
            missing = unit_not_ready(
                unit, unit_text=cat.stdout,
                run=lambda argv: subprocess.run(argv, capture_output=True,
                                                text=True, check=False))
            if missing:
                msgs.append(f"  warning: {unit} not enabled — "
                            f"{'; '.join(missing)} (its install or setup "
                            f"creates it; enable runs again at smd apply)")
                continue
        if dry_run:
            msgs.append(f"  (dry-run) would enable {unit} (was: {state})")
            continue
        r2 = subprocess.run(
            elevate(['systemctl', 'enable', unit]),
            capture_output=True, text=True, check=False,
        )
        if r2.returncode == 0:
            msgs.append(f"  enabled {unit} (was: {state})")
            if start_timers and unit.endswith('.timer'):
                r3 = subprocess.run(elevate(['systemctl', 'start', unit]),
                                    capture_output=True, text=True,
                                    check=False)
                if r3.returncode == 0:
                    msgs.append(f"  started {unit}")
                else:
                    err = ((r3.stderr or r3.stdout).strip().splitlines() or
                           ['unknown error'])[-1]
                    msgs.append(f"  warning: could not start {unit}: {err}")
        else:
            err = (r2.stderr or r2.stdout).strip().splitlines()[-1] if (r2.stderr or r2.stdout) else 'unknown error'
            msgs.append(f"  warning: could not enable {unit}: {err}")
    return msgs


def run_deploy_build_steps(repo_dir: Path, *, dry_run: bool = False,
                           runner=subprocess.run,
                           force: bool = False) -> tuple[bool, list[str]]:
    """Execute a deploy.toml ``[build].steps`` sequence.  Returns (ok, messages).

    The client contract (docs/CLIENT-CONTRACT.md §5) has always described
    ``[build]`` as a phase sigmond drives, with ``produces`` naming the
    artefacts it yields — the readiness gate already reads ``produces`` to
    decide whether a component counts as built.  Only the code that runs the
    steps was missing.

    ⛔ What that cost.  `install_client()` fell back to a "deploy.toml-only
    install" for a client with no install.sh: it linked the systemd units, set
    ok=True and returned success, having never created the venv those units
    launch from.  On the v3.37 build it printed `✓ hamsci-physics installed`
    and the capture gate then failed on `client binary not found`.  Both were
    true.  AC0G-B4 runs GRAPE only because someone built that venv by hand.

    Two rules the implementation keeps:

    * a failed step ENDS the sequence and names itself — a build that did not
      happen must never read as one;
    * exit 0 is not evidence.  When ``produces`` is declared, the artefacts
      must exist afterwards, or the build failed however cheerfully its
      commands returned.

    ``produces`` doubles as the idempotence check: if every declared artefact
    is already present, the steps are skipped.  Steps run with the repo root as
    cwd, because the contract writes them relative to it.

    ``force`` skips that shortcut.  `smd update` passes it: the check guards a
    first install, while an update needs the build precisely when the venv
    exists already, holding old dependencies.  ``produces`` is still checked
    after the steps.
    """
    deploy_toml = repo_dir / 'deploy.toml'
    if not deploy_toml.exists():
        return True, []
    try:
        with open(deploy_toml, 'rb') as fh:
            config = tomllib.load(fh)
    except Exception as exc:
        return False, [f'  could not read {deploy_toml}: {exc}']

    build = config.get('build') or {}
    steps = list(build.get('steps') or [])
    produces = [Path(p) for p in (build.get('produces') or [])]
    if not steps:
        return True, []

    if not force and produces and all(p.exists() for p in produces):
        # No stamp here: present artefacts say nothing about which commit
        # built them, so the next `smd update` still builds once.
        return True, [f'  already built ({len(produces)} artefact(s) present)'
                      f' — skipping {len(steps)} build step(s)']

    # The commit these steps build, read before they run.
    head = None if dry_run else build_stamp.head_of(repo_dir)
    msgs: list[str] = []
    for step in steps:
        if dry_run:
            msgs.append(f'  (dry-run) would run: {step}')
            continue
        msgs.append(f'  build: {step}')
        try:
            result = runner(step, shell=True, cwd=str(repo_dir),
                            capture_output=True, text=True)
        except OSError as exc:
            msgs.append(f'  build step failed to start: {step}: {exc}')
            return False, msgs
        if result.returncode != 0:
            tail = ((result.stderr or result.stdout or '') or '').strip()[-400:]
            msgs.append(f'  build step FAILED (exit {result.returncode}): '
                        f'{step}')
            if tail:
                msgs.append(f'    {tail}')
            return False, msgs
    if dry_run:
        return True, msgs

    # Exit 0 is not evidence.  Check what the steps claim to have produced.
    absent = [str(p) for p in produces if not p.exists()]
    if absent:
        msgs.append('  build steps all exited 0 but declared artefact(s) are '
                    'absent: ' + ', '.join(absent))
        return False, msgs
    # Record the built commit, so `smd update` and `smd align` can tell a
    # venv built from this HEAD from one built before a pull (v3.83 final
    # review, finding 1).  Only a build that succeeded writes it.
    if head:
        warning = build_stamp.write_stamp(repo_dir, head)
        if warning:
            msgs.append(warning)
    return True, msgs


def apply_deploy_toml_links(repo_dir: Path, dry_run: bool = False) -> list[str]:
    """Execute 'link' kind install steps from deploy.toml that are missing or wrong.

    Creates symlinks declared in [[install.steps]] with kind="link".  Skips
    steps where the symlink already points at the correct target.  Returns a
    list of human-readable messages (one per action taken or error).

    Safe to call on every apply — link creation is idempotent.
    """
    deploy_toml = repo_dir / 'deploy.toml'
    if not deploy_toml.exists():
        return []
    try:
        with open(deploy_toml, 'rb') as f:
            config = tomllib.load(f)
    except Exception as exc:
        return [f"warning: could not read {deploy_toml}: {exc}"]

    msgs: list[str] = []
    for step in config.get('install', {}).get('steps', []):
        if step.get('kind') != 'link':
            continue
        src_rel = step.get('src', '')
        dst_str = step.get('dst', '')
        if not src_rel or not dst_str:
            continue
        src  = (repo_dir / src_rel).resolve()
        dst  = Path(dst_str)
        if not src.exists():
            continue
        # Already correct?
        if dst.is_symlink() and dst.resolve() == src:
            continue
        if dry_run:
            msgs.append(f"  (dry-run) would link {dst} → {src}")
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            dst.symlink_to(src)
            msgs.append(f"  linked {dst.name} → {src}")
        except OSError as exc:
            msgs.append(f"  warning: could not link {dst}: {exc}")

    # Also link EVERY systemd unit file shipped in the repo's systemd/ dir
    # (services, timers, targets, ...), not just the ones with an explicit
    # [[install.steps]] link.  The [systemd] lifecycle list and the unit deps
    # (a .timer triggers its .service, a .service has OnFailure=, etc.) assume
    # all the component's units are installed; authors routinely ship a unit
    # without a link step (e.g. hf-timestd's grape-*.timer AND the
    # grape-*.service they trigger), so `smd start` fails 'Unit not found'.
    # Drop-in *.conf files are not units (handled by their own steps); skip.
    _UNIT_EXTS = ('.service', '.timer', '.target', '.socket', '.path',
                  '.mount', '.slice')
    systemd_dir = repo_dir / 'systemd'
    for src in (sorted(systemd_dir.iterdir()) if systemd_dir.is_dir() else []):
        if not src.is_file() or src.suffix not in _UNIT_EXTS:
            continue
        src = src.resolve()
        dst = Path('/etc/systemd/system') / src.name
        if dst.is_symlink() and dst.resolve() == src:
            continue
        if dry_run:
            msgs.append(f"  (dry-run) would link {dst} → {src}")
            continue
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            dst.symlink_to(src)
            msgs.append(f"  linked {dst.name} → {src}")
        except OSError as exc:
            msgs.append(f"  warning: could not link {dst}: {exc}")
    return msgs


def _clone_source_only_deps(
    entry: CatalogEntry,
    catalog: Optional[dict],
    *,
    base: Optional[Path] = None,
    dry_run: bool = False,
) -> None:
    """Auto-clone source-only deps declared in ``entry.requires``.

    A "source-only dep" is a catalog entry with a ``repo`` URL but no
    ``install_script`` — the consumer's install.sh / pyproject.toml
    references the checkout directly (e.g. ``callhash`` and
    ``hs-uploader`` are declared as ``[tool.uv.sources]`` editable
    siblings by wspr-recorder / psk-recorder / mag-recorder).
    Sigmond's job is to ensure the source tree exists where the
    consumer expects it.

    No-op when ``catalog`` is None (test paths / older callers).
    Already-cloned deps are left alone.

    Resolves ``base`` at call time (not via a default-arg binding) so
    tests can monkeypatch ``GIT_BASE`` to keep the dep-already-on-disk
    check away from a real ``/opt/git/sigmond/`` on the host.
    """
    if not catalog:
        return
    if base is None:
        base = GIT_BASE
    for dep_name in entry.requires:
        dep = catalog.get(dep_name)
        if dep is None or not dep.repo or dep.install_script:
            continue
        dep_dir = base / dep_name
        if dep_dir.exists():
            continue
        if dry_run:
            print(f"  (dry-run) would clone source dep {dep_name} from {dep.repo}")
            continue
        print(f"  cloning source dep {dep_name} from {dep.repo}")
        try:
            clone_repo(dep, base=base, ref=dep.pin)
        except RuntimeError as exc:
            print(f"  warning: could not clone {dep_name}: {exc}",
                  file=sys.stderr)


def install_client(
    entry: CatalogEntry,
    *,
    dry_run: bool = False,
    yes: bool = False,
    pull: bool = False,
    catalog: Optional[dict] = None,
) -> bool:
    """Full install flow: clone repo + run install.sh + deploy.toml link steps.

    Returns True on success, False if the client can't be installed this way.

    A missing ``install_script`` in the catalog is no longer fatal: as long
    as the entry has a repo URL we clone it and look for an install.sh
    inside.  Clients like mag-recorder rely on this convention rather than
    pinning the script path in the catalog.

    When *catalog* is supplied, any required catalog entry that's a pure
    source dep (has a ``repo`` URL but no ``install_script``) is cloned
    to ``/opt/git/sigmond/<name>`` before the consumer's install.sh runs.
    """
    if not entry.install_script and not entry.repo:
        return False

    local = _locally_managed()
    if entry.name in local:
        # Its install.sh or [build] would rebuild a checkout the site
        # manages by hand.  Nothing to do is the install asked for.
        repo_dir = GIT_BASE / entry.name
        sha = _short_head(repo_dir) if repo_dir.exists() else None
        print(f"  {local.note(entry.name, sha)} — not installed by sigmond")
        return True

    repo_dir = clone_repo(entry, pull_if_exists=pull, ref=entry.pin)
    _clone_source_only_deps(entry, catalog, dry_run=dry_run)
    script = find_install_script(entry, repo_dir)
    if script is None:
        # No install.sh anywhere — fall back to a deploy.toml-driven install:
        # its [build].steps, then the link steps and systemd enables below.
        # Only counts as success if the deploy.toml actually defined something
        # to do.
        deploy = repo_dir / 'deploy.toml'
        if not deploy.exists():
            print(f"[err] {entry.name}: no install_script and no deploy.toml in {repo_dir}",
                  file=sys.stderr)
            return False
        # ⛔ The build runs HERE and only here — in the branch where nothing
        # else builds the client.  hf-timestd, wspr-recorder, psk-recorder and
        # meteor-scatter also declare [build].steps, and all four ship an
        # install.sh that already does that work; running their steps a second
        # time on every install would cost minutes and gain nothing.  A client
        # that grows an install.sh later stops running them, which is right:
        # its script owns the build from that point.
        ok, build_msgs = run_deploy_build_steps(repo_dir, dry_run=dry_run)
        for msg in build_msgs:
            print(msg)
        if not ok:
            print(f"[err] {entry.name}: deploy.toml [build] steps failed — "
                  f"refusing to report an install that did not build",
                  file=sys.stderr)
            return False
    else:
        ok = run_install_script(entry, repo_dir, dry_run=dry_run, yes=yes)
    # Apply any deploy.toml link steps not covered by install.sh (idempotent).
    link_msgs = apply_deploy_toml_links(repo_dir, dry_run=dry_run)
    reload_needed = False
    if link_msgs:
        for msg in link_msgs:
            print(msg)
        # Reload systemd if we wrote any new unit files.
        if not dry_run and any('/etc/systemd' in m for m in link_msgs
                               if not m.startswith('  warning')):
            reload_needed = True

    # ⛔ Hold radiod's consumers until a LAN that can carry multicast exists.
    #
    # network-online.target can come true while loopback is still the only
    # multicast-capable interface.  A recorder started then joins a group that
    # reaches nobody, sees no packets, and reports perfect health — a station
    # that boots, looks right, and records nothing.  ka9q-radio ships
    # wait-for-lan and lan.target for exactly this, and radiod's own unit
    # already waits; its Wants= on our units pulls them in but orders nothing,
    # so the consumers could still start first.
    #
    # Only components that actually talk to radiod need it, hence the catalog
    # check — a decode-only host should not run wait-for-lan at all.
    if 'ka9q-radio' in (getattr(entry, 'requires', None) or ()):
        try:
            from sigmond.lan_order import ensure_lan_ordering
            from sigmond.lifecycle import resolve_units
            unit_names = [u.unit for u in resolve_units([entry.name], [entry.name])]
            lan_msgs = ensure_lan_ordering(unit_names, dry_run=dry_run)
            for msg in lan_msgs:
                print(msg)
            if lan_msgs and not dry_run:
                reload_needed = True
        except Exception as exc:
            # Never fail an install over the ordering hint; say so and move on.
            print(f"  warning: could not order {entry.name} after lan.target: "
                  f"{type(exc).__name__}: {exc}")

    if reload_needed:
        subprocess.run(['systemctl', 'daemon-reload'], capture_output=True)
    # No enabling here: an installed client is not yet a configured one.
    # Its units are enabled (and its timers started) when `smd config init`
    # succeeds, or by `smd apply`.  Enabling at install let the next
    # `smd start` start services whose config or service user did not
    # exist yet (v3.91 nested test, 2026-11-13: timestd-core-recorder with
    # no timestd-config.toml, station-web before its stationweb user).
    return ok
