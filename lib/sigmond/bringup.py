"""Bring-up orchestration engine (install-orchestration design, Phase B).

Turns a catalog ``Profile`` into an ordered, conditional sequence of bring-up
``Step``s — install -> per-client config interview -> background FFT wisdom ->
start, with checkpoints between.  Plan-building (:func:`build_plan`) is pure and
unit-testable; execution lives in ``smd`` (``cmd_bringup``) so this module stays
free of subprocess/TTY/root concerns and the TUI can render a plan before running
it.

See docs/install-orchestration-design.md for the staged model this implements.
"""
from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

# FFT wisdom artifact radiod imports at startup; Stage 4 waits on it (local).
WISDOM_FILE = Path('/etc/fftw/wisdomf')

# Settle inserted after each radiod-bound client starts, so it finishes
# provisioning its channels before the next client contends for radiod's
# control plane.  Simultaneous provisioning starves radiod and yields 0
# channels (see docs/install-orchestration-design.md / greenfield notes).
CLIENT_STAGGER_S = 20

# Stage labels (also the progress-group headers the executor prints).
# How long a FIRST bring-up waits for the RX-888 to appear before giving up.
# Measured worst case: AI6VN 2026-10-23 took over three minutes from the gate
# running to the card being usable, on a VM with passed-through USB and a hub
# needing a link blip.  240 s covers that with margin; see the gate step below
# for why the first boot is the worst case and why waiting is the cheap side
# of the trade.
RX888_FIRSTBOOT_WAIT_S = 240


# The shared sink, group-writable for every writer (sigmond#42).  Bring-up
# runs it before any install; `smd align` runs it on a radiod-only host
# before hs-uploader's install.sh, which then names this file in its
# /etc/hs-uploader/sink.toml.  Idempotent; repairs a raced file too.
SINK_PATH = Path('/var/lib/sigmond/sink.db')


def provision_sink(path: Path = SINK_PATH, *, group: str = 'sigmond',
                   gid: Optional[int] = None,
                   fchown=os.fchown) -> tuple:
    """Make ``path`` a 0664 root:<group> regular file in a 2775
    root:<group> directory.  Returns (ok, message); never raises.

    The directory is group-writable, so a group member can plant a symlink
    or hard link where sink.db belongs; a chgrp/chmod by path would then
    hand its target (/etc/shadow) to the group.  So: the directory is
    opened O_NOFOLLOW, the file O_NOFOLLOW relative to it (O_CREAT|O_EXCL
    when absent), and only a regular file with one link is changed,
    through its descriptor.  No sticky bit: sink writers of different
    users delete one another's SQLite journals there."""
    import grp
    path = Path(path)
    if gid is None:
        try:
            gid = grp.getgrnam(group).gr_gid
        except KeyError:
            return False, f'no group {group!r}; {path} not provisioned'
    d = path.parent
    try:
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.mkdir(d, 0o2775)
        except FileExistsError:
            pass
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        return False, f'{d}: not a plain directory ({exc}); refused'
    try:
        fchown(dfd, 0, gid)
        os.fchmod(dfd, 0o2775)
        try:
            fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_EXCL
                         | os.O_NOFOLLOW, 0o664, dir_fd=dfd)
        except FileExistsError:
            try:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW
                             | os.O_NONBLOCK, dir_fd=dfd)
            except OSError as exc:
                return False, (f'{path} is a symlink or cannot be opened '
                               f'({exc}); refused, nothing changed')
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                return False, f'{path} is not a regular file; refused'
            if st.st_nlink != 1:
                return False, (f'{path} has {st.st_nlink} hard links; '
                               f'refused, nothing changed')
            fchown(fd, 0, gid)
            os.fchmod(fd, 0o664)
        finally:
            os.close(fd)
    except OSError as exc:
        return False, f'{path}: {exc}'
    finally:
        os.close(dfd)
    return True, f'{path}: 0664 root:{group}'


