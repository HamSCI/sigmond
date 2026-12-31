"""Drift items for the unit kind.

* every unit a running component's deploy.toml declares must exist in the
  unit directory; a missing template (``x@.service``) is a fault only
  while an instance of it is enabled or active (a second radiod's
  ka9q-web@<id>, old shape).  ka9q-web 2.91's ``instance_units`` expand to
  one ka9q-web-<rid>.socket per env file, so a socket missing while its env
  file exists faults; its per-connection worker template is not declared,
  so no worker running is no item.  A listed timer must be enabled, unless the component's
  own service profile leaves it off (hf-timestd, ``profile_left_off``).
* a component topology enables but whose main service is stopped (an
  operator stopped it on purpose, as KFS-OMNI does hf-timestd) raises no
  fault for its units, only one drift item naming the stopped service.
  ``component_running`` is the one place that rule lives.
* sigmond's own systemd/sigmond-*.{service,timer,path} must match the
  installed copies byte for byte.  Whether they are enabled stays out of
  scope: several install on purpose without enabling.
* an enabled sigmond unit (or the service an enabled timer starts) whose
  ExecStart program is missing faults (``missing_program_items``).
* a unit enabled for a component that topology disables is drift.
* a stopped component whose local device reads absent (``dormant``)
  raises nothing here: align switched it off, or the device collector
  faults it.

install_own_units copies sigmond's own units the way install.sh does, so
`smd align --apply` can land units added after a station's install.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Mapping

from sigmond import component_state
from sigmond.drift.model import Item

_APPLY = "smd align --apply"
_OWN_GLOBS = ("sigmond-*.service", "sigmond-*.timer", "sigmond-*.path")

# The sigmond timers install.sh enables, and so `smd align --apply` enables
# where a station lacks one (a timer that arrived after its install).
# tests/test_align_enables_units.py parses install.sh and holds the two
# equal.  The rest stay off by design: heartbeat (fails until [heartbeat]
# is set), decode-health-collect (the operator's call), the per-client
# trims (trim-all covers them), the timing/radiod watchdogs and netguard.
INSTALL_ENABLED_TIMERS = (
    "sigmond-recorder-watchdog.timer",
    "sigmond-mdns.timer",
    "sigmond-time-sync.timer",
    "sigmond-link.timer",
    "sigmond-service-events.timer",
    "sigmond-ts1-advertise.timer",
    "sigmond-link-rac.timer",
    "sigmond-sdr-recover.timer",
    "sigmond-storage-trim-all.timer",
    "sigmond-gap-hourly.timer",
    "sigmond-path-tally.timer",
    "sigmond-integrity.timer",
    "sigmond-drift.timer",
    "sigmond-location-check.timer",
    "sigmond-timing-reconcile.timer",
    "sigmond-snapshot.timer",
    "sigmond-component-fetch.timer",
    "sigmond-storage.timer",
    "sigmond-storage-expire.timer",
)
# The .path units install.sh enables; align enables them the same way.
INSTALL_ENABLED_PATHS = (
    "sigmond-snapshot-request.path",
    "sigmond-watch-feed.path",
)
# `smd archive add` enables it, `smd archive remove --forget` disables it:
# align enables it only while /etc/sigmond/archive.toml names a drive.
ARCHIVE_HEALTH_TIMER = "sigmond-archive-health.timer"


def _declared(base: Path, name: str) -> list:
    """Unit names from deploy.toml [systemd] (units, then templated_units)."""
    deploy = None
    path = Path(base) / name / "deploy.toml"
    try:
        with open(path, "rb") as f:
            deploy = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        deploy = None
    if deploy is None:
        shim = component_state.fallback_shim_path(name)
        if shim is not None:
            try:
                with open(shim, "rb") as f:
                    deploy = tomllib.load(f)
            except (OSError, tomllib.TOMLDecodeError):
                deploy = None
    return component_state._systemd_unit_names(deploy or {})


declared_units = _declared


def main_service(units) -> "str | None":
    """The first declared non-template ``.service``, or None."""
    for u in units:
        if u.endswith(".service") and "@." not in u:
            return u
    return None


def component_running(units, enabled: bool,
                      service_active: Callable[[str], bool]) -> bool:
    """True when topology enables the component and its main service
    (``main_service(units)``) is active, or it declares no such service.

    A component that declares only templated units counts as running when
    enabled.  A declared main service that is missing reads as not running:
    this checks no unit file, so a caller that needs the install state
    checks existence itself."""
    if not enabled:
        return False
    svc = main_service(units)
    return svc is None or bool(service_active(svc))


# hf-timestd decides for itself which of its units run: its service profile
# (archive, rtp, fusion, full) and [services] overrides.  On an rtp station
# the profile leaves timestd-fusion.service and timestd-chrony-monitor.timer
# off, so neither align nor the drift report may treat them as wanted.
HF_TIMESTD = "hf-timestd"

# ka9q-web before 2.91 ran a resident ka9q-web.service; while that is still
# enabled the station has not migrated (`smd install ka9q-web` does it).
KA9Q_WEB = "ka9q-web"
KA9Q_WEB_LEGACY = "ka9q-web.service"


def profile_left_off(base: Path, name: str, *, run=None) -> tuple:
    """(the declared units the component's own service profile leaves off,
    None), or (None, why) when that cannot be read.

    Only hf-timestd has a profile: `<base>/hf-timestd/venv/bin/hf-timestd
    profile show --json` (hf-timestd cli.py), whose "services" map holds a
    row per service with "enabled" and "unit".  Another component leaves
    nothing off.  A caller that gets None fails closed (align enables
    nothing for hf-timestd) or keeps its old behaviour (the drift report)."""
    on_off, why = profile_units(base, name, run=run)
    return (None, why) if on_off is None else (on_off[1], None)


def profile_units(base: Path, name: str, *, run=None) -> tuple:
    """((the units the component's service profile runs, the units it
    leaves off), None), or (None, why) when the profile cannot be read.
    As `profile_left_off`, from one `profile show --json`; a component
    without a profile runs and leaves off nothing by name."""
    import json
    if name != HF_TIMESTD:
        return (frozenset(), frozenset()), None
    run = run or subprocess.run
    binary = Path(base) / name / "venv" / "bin" / "hf-timestd"
    if not binary.is_file():
        return None, f"no {binary} to read its service profile"
    try:
        r = run([str(binary), "profile", "show", "--json"],
                capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"hf-timestd profile show failed ({exc})"
    if r.returncode != 0:
        why = ((r.stderr or "").strip().splitlines() or [""])[-1]
        return None, (f"hf-timestd profile show failed (exit {r.returncode})"
                      + (f": {why}" if why else ""))
    try:
        rows = json.loads(r.stdout or "")["services"]
        on, off = set(), set()
        for row in rows.values():
            if not isinstance(row["enabled"], bool) or not isinstance(row["unit"], str):
                raise TypeError("a service row lacks enabled/unit")
            if row["unit"]:
                (on if row["enabled"] else off).add(row["unit"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        return None, f"hf-timestd profile show --json unreadable ({exc})"
    return (on, off), None


def _exists(unit_dir: Path, unit: str) -> bool:
    p = Path(unit_dir) / unit
    return p.exists() or p.is_symlink()


def own_unit_files(sigmond_repo: Path) -> list:
    out = []
    for pat in _OWN_GLOBS:
        out.extend(sorted((Path(sigmond_repo) / "systemd").glob(pat)))
    return [p for p in out if p.is_file()]


def install_own_tmpfiles(sigmond_repo: Path, dest: Path) -> list:
    """Copy sigmond's missing or changed tmpfiles.d entries into ``dest``, as
    install.sh does once.  They say so in their first line; the other
    sigmond-*.conf files are unit drop-ins.  Returns the paths written."""
    wrote = []
    for src in sorted((Path(sigmond_repo) / "systemd").glob("sigmond-*.conf")):
        text = src.read_bytes()
        if not text.startswith(b"# /etc/tmpfiles.d/"):
            continue
        dst = Path(dest) / src.name
        if not _differs(src, dst):
            continue
        tmp = dst.with_name(f".{src.name}.new")
        tmp.write_bytes(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, dst)
        wrote.append(dst)
    return wrote


def _differs(src: Path, dst: Path) -> bool:
    try:
        return dst.read_bytes() != src.read_bytes()
    except OSError:
        return True


def unit_items(base: Path, enabled: Mapping[str, bool], *,
               sigmond_repo: Path,
               unit_dir: Path = Path("/etc/systemd/system"),
               is_enabled: Callable[[str], bool],
               service_active: Callable[[str], bool],
               template_instances: Callable[[str], int],
               service_crashed: Callable[[str], bool] = lambda unit: False,
               dormant=frozenset(),
               left_off: Callable[[str], "set | None"] = lambda name: None,
               retired=None) -> list:
    """``left_off(name)``: the units the component's own service profile
    leaves off (`profile_left_off`), or None when unknown.  An installed
    timer it names raises no "not enabled" fault.

    ``service_crashed``: the main service is down though nobody stopped it
    (`build_report.systemctl_crashed`).  Its component is in use, so its
    missing and disabled units still fault.

    ``dormant``: components whose local device reads absent (v3.94
    Task 8).  A stopped one raises no "not running" drift: `smd start`
    refuses it, and `smd check` reads it "dormant" (or the device
    collector faults it, when it recorded from the device before).

    ``retired``: sigmond's retired units (default
    ``unit_moves.RETIRED_OWN``), which `missing_program_items` leaves to
    the retire fault."""
    out = []
    unit_dir = Path(unit_dir)
    for name in sorted(enabled):
        units = _declared(base, name)
        if enabled[name]:
            svc = main_service(units)
            # A stop is deliberate only when the service is installed; a
            # missing main service is a failed install and faults below.
            if (svc is not None and _exists(unit_dir, svc)
                    and not component_running(units, True, service_active)):
                if name in dormant:
                    continue
                crashed = service_crashed(svc)
                state = ("has failed or is still starting" if crashed
                         else "is not running")
                out.append(Item("unit", "drift", svc,
                                f"{name} is enabled but {svc} {state}",
                                f"smd start {name}"))
                if not crashed:
                    continue
            if (name == KA9Q_WEB and _exists(unit_dir, KA9Q_WEB_LEGACY)
                    and is_enabled(KA9Q_WEB_LEGACY)):
                # Old shape still resident: its env files are not sockets
                # yet, so one pending action instead of a fault per socket.
                out.append(Item("unit", "drift", KA9Q_WEB_LEGACY,
                                "ka9q-web not migrated to 2.91: run smd "
                                "install ka9q-web", "smd install ka9q-web"))
                continue
            for u in units:
                if not _exists(unit_dir, u):
                    if "@." in u and template_instances(u) <= 0:
                        continue  # no instance needs the template
                    out.append(Item("unit", "fault", u,
                                    f"{name} declares {u}; not installed in "
                                    f"{unit_dir}", _APPLY))
                elif (u.endswith(".timer") and "@." not in u
                      and u not in (left_off(name) or ())
                      and not is_enabled(u)):
                    out.append(Item("unit", "fault", u,
                                    f"{name} timer {u} is installed but not "
                                    "enabled", _APPLY))
        else:
            for u in units:
                if ("@." not in u and _exists(unit_dir, u)
                        and is_enabled(u)):
                    out.append(Item(
                        "unit", "drift", u,
                        f"{u} is enabled; topology disables {name}",
                        f"smd disable {name} (stops and disables its units)"))
    for src in own_unit_files(sigmond_repo):
        dst = unit_dir / src.name
        if not _exists(unit_dir, src.name):
            out.append(Item("unit", "fault", src.name,
                            f"sigmond unit {src.name} is not installed",
                            _APPLY))
        elif _differs(src, dst):
            out.append(Item("unit", "fault", src.name,
                            f"installed {src.name} differs from sigmond's "
                            "copy", _APPLY))
    out += missing_program_items(base, sigmond_repo=sigmond_repo, unit_dir=unit_dir,
                                 is_enabled=is_enabled, retired=retired)
    return out


# ExecStart= prefixes systemd reads before the path (systemd.service(5)).
_EXEC_PREFIXES = "-@:+!"


def _unit_values(path: Path, key: str) -> list:
    """Every ``key=`` value in a unit file, in order; [] when unreadable."""
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith(key + "="):
            out.append(line[len(key) + 1:].strip())
    return out


def exec_programs(service_file: Path) -> list:
    """The absolute program path of each ExecStart= in ``service_file``.
    A relative name (systemd searches its own PATH) yields none."""
    out = []
    for value in _unit_values(service_file, "ExecStart"):
        prog = value.split()[0].lstrip(_EXEC_PREFIXES) if value.split() else ""
        if prog.startswith("/"):
            out.append(prog)
    return out


def _runs(unit: str, unit_dir: Path) -> str:
    """The service a unit runs: itself, or the one a timer names (Unit=,
    else the timer's own stem)."""
    if unit.endswith(".service"):
        return unit
    named = _unit_values(Path(unit_dir) / unit, "Unit")
    return named[-1] if named else unit[:-len(".timer")] + ".service"


def _program_fix(prog: str, sigmond_repo: Path) -> str:
    """Re-make the link install.sh makes: ``<prog>`` -> the checkout's
    bin/<name> or scripts/<name>[.py], when one exists; else install.sh."""
    name = Path(prog).name
    for rel in (f"bin/{name}", f"scripts/{name}", f"scripts/{name}.py"):
        src = Path(sigmond_repo) / rel
        if src.is_file():
            return f"ln -sf {src} {prog}"
    return f"bash {Path(sigmond_repo) / 'install.sh'}"


def missing_program_items(base: Path, *, sigmond_repo: Path, unit_dir: Path,
                          is_enabled: Callable[[str], bool], retired=None) -> list:
    """A fault for each enabled sigmond unit whose ExecStart program is
    missing (absent, or a link that dangles): systemd fails it with
    203/EXEC at every run.  AC0G-B2, 2026-12-01: align copied
    sigmond-t6-stuck-watchdog's units and enabled its timer, but only
    install.sh links the program into /usr/local/sbin.

    It reads the installed sigmond-*.{service,timer} (the copies systemd
    runs) and, for a timer, the service it starts.  It leaves alone a unit
    sigmond retired (``retired``, default ``unit_moves.RETIRED_OWN``: the
    retire fault covers it, fixed by align) and one another component's
    deploy.toml lists (its own install governs it).  The fix it names: the
    link install.sh makes, or install.sh itself; ``systemctl disable --now``
    for a unit this sigmond no longer ships."""
    from sigmond import unit_moves
    unit_dir = Path(unit_dir)
    if retired is None:
        retired = unit_moves.RETIRED_OWN
    gone = {u for r in retired for u in r.units}
    shipped = {p.name for p in own_unit_files(sigmond_repo)}
    try:
        checkouts = sorted(p.name for p in Path(base).iterdir()
                           if (p / "deploy.toml").is_file())
    except OSError:
        checkouts = []
    others = {u for u, owners in unit_moves.unit_shippers(base, checkouts).items()
              if set(owners) - {"sigmond"}}
    installed = sorted({p.name for pat in ("sigmond-*.service", "sigmond-*.timer")
                        for p in unit_dir.glob(pat)
                        if "@" not in p.name})
    out = []
    for unit in installed:
        if unit in gone or unit in others or not is_enabled(unit):
            continue
        service = _runs(unit, unit_dir)
        if service in gone or service in others:
            continue
        for prog in exec_programs(unit_dir / service):
            if os.path.exists(prog):
                continue
            via = "" if service == unit else f" (via {service})"
            if unit in shipped:
                out.append(Item("unit", "fault", unit,
                                f"{unit} is enabled but its program {prog}{via} "
                                "is missing; systemd fails it with 203/EXEC",
                                _program_fix(prog, sigmond_repo)))
            else:
                out.append(Item("unit", "fault", unit,
                                f"{unit} is enabled but its program {prog}{via} "
                                "is missing, and this sigmond no longer ships "
                                f"{unit}", f"systemctl disable --now {unit}"))
            break
    return out


def excepted_units(exceptions_path, now) -> tuple:
    """(unit names a live drift exception covers, the read error or None).
    A live exception has not passed its ``until``; an expired test is the
    restore the fault asks for, so it covers nothing."""
    from sigmond.drift import exceptions as drift_exceptions
    path = Path(exceptions_path or drift_exceptions.DEFAULT_PATH)
    now = now or datetime.now(timezone.utc)
    excs, err = drift_exceptions.load_checked(path, now)
    today = now.astimezone(timezone.utc).date() if now.tzinfo else now.date()
    names = {e.key[len("unit:"):] for e in excs
             if e.key.startswith("unit:") and today <= e.until}
    return names, err


def install_own_units(sigmond_repo: Path, unit_dir: Path, *,
                      run=subprocess.run, exceptions_path=None, now=None,
                      say: Callable[[str], None] = print) -> list:
    """Copy missing or changed sigmond units into unit_dir (0644, atomic).

    Final review I3: a unit a drift exception covers (``unit:<name>``,
    standing or test, not yet ended) stays as it is, installed or not
    (one line through ``say``), and so does every
    installed unit that differs while the exceptions file cannot be read.
    An installed unit this replaces is kept first as
    ``<unit>.bak-drift-<UTC stamp>``; ``say`` gets one line per
    replacement.

    Enables and starts nothing.  Returns the names written.  ``run`` is
    kept for callers that inject a runner; the copy itself needs none.
    """
    unit_dir = Path(unit_dir)
    excepted, err = excepted_units(exceptions_path, now)
    stamp = (now or datetime.now(timezone.utc)).astimezone(
        timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if err is not None:
        say(f"  sigmond-units: {err}; no installed unit is replaced")
    wrote = []
    for src in own_unit_files(sigmond_repo):
        dst = unit_dir / src.name
        present = dst.is_file()
        if present and not _differs(src, dst):
            continue
        if src.name in excepted:
            # Missing or hand-edited on purpose: either way, left alone.
            say(f"  sigmond-units: left {src.name} as it is: a drift "
                f"exception covers unit:{src.name}")
            continue
        if present and err is not None:
            continue
        bak = None
        if present:
            bak = dst.with_name(f"{src.name}.bak-drift-{stamp}")
            shutil.copy2(dst, bak)
        fd, tmp = tempfile.mkstemp(dir=unit_dir, prefix=f".{src.name}.")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(src.read_bytes())
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o644)
            os.replace(tmp, dst)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        if bak is not None:
            say(f"  sigmond-units: replaced {src.name}; the old copy is "
                f"{bak}")
        wrote.append(src.name)
    return wrote
