"""`smd admin chirp convert|check|retire`: a receiver's codar-sounder
instance gains a chirp-recorder instance beside it, one night compares the
two, and codar-sounder then retires.  Convert is described here; check and
retire under "Task 22" below.

chirp-recorder replaces codar-sounder.  A station moves one receiver at a
time: convert starts chirp-recorder on the channels codar-sounder records,
both run side by side for at least one night, `check` compares their
arrivals, and `retire` stops codar-sounder (plan Task 22).  Nobody retires
codar-sounder by hand.

Convert takes these steps, in order:

1. `convert_targets` refuses an instance keyed by its radiod (the station
   has not run `smd admin instance split codar-sounder`), an instance whose
   reporter id differs from its key (a move `smd admin receiver apply`
   still owes), a receiver that already holds a chirp-recorder config, a
   state file it cannot trust, and a radiod-only host.
2. `chirp-recorder config init --from-codar` writes the receiver's config
   from codar-sounder's own file.
3. `chirp-recorder validate --json` reports the capacity admission on
   stdout.  It runs inside a transient scope (`systemd-run --scope`) that
   carries chirp-recorder@KEY's own MemoryMax, read with `systemctl show`:
   chirp-recorder refuses channels priced above 80 % of the memory.max of
   the cgroup it runs in, and from smd's cgroup ("max") that rule never
   applied.  AC0G-B4, 2026-12-13: convert admitted 26.251 MHz, then the
   unit (MemoryMax=4G) refused it at start.  A unit with no numeric
   MemoryMax runs validate bare.  When it refuses any channel, convert prints the reasons,
   removes the file step 2 wrote, and stops.  stderr carries the client's
   log lines; convert prints them and never parses them.
4. `hs-uploader sink set chirp-recorder fill`: chirp-recorder stores its
   rows and sends none during the side-by-side night.
5. Convert sets ``[component.chirp-recorder] enabled = true`` in topology
   itself (not through `smd enable`, which would also enable at boot every
   chirp-recorder unit it finds), and `smd admin uploader manifest --write`
   renders the pipelines of the clients topology enables.
6. The ``pin`` callback (bin/smd `_chirp_pin`) writes
   ``chirp-recorder@.service.d/smd-cpu-affinity.conf`` through the writer
   `smd apply` uses, so the unit stays off radiod's CPUs, and convert runs
   `systemctl daemon-reload` when the file changed.  Then
   `systemctl enable --now chirp-recorder@KEY.service`, then the state file
   `/var/lib/sigmond/chirp-migrate/KEY.json`, which Task 22 reads.
   (AC0G-B4, 2026-12-13: convert started the unit with no drop-in, and it
   ran on every CPU, radiod's fenced pair included.)

Any failure rolls back what this run did: it disables and stops the unit if
step 6 began, removes the config step 2 wrote, clears the topology flag if
this run set it, and renders the manifest again if step 5 rendered it.  The
sink switch stays at ``fill``: hs-uploader has no verb that removes a
switch, and with this run's unit gone no chirp-recorder rows come from this
receiver; the next convert sets it again.  The template's CPU drop-in
stays too: it holds what `smd apply` would write for it anyway.  So a second
run starts clean.
A receiver whose state file exists is done, and a second run does nothing.
codar-sounder is never stopped, restarted or edited here; radiod is never
touched.

Root and /var/lib/sigmond (root:sigmond 2775): the state directory is
reached by descriptor through `instance_move._open_private`, which refuses
a link, a foreign owner, or group or other write.  The state file is read
with O_NOFOLLOW and checked for owner and mode, and written as a fresh
O_EXCL temporary file renamed within that directory.  A lock file there
keeps two runs apart.  The config removal goes through a descriptor on
/etc/chirp-recorder after checking that only root can write it.

Every command runs through the injectable
``run(argv) -> (rc, stdout, stderr)``.  ``etc_root`` (or ``root``, standing
for ``/``) lets tests use a scratch tree.  Stdlib only.
"""
from __future__ import annotations

import fcntl
import json
import os
import secrets
import shutil
import stat
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from . import instance_move as _im
from .instance import (InvalidReporterId, display_reporter_id, instance_key,
                       parse_user_reporter_id, systemd_escape)
from .instance_move import JournalError, existing_instances
from .instance_split import (Step, config_radiods, config_reporter,
                             is_reporter_key, shared_config)

STATE_DIR = Path("/var/lib/sigmond/chirp-migrate")
#: Stands for ``/``.  `check` and `retire_steps` default to it; tests point
#: it at a scratch tree.
ROOT = Path("/")
CODAR = "codar-sounder"
CHIRP = "chirp-recorder"
SINK_REASON = "side by side with codar-sounder"
SINK_BY = "smd admin chirp convert"
_LOCK = ".lock"
#: What lifts the ``fill`` convert sets, named wherever a message leaves it.
LIFT_FILL = ("`smd admin chirp retire KEY` lifts it to upload after a passing "
             "check; by hand: hs-uploader sink set chirp-recorder upload "
             "--reason TEXT --by NAME")
_MANIFEST = ("smd", "admin", "uploader", "manifest", "--write")

#: The brief's step number for each phase, as `--dry-run` prints them.
BRIEF_STEP = {"config": 2, "validate": 3, "sink": 4, "topology": 5,
              "manifest": 5, "pin": 6, "start": 6, "state": 6}

#: ``pin(unit) -> (status, detail)``: keep ``unit``'s template off radiod's
#: CPUs.  status is "wrote" (the drop-in changed; convert reloads systemd),
#: "noop" (already in place), "skip" (no local radiod to keep off; the unit
#: starts unpinned) or "error" (convert stops and rolls back).
Pinner = Callable[[str], tuple]

# (argv, env=None) -> (rc, stdout, stderr); a 2-tuple (rc, output) is read
# as stdout alone.
Runner = Callable[..., tuple]

# Where each bare program name in a Step resolves when the real system runs
# it.  Steps keep the bare names so `--dry-run` reads as the brief writes it.
_PROGRAMS = {
    CHIRP: "/usr/local/bin/chirp-recorder",
    "smd": "/usr/local/bin/smd",
}