def provision_sink_main() -> int:
    ok, msg = provision_sink()
    print(('provision sink: ' if ok else 'provision sink: REFUSED: ') + msg,
          file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


# Bring-up runs steps as argv: run the helper in this interpreter, with this
# checkout's lib on the path.  -I (isolated): the step runs as root, so no
# cwd, user site-packages or PYTHON* variable may put a module ahead of it.
SINK_PROVISION_ARGV = [sys.executable, '-I', '-c',
                       f'import sys; sys.path.insert(0, {str(Path(__file__).resolve().parents[1])!r}); '
                       'from sigmond.bringup import provision_sink_main; '
                       'sys.exit(provision_sink_main())']

STAGE1 = 'Stage 1 — radiod + host tuning'
STAGE2 = 'Stage 2 — hf-timestd (timing authority)'
STAGE3A = 'Stage 3a — radiod-bound clients'
STAGE3B = 'Stage 3b — independent clients'
STAGE4 = 'Stage 4 — start + verify'

# hf-timestd gets its own stage (timing authority, before consumers); the
# independent set runs on the 3b track.  Both are therefore skipped by the
# radiod-bound 3a loop.
#
# ⛔ INDEPENDENT MEANS "DOES NOT USE RADIOD", AND THAT DECIDES WHEN IT STARTS.
# rob, 2026-09-30: "the ones independent of radiod should start as soon as the
# VM is up ... only things that use the radio services" wait for it.
#
#   mag-recorder    talks to an RM3100 over a USB I2C adapter
#   station-web     serves reports and documentation off the filesystem
#   hamsci-physics  post-processes files already on disk (timer-driven)
#   gmag-webui      the magnetometer dashboard; reads mag-recorder's feed
#   frc-contesting  the FRC dashboard; reads the spot sink (its waterfall asks
#                   radiod for a channel only while someone watches it)
#
# ⛔ gmag-webui was found still staggered by RUNNING the new plan on a live
# station, not by reading it: it is not in the profile's `clients` tuple (it
# arrives via the catalog), so a static read of the plan missed it.  It is the
# magnetometer page -- the exact thing the operator is waiting on -- and it
# touches radiod not at all.
#
# None of them opens a radiod channel, so none of them can starve radiod's
# control plane -- which is the ONLY thing CLIENT_STAGGER_S protects.  They
# were nevertheless queued behind the whole staggered set, because the start
# phase was one flat ordered list.  On a dasi2 install that is four staggered
# clients plus a wait-for-streaming ahead of them: rob watched a healthy
# station show no station-web and no magnetometer for about fifteen minutes
# after radiod was up, with nothing wrong (v3.63, AI6VN-PM, 2026-09-30).
#
# ⚠ gpsdo-monitor and igmp-querier are NOT here on purpose.  They look
# independent and are not: radiod's transport is multicast (igmp-querier) and
# its sample clock is disciplined against the GPSDO.  They belong to the
# radiod stack and start with it.
_TIMING_AUTHORITY = 'hf-timestd'
_INDEPENDENT = frozenset({'mag-recorder', 'station-web', 'hamsci-physics',
                          'gmag-webui', 'frc-contesting'})

# Components that exist only for a device on this machine's USB.  With the
# device absent (named in `dormant`) they install DORMANT: installed,
# enabled=false in topology, units stopped and disabled -- the device
# decides, whatever the profile says.
#
# gpsdo-monitor joined them for v3.94 (bare-metal run 2, 2026-11-21).  Its
# older treatment -- enabled in topology, skipped by `smd start` -- left
# topology ON with the units OFF, which `smd check` reads as "enabled in
# topology but not running"; and with no SDR it rode the deferred radio half,
# where its own install.sh started it with topology OFF ("runs but topology
# does not enable it").  Either way not consistent.  The GPSDO arriving later
# lights it the same way as a magnetometer: `smd adopt` (cmd_start enables a
# named component), or the next bring-up, which finds the GPSDO and enables it.
_SENSOR_ONLY = frozenset({'mag-recorder', 'gmag-webui', 'gpsdo-monitor'})

# The plan label for a dormant component's disable step.
_NO_DEVICE = {'gpsdo-monitor': 'no GPSDO'}

# Clients that take a per-reporter instance (`<client>@<reporter-id>`).  When a
# reporter id is supplied, bring-up creates + enables the instance instead of
# starting a base-config unit.  wspr-recorder, psk-recorder, and
# meteor-scatter all seed a complete per-instance config from their shared
# config (the [[radiod]] block + bands), so `<client>@<reporter>` runs
# directly (sigmond#16; meteor-scatter field-validated on AC0G-B4
# 2026-07-29/30).  (Multi-radiod *source selection* for psk via `sources
# apply` is still deferred, but irrelevant to the single-radiod
# reporter-keyed path bring-up uses.)
_REPORTER_KEYED = frozenset({'wspr-recorder', 'psk-recorder', 'meteor-scatter'})
# Clients with no shared config: `config init` writes one receiver's file and
# refuses without an instance (chirp-recorder: "no instance: pass --instance or
# set SIGMOND_INSTANCE").  Bring-up configures them once per reporter instead
# of once per client.  The step may fail: chirp-recorder refuses a receiver
# with no CODAR transmitter in range, or one whose reporter id differs from
# the station's (STATION_REPORTER_ID); the station runs on without it, and
# `smd config init chirp-recorder <KEY> --non-interactive` retries.
_CONFIG_PER_RECEIVER = frozenset({'chirp-recorder'})


@dataclass
class Step:
    """One bring-up action.  ``argv`` is what the executor runs (an ``smd`` or
    ``systemctl`` invocation); empty for ``note``/``wait-wisdom`` steps that the
    executor handles specially."""
    stage: str
    label: str
    kind: str                       # install|config|tune|wisdom|start|checkpoint|note|wait-wisdom|wait-streaming
    argv: list = field(default_factory=list)
    hard: bool = False              # checkpoint: abort the run on failure
    background: bool = False         # fire-and-don't-wait
    check: str = ''                 # checkpoint probe id (see executor._probe)
    settle_s: int = 0               # executor sleeps this long after the step
    may_fail: bool = False          # non-fatal BY DESIGN: a non-zero exit is not
                                    # a failed bring-up (e.g. sdr-recover on a
                                    # hub that cannot switch power)


@dataclass
class Plan:
    profile: str
    local_radiod: bool
    # (status_dns, reporter_id) per kept remote radiod; empty on a local host.
    remote_radiods: tuple = ()
    steps: list = field(default_factory=list)
    # True when the plan defers the radio half because no SDR was on the bus.
    # The executor then exits PARTIAL (rc 3), never "done" -- see build_plan.
    sdr_absent: bool = False
    # True when Stage 4 holds uploads before the manifest step; the executor
    # then offers the release at the end of a COMPLETE run.
    hold_uploads: bool = False


UPLOAD_HOLD_REASON = 'first install from the repos: held until checks pass'


def should_hold_uploads(coordination_path=None, root: str = '/') -> bool:
    """A repo install's first bring-up holds uploads; nothing else does.

    Michael, 2026-11-05: a first install sends nothing but the heartbeat until
    the final validate passes and the operator lets uploads go (meanwhile the
    clients keep FT8 spots one hour, WSPR spots 24 hours), so no bench
    spots and no spots under a wrong call leave by surprise.  The appliance
    image arrives uploading and keeps that.  An existing [uploads] block means
    someone already decided (an operator's release, or the hold this very rule
    wrote on a first run), so a re-run never re-holds.

    A first install also has no hs-uploader yet.  A repo-install station that
    uploads fine has no [uploads] block either, and keying on the block alone
    held it on its next `smd bringup` (final review I3, 2026-11-05).
    """
    from .coordination import load_coordination
    from .paths import COORDINATION_PATH
    from .provenance import is_appliance_install
    from .uploader_manifest import hs_uploader_installed
    if is_appliance_install(root):
        return False
    if hs_uploader_installed(root):
        return False
    coord = load_coordination(coordination_path or COORDINATION_PATH)
    return not coord.uploads.declared


def _instance_key(rid: str) -> str:
    """A reporter ID as its instance key (AC0G/B4 -> AC0G-B4)."""
    from .instance import instance_key
    try:
        return instance_key(rid)
    except ValueError:
        return rid


def _reporter_key(rid: str) -> str:
    """A reporter ID in storage form, for comparing spellings."""
    from .instance import parse_user_reporter_id
    try:
        return parse_user_reporter_id(rid)
    except ValueError:
        return rid


def _same_reporter(a: str, b: str) -> bool:
    return _reporter_key(a) == _reporter_key(b)


def planned_instances(*, local_radiod: bool, remote_entries,
                      local_receivers, reporter, receivers_declared: bool) -> list:
    """The (reporter, clients or None) instances bring-up will create.

    One per kept radiod, one per declared local receiver when there are
    several, else the single ``--reporter``.  ``None`` means every bound
    client.  ``build_plan`` and the capacity gate both read this."""
    if remote_entries and not local_radiod:
        instances = [(r, c) for _, r, c in remote_entries]
    else:
        if len(local_receivers) >= 2:
            instances = [(r, c) for _, r, c in local_receivers]
        elif reporter and (local_receivers or not receivers_declared):
            # A declared list names every instance; the bare --reporter
            # adds none it does not list.
            only = [c for _, r, c in local_receivers
                    if _same_reporter(r, reporter)]
            instances = [(reporter, only[0] if only else None)]
        else:
            instances = []
        instances += [(r, c) for _, r, c in remote_entries]
    return instances


def _receiver_apply_argv(smd: str, profile, skip) -> list:
    """Stage 1's `receiver apply`, naming the profile's reporter-keyed
    clients minus ``skip`` so a receiver with no ``clients`` binds only
    what this bring-up installs (ruling R14)."""
    names = sorted(c for c in profile.clients
                   if c in _REPORTER_KEYED and c not in skip)
    return [smd, 'admin', 'receiver', 'apply', '--clients', ','.join(names)]


def build_plan(profile, *, local_radiod: bool,
               remote_radiods=(),
               timing_radiod: str = '',
               smd: str = 'smd', with_optional: bool = False,
               non_interactive: bool = False, skip=frozenset(),
               dormant=frozenset(), no_config=frozenset(),
               reporter: Optional[str] = None,
               sdr_absent: bool = False,
               hold_uploads: bool = False,
               receivers_declared: bool = False,
               local_receivers=(),
               local_only=frozenset(),
               release_list: Optional[str] = None,
               already_enabled=frozenset()) -> Plan:
    """Pure: a profile + radiod locality -> the ordered Step list.

    ``local_radiod`` gates the entire radiod stack (infra, ka9q-radio, tuning,
    radiod config, FFT wisdom).  When False the host binds a remote radiod and
    none of that — nor the wisdom wait — applies.  ``mag-recorder`` is emitted
    on the independent 3b track regardless of locality.

    ``dormant`` names hardware-gated components whose device is absent.  The
    device-only ones (_SENSOR_ONLY: mag-recorder, gmag-webui, gpsdo-monitor)
    install DORMANT: off in topology, units stopped and disabled, never named
    to a start.  Any other dormant component still installs + configures +
    enables, with a SOFT "configured" checkpoint, so a config step that can't
    fully complete without the device doesn't abort the whole bring-up
    (docs/install-redesign.md §3).  Distinct from ``skip`` (excluded entirely).

    ``no_config`` names components with NO config contract — a Deno app or a
    static server, not a contract-conformant client.  They install, enable and
    start like anything else, but get no config interview and no ``configured:``
    checkpoint, because neither can succeed: there is nothing to interview and
    no config for the probe to find.  ``ka9q-web`` has always had this
    treatment implicitly, by sitting in ``local_radiod_infra`` rather than in
    ``clients``; ``gmag-webui`` sits in ``clients`` and needs it named.

    ``sdr_absent`` (local radiod only) means no SDR was on the USB bus when
    bring-up began.  mjh, 2026-10-04, from Fargo: never write "done" when not
    done; offer an abort, but by default carry on without the radio.  So the
    plan still INSTALLS everything, and runs the independent track whole, but
    defers every step that needs radiod's configuration: radiod's own config
    and its hard checkpoint, host tuning (``smd apply`` starts radiod), FFT
    wisdom, the ka9q-web unit, every radiod-bound client's config, instance
    and upload flag, the streaming waits and the radiod-bound starts.  The
    radio half is installed WITHOUT enabling it in topology, so Stage 4's
    catch-all ``smd start`` cannot start a recorder that has no config.  The
    plan is marked partial; re-running bring-up once the card is present
    (firstrun does that on its arrival) completes it.

    ``remote_radiods`` (client host only) lists each kept radiod as
    ``(status_dns, reporter_id)``, from discovery or ``--remote-radiod``
    (spec 4.4).  Stage 1 binds each one (`smd admin sources bind`) before any
    client is configured, and the reporter-keyed clients get one instance
    per radiod, named by its reporter ID.  hf-timestd has no per-radiod
    instance: with one radiod it binds to it; with several, to
    ``timing_radiod`` alone, and with none named it installs but stays idle.

    ``receivers_declared`` says site-profile.toml carries a ``[[receiver]]``
    list.  Stage 1 then binds every receiver with ONE ``smd admin receiver
    apply`` (in place of the per-pair ``sources bind`` steps), and a hard
    checkpoint holds every declared instance to its own radiod.  Entries of
    ``remote_radiods`` may then carry a third item, the receiver's clients.
    ``local_receivers`` holds ``(status_dns, reporter_id, clients)`` for the
    receivers on this host's own radiods; with two or more, the instance
    loops run over them instead of ``reporter``.  ``local_only`` names the
    reporter IDs whose instances get ``config upload ... --off`` (receivers
    that do not upload, such as one sharing another's antenna).

    ``already_enabled`` names the components topology enabled before this
    run (cmd_bringup reads it).  A deferred one of those is left as it is:
    a hand re-run while an established station's RX888 is off the bus must
    not switch its radio stack off, since nothing would switch it back on.
    None means topology could not be read: then nothing is disabled.

    ``release_list`` (an absolute path, `smd bringup --release-list`) is
    appended as ``--release-list <path>`` to every ``smd install`` step, so
    each install checks out the commits that list names.  None leaves the
    plan exactly as it was.
    """
    deferring = bool(sdr_absent and local_radiod)
    # (status_dns, reporter_id, clients or None); None means every bound client.
    remote_entries = (tuple((str(e[0]), str(e[1]),
                             tuple(e[2]) if len(e) > 2 else None)
                            for e in remote_radiods)
                      if (not local_radiod or receivers_declared) else ())
    remote_radiods = tuple((d, r) for d, r, _ in remote_entries)
    local_receivers = tuple((str(d), str(r), tuple(c))
                            for d, r, c in local_receivers)
    instances = planned_instances(
        local_radiod=local_radiod, remote_entries=remote_entries,
        local_receivers=local_receivers, reporter=reporter,
        receivers_declared=receivers_declared)
    reporters = [r for r, _ in instances]

    def reporters_for(client: str) -> list:
        return [r for r, c in instances if c is None or client in c]

    off_keys = {_reporter_key(r) for r in local_only}
    # Timing follows the remote radiods only on a host with none of its own.
    # One radiod counts once, however many receivers listen to it.
    by_dns: dict = {}
    for d, r in (remote_radiods if not local_radiod else ()):
        by_dns.setdefault(d.lower(), (d, r))
    timing_pool = tuple(by_dns.values())
    if len(timing_pool) == 1:
        timing_dns = timing_pool[0][0]
    else:
        timing_dns = next((d for d, _ in timing_pool
                           if d.lower() == (timing_radiod or '').lower()), '')
    # AC0G-B2 (spec 4.4, Michael 2026-11-05): with several radiods and none
    # named for timing, hf-timestd installs but stays idle, and says so.
    timing_idle = bool(timing_pool) and not timing_dns
    # A profile with no clients brings up a radiod-only host: radiod for its
    # SDRs, published on the LAN (ttl=1) for a decoder host elsewhere.  It
    # gets Stage 1 and the radiod starts, and ends on a hard check that each
    # radiod is running and its status name resolves.  No sink, no clients,
    # no uploader, no site-profile render, no cpu-affinity: nothing here
    # decodes or uploads.  Keyed on the profile's shape, not its name, so an
    # operator's own clientless profile behaves the same.
    radiod_only = not profile.clients
    steps: list = []

    # Pre-create the shared SQLite sink with group-writable perms BEFORE any
    # component install: hs-uploader bootstraps during the install steps and,
    # if it wins the creation race, leaves a 0-byte 0644 sink.db that the
    # recorder users (group sigmond) can't write — every decode then drops
    # silently while all health checks stay green (sigmond#42; hit live on
    # the B4 appliance bring-up 2026-07-27).  chmod/chgrp run unconditionally
    # so a previously-raced file is repaired too.  Idempotent.
    if not radiod_only:
        steps.append(Step(STAGE1, 'provision shared sink.db (group-writable, '
                                  'pre-empts writer race — sigmond#42)', 'tune',
                          argv=SINK_PROVISION_ARGV))

    activated: list = []    # components this plan enables (start-eligible)
    deferred: list = []     # radio half installed --no-enable (no SDR)

    def install(stage: str, comp: str, enable: bool = True,
                why: str = 'radio deferred') -> None:
        # Enable in topology BEFORE installing.  `smd install --components` builds
        # the component but does NOT flip topology `enabled=true` (only
        # `smd install --profile` does, via set_component_enabled).  Without this
        # the whole station stays `enabled=false`: `smd status`/`validate` see
        # nothing "declared" and the Stage-4 `smd start` steps have nothing to
        # start (radiod is left disabled/inactive).  `smd enable` is idempotent,
        # so re-running bring-up is a no-op here.
        if comp in _SENSOR_ONLY and comp in dormant:
            # No sensor on the bus.  Build it, leave it OUT of topology (an
            # image may ship enabled=true, so say so explicitly), start
            # nothing.  `smd enable <comp>` lights it once the sensor is there.
            steps.append(Step(stage, f'install {comp}',
                              'install',
                              argv=[smd, 'install', '--components', comp, '--yes',
                                    '--no-enable', '--no-pull']))
            steps.append(Step(stage, f'disable {comp} (DORMANT — '
                                     f'{_NO_DEVICE.get(comp, "no sensor")})',
                              'tune', argv=[smd, 'disable', comp]))
            return
        if not enable:
            # Deferred radio half (no SDR): build it, leave it disabled, so no
            # catch-all start can launch it before it is configured.
            deferred.append(comp)
            steps.append(Step(stage, f'install {comp} (not enabled — {why})',
                              'install',
                              argv=[smd, 'install', '--components', comp, '--yes',
                                    '--no-enable', '--no-pull']))
            return
        activated.append(comp)
        steps.append(Step(stage, f'enable {comp}', 'enable',
                          argv=[smd, 'enable', comp]))
        # --no-pull: install the checkout the image shipped at its manifest
        # pin, never a fresh origin/main (v3.82 row 1).
        steps.append(Step(stage, f'install {comp}', 'install',
                          argv=[smd, 'install', '--components', comp, '--yes',
                                '--no-pull']))

    def configure(stage: str, client: str) -> None:
        argv = [smd, 'config', 'init', client]
        label = f'configure {client}'
        # Client config interviews default to --non-interactive: each client's
        # own wizard (e.g. psk-recorder's whiptail) can't render/read input
        # inside bring-up's nested terminal, and sigmond already supplies the
        # essentials (callsign / grid / radiod) via the env — the operator
        # fine-tunes later with `smd config edit <client>`.  radiod is the
        # exception: it's sigmond's own inline text wizard (works here, and the
        # operator sets the antenna), so it stays interactive unless the whole
        # bring-up was invoked with --non-interactive.
        # ...and also when there is no terminal to interview on.  Without
        # this the radiod step exits 2 in any non-TTY bring-up and the station
        # ends up with NO radiod instance at all — which is strictly worse
        # than defaults the operator refines later with `smd config edit
        # radiod` (AI6VN, v3.40, 2026-09-17: fresh install, bring-up run over
        # ssh, "step exited 2: smd config init radiod", zero radiod@ units).
        if non_interactive or client != 'radiod' or not sys.stdin.isatty():
            argv.append('--non-interactive')
        if non_interactive:
            label += ' (non-interactive)'
        if client == 'radiod' and radiod_only:
            # Published on the LAN: the decoder host is another machine.
            argv += ['--ttl', '1']
        steps.append(Step(stage, label, 'config', argv=argv))

    def checkpoint(stage: str, label: str, check: str, hard: bool = False) -> None:
        steps.append(Step(stage, f'checkpoint: {label}', 'checkpoint',
                          check=check, hard=hard))

    # --- Stage 1: radiod stack (local only) ---
    if deferring:
        steps.append(Step(STAGE1, 'NO SDR on the USB bus — installing the radiod '
                                  'stack but deferring its configuration, host '
                                  'tuning, FFT wisdom and every radiod-bound '
                                  'client until the SDR appears', 'note'))
        for infra in profile.local_radiod_infra:
            if infra in skip:
                continue
            install(STAGE1, infra, enable=False)
        install(STAGE1, 'ka9q-radio', enable=False)
        if with_optional:
            for opt in profile.optional:
                install(STAGE1, opt, enable=False)
    elif local_radiod:
        for infra in profile.local_radiod_infra:
            if infra in skip:           # hardware-gated infra absent (e.g. no GPSDO)
                continue
            install(STAGE1, infra)
        install(STAGE1, 'ka9q-radio')
        # ⛔ A failed radiod install ends the run HERE.  Everything after it
        # (radiod config, wisdom, every radiod-bound client) presumes a radiod
        # binary.  sigma, the first bare-metal repo install (2026-11-04): the
        # ka9q-radio pin was missing from a shallow clone, the install step
        # retried and gave up, and bring-up ran another 20 minutes starting
        # clients against a radiod that did not exist, reporting each failure
        # one at a time.  The cause was one line near the top of the log.
        checkpoint(STAGE1, 'radiod installed', check='radiod-installed', hard=True)
        if with_optional:
            for opt in profile.optional:
                install(STAGE1, opt)
        # The RX-888 must be on the bus before `configure radiod`, not merely
        # before radiod STARTS: config init probes the USB bus to detect the
        # SDR, and a miss there fails the hard 'radiod configured' checkpoint
        # below and aborts the whole bring-up.  Placing this in stage 4 (as it
        # first was) is useless -- bring-up never gets that far.
        #
        # AI6VN, v3.42, 2026-09-17: the card was NOT latched, it was not ready
        # yet.  An RX-888 enumerates first as its FX3 bootloader and only
        # becomes 04b4:00f1 once firmware is loaded, and bring-up installs
        # that firmware and reloads udev EARLIER IN THIS SAME RUN -- so the
        # card appeared moments after config init had already given up.  The
        # gate therefore waits for the card before resorting to a port reset.
        #
        # Non-fatal by design: a station with no local card, or a hub that
        # cannot switch power, still brings up everything else.
        # ⛔ WAIT FAR LONGER THAN THE ROUTINE DEFAULT.  sdr-recover's 60 s is
        # right for a recovery run on a settled station; a FIRST boot is the
        # worst case there is for card timing, and the two compound:
        #   - the FX3 firmware was installed moments ago in this same run,
        #   - udev was reloaded in this same run,
        #   - a passed-through USB controller in a VM settles late,
        #   - and on a hub that does not follow the bootloader-to-SuperSpeed
        #     transition the card must ALSO be blipped by sdr-recover's timer
        #     before it is usable (see promote_link()).
        # AI6VN, v3.78 greenfield install 2026-10-23: the gate gave up, the
        # hard checkpoint failed with "/etc/radio: 0 radiod conf(s)", radiod
        # was never enabled, and the card was healthy on the bus minutes
        # later.  Re-running `smd bringup dasi2` by hand then worked first
        # time and wrote 10 configs -- nothing was wrong but the waiting.
        #
        # The cost of waiting is paid ONLY by a station whose card really is
        # absent, once, on its first boot.  The cost of not waiting is a
        # station that comes up with no radio at all and needs a human.
        steps.append(Step(STAGE1, 'ensure the RX-888 is on the bus (wait for a '
                                  'slow FX3, recover a latched card)', 'tune',
                          argv=['/usr/local/sbin/sigmond-sdr-recover',
                                '--ensure-present',
                                '--wait-seconds', str(RX888_FIRSTBOOT_WAIT_S)],
                          may_fail=True))
        configure(STAGE1, 'radiod')
        if radiod_only:
            # A conf already on disk (a host turned radiod-only, or one
            # configured before) keeps its ttl and iface: `configure radiod`
            # skips a configured host.  Edit them in place, every other line
            # untouched: ttl = 1, and the LAN iface where iface is lo or
            # absent.  A no-op on the conf `configure radiod` just wrote.
            steps.append(Step(STAGE1, 'publish radiod on the LAN (ttl = 1, '
                                      'LAN iface) in each existing conf',
                              'tune', argv=[smd, 'admin', 'radiod', 'publish']))
        # Tune AFTER `configure radiod`, never before: `smd apply` writes
        # per-INSTANCE affinity drop-ins and enables + starts any radiod
        # instance it finds, so running it pre-config acts on a stale or
        # pre-existing instance (a golden-image station carries one) before
        # the operator has even named the station — rob hit this live on the
        # first USB-image bring-up, 2026-07-25.  Configuration and naming
        # first; affinity/tuning applied to the configured result.
        steps.append(Step(STAGE1, 'apply host tuning (affinity / governor / rmem)',
                          'tune', argv=[smd, 'apply']))
        steps.append(Step(STAGE1, 'launch FFT wisdom planner', 'wisdom',
                          argv=['systemctl', 'start', '--no-block',
                                'sigmond-wisdom.service'], background=True))
        checkpoint(STAGE1, 'radiod configured', check='radiod-configured', hard=True)
        if receivers_declared:
            # The [[receiver]] list names each reporter's radiod; apply it
            # once the radiods exist and before any client is configured.
            # It binds only this profile's clients (ruling R14).
            steps.append(Step(STAGE1, 'bind receivers to local radiods',
                              'config',
                              argv=_receiver_apply_argv(smd, profile, skip)))
        web_here = ('ka9q-web' in profile.local_radiod_infra
                    or (radiod_only and with_optional
                        and 'ka9q-web' in profile.optional))
        if web_here and 'ka9q-web' not in skip:
            # ka9q-web builds with the Stage-1 infra above, but its unit-writer
            # refuses to install ka9q-web.service until coordination.env carries
            # SIGMOND_RADIOD_STATUS — which `configure radiod` only just wrote.
            # Re-run the (idempotent, sha-compared) install so the unit exists
            # before Stage 4 tries to start it; without this every greenfield
            # bring-up ends with "Unit ka9q-web.service not found".
            steps.append(Step(STAGE1, 'install ka9q-web unit (post-radiod-config)',
                              'install',
                              argv=[smd, 'install', '--components', 'ka9q-web',
                                    '--yes', '--no-pull']))
    else:
        dns = ', '.join(d for d, _ in remote_radiods) or 'auto-discover'
        steps.append(Step(STAGE1, f'using remote radiod ({dns}) — skipping radiod '
                          'stack, gpsdo-monitor, and FFT wisdom', 'note'))
        # AC0G-B2, 2026-11-05: a client-only host never ran `smd apply`, so
        # net.core.rmem_max stayed 208 KB against a 16 MB multicast floor.
        # Apply writes the rmem/usbfs tuning whatever radiod lives elsewhere.
        steps.append(Step(STAGE1, 'apply host tuning (rmem / usbfs)',
                          'tune', argv=[smd, 'apply'], may_fail=False))
        # AC0G-B2, 2026-11-04: the radiod's name reached only the note above,
        # so nothing recorded it and every client started on a template
        # radiod.  Bind each kept radiod before any client is configured:
        # `config init` then resolves its radiod from coordination.
        bound = [c for c in profile.clients
                 if c in _REPORTER_KEYED and c not in skip]
        if receivers_declared:
            # One writer: the declared list, applied as written (ruling R2).
            steps.append(Step(STAGE1, 'bind declared receivers', 'config',
                              argv=_receiver_apply_argv(smd, profile, skip)))
        for status_dns, rid in (() if receivers_declared else remote_radiods):
            argv = [smd, 'admin', 'sources', 'bind', status_dns,
                    '--reporter', rid, '--clients', ','.join(bound)]
            if status_dns == timing_dns:
                argv.append('--timing')
            steps.append(Step(STAGE1, f'bind radiod {status_dns} as {rid}',
                              'config', argv=argv))

    # --- Stage 2: hf-timestd (timing authority; radiod-bound) ---
    if (_TIMING_AUTHORITY in profile.clients and _TIMING_AUTHORITY not in skip
            and timing_idle):
        # Not enabled, so Stage 4's catch-all `smd start` leaves it alone.
        install(STAGE2, _TIMING_AUTHORITY, enable=False,
                why='no timing radiod named')
        steps.append(Step(STAGE2, 'hf-timestd installed but idle: name its '
                                  'radiod with --timing-radiod', 'note'))
    elif _TIMING_AUTHORITY in profile.clients and _TIMING_AUTHORITY not in skip:
        install(STAGE2, _TIMING_AUTHORITY, enable=not deferring)
        if _TIMING_AUTHORITY not in no_config and not deferring:
            configure(STAGE2, _TIMING_AUTHORITY)
            checkpoint(STAGE2, 'hf-timestd configured',
                       check=f'configured:{_TIMING_AUTHORITY}',
                       hard=_TIMING_AUTHORITY not in dormant)

    # --- Stage 3a: radiod-bound spot clients ---
    for client in profile.clients:
        if (client == _TIMING_AUTHORITY or client in _INDEPENDENT
                or client in skip):
            continue
        install(STAGE3A, client, enable=not deferring)
        if deferring:
            continue    # config, instance and upload flag need radiod's status
        # ⛔ Both of these guards were missing here while the Stage-3b loop
        # below carried them, and the two loops disagreeing IS the defect:
        # gmag-webui rides this track, so a Fargo station with no
        # magnetometer hard-aborted its whole bring-up on a dashboard it was
        # never going to use (AC0G-ND, 2026-09-02).  cmd_bringup had already
        # put it in `dormant`; this loop threw that away.
        if client in _CONFIG_PER_RECEIVER and client not in no_config:
            for rep_id in reporters_for(client):
                steps.append(Step(
                    STAGE3A, f'configure {client}@{rep_id}', 'config',
                    argv=[smd, 'config', 'init', client,
                          _instance_key(rep_id), '--non-interactive'],
                    may_fail=True))
        elif client not in no_config:
            configure(STAGE3A, client)
            checkpoint(STAGE3A, f'{client} configured',
                       check=f'configured:{client}',
                       hard=client not in dormant)
        # Create the per-reporter instance from the base config (status + bands
        # the config step just wrote).  `instance add` only scaffolds the files;
        # Stage 4 enables/starts it (staggered).  Without a reporter id the
        # client falls back to its base-config start.
        for rep_id in (reporters_for(client) if client in _REPORTER_KEYED
                       else []):
            # A changed reporter id already MOVED its instance: Stage 1's
            # `receiver apply` (above) runs plan_moves/apply_moves before
            # any instance is added here, so this never makes a second one.
            # --force makes re-add idempotent (create only missing files, leave
            # existing ones) so re-running bring-up doesn't error on an instance
            # that's already scaffolded.
            steps.append(Step(STAGE3A,
                              f'create reporter instance {client}@{rep_id}',
                              'enable',
                              argv=[smd, 'admin', 'instance', 'add', '--force',
                                    client, rep_id]))
            # Enable the instance's upstream upload.  `--on` alone writes the
            # server route (psk server-merge, meteor deposit): the rows ride
            # the wspr-recorder tar to wsprdaemon.org, which forwards them.
            # The site sink switch governs the tar.  Idempotent.
            # A receiver that does not upload (one sharing another's antenna)
            # gets --off, which takes no --via.
            if _reporter_key(rep_id) in off_keys:
                steps.append(Step(STAGE3A,
                                  f'keep {client}@{rep_id} local (no upload)',
                                  'config',
                                  argv=[smd, 'config', 'upload', client,
                                        rep_id, '--off']))
                continue
            steps.append(Step(STAGE3A,
                              f'enable upload {client}@{rep_id}',
                              'config',
                              argv=[smd, 'config', 'upload', client,
                                    rep_id, '--on']))

    # The instances made just above were seeded from each client's shared
    # config, whose radiod came from coordination, so on a host with several
    # radiods none of them names its own yet.  Render each instance's source
    # file (written by Stage 1's bind) into it before anything starts.
    if (remote_radiods or (receivers_declared and instances)) and not deferring:
        steps.append(Step(STAGE3A, 'render each instance\'s radiod into its '
                                   'config', 'tune',
                          argv=[smd, 'admin', 'sources', 'apply']))
        # ⛔ HARD, because the step above is not.  With several radiods
        # answering, the clients' config init writes a fabricated
        # rx888-status.local / my-rx888-status.local, and the "configured"
        # checkpoint passes against it (task 7 review, 2026-11-05).  If
        # `sources apply` failed, every instance would start on that name.
        pairs = [f'{c}@{r}' for c in profile.clients
                 if c in _REPORTER_KEYED and c not in skip
                 for r in reporters_for(c)]
        if pairs:
            checkpoint(STAGE3A, 'every instance names its own radiod',
                       check='instances-bound:' + ','.join(pairs), hard=True)

    # Provision the shared hs-uploader watermark dir.  Recorder units list
    # /var/lib/hs-uploader in ReadWritePaths under ProtectSystem=strict, so it
    # MUST exist before they start or systemd aborts the sandbox with
    # 226/NAMESPACE.  It's normally created by hs-uploader/install.sh, which
    # bring-up doesn't invoke (hs-uploader is a source-only sibling), so create
    # it here — root:sigmond, setgid + group-writable like /var/lib/sigmond, so
    # every HamSCI recorder user (in the sigmond group) can write.  `install -d`
    # is idempotent.
    #
    # ⛔ AHEAD OF STAGE 3b, because that stage now STARTS clients as it installs
    # them.  While every start lived in Stage 4 this sat comfortably above them;
    # moving the independents earlier moved them above this, and mag-recorder
    # would have hit 226/NAMESPACE on a directory nothing had created yet.
    # Cheap enough to be unconditional: it is one idempotent `install -d`.
    if not radiod_only:
        steps.append(Step(STAGE3B, 'provision shared hs-uploader watermark dir',
                          'tune',
                          argv=['install', '-d', '-m', '2775', '-o', 'root',
                                '-g', 'sigmond', '/var/lib/hs-uploader']))

    # --- Stage 3b: independent clients (no radiod, no wisdom wait) ---
    for client in profile.clients:
        if client in _INDEPENDENT and client not in skip:
            install(STAGE3B, client)
            if client not in no_config:
                configure(STAGE3B, client)
                # Soft checkpoint for a dormant (hardware-absent) client: its
                # config step may not fully complete without the device, and
                # that must not abort the bring-up — it lights up when the
                # hardware is attached.
                checkpoint(STAGE3B, f'{client} configured',
                           check=f'configured:{client}',
                           hard=client not in dormant)
            # ⛔ START IT HERE, NOT IN STAGE 4.  Installed-and-configured is
            # everything this client needs; it uses no radiod, so there is
            # nothing left to wait for.  Deferring the start to Stage 4 made it
            # wait for EVERY remaining component to install first.
            #
            # Measured on a v3.64 first install (AI6VN-PM, 2026-10-01):
            #   station-web installed at log line 929, started at line 1196 --
            #   267 lines and ~5 minutes apart, idle the whole time.
            #   VM booted 00:23:43, station-web active 00:31:04 (+7m21).
            #
            # That matters because an operator reaching a station through its
            # RAC channels sees the tunnel come up long before the service
            # behind it does, so a working station reads as a broken one.
            # rob, 2026-10-01: "all my access is through the RAC channels ...
            # we want to optimise for the RAC channels to be available as soon
            # as possible."
            #
            # ⚠ Stage 4 still runs `smd start` over everything enabled, so a
            # client that fails here is retried there -- this is an EARLY start,
            # not the only one.
            if client in _SENSOR_ONLY and client in dormant:
                continue        # dormant: nothing to start until the sensor is there
            steps.append(Step(STAGE3B, f'start {client} (independent — no radiod)',
                              'start',
                              argv=[smd, 'start', '--components', client]))

    # ⛔ OFF IN TOPOLOGY MEANS STOPPED.  `--no-enable` only declines to enable
    # the deferred radio half; several of those components' own install.sh
    # enable and START their unit anyway (igmp-querier, gpsdo-monitor).  The
    # bare-metal v3.94 run (2026-11-21, no SDR) ended with both running while
    # topology had them off, and `smd check` failed it.  So stop and disable
    # what was deferred, once every install is done and before the manifest
    # renders.  The SDR's arrival re-runs bring-up (firstrun), whose full plan
    # enables each one and starts it (`smd start` re-enables a disabled unit).
    #
    # ⛔ ONLY WHAT THIS RUN BROUGHT.  A component topology already enabled is
    # an established station's radio stack, and a hand `smd bringup` while
    # its RX888 is off the bus (it drops off on ND and B4) must not switch it
    # off: firstrun re-runs only on its own marker, so nothing would switch
    # it back on (fix round 1, I1).  Unknown topology (None): disable nothing.
    newly = ([c for c in dict.fromkeys(deferred) if c not in already_enabled]
             if already_enabled is not None else [])
    if deferring and newly:
        steps.append(Step(STAGE4,
                          'stop + disable the deferred radio half (its '
                          'installs may have started it)', 'tune',
                          argv=[smd, 'disable', *newly]))

    if radiod_only:
        return _with_release_list(release_list, _radiod_only_stage4(
            profile, steps, local_radiod=local_radiod,
            deferring=deferring, skip=skip | _dormant_off(dormant),
            with_optional=with_optional, smd=smd,
            remote_radiods=remote_radiods))

    # Re-render the site profile now that stages 1-3 created every client's
    # config: this pushes the PSWS station/instrument ids from
    # site-profile.toml THROUGH into each recorder's own config file — the
    # earlier pre-config render could only seed coordination (the client
    # files didn't exist yet).  Quiet no-op on hosts without a site profile
    # (legacy prompt-driven identity) and idempotent otherwise.  MUST come
    # before the manifest step, which resolves {station_id}/{instrument_id}
    # from those client configs.
    steps.append(Step(STAGE4, 'render site profile (PSWS ids into client '
                              'configs)', 'tune',
                      argv=[smd, 'config', 'render', '--if-present']))

    # First install from the repos: hold uploads BEFORE the manifest step, so
    # the manifest renders heartbeat-only and nothing ships (spec 6.3).
    if hold_uploads:
        steps.append(Step(STAGE4, 'hold uploads until checks pass', 'tune',
                          argv=[smd, 'config', 'uploads', 'disable',
                                '--reason', UPLOAD_HOLD_REASON]))

    # Generate the single-host uploader manifest from each enabled client's
    # deploy.toml [[hs_uploader.pipeline]] declarations (identity substituted
    # from coordination + per-client configs), then enable + start the daemon.
    # Runs after clients are installed+configured (stages 1-3), so PSWS ids /
    # reporter ids exist; idempotent (a no-op restart when nothing changed).
    steps.append(Step(STAGE4, 'generate hs-uploader manifest + enable daemon',
                      'tune',
                      argv=[smd, 'admin', 'uploader', 'manifest',
                            '--write', '--enable']))

    # Heal any leftover legacy config before starting: a stale client config
    # from a prior install (e.g. the legacy `status_address` field) that
    # `config init` refused to overwrite would otherwise fail to load.  This
    # rewrites it to the canonical `status` schema and canonicalizes the radiod
    # identity in coordination.toml.  Idempotent — a no-op when nothing is
    # legacy, so it's harmless on a truly-clean host.
    steps.append(Step(STAGE4, 'migrate any legacy config to the canonical radiod '
                              'schema', 'tune',
                      argv=[smd, 'admin', 'radiod', 'migrate', '--yes']))

    # --- Stage 4: start, ORDERED so clients never provision against a cold
    # radiod.  radiod reaches systemd 'active' (forked) ~10 s — and on a cold
    # start up to ~3 min — before it logs 'rx888 running' (actually streaming);
    # a client started in that window provisions 0 channels.  So on a local
    # radiod: start the radiod stack, WAIT for streaming + a settle margin,
    # THEN start the radiod-bound clients staggered.  Independent clients (mag)
    # aren't gated on radiod.  A final idempotent `smd start` sweeps up anything
    # enabled-but-unstarted (e.g. inert rac stays inert). ---
    radiod_bound = [c for c in profile.clients
                    if c not in skip and c not in _INDEPENDENT
                    and not (timing_idle and c == _TIMING_AUTHORITY)]
    independent = [c for c in profile.clients
                   if c not in skip and c in _INDEPENDENT]

    # Independent clients already started in Stage 3b, the moment each was
    # installed and configured -- see the note there.  Stage 4's catch-all
    # `smd start` below still covers any that did not come up.

    if deferring:
        radiod_bound = []           # installed, not enabled, nothing to start
    elif local_radiod:
        steps.append(Step(STAGE4, 'wait for FFT wisdom before starting radiod',
                          'wait-wisdom'))
        # A dormant device client is left out: `smd start --components X`
        # enables X in topology, which would undo its Stage-1 disable.
        off = _dormant_off(dormant)
        radiod_stack = ['ka9q-radio'] + [i for i in profile.local_radiod_infra
                                         if i not in skip and i not in off]
        steps.append(Step(STAGE4, 'start radiod + local-radiod infra', 'start',
                          argv=[smd, 'start', '--components', ','.join(radiod_stack)]))
        steps.append(Step(STAGE4,
                          'wait for radiod streaming (rx888 running) + settle',
                          'wait-streaming'))

    for client in radiod_bound:
        if reporters and client in _REPORTER_KEYED:
            # `instance enable` does systemctl enable --now on the per-reporter
            # unit (wspr-recorder@<reporter>), so it both declares and starts it.
            for rep_id in reporters_for(client):
                steps.append(Step(STAGE4, f'start {client}@{rep_id} (staggered)',
                                  'start',
                                  argv=[smd, 'admin', 'instance', 'enable',
                                        client, rep_id],
                                  settle_s=CLIENT_STAGGER_S))
        else:
            steps.append(Step(STAGE4, f'start {client} (staggered)', 'start',
                              argv=[smd, 'start', '--components', client],
                              settle_s=CLIENT_STAGGER_S))
    if deferring:
        # ⛔ NOT a bare `smd start`.  --no-enable only declines to ENABLE the
        # radio half; it cannot disable what the image's topology already
        # enables, and the DASI golden VM ships hf-timestd, psk, meteor,
        # igmp-querier and ka9q-web enabled=true.  A bare catch-all then
        # started igmp-querier and failed on "Unit ka9q-web.service not found"
        # (v3.67 nested test, 2026-10-05 01:07Z) -- a red step in a partial
        # bring-up that had done exactly what it should.  So name what this
        # plan activated, and nothing it deferred.
        startable = [c for c in activated if c not in deferred]
        if startable:
            steps.append(Step(STAGE4, 'start the components this plan activated '
                                      '(radio half deferred)', 'start',
                              argv=[smd, 'start', '--components', ','.join(startable)]))
    else:
        steps.append(Step(STAGE4, 'start any remaining enabled components', 'start',
                          argv=[smd, 'start']))

    # hs-uploader burns its systemd start-limit during Stages 1-3: the
    # component install bootstraps the daemon before any client pipelines
    # exist, so it exits ("no pipelines built — nothing to do") and
    # crash-loops until systemd gives up.  Every later start then fails
    # with "Start request repeated too quickly" and the uploader stays
    # dead after an otherwise-green bring-up.  The manifest step above has
    # written the real pipelines by now — clear the failed state and
    # restart onto the final manifest.  Idempotent: reset-failed is a
    # no-op when healthy, restart just reloads.
    steps.append(Step(STAGE4, 'clear hs-uploader start-limit (pre-manifest '
                              'crash-loop)', 'start',
                      argv=['systemctl', 'reset-failed', 'hs-uploader.service']))
    # may_fail: a manifest with ZERO pipelines (uploads held and heartbeat
    # declined -- K3LR's state on 10-01) makes hs-uploader exit "nothing to
    # do" before READY, so the restart exits 1 on a station that is fine.
    # With failed steps now making a run INCOMPLETE (retry, retry, gave-up),
    # that would have condemned such a station on every boot.
    # try-restart, not restart: the manifest step above starts the daemon
    # itself when it succeeds.  When it fails (a failed probe or migrate),
    # it leaves the old manifest and the daemon as it found them, and its
    # non-zero exit already marks the run INCOMPLETE.  A plain restart here
    # would start a daemon that step left stopped (spec-key-split-v373
    # §5.2).
    steps.append(Step(STAGE4, 'restart hs-uploader on the final manifest',
                      'start',
                      argv=['systemctl', 'try-restart', 'hs-uploader.service'],
                      may_fail=True))

    # Now that every client is running, pin them OFF radiod's cache-pair (cores
    # 0-1).  Stage 1's `smd apply` writes the exclusion files but runs before the
    # clients exist and doesn't daemon-reexec the manager CPUAffinity, so without
    # this the recorders/web-api start on all cores, contend with radiod's USB
    # reader, and the RX888 FX3 overruns → 'rx888 has aborted' → radiod restart
    # cascade (cycle gaps, missing bands, out-of-order uploads, low output).
    # `cpu-affinity --apply` daemon-reexecs the exclusion + sets AllowedCPUs on
    # every running service; idempotent.
    if local_radiod and not deferring:
        steps.append(Step(STAGE4, 'reserve radiod cores (apply cache-pair CPU exclusion)',
                          'tune',
                          argv=[smd, 'admin', 'diag', 'cpu-affinity', '--apply']))
    checkpoint(STAGE4, 'final validate', check='validate')
    if deferring:
        steps.append(Step(STAGE4, 'PARTIAL — the radio half waits for the SDR; '
                                  'bring-up completes when it is plugged in '
                                  '(or run `smd bringup` again)', 'note'))

    return _with_release_list(release_list, Plan(
        profile=profile.name, local_radiod=local_radiod,
        remote_radiods=remote_radiods, steps=steps,
        sdr_absent=deferring, hold_uploads=hold_uploads))


def _dormant_off(dormant) -> frozenset:
    """The dormant components bring-up leaves off in topology (_SENSOR_ONLY)."""
    return frozenset(c for c in dormant if c in _SENSOR_ONLY)


def _with_release_list(release_list: Optional[str], plan: Plan) -> Plan:
    """Append ``--release-list <path>`` to each ``smd install`` step.
    ``argv[1] == 'install'`` marks one (``argv[0]`` is smd itself; the
    coreutils ``install -d`` step has 'install' at ``argv[0]``)."""
    if release_list:
        for step in plan.steps:
            if step.argv[1:2] == ['install']:
                step.argv = [*step.argv, '--release-list', release_list]
    return plan


def _radiod_only_stage4(profile, steps: list, *, local_radiod: bool,
                        deferring: bool, skip, with_optional: bool, smd: str,
                        remote_radiods: tuple) -> Plan:
    """Stage 4 of a clientless (radiod-only) plan: start radiod, prove it is
    published on the LAN, validate.  See build_plan."""
    if local_radiod and not deferring:
        steps.append(Step(STAGE4, 'wait for FFT wisdom before starting radiod',
                          'wait-wisdom'))
        # No catch-all `smd start` follows, so the chosen optional infra
        # (igmp-querier, ka9q-web) starts here with radiod.
        radiod_stack = ['ka9q-radio'] + [i for i in profile.local_radiod_infra
                                         if i not in skip]
        if with_optional:
            radiod_stack += [o for o in profile.optional
                             if o not in skip and o not in radiod_stack]
        steps.append(Step(STAGE4, 'start radiod + local-radiod infra', 'start',
                          argv=[smd, 'start', '--components', ','.join(radiod_stack)]))
        steps.append(Step(STAGE4,
                          'wait for radiod streaming (rx888 running) + settle',
                          'wait-streaming'))
        steps.append(Step(STAGE4, 'checkpoint: radiod published on the LAN',
                          'checkpoint', check='radiod-published', hard=True))
    steps.append(Step(STAGE4, 'checkpoint: final validate', 'checkpoint',
                      check='validate'))
    if deferring:
        steps.append(Step(STAGE4, 'PARTIAL — the radio half waits for the SDR; '
                                  'bring-up completes when it is plugged in '
                                  '(or run `smd bringup` again)', 'note'))
    return Plan(profile=profile.name, local_radiod=local_radiod,
                remote_radiods=remote_radiods, steps=steps,
                sdr_absent=deferring)