def default_run(argv, env: Optional[dict] = None) -> tuple:
    """Run one Step's argv; (rc, stdout, stderr).  hs-uploader runs through
    the daemon's own interpreter, as every hs-uploader call sigmond makes
    does."""
    import subprocess
    argv = list(argv)
    if argv and argv[0] == "systemd-run" and "--" in argv:
        # The program a scope wraps resolves as a bare Step program does.
        i = argv.index("--") + 1
        if i < len(argv) and argv[i] in _PROGRAMS:
            prog = _PROGRAMS[argv[i]]
            if not Path(prog).exists():
                prog = shutil.which(argv[i]) or prog
            argv[i] = prog
    try:
        if argv[0] == "hs-uploader":
            from .uploader_manifest import run_hs_uploader
            p = run_hs_uploader(argv[1:], timeout=60)
        else:
            prog = _PROGRAMS.get(argv[0])
            if prog and not Path(prog).exists():
                prog = shutil.which(argv[0]) or prog
            p = subprocess.run([prog or argv[0], *argv[1:]],
                               capture_output=True, text=True, check=False,
                               env=env, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        return 127, "", str(exc)
    return p.returncode, p.stdout or "", p.stderr or ""


def _call(run: Runner, argv) -> tuple:
    r = run(list(argv))
    if len(r) == 2:
        return r[0], r[1], ""
    return r[0], r[1], r[2]


class MigrateRefused(Exception):
    """A migration step that must not run; the verb prints it and exits 1.
    Task 22's `retire_steps` raises it too."""


class StateUnreadable(MigrateRefused):
    """The state directory exists but this user may not open it: a non-root
    `--dry-run` once root's 0700 directory stands."""


@dataclass(frozen=True)
class ConvertTarget:
    key: str              # AC0G-B4
    reporter_id: str      # AC0G/B4
    radiod: str           # b4-status.local
    codar_config: Path    # /etc/codar-sounder/AC0G-B4.toml


# --------------------------------------------------------------------------
# paths
# --------------------------------------------------------------------------

def _etc_of(t: ConvertTarget) -> Path:
    return Path(t.codar_config).parent.parent


def _real(etc_root: Path) -> bool:
    return Path(etc_root) == Path("/etc")


def state_path(etc_root: Path, key: str) -> Path:
    """`/var/lib/sigmond/chirp-migrate/<KEY>.json` beside ``etc_root``.
    For messages and tests; the code reaches the file by descriptor."""
    return Path(etc_root).parent / STATE_DIR.relative_to("/") / f"{key}.json"


def chirp_config(etc_root: Path, key: str) -> Path:
    return Path(etc_root) / CHIRP / f"{key}.toml"


def chirp_unit(key: str) -> str:
    return f"{CHIRP}@{systemd_escape(key)}.service"


def codar_unit(key: str) -> str:
    return f"{CODAR}@{systemd_escape(key)}.service"


def topology_path(etc_root: Path) -> Path:
    if _real(etc_root):
        from .paths import TOPOLOGY_PATH
        return TOPOLOGY_PATH
    return Path(etc_root) / "sigmond" / "topology.toml"


def _role_path(etc_root: Path) -> Path:
    from . import station_role
    if _real(etc_root):
        return station_role.ROLE_PATH
    return Path(etc_root) / "sigmond" / "station-role"


# --------------------------------------------------------------------------
# the state directory, by descriptor
# --------------------------------------------------------------------------

def _state_dir_fd(etc_root: Path, create: bool = False):
    """A descriptor on the state directory, or None when it is absent and
    ``create`` is off.  Raises MigrateRefused on a link, a foreign owner,
    or group or other write, and StateUnreadable when the caller may not
    open it (root's 0700 directory, opened by anyone else)."""
    var_root = Path(etc_root).parent / "var"
    where = state_path(etc_root, "").parent
    try:
        os.close(os.open(where, _im._DIR_FLAGS))
    except PermissionError:
        raise StateUnreadable(
            f"{where} is root's alone (mode 0700): run as root to read the "
            f"conversion state") from None
    except OSError:
        pass                  # absent, or a link: _open_private says which
    try:
        return _im._open_private(_im._sigmond_var(var_root), STATE_DIR.name,
                                 "migration state directory", create=create)
    except JournalError as exc:
        raise MigrateRefused(str(exc)) from None


def read_state(etc_root: Path, key: str) -> Optional[dict]:
    """The receiver's state, or None when it has none.  Raises
    MigrateRefused for a file it cannot trust: a link, not a regular file,
    not owned by root, writable by group or other, or not a state record
    for ``key``."""
    where = state_path(etc_root, key)
    dfd = _state_dir_fd(etc_root)
    if dfd is None:
        return None
    try:
        name = f"{key}.json"
        try:
            os.stat(name, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                         | os.O_CLOEXEC, dir_fd=dfd)
        except OSError as exc:
            raise MigrateRefused(f"{where}: {exc.strerror} (a link or not a "
                                 f"plain file); remove it by hand") from None
        with os.fdopen(fd, "r") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode):
                raise MigrateRefused(f"{where} is not a regular file")
            if st.st_uid != _im._trusted_uid():
                raise MigrateRefused(f"{where} is not owned by root")
            if st.st_mode & 0o022:
                raise MigrateRefused(f"{where} is writable by group or other")
            raw = fh.read(1 << 16)
    finally:
        os.close(dfd)
    try:
        doc = json.loads(raw)
    except ValueError:
        raise MigrateRefused(f"{where} holds no JSON") from None
    if not isinstance(doc, dict) or doc.get("key") != key:
        raise MigrateRefused(f"{where} is not the state record of {key}")
    return doc


def _write_state(etc_root: Path, key: str, doc: dict) -> None:
    """Write the state file whole: a fresh O_EXCL|O_NOFOLLOW temporary
    file in the state directory, renamed over ``KEY.json`` within it."""
    dfd = _state_dir_fd(etc_root, create=True)
    tmp = f".{key}.json.{os.getpid()}.{secrets.token_hex(4)}.part"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                     | os.O_CLOEXEC, 0o644, dir_fd=dfd)
        try:
            with os.fdopen(fd, "w") as fh:
                fh.write(json.dumps(doc, indent=2) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, f"{key}.json", src_dir_fd=dfd, dst_dir_fd=dfd)
        except BaseException:
            try:
                os.unlink(tmp, dir_fd=dfd)
            except OSError:
                pass
            raise
    finally:
        os.close(dfd)


def _lock(etc_root: Path) -> int:
    """Hold the state directory's lock; returns its descriptor.  Raises
    MigrateRefused when another run holds it."""
    dfd = _state_dir_fd(etc_root, create=True)
    try:
        try:
            fd = os.open(_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
                         | os.O_CLOEXEC, 0o600, dir_fd=dfd)
        except OSError as exc:
            raise MigrateRefused(f"{state_path(etc_root, '').parent / _LOCK}:"
                                 f" {exc.strerror}") from None
    finally:
        os.close(dfd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise MigrateRefused("another `smd admin chirp` run holds the lock; "
                             "wait for it to finish") from None
    return fd


def _remove_config(path: Path) -> Optional[str]:
    """Unlink ``path`` through a descriptor on its directory, when only
    root can write that directory.  None on success (or nothing there),
    else why it stayed."""
    try:
        pfd = os.open(path.parent, _im._DIR_FLAGS)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"could not open {path.parent}: {exc.strerror}; remove {path} by hand"
    try:
        st = os.fstat(pfd)
        if st.st_uid != _im._trusted_uid() or st.st_mode & 0o022:
            return (f"refusing to remove {path}: others than root can write "
                    f"{path.parent}; remove it by hand")
        try:
            os.unlink(path.name, dir_fd=pfd)
        except FileNotFoundError:
            pass
        except OSError as exc:
            return f"could not remove {path}: {exc.strerror}; remove it by hand"
    finally:
        os.close(pfd)
    return None


# --------------------------------------------------------------------------
# targets
# --------------------------------------------------------------------------

_SPLIT_FIRST = "run `smd admin instance split codar-sounder` first"


def _scan(etc_root: Path, run: Runner, dry_run: bool = False,
          adoptable: Optional[list] = None) -> "tuple[list, list, list]":
    """(targets, [(key or None, refusal)], notes).  A None key refuses for
    the whole station.  A dry run that may not open the state directory
    (root's 0700, read by anyone else) lists every instance as a target and
    says, in ``notes``, that some may have converted already.

    ``adoptable`` (the fleet cutover's list): a receiver that holds a
    chirp-recorder config but no state file goes there, as a target, instead
    of into the refusals."""
    from . import station_role
    etc_root = Path(etc_root)
    targets: list = []
    refused: list = []
    notes: list = []
    blind = False
    why = station_role.refusal(CHIRP, station_role.role(_role_path(etc_root)))
    if why:
        refused.append((None, why))
    shared = shared_config(CODAR, etc_root)
    if shared.exists() and config_radiods(shared):
        refused.append((None, f"{shared} still names "
                              f"{', '.join(config_radiods(shared))}: "
                              f"{_SPLIT_FIRST}"))
    try:
        dfd = _state_dir_fd(etc_root)
        if dfd is not None:
            os.close(dfd)
    except StateUnreadable as exc:
        if not dry_run:
            refused.append((None, str(exc)))
            return targets, refused, notes
        blind = True
        notes.append(f"{exc}; this dry run cannot see which receivers "
                     f"converted already, so it lists every one")
    except MigrateRefused as exc:
        refused.append((None, str(exc)))
        return targets, refused, notes
    for e in existing_instances(CODAR, etc_root, run=run):
        cfg = etc_root / CODAR / f"{e.key}.toml"
        if cfg == shared:
            continue
        if not is_reporter_key(e.key):
            refused.append((None, f"{CODAR}@{e.key} is keyed by its radiod, "
                                  f"not a reporter: {_SPLIT_FIRST}"))
            continue
        try:
            if not blind and read_state(etc_root, e.key) is not None:
                continue
        except MigrateRefused as exc:
            refused.append((e.key, str(exc)))
            continue
        rid = config_reporter(cfg)
        if not rid:
            refused.append((e.key, f"{cfg} has no [instance] reporter_id; "
                                   f"{_SPLIT_FIRST}"))
            continue
        try:
            display = display_reporter_id(parse_user_reporter_id(rid))
            rkey = instance_key(rid)
        except (InvalidReporterId, ValueError) as exc:
            refused.append((e.key, f"{cfg}: reporter_id {rid!r}: {exc}"))
            continue
        if rkey != e.key:
            refused.append((e.key, f"{CODAR}@{e.key} records reporter "
                                   f"{display}, whose instance is {rkey}: run"
                                   f" `smd admin receiver apply` to move it "
                                   f"first"))
            continue
        radiods = config_radiods(cfg)
        radiod = e.radiod or (radiods[0] if len(radiods) == 1 else "")
        if not radiod:
            refused.append((e.key, f"{cfg} names "
                                   f"{', '.join(radiods) or 'no radiod'}; a "
                                   f"receiver's instance reads one"))
            continue
        mine = chirp_config(etc_root, e.key)
        if os.path.lexists(mine) and adoptable is not None:
            adoptable.append(ConvertTarget(e.key, display, radiod, cfg))
            continue
        if os.path.lexists(mine):
            refused.append((e.key, f"{mine} exists already; if "
                                   f"{chirp_unit(e.key)} runs, stop and "
                                   f"disable it, then move the file aside so "
                                   f"convert writes it from {cfg.name}"))
            continue
        targets.append(ConvertTarget(e.key, display, radiod, cfg))
    return targets, refused, notes


def convert_targets(etc_root: Path, run: Runner = default_run
                    ) -> "tuple[list[ConvertTarget], list[str]]":
    """(targets, refusals) over every codar-sounder instance under
    ``etc_root``.  A receiver already converted (its state file exists)
    appears in neither list.  Reads files only."""
    targets, refused, _ = _scan(etc_root, run)
    return targets, [m for _, m in refused]


# --------------------------------------------------------------------------
# steps
# --------------------------------------------------------------------------

def convert_steps(t: ConvertTarget) -> list:
    """Steps 2-6 for one receiver, in order.  The topology and state steps
    carry no argv: `apply` does them in process."""
    etc = _etc_of(t)
    return [
        Step("config", f"write {chirp_config(etc, t.key)} from "
             f"{t.codar_config.name}",
             (CHIRP, "config", "init", "--non-interactive",
              "--instance", t.key, "--reporter-id", t.reporter_id,
              "--radiod-status", t.radiod,
              "--from-codar", str(t.codar_config)), t),
        Step("validate", "check capacity for every channel",
             (CHIRP, "validate", "--json", "--instance", t.key,
              # a full minute: work on a station comes in minute bursts
              "--capacity-seconds", "60"), t),
        Step("sink", "hold chirp-recorder's rows on this station (sink fill)",
             ("hs-uploader", "sink", "set", CHIRP, "fill",
              "--reason", SINK_REASON, "--by", SINK_BY), t),
        Step("topology", f"enable chirp-recorder in {topology_path(etc)}",
             (), t),
        Step("manifest", "render chirp-recorder's uploader pipelines",
             _MANIFEST, t),
        Step("pin", f"keep {CHIRP}@.service off radiod's CPUs "
             f"({CHIRP}@.service.d/smd-cpu-affinity.conf)", (), t),
        Step("start", f"enable and start {chirp_unit(t.key)}",
             ("systemctl", "enable", "--now", chirp_unit(t.key)), t),
        Step("state", f"record the conversion in {state_path(etc, t.key)}",
             (), t),
    ]


def _under_unit_memory_cap(run: Runner, unit: str, argv,
                           say: Callable[[str], None]) -> tuple:
    """``argv`` wrapped in a transient scope carrying ``unit``'s MemoryMax,
    so chirp-recorder's admission reads the cap the unit will run under
    (its own cgroup's memory.max).  ``argv`` unchanged when the unit has no
    numeric MemoryMax ("infinity", or no unit file)."""
    rc, out, _ = _call(run, ("systemctl", "show", "-p", "MemoryMax", "--value",
                             unit))
    cap = out.strip()
    if rc != 0 or not cap.isdigit():
        return tuple(argv)
    say(f"capacity checked under {unit}'s MemoryMax ({int(cap) >> 20} MiB)")
    return ("systemd-run", "--scope", "--quiet", "--collect",
            f"--property=MemoryMax={cap}", "--", *argv)


def _capacity_refusals(stdout: str) -> "tuple[list[str], list[str]]":
    """(refusal lines, admitted channel names) from `validate --json`'s
    stdout.  An answer that cannot be read refuses."""
    try:
        doc = json.loads(stdout)
    except ValueError:
        return [f"validate --json printed no JSON on stdout: "
                f"{stdout.strip()[:200] or 'nothing'}"], []
    if not isinstance(doc, dict):
        return ["validate --json printed no JSON object"], []
    why: list = []
    for i in doc.get("issues") or []:
        if isinstance(i, dict) and i.get("severity") == "fail":
            why.append(str(i.get("message", "")))
    cap = doc.get("capacity")
    if not isinstance(cap, dict):
        why.append("validate --json reports no capacity block")
        return why, []
    for item in cap.get("refused") or []:
        if isinstance(item, (list, tuple)) and len(item) == 2:
            why.append(f"channel {item[0]}: {item[1]}")
        else:
            why.append(f"channel refused: {item}")
    admitted = [str(n) for n in cap.get("admitted") or []]
    if not admitted and not why:
        why.append("the capacity block admits no channel")
    return why, admitted


def _state_doc(t: ConvertTarget, channels: list) -> dict:
    return {"key": t.key, "reporter_id": t.reporter_id, "radiod": t.radiod,
            "started_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "codar_unit": codar_unit(t.key), "channels": list(channels),
            "verdict": None, "verdicts": [], "retired_at": None}


def apply(steps: list, run: Runner = default_run,
          say: Callable[[str], None] = print,
          pin: Optional[Pinner] = None) -> int:
    """Run `convert_steps` output in order; 0 when every step succeeded.

    Stops at the first failure and rolls back what this run did (see the
    module docstring); codar-sounder is never touched."""
    from .topology import load_topology, set_component_enabled
    did = {"config": None, "sink": False, "topology": None,
           "manifest": False, "unit": None}
    channels: list = []

    def rollback() -> None:
        reverted = False
        keep_config = False
        if did["unit"]:
            rc, out, err = _call(run, ("systemctl", "disable", "--now",
                                       did["unit"]))
            if rc == 0:
                say(f"reverted: disabled and stopped {did['unit']}")
                reverted = True
            else:
                keep_config = True
                say(f"FAILED: systemctl disable --now {did['unit']} (exit "
                    f"{rc}); kept {did['config']} so the unit keeps its "
                    f"config: disable it by hand, then remove the file")
        if did["config"] is not None and not keep_config:
            why = _remove_config(did["config"])
            if why:
                say(f"FAILED: {why}")
            else:
                say(f"reverted: removed {did['config']}")
                reverted = True
        if did["topology"] is not None:
            try:
                set_component_enabled(CHIRP, False, did["topology"])
                say("reverted: chirp-recorder disabled in topology again")
                reverted = True
            except OSError as exc:
                say(f"FAILED: could not clear chirp-recorder in "
                    f"{did['topology']}: {exc}")
        if did["manifest"]:
            rc, out, err = _call(run, _MANIFEST)
            if rc == 0:
                say("reverted: uploader manifest rendered again")
            else:
                say(f"FAILED: {' '.join(_MANIFEST)} (exit {rc}); run it by "
                    f"hand")
        if did["sink"]:
            say("left: the chirp-recorder sink switch stays at fill "
                "(hs-uploader has no verb that removes a switch; no unit of "
                "this run records, and the next convert sets it again).  "
                f"{LIFT_FILL}")
        say(f"{'nothing else' if reverted else 'nothing'} changed; "
            f"{CODAR} still runs")

    def failed(s, rc, out, err) -> int:
        say(f"FAILED: {' '.join(s.argv) or s.text} (exit {rc})")
        for line in (out + err).strip().splitlines():
            say(f"    {line}")
        rollback()
        return 1

    for s in steps:
        t = s.target
        etc = _etc_of(t)
        if s.phase == "topology":
            path = topology_path(etc)
            try:
                if not load_topology(path).is_enabled(CHIRP):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    set_component_enabled(CHIRP, True, path)
                    did["topology"] = path
                    say(s.text)
                else:
                    say(f"chirp-recorder already enabled in {path}")
            except (OSError, ValueError) as exc:
                say(f"FAILED: {s.text}: {exc}")
                rollback()
                return 1
            continue
        if s.phase == "pin":
            unit = chirp_unit(t.key)
            if pin is None:
                say(f"{unit}: not pinned (no pinner given); "
                    f"`smd admin diag cpu-affinity --apply` pins it")
                continue
            try:
                status, detail = pin(unit)
            except Exception as exc:                       # noqa: BLE001
                status, detail = "error", f"{type(exc).__name__}: {exc}"
            if status == "error":
                say(f"FAILED: {s.text}: {detail}")
                rollback()
                return 1
            if status == "wrote":
                rc, out, err = _call(run, ("systemctl", "daemon-reload"))
                if rc != 0:
                    return failed(Step("pin", "systemctl daemon-reload",
                                       ("systemctl", "daemon-reload"), t),
                                  rc, out, err)
            if status == "skip":
                say(f"{unit}: not pinned: {detail}")
            else:
                say(f"{s.text}: {detail}")
            continue
        if s.phase == "state":
            try:
                _write_state(etc, t.key, _state_doc(t, channels))
            except (OSError, MigrateRefused) as exc:
                say(f"FAILED: {s.text}: {exc}")
                rollback()
                return 1
            say(s.text)
            continue
        if s.phase == "start":
            did["unit"] = chirp_unit(t.key)       # enable --now may half-succeed
        argv = s.argv
        if s.phase == "validate":
            argv = _under_unit_memory_cap(run, chirp_unit(t.key), argv, say)
        rc, out, err = _call(run, argv)
        if s.phase == "config" and os.path.lexists(chirp_config(etc, t.key)):
            did["config"] = chirp_config(etc, t.key)   # targets saw none there
        if s.phase == "validate":
            for line in err.strip().splitlines():
                say(f"    {CHIRP} (stderr): {line}")
            why, channels = _capacity_refusals(out)
            if why:
                say(f"FAILED: {CHIRP}@{t.key} cannot record every channel "
                    f"{CODAR} records:")
                for w in why:
                    say(f"    {w}")
                rollback()
                return 1
            say(f"capacity admits {', '.join(channels)}")
            continue
        if rc != 0:
            return failed(s, rc, out, err)
        if s.phase == "config" and did["config"] is None:
            say(f"FAILED: {' '.join(s.argv)} wrote no "
                f"{chirp_config(etc, t.key)}")
            rollback()
            return 1
        if s.phase in ("sink", "manifest"):
            did[s.phase] = True
        say(s.text)
    return 0


def apply_convert(root: Path, *, key: Optional[str] = None,
                  run: Runner = default_run, dry_run: bool = False,
                  say: Callable[[str], None] = print,
                  pin: Optional[Pinner] = None) -> int:
    """Targets, steps and apply in one call.  ``root`` stands for ``/``;
    ``key`` (any spelling of a reporter id) limits the run to one receiver.
    Returns 0 when every target converted, or none needed it."""
    etc_root = Path(root) / "etc"
    want = None
    if key:
        try:
            want = instance_key(key)
        except (InvalidReporterId, ValueError) as exc:
            say(f"FAILED: {key!r}: {exc}")
            return 1
    lock = None
    if not dry_run:
        try:
            lock = _lock(etc_root)
        except MigrateRefused as exc:
            say(f"FAILED: {exc}")
            say("refused; nothing changed")
            return 1
    try:
        return _convert(etc_root, want, run, dry_run, say, pin)
    finally:
        if lock is not None:
            os.close(lock)


def _convert(etc_root, want, run, dry_run, say, pin=None) -> int:
    targets, refused, notes = _scan(etc_root, run, dry_run)
    for n in notes:
        say(f"note: {n}")
    if want:
        targets = [t for t in targets if t.key == want]
        refused = [(k, m) for k, m in refused if k in (want, None)]
    for _, m in refused:
        say(f"FAILED: {m}")
    if refused:
        say("refused; nothing changed")
        return 1
    if not targets:
        if want and not notes and read_state(etc_root, want) is not None:
            say(f"{want}: converted already "
                f"({state_path(etc_root, want)}); nothing to do")
            return 0
        if want:
            say(f"FAILED: no {CODAR} instance {want} under {etc_root / CODAR}")
            return 1
        say(f"nothing to convert: every {CODAR} instance has a "
            f"{CHIRP} beside it, or none exists")
        return 0
    rc = 0
    for t in targets:
        steps = convert_steps(t)
        say(f"{t.reporter_id} ({t.key}) on {t.radiod}"
            + (" (dry run)" if dry_run else ""))
        if dry_run:
            say("  1. checks passed: a reporter-keyed instance, no "
                "chirp-recorder config yet")
            for s in steps:
                say(f"  {BRIEF_STEP[s.phase]}. {s.text}")
                if s.argv:
                    say(f"       {' '.join(s.argv)}")
            continue
        if apply(steps, run=run, say=say, pin=pin) != 0:
            rc = 1
    if dry_run:
        say("dry run; nothing changed")
    return rc


# ==========================================================================
# Task 22: `smd admin chirp check` and `smd admin chirp retire`
# ==========================================================================
#
# check: after a covered night, `chirp-recorder agree` judges the receiver's
# own rows, and the verdict lands in the state file, one per night.  With a
# second chirp-recorder at the same site (`--neighbour`, its daily rows
# copied here) the two receivers' delays must agree; without one the recorder
# must have run, held T6, and repeated its delays from interval to interval.
# codar-sounder is not asked: its own delays stood ms apart between AC0G-B4
# and AC0G-SIGMA (2026-12-16), so nothing right could agree with them.
#
# retire: once the last N stored verdicts pass on consecutive covered
# nights, all within the last 14 days, codar-sounder goes for that receiver.  First a pre-flight that
# changes nothing:
#   0. `hs-uploader sink status --json` must list chirp-recorder's switch,
#      and not at `off` (an operator's choice the raise to upload would
#      override); each file to move aside must sit in a directory only root
#      can write, with no `*.retired-STAMP` already in the way.
# Then one state write records `sink_before_retire`, `retire_stamp` and, on
# a forced retire, `forced` and `forced_partner`.  From here the retire has
# begun.  Then, in order:
#   1. systemctl disable --now codar-sounder@KEY.service;
#   2. /etc/codar-sounder/KEY.toml, env/KEY.env and
#      /etc/sigmond/clients/codar-sounder@KEY.sources.toml move aside to
#      *.retired-STAMP, after a copy into instance_move's /etc-side backup,
#      as instance_move.apply_retires does.  Data under
#      /var/lib/codar-sounder stays, and so does the unit's drop-in
#      directory (the unit stays disabled, so it applies to nothing);
#   3. codar-sounder leaves topology, by the same set_component_enabled
#      convert uses, only when no codar-sounder instance remains on the host
#      (validate_receivers keeps codar-sounder out of a receiver's
#      `clients`, so the site profile holds nothing to remove);
#   4. smd admin uploader manifest --write;
#   5. hs-uploader sink set chirp-recorder upload: the held rows ship;
#   6. retired_at in the state file.
#
# A step that fails stops the run.  What ran stays (codar-sounder down,
# chirp-recorder still holding its rows at fill), and a second run resumes:
# once `sink_before_retire` stands the verdict gate no longer applies (a
# night codar-sounder spent down would read `insufficient`), check refuses
# until the retire finishes, a disabled unit disables again, a file already
# aside is skipped, and the first stamp and switch reading are kept.
#
# None of the commands these verbs run takes the lifecycle lock that
# `bin/smd` holds around them: systemctl, chirp-recorder and hs-uploader
# never touch it, and `smd admin uploader manifest --write` dispatches
# outside main()'s locked set and takes hs-uploader's install lock alone.

CHECK_STATUSES = ("pass", "fail", "insufficient")
RETIRE_REASON = "codar-sounder retired"
RETIRE_BY = "smd admin chirp retire"
_NIGHT = "00:00-06:00 local solar time"
CHECK_BASES = ("neighbour", "alone")

#: The brief's step number for each retire phase, as `--dry-run` prints them.
RETIRE_STEP = {"disable": 1, "aside": 2, "topology": 3, "manifest": 3,
               "sink": 4, "state": 5}


def _root(root) -> Path:
    return Path(root) if root is not None else Path(ROOT)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(text: str) -> datetime:
    t = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _key(key: str) -> str:
    try:
        return instance_key(key)
    except (InvalidReporterId, ValueError) as exc:
        raise MigrateRefused(f"{key!r}: {exc}") from None


def _utc_date() -> date:
    return datetime.now(timezone.utc).date()


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d")


def _retire_begun(st: dict) -> bool:
    """True once a retire has run its pre-flight and recorded the switch:
    codar-sounder may already be down."""
    return isinstance(st.get("sink_before_retire"), dict)


def _half_retired(key: str, st: dict) -> str:
    return (f"{key}: a retire began "
            f"({st['sink_before_retire'].get('read_at', 'time unknown')}) "
            f"and has not finished; codar-sounder may be down.  Run `smd "
            f"admin chirp retire {key}` again to finish it")


# ---- the night ----------------------------------------------------------

def _solar_offset(lon: float) -> timedelta:
    return timedelta(hours=float(lon) / 15.0)


def _first_midnight(t: datetime, lon: float) -> datetime:
    """The first local solar midnight at or after ``t``, in UTC."""
    off = _solar_offset(lon)
    local = t + off
    day = datetime(local.year, local.month, local.day, tzinfo=timezone.utc)
    if day < local:
        day += timedelta(days=1)
    return day - off


def _last_midnight(now: datetime, lon: float) -> datetime:
    """The latest local solar midnight whose 00:00-06:00 closed by ``now``."""
    off = _solar_offset(lon)
    local = now - timedelta(hours=6) + off
    return datetime(local.year, local.month, local.day,
                    tzinfo=timezone.utc) - off


def night_covered(started_at: datetime, now: datetime,
                  receiver_lon: float) -> bool:
    """True once the window from ``started_at`` to ``now`` holds a whole
    00:00-06:00 local solar time at ``receiver_lon`` and spans at least
    12 h (Michael, 2026-11-19, decision 3)."""
    if now - started_at < timedelta(hours=12):
        return False
    return _first_midnight(started_at, receiver_lon) + timedelta(hours=6) <= now


def _cut(started_at: datetime, now: datetime, m: datetime, lon: float):
    """(night date, since, until) for the night whose local solar midnight
    falls at ``m``: local solar noon to noon around it, cut to the
    side-by-side window.  The night carries the local solar date of its
    midnight (the morning's date)."""
    since = max(started_at, m - timedelta(hours=12))
    until = min(now, m + timedelta(hours=12))
    return (m + _solar_offset(lon)).date().isoformat(), since, until


def _night_window(started_at: datetime, now: datetime, lon: float):
    """The latest covered night, as `_cut` gives it; None when no night is
    covered yet."""
    if not night_covered(started_at, now, lon):
        return None
    m = _last_midnight(now, lon)
    if m < started_at:
        return None
    return _cut(started_at, now, m, lon)


def _named_night(night: str, started_at: datetime, now: datetime,
                 lon: float):
    """The night dated ``night`` (YYYY-MM-DD, local solar), as `_cut` gives
    it.  Raises MigrateRefused for a night the side-by-side window does not
    hold whole."""
    try:
        d = date.fromisoformat(night)
    except ValueError:
        raise MigrateRefused(f"--night {night!r} is no YYYY-MM-DD date") \
            from None
    m = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) \
        - _solar_offset(lon)
    if m < started_at:
        raise MigrateRefused(f"the night of {night} began before the "
                             f"side-by-side window ({_iso(started_at)})")
    if m + timedelta(hours=6) > now or not night_covered(started_at, now,
                                                          lon):
        raise MigrateRefused(f"the night of {night} has not closed: its "
                             f"{_NIGHT} ends {_iso(m + timedelta(hours=6))}, "
                             f"and the window needs 12 h")
    return _cut(started_at, now, m, lon)


def _grid_lon(grid: str) -> float:
    g = grid.strip()
    if len(g) not in (4, 6) or not g[:2].isalpha() or not g[2:4].isdigit():
        raise ValueError(f"bad grid square {grid!r}")
    lon = (ord(g[0].upper()) - 65) * 20 - 180 + int(g[2]) * 2
    if len(g) == 6:
        if not g[4].isalpha():
            raise ValueError(f"bad grid square {grid!r}")
        return lon + (ord(g[4].lower()) - 97) * (2 / 24) + 1 / 24
    return lon + 1.0


def _read_toml(path: Path, missing: str) -> dict:
    import tomllib
    from . import safe_write
    try:
        text = safe_write.read_nofollow(path)
    except OSError as exc:
        raise MigrateRefused(f"{path}: {exc}") from None
    if text is None:
        raise MigrateRefused(f"{path} is missing: {missing}")
    try:
        return tomllib.loads(text)
    except ValueError as exc:
        raise MigrateRefused(f"{path}: {exc}") from None


def receiver_lon(etc_root: Path, key: str) -> float:
    """The receiver's longitude from chirp-recorder's own config:
    ``[station] receiver_lon``, else the centre of ``grid_square``.  Read
    without following a link."""
    path = chirp_config(etc_root, key)
    st = _read_toml(path, "the receiver's longitude places its night"
                    ).get("station") or {}
    lon = st.get("receiver_lon")
    if isinstance(lon, (int, float)) and -180 <= lon <= 180:
        return float(lon)
    try:
        return _grid_lon(str(st.get("grid_square") or ""))
    except ValueError:
        raise MigrateRefused(f"{path}: [station] gives neither receiver_lon "
                             f"nor a grid_square") from None


# ---- verdicts -----------------------------------------------------------

#: Only passes from nights this recent count toward a retire (Michael,
#: 2026-11-22, decision 3): an antenna, radiod or either recorder may have
#: changed since an older night.
VERDICT_MAX_AGE_DAYS = 14


def _passing_run(verdicts, max_age_days: Optional[int] = VERDICT_MAX_AGE_DAYS
                 ) -> int:
    """How many passing verdicts end the list, on consecutive covered
    nights no more than ``max_age_days`` before the host's UTC date (None
    counts them at any age)."""
    oldest = None if max_age_days is None \
        else _utc_date() - timedelta(days=max_age_days)
    n = 0
    prev = None
    for v in reversed(verdicts if isinstance(verdicts, list) else []):
        # No basis: the old comparison with codar-sounder, which proves nothing.
        if not isinstance(v, dict) or v.get("status") != "pass" \
                or v.get("covered") is False \
                or v.get("basis") not in CHECK_BASES:
            break
        try:
            night = date.fromisoformat(str(v.get("night")))
        except ValueError:
            break
        if prev is not None and night != prev - timedelta(days=1):
            break
        if oldest is not None and night < oldest:
            break
        prev = night
        n += 1
    return n


def _print_verdict(d: dict, say) -> None:
    rows = [r for r in d.get("rows") or [] if isinstance(r, dict)]
    for gating in (True, False):
        for r in rows:
            if bool(r.get("gating")) != gating:
                continue
            say(f"  {str(r.get('name')):10s} {r.get('value')!s:>12}  limit "
                f"{r.get('limit')!s:>8}  "
                f"{'gates' if gating else 'reported'}  "
                f"{'ok' if r.get('passed') else 'FAIL'}")


def check(key: str, *, run: Runner = default_run, now=None, root=None,
          night: Optional[str] = None, neighbour: Optional[str] = None,
          neighbour_rows=None, say: Callable[[str], None] = print) -> dict:
    """Judge chirp-recorder's delays over the latest covered night (or the
    one dated ``night``) and append the verdict to the state file's
    ``verdicts`` (one per night; a second check of the same night replaces
    the first).  ``neighbour`` names a second chirp-recorder at the same site
    and ``neighbour_rows`` the directory its daily rows were copied to.

    Returns ``{"status": ...}``: ``window`` while no night is covered,
    ``error`` when `chirp-recorder agree` gave no verdict (nothing stored in
    either case), else the verdict's own ``pass``, ``fail`` or
    ``insufficient``.  Raises MigrateRefused for a receiver it cannot check,
    a half-finished retire among them."""
    key = _key(key)
    if bool(neighbour) != bool(neighbour_rows):
        raise MigrateRefused("--neighbour and --neighbour-rows go together")
    etc_root = _root(root) / "etc"
    now = now or datetime.now(timezone.utc)
    beside = (("--neighbour", str(neighbour), "--neighbour-rows", str(neighbour_rows))
              if neighbour else ())
    lock = _lock(etc_root)
    try:
        return _check(etc_root, key, run, now, night, beside, say)
    finally:
        os.close(lock)


def _check(etc_root, key, run, now, night, beside, say) -> dict:
    st = read_state(etc_root, key)
    if st is None:
        raise MigrateRefused(f"{key} has no conversion state: run `smd admin "
                             f"chirp convert {key}` first")
    if st.get("retired_at"):
        raise MigrateRefused(f"{key}: codar-sounder retired already "
                             f"({st['retired_at']}); nothing to check")
    if _retire_begun(st):
        raise MigrateRefused(_half_retired(key, st))
    try:
        started = _parse_iso(st["started_at"])
    except (KeyError, ValueError):
        raise MigrateRefused(f"{state_path(etc_root, key)}: no readable "
                             f"started_at") from None
    lon = receiver_lon(etc_root, key)
    if night is not None:
        win = _named_night(night, started, now, lon)
    else:
        win = _night_window(started, now, lon)
    if win is None:
        first = max(_first_midnight(started, lon) + timedelta(hours=6),
                    started + timedelta(hours=12))
        msg = (f"{key}: no whole night yet; the check waits for a window "
               f"that holds {_NIGHT} (longitude {lon:.2f}) and spans 12 h: "
               f"from {_iso(first)}")
        say(msg)
        return {"status": "window", "message": msg, "ready_at": _iso(first)}
    night, since, until = win
    argv = (CHIRP, "agree", "--instance", key, "--since", _iso(since),
            "--until", _iso(until), *beside, "--json")
    say(f"{key}: night {night}, {_iso(since)} to {_iso(until)}")
    rc, out, err = _call(run, argv)
    for line in err.strip().splitlines():
        say(f"    {CHIRP} (stderr): {line}")
    try:
        d = json.loads(out)
    except ValueError:
        d = None
    status = d.get("status") if isinstance(d, dict) else None
    if status not in CHECK_STATUSES or d.get("basis") not in CHECK_BASES or not isinstance(d.get("rows"), list) \
            or rc not in (0, 1):
        msg = (f"FAILED: {' '.join(argv)} (exit {rc}) gave no verdict"
               + (f" (status {status!r})" if status else ""))
        say(msg)
        return {"status": "error", "message": msg, "night": night}
    entry = {"night": night, "status": status, "rows": d["rows"],
             "since": _iso(since), "until": _iso(until), "covered": True,
             "checked_at": _iso(now)}
    entry["basis"] = d["basis"]
    if beside:
        entry["neighbour"] = beside[1]
    verdicts = [v for v in st.get("verdicts") or []
                if isinstance(v, dict) and v.get("night") != night]
    verdicts.append(entry)
    verdicts.sort(key=lambda v: str(v.get("night")))
    st["verdicts"] = verdicts
    st["verdict"] = status
    _write_state(etc_root, key, st)
    say(f"{key}: {status} for the night of {night}"
        + (f", against {beside[1]}" if beside else
           ", judged alone (a constant timing error would not show)"))
    _print_verdict(d, say)
    run_n = _passing_run(verdicts)
    say(f"{key}: {run_n} passing night{'s' if run_n != 1 else ''} in a row "
        f"stored in {state_path(etc_root, key)}")
    return {"status": status, "night": night, "rows": d["rows"],
            "message": f"{status} for the night of {night}"}


# ---- retire -------------------------------------------------------------

@dataclass(frozen=True)
class RetireTarget:
    key: str
    etc_root: Path


def _codar_files(etc_root: Path, key: str) -> list:
    """What retire moves aside: config, env and sigmond's sources file, as
    instance_move.apply_retires does."""
    d = Path(etc_root) / CODAR
    return [d / f"{key}.toml", d / "env" / f"{key}.env",
            _im._clients_dir(etc_root) / f"{CODAR}@{key}.sources.toml"]


def _dropin(etc_root: Path, key: str) -> Path:
    return (Path(etc_root) / "systemd" / "system"
            / f"{CODAR}@{systemd_escape(key)}.service.d")


def _states(etc_root: Path) -> list:
    """Every state record in the state directory that reads cleanly."""
    dfd = _state_dir_fd(etc_root)
    if dfd is None:
        return []
    try:
        names = sorted(os.listdir(dfd))
    finally:
        os.close(dfd)
    out = []
    for n in names:
        if not n.endswith(".json") or n.startswith("."):
            continue
        try:
            st = read_state(etc_root, n[:-len(".json")])
        except MigrateRefused:
            continue
        if st is not None:
            out.append(st)
    return out


def _gate(etc_root: Path, key: str, st: dict, nights: int,
          force_reason: Optional[str]) -> Optional[str]:
    """Apply the verdict gate; the forced retire's partner key, or None.
    Raises MigrateRefused with the rule that fails."""
    verdicts = st.get("verdicts") or []
    have = _passing_run(verdicts)
    stale = (f" (passes older than {VERDICT_MAX_AGE_DAYS} days no longer "
             f"count)" if _passing_run(verdicts, None) > have else "")
    if force_reason is None:
        if have == 0:
            raise MigrateRefused(
                f"{key}: no passing check ends its record{stale}; run `smd "
                f"admin chirp check {key}` after a covered night ({_NIGHT}, "
                f"12 h)")
        if have < nights:
            raise MigrateRefused(
                f"{key} holds {have} passing night{'s' if have != 1 else ''} "
                f"in a row{stale}; retire wants {nights}")
        return None
    rule = (f"--force serves one case only: {key}'s own latest check "
            f"reads \"insufficient\" (hf-timestd ties another radiod on "
            f"this host) while a partner receiver here holds {nights} "
            f"passing night{'s' if nights != 1 else ''} in a row")
    if not force_reason.strip():
        raise MigrateRefused(f"{rule}; --force needs --reason TEXT")
    last = verdicts[-1] if verdicts and isinstance(verdicts[-1], dict) else {}
    if last.get("status") != "insufficient":
        raise MigrateRefused(
            f"{rule}; {key}'s latest check reads "
            f"{last.get('status') or 'nothing'}, not \"insufficient\"")
    partners = [p["key"] for p in _states(etc_root)
                if p.get("key") != key
                and _passing_run(p.get("verdicts")) >= nights]
    if not partners:
        raise MigrateRefused(f"{rule}; no partner receiver on this host "
                             f"holds them")
    return partners[0]


def retire_steps(key: str, *, nights: int = 1,
                 force_reason: Optional[str] = None, root=None,
                 record: bool = True,
                 cutover_reason: Optional[str] = None,
                 by: str = None) -> list:
    """Retire's steps for one receiver, in order; raises MigrateRefused
    unless its last ``nights`` stored verdicts pass on consecutive covered
    nights, each within VERDICT_MAX_AGE_DAYS of today (UTC).  Once a retire has begun (``sink_before_retire`` stands) the
    gate no longer applies: the steps resume.

    ``force_reason`` serves one case (Michael, 2026-11-19, decision 6):
    this receiver's own latest check reads ``insufficient`` and a partner
    receiver on this host holds ``nights`` passing verdicts.  ``record``
    writes the reason and the partner's key into the state file;
    `apply_retire` passes False and records them only after its
    pre-flight.

    ``cutover_reason`` (the v3.100 fleet cutover, `smd align --apply`):
    the fleet retires codar-sounder by decision, so the verdict gate does
    not apply; `_retire` records the reason in the state file.  ``by``
    names the agent on the sink switch (default RETIRE_BY)."""
    key = _key(key)
    etc_root = _root(root) / "etc"
    if nights < 1:
        raise MigrateRefused("--nights must be at least 1")
    st = read_state(etc_root, key)
    if st is None:
        raise MigrateRefused(f"{key} has no conversion state: run `smd admin "
                             f"chirp convert {key}` first")
    if st.get("retired_at"):
        raise MigrateRefused(f"{key}: codar-sounder retired already "
                             f"({st['retired_at']})")
    if not _retire_begun(st) and cutover_reason is None:
        partner = _gate(etc_root, key, st, nights, force_reason)
        if partner is not None and record:
            st["forced"] = force_reason.strip()
            st["forced_partner"] = partner
            _write_state(etc_root, key, st)
    t = RetireTarget(key, etc_root)
    stamp = st.get("retire_stamp") or _today()
    moved = ", ".join(str(p) for p in _codar_files(etc_root, key))
    return [
        Step("disable", f"disable and stop {codar_unit(key)}",
             ("systemctl", "disable", "--now", codar_unit(key)), t),
        Step("aside", f"move {moved} aside to *.retired-{stamp}, after a "
             f"backup; /var/lib/{CODAR} and the unit's drop-in stay", (), t),
        Step("topology", f"disable {CODAR} in {topology_path(etc_root)} "
             f"once no {CODAR} instance remains", (), t),
        Step("manifest", "render the uploader pipelines again", _MANIFEST, t),
        Step("sink", "let chirp-recorder's held rows ship (sink upload)",
             ("hs-uploader", "sink", "set", CHIRP, "upload",
              "--reason", RETIRE_REASON, "--by", by or RETIRE_BY), t),
        Step("state", f"record retired_at in {state_path(etc_root, key)}",
             (), t),
    ]


def _sink_found(run: Runner) -> "tuple[Optional[dict], str]":
    """(chirp-recorder's switch as `hs-uploader sink status --json` reads
    it, why not)."""
    argv = ("hs-uploader", "sink", "status", "--json")
    rc, out, err = _call(run, argv)
    try:
        doc = json.loads(out)
    except ValueError:
        doc = None
    if rc != 0 or not isinstance(doc, dict) or doc.get("schema") != 1:
        why = (err or out).strip().splitlines()
        return None, (f"{' '.join(argv)} (exit {rc}) could not read the "
                      f"switches" + (f": {why[0]}" if why else ""))
    for c in doc.get("clients") or []:
        if isinstance(c, dict) and c.get("client") == CHIRP:
            return {"file_state": c.get("file_state"),
                    "effective": c.get("effective")}, ""
    return {"file_state": "missing", "effective": None}, ""


def _aside_plan(paths: list, stamp: str) -> "tuple[list, list, Optional[str]]":
    """(to move [(path, new name)], already aside [(path, new name)], why
    not).  Reads only: each parent opened by descriptor must belong to root
    alone, and no ``*.retired-<stamp>`` may stand beside a file still to
    move."""
    todo, done = [], []
    for p in paths:
        new = f"{p.name}.retired-{stamp}"
        try:
            pfd = os.open(p.parent, _im._DIR_FLAGS)
        except FileNotFoundError:
            continue
        except OSError as exc:
            return todo, done, (f"could not open {p.parent}: {exc.strerror}; "
                                f"move {p} by hand")
        try:
            st = os.fstat(pfd)
            here = there = True
            try:
                os.stat(p.name, dir_fd=pfd, follow_symlinks=False)
            except FileNotFoundError:
                here = False
            try:
                os.stat(new, dir_fd=pfd, follow_symlinks=False)
            except FileNotFoundError:
                there = False
        finally:
            os.close(pfd)
        if here and (st.st_uid != _im._trusted_uid() or st.st_mode & 0o022):
            return todo, done, (f"refusing to move {p}: others than root can "
                                f"write {p.parent}; move it aside by hand")
        if here and there:
            return todo, done, (f"{p.parent / new} exists already; move {p} "
                                f"aside by hand")
        if here:
            todo.append((p, new))
        elif there:
            done.append((p, new))
    return todo, done, None


def _move_aside(paths: list, stamp: str, etc_root: Path, say) -> Optional[str]:
    """Back up, then rename each path `_aside_plan` passes to
    ``*.retired-<stamp>`` within its directory, by descriptor.  A path
    already aside (a resumed run) is skipped.  None on success, else why it
    stopped."""
    todo, done, why = _aside_plan(paths, stamp)
    if why:
        return why
    for p, new in done:
        say(f"{p} is aside already ({new})")
    if not todo:
        return None
    var_root = Path(etc_root).parent / "var"
    try:
        backup = _im._backup([p for p, _ in todo], var_root,
                             datetime.now(timezone.utc).strftime(
                                 "%Y%m%dT%H%M%SZ"), Path(etc_root))
    except (OSError, JournalError) as exc:
        return f"backup failed: {exc}"
    say(f"backed up to {backup}")
    for p, new in todo:
        try:
            _im._rename_at(p, new)
        except OSError as exc:
            return f"could not move {p}: {exc.strerror}"
        say(f"{p} -> {new}")
    return None


def _codar_left(etc_root: Path) -> list:
    shared = shared_config(CODAR, etc_root)
    return [e.key for e in existing_instances(CODAR, etc_root)
            if Path(etc_root) / CODAR / f"{e.key}.toml" != shared]


def apply_retire(root, *, key: str, nights: int = 1,
                 force_reason: Optional[str] = None,
                 run: Runner = default_run, dry_run: bool = False,
                 say: Callable[[str], None] = print) -> int:
    """The gate, the pre-flight, one state write, then `retire_steps` in
    order.  ``root`` stands for ``/``.  0 when the receiver retired (or had
    already)."""
    etc_root = Path(root) / "etc"
    try:
        k = _key(key)
    except MigrateRefused as exc:
        say(f"FAILED: {exc}")
        return 1
    lock = None
    try:
        if not dry_run:
            lock = _lock(etc_root)
        return _retire(etc_root, k, nights, force_reason, run, dry_run, say)
    except MigrateRefused as exc:
        # Raised only before the state write that begins the retire, or by
        # that write itself (atomic): nothing changed.
        say(f"FAILED: {exc}")
        say("refused; nothing changed")
        return 1
    finally:
        if lock is not None:
            os.close(lock)


def _retire(etc_root, key, nights, force_reason, run, dry_run, say,
            cutover_reason: Optional[str] = None, by: str = None) -> int:
    from .topology import load_topology, set_component_enabled
    st = read_state(etc_root, key)
    if st is not None and st.get("retired_at"):
        say(f"{key}: codar-sounder retired already ({st['retired_at']}); "
            f"nothing to do")
        return 0
    steps = retire_steps(key, nights=nights, force_reason=force_reason,
                         root=Path(etc_root).parent, record=False,
                         cutover_reason=cutover_reason, by=by)
    begun = _retire_begun(st)
    say(f"{key}: retire codar-sounder"
        + (" (resuming the retire begun earlier)" if begun else "")
        + (" (dry run)" if dry_run else ""))
    if dry_run:
        say("  0. pre-flight: read chirp-recorder's sink switch, check what "
            "moves aside, record both")
        say("       hs-uploader sink status --json")
        for s in steps:
            say(f"  {RETIRE_STEP[s.phase]}. {s.text}")
            if s.argv:
                say(f"       {' '.join(s.argv)}")
        say("dry run; nothing changed")
        return 0

    # Pre-flight: reads only.  Every refusal here leaves the station as it
    # stood.
    found, why = _sink_found(run)
    if found is None:
        raise MigrateRefused(why)
    if found["file_state"] == "off":
        raise MigrateRefused(
            f"chirp-recorder's sink switch reads off, which an operator set; "
            f"retire would raise it to upload.  Set it to fill or upload "
            f"first (hs-uploader sink set chirp-recorder fill --reason TEXT "
            f"--by NAME), or leave codar-sounder running")
    if found["file_state"] == "missing":
        raise MigrateRefused(
            "hs-uploader sink status lists no chirp-recorder switch, so the "
            "raise to upload would fail with codar-sounder down; set it "
            "first (hs-uploader sink set chirp-recorder fill --reason TEXT "
            "--by NAME)")
    stamp = st.get("retire_stamp") or _today()
    _, _, why = _aside_plan(_codar_files(etc_root, key), stamp)
    if why:
        raise MigrateRefused(why)
    partner = None
    if not begun and cutover_reason is None:
        partner = _gate(etc_root, key, st, nights, force_reason)

    # One atomic write begins the retire.
    st = read_state(etc_root, key)
    if not _retire_begun(st):
        st["sink_before_retire"] = dict(found, read_at=_iso(
            datetime.now(timezone.utc)))
    st.setdefault("retire_stamp", stamp)
    if partner is not None:
        st["forced"] = force_reason.strip()
        st["forced_partner"] = partner
    if cutover_reason is not None:
        st.setdefault("cutover", cutover_reason)
    _write_state(etc_root, key, st)
    say(f"chirp-recorder's sink switch read "
        f"{st['sink_before_retire']['file_state']} before the retire "
        f"(effective {st['sink_before_retire']['effective']}); recorded")
    if partner is not None:
        say(f"forced: {st['forced']} (partner {partner}); recorded")

    def stop(msg: str) -> int:
        say(f"FAILED: {msg}")
        say(f"stopped; what ran stays.  Run `smd admin chirp retire {key}` "
            f"again to finish: each step resumes")
        return 1

    for s in steps:
        if s.phase == "aside":
            why = _move_aside(_codar_files(etc_root, key), stamp, etc_root,
                              say)
            if why:
                return stop(why)
            say(f"left: {_dropin(etc_root, key)} (the unit's drop-in, if any)"
                f" stays; the unit is disabled")
            continue
        if s.phase == "topology":
            left = _codar_left(etc_root)
            path = topology_path(etc_root)
            if left:
                say(f"{CODAR} stays in topology: {', '.join(left)} remain")
                continue
            try:
                if load_topology(path).is_enabled(CODAR):
                    set_component_enabled(CODAR, False, path)
                    say(f"{CODAR} disabled in {path}: no instance remains")
            except (OSError, ValueError) as exc:
                return stop(f"{s.text}: {exc}")
            continue
        if s.phase == "state":
            try:
                st = read_state(etc_root, key)
                if st is None:
                    raise MigrateRefused(f"{state_path(etc_root, key)} "
                                         f"vanished")
                st["retired_at"] = _iso(datetime.now(timezone.utc))
                _write_state(etc_root, key, st)
            except (OSError, MigrateRefused) as exc:
                return stop(f"{s.text}: {exc}")
            say(s.text)
            continue
        rc, out, err = _call(run, s.argv)
        if rc != 0:
            for line in (out + err).strip().splitlines():
                say(f"    {line}")
            return stop(f"{' '.join(s.argv)} (exit {rc})")
        say(s.text)
    return 0


# ==========================================================================
# The v3.100 fleet cutover: `smd align --apply` runs convert, then retire
# ==========================================================================
#
# Michael, 2026-12-21: "deprecate codar-sounder, make chirp-recorder active".
# The fleet ladder (AC0G-B4 and AC0G/S) ran `smd admin chirp check` and
# passed; every other station retires codar-sounder by that decision, with
# no night of its own.  So align, after its bring-up, does for each
# codar-sounder receiver on the host what an operator would type:
#
#   1. a receiver that already runs chirp-recorder from its own config, but
#      holds no state file (it never went through convert), is adopted: a
#      state file records it, and a missing sink switch is set to fill so
#      the retire's raise to upload has a switch to raise;
#   2. `convert` (above) for every receiver that has no chirp-recorder yet;
#   3. `retire` (above) for every receiver not retired, with the verdict
#      gate lifted (``cutover_reason``) and the reason kept in the state
#      file.
#
# A receiver convert refuses keeps codar-sounder running: nothing retires a
# receiver that has no chirp-recorder beside it.  The run says why and
# returns "failed"; the next align tries again.

CUTOVER_REASON = ("v3.100 fleet cutover: codar-sounder deprecated, "
                  "chirp-recorder replaces it (Michael, 2026-12-21)")
CUTOVER_BY = "smd align --apply"


def _codar_pending(etc_root: Path) -> list:
    """The receiver keys the cutover still owes a retire, sorted: every
    codar-sounder instance config left, and every state file whose retire
    began (its config may be aside already) but has no ``retired_at``."""
    keys = set(_codar_left(etc_root))
    for st in _states(etc_root):
        if st.get("key") and not st.get("retired_at") and _retire_begun(st):
            keys.add(st["key"])
    return sorted(keys)


def _unit_enabled(run: Runner, unit: str) -> bool:
    rc, out, _ = _call(run, ("systemctl", "is-enabled", unit))
    return rc == 0 and out.strip().splitlines()[-1:] == ["enabled"]


def _adopt(etc_root: Path, t: ConvertTarget, run: Runner, say) -> Optional[str]:
    """Record a receiver whose chirp-recorder runs already from its own
    config; None on success, else why not."""
    unit = chirp_unit(t.key)
    if not _unit_enabled(run, unit):
        return (f"{chirp_config(etc_root, t.key)} exists but {unit} is not "
                f"enabled: finish or undo that chirp-recorder by hand (or "
                f"move the file aside so convert writes it)")
    found, why = _sink_found(run)
    if found is None:
        return why
    if found["file_state"] == "missing":
        argv = ("hs-uploader", "sink", "set", CHIRP, "fill",
                "--reason", "adopted by the fleet cutover", "--by", CUTOVER_BY)
        rc, out, err = _call(run, argv)
        if rc != 0:
            return f"{' '.join(argv)} (exit {rc}): {(err or out).strip()}"
        say(f"{CHIRP} sink switch set to fill (it had none)")
    doc = _state_doc(t, [])
    doc["adopted"] = True
    _write_state(etc_root, t.key, doc)
    say(f"{t.key}: adopted the running {unit}; recorded in "
        f"{state_path(etc_root, t.key)}")
    return None


def cutover(root, *, run: Runner = default_run,
            say: Callable[[str], None] = print,
            pin: Optional[Pinner] = None) -> "tuple[str, str]":
    """Bring every codar-sounder receiver under ``root`` (standing for
    ``/``) to chirp-recorder alone.  Returns (outcome, detail) for align:
    ``left`` (no codar-sounder receiver here, and codar-sounder out of
    topology), ``ran`` (every one retired now or before, or, with no
    receiver, codar-sounder taken out of topology) or ``failed`` (one or more still run codar-sounder; the
    detail says which and why).  The caller holds the lifecycle lock."""
    try:
        clear_leftover(root, run=run, say=say)
        return _cutover(Path(root), run, say, pin)
    except MigrateRefused as exc:
        return "failed", f"codar-sounder still runs here: {exc}"


def _is_leftover(etc_root: Path, run: Runner) -> bool:
    """True when codar-sounder's shared config names a radiod and nothing here
    could run it: no program, no unit, no receiver config or cutover under
    way, and topology leaves it off (WW0WWV, 2026-12-30)."""
    shared = shared_config(CODAR, etc_root)
    if not (shared.exists() and config_radiods(shared)):
        return False
    if (os.path.lexists(Path(etc_root).parent / "usr" / "local" / "bin" / CODAR)
            or _codar_enabled(etc_root) or _codar_pending(etc_root)):
        return False
    rc, out, _ = run(["systemctl", "list-units", "--all", "--plain",
                      "--no-legend", f"{CODAR}@*.service"])
    return rc == 0 and not (out or "").strip()


def clear_leftover(root, *, run: Runner = default_run,
                   say: Callable[[str], None] = print) -> bool:
    """Move a leftover shared config aside, so align stops trying to move a
    receiver nobody runs.  True when it moved one.  The caller holds the
    lifecycle lock."""
    etc_root = Path(root) / "etc"
    if not _is_leftover(etc_root, run):
        return False
    shared = shared_config(CODAR, etc_root)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    aside = shared.with_name(f"{shared.name}.retired-{stamp}")
    try:
        os.rename(shared, aside)
    except OSError as exc:
        say(f"{CODAR}: not installed here, but its old {shared} would not "
            f"move aside: {exc}")
        return False
    say(f"{CODAR}: not installed here; its old {shared.name} moved aside to "
        f"{aside.name}")
    return True


def install_owed(root) -> bool:
    """True when codar-sounder receivers remain under ``root`` (standing for
    ``/``) and chirp-recorder is not installed (no /usr/local/bin/chirp-recorder):
    the cutover cannot start until chirp-recorder's install.sh has run."""
    root = Path(root)
    etc_root = root / "etc"
    shared = shared_config(CODAR, etc_root)
    unsplit = shared.exists() and bool(config_radiods(shared))
    if not _codar_pending(etc_root) and not unsplit:
        return False
    return not os.path.exists(root / "usr" / "local" / "bin" / CHIRP)


def _codar_enabled(etc_root: Path) -> bool:
    from .topology import load_topology
    path = topology_path(etc_root)
    return path.exists() and load_topology(path).is_enabled(CODAR)


def _retire_idle(etc_root: Path, run: Runner, say) -> "tuple[str, str]":
    """codar-sounder stands enabled with no receiver to move (a station with
    no SDR; the v3.99 update rig, 2026-12-22).  Stop whatever codar-sounder@
    unit remains and take codar-sounder out of topology, as the retire's
    step 3 does once no instance remains.  Its checkout and
    /var/lib/codar-sounder stay (purge_on_remove = false).  A unit that will
    not stop keeps it in topology, and the next align tries again."""
    rc, out, _ = run(["systemctl", "list-units", "--all", "--plain",
                      "--no-legend", f"{CODAR}@*.service"])
    units = [ln.split()[0] for ln in (out or "").splitlines()
             if ln.split() and ln.split()[0].startswith(f"{CODAR}@")]
    stuck = []
    for u in units:
        if run(["systemctl", "disable", "--now", u])[0] != 0:
            stuck.append(u)
    if stuck:
        return "failed", (f"no codar-sounder receiver here, but "
                          f"{', '.join(stuck)} would not stop; codar-sounder "
                          f"stays in topology")
    from .topology import set_component_enabled
    set_component_enabled(CODAR, False, topology_path(etc_root))
    say(f"{CODAR}: no receiver on this station; stopped "
        f"{', '.join(units) or 'nothing (no unit ran)'} and left topology")
    return "ran", ("no codar-sounder receiver on this station: codar-sounder "
                   "left topology (its checkout and data stay)")


def _cutover(root: Path, run: Runner, say, pin) -> "tuple[str, str]":
    etc_root = root / "etc"
    shared = shared_config(CODAR, etc_root)
    unsplit = shared.exists() and bool(config_radiods(shared))
    pending = _codar_pending(etc_root)
    if not pending and not unsplit:
        if _codar_enabled(etc_root):
            return _retire_idle(etc_root, run, say)
        return "left", "no codar-sounder receiver on this station"
    if not os.path.exists(root / "usr" / "local" / "bin" / CHIRP):
        return "failed", (f"codar-sounder still runs here "
                          f"({', '.join(pending) or shared.name}) and "
                          f"{CHIRP} is not installed: smd install {CHIRP}, "
                          f"then smd align --apply")
    problems: list = []
    lock = _lock(etc_root)
    try:
        adopt: list = []
        targets, refused, _ = _scan(etc_root, run, adoptable=adopt)
        for t in adopt:
            why = _adopt(etc_root, t, run, say)
            if why:
                problems.append(f"{t.key}: {why}")
        if targets or refused:
            if _convert(etc_root, None, run, False, say, pin) != 0:
                problems.append("convert did not finish: "
                                + ("; ".join(m for _, m in refused)
                                   or "see above"))
        for key in _codar_pending(etc_root):
            try:
                st = read_state(etc_root, key)
            except MigrateRefused as exc:
                problems.append(str(exc))
                continue
            if st is None:
                continue        # convert refused it; named above
            try:
                rc = _retire(etc_root, key, 1, None, run, False, say,
                             cutover_reason=CUTOVER_REASON, by=CUTOVER_BY)
            except MigrateRefused as exc:
                problems.append(f"{key}: {exc}")
                continue
            if rc != 0:
                problems.append(f"{key}: the retire stopped part way "
                                f"(see above)")
    finally:
        os.close(lock)
    left = _codar_pending(etc_root)
    if problems or left or (shared.exists() and config_radiods(shared)):
        still = ", ".join(left) or shared.name
        return "failed", (f"codar-sounder still runs for {still}: "
                          + "; ".join(problems or ["see above"]))
    return "ran", "every codar-sounder receiver now records with chirp-recorder"
