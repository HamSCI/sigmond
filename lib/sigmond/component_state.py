"""Lifecycle state inference for sigmond-managed components.

A component progresses through these stages:

    available  →  installed  →  configured  →  enabled  →  running

`available`   the source repo is cloned at /opt/git/sigmond/<name>/ but the
              operator hasn't run any setup steps yet (no [build] produces
              artifacts on disk).

`installed`   the deploy.toml's [build] produces paths all exist (typically
              /opt/<name>/venv/bin/<name> and friends — `smd install` ran).

`configured`  every [[install.steps]] kind="render" dst path exists (typically
              /etc/<name>/<name>-config.toml — the operator ran a config
              wizard or manually populated the file).

`enabled`     /etc/sigmond/topology.toml has [component.<name>] enabled = true.

`running`     at least one of the deploy.toml [systemd] units is active.

Constraint: `smd start` / `smd restart` REFUSE to operate on components that
are not yet configured.  The state model is the single source of truth for
that check.

This module is pure (no side effects) — readers query the filesystem and
topology; they don't mutate anything.
"""

from __future__ import annotations

import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

GIT_BASE = Path("/opt/git/sigmond")


@dataclass(frozen=True)
class ComponentState:
    """Inferred lifecycle state for one component."""

    name: str

    # Filesystem signals (each independently true/false)
    cloned:     bool   # source repo exists at /opt/git/sigmond/<name>/
    installed:  bool   # all [build] produces paths exist
    configured: bool   # all [[install.steps]] render dst paths exist
    enabled:    bool   # topology entry exists with enabled = true
    active:     bool   # at least one [systemd] unit is currently active

    # Number of declared units that are inactive (for display)
    inactive_unit_count: int = 0
    active_unit_count:   int = 0

    # ----- derived properties -----

    @property
    def stage(self) -> str:
        """Single keyword summarising the most-advanced stage reached."""
        if self.active:
            return "running"
        if self.enabled:
            return "enabled"
        if self.configured:
            return "configured"
        if self.installed:
            return "installed"
        if self.cloned:
            return "downloaded"   # source cloned but not yet built
        return "available"        # in the catalog, not downloaded

    @property
    def can_start(self) -> bool:
        """True iff a `smd start` of this component is safe to attempt.

        Hard gate: must be installed AND configured.  Sigmond refuses to
        invoke systemctl on a component that hasn't been through both
        `smd install` and `smd config init` — would either fail with a
        cryptic error from the unit file or silently produce no output.
        """
        return self.installed and self.configured

    @property
    def display_status(self) -> str:
        """Operator-friendly one-liner naming the next command needed.

        Drops the "sudo " prefix from suggested commands — sigmond now
        auto-elevates via sudo when invoked as a non-root user, so the
        prefix is just noise.
        """
        if not self.cloned:
            return f"available — needs: smd install {self.name}"
        if not self.installed:
            return f"downloaded — needs: smd install {self.name}"
        if not self.configured:
            return f"installed — needs: smd config init {self.name}"
        if not self.enabled:
            return f"configured — enable with: smd enable {self.name}"
        if not self.active:
            return "enabled, stopped"
        return "enabled, running"


# ---------------------------------------------------------------------------
# Detection helpers (pure)
# ---------------------------------------------------------------------------


def _read_deploy_toml(name: str) -> Optional[dict]:
    """Return parsed deploy.toml for a component, or None if missing."""
    path = GIT_BASE / name / "deploy.toml"
    if not path.exists():
        return None
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None


_REPO_SHIMS = Path(__file__).resolve().parents[2] / "etc" / "clients"
_INSTALLED_SHIMS = Path("/etc/sigmond/clients")


def fallback_shim_path(name: str, *, repo: Path = _REPO_SHIMS,
                       installed: Path = _INSTALLED_SHIMS) -> Optional[Path]:
    """The lifecycle shim for a deploy-less component, or None.

    The running sigmond checkout's own etc/clients/ copy comes first.
    install.sh copies those files into /etc/sigmond/clients/ once, and
    nothing refreshes the copies: AC0G-B1 (2026-11-11) still held its
    09-28 ka9q-web shim without the 10-31 `templated_units` entry, so
    `smd disable ka9q-web` stopped ka9q-web.service and left
    ka9q-web@ac0g-b1-b running.  The installed copy remains the fallback
    for a host whose checkout lacks the file.
    """
    for base in (repo, installed):
        path = base / f"{name}.deploy.toml"
        if path.exists():
            return path
    return None


def _read_shim_deploy(name: str) -> Optional[dict]:
    """Synthesized lifecycle shim for deploy-less components (non-conformant
    infra like igmp-querier carries its [systemd] units here)."""
    path = fallback_shim_path(name)
    if path is None:
        return None
    try:
        with open(path, "rb") as f:
            return tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return None


def _produces_paths(deploy: dict) -> list[Path]:
    """Paths that should exist after a successful `smd install`.

    Reads [build].produces (a list of absolute path strings).
    """
    build = deploy.get("build") or {}
    produces = build.get("produces") or []
    return [Path(p) for p in produces if isinstance(p, str)]


def _render_dst_paths(deploy: dict) -> list[Path]:
    """Paths that the install steps' kind="render" entries produce.

    These are the config files an operator would populate (template
    -> /etc/<name>/<name>-config.toml etc.).  A component is "configured"
    iff every render dst exists.
    """
    install = deploy.get("install") or {}
    steps = install.get("steps") or []
    out: list[Path] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        if step.get("kind") == "render":
            dst = step.get("dst")
            if isinstance(dst, str):
                out.append(Path(dst))
    return out


def _systemd_unit_names(deploy: dict) -> list[str]:
    """Concrete + templated unit names the deploy.toml claims this component
    contributes to systemd."""
    sd = deploy.get("systemd") or {}
    out: list[str] = []
    for u in sd.get("units") or []:
        if isinstance(u, str):
            out.append(u)
    for u in sd.get("templated_units") or []:
        if isinstance(u, str):
            out.append(u)
    # instance_units ("ka9q-web-{instance}.socket"): concrete names, one per
    # env file lifecycle finds, so callers that stop, check or drift-test
    # names never see the "{instance}" placeholder.
    if sd.get("instance_units"):
        from sigmond.lifecycle import expand_instance_units
        out.extend(r.unit for r in expand_instance_units(
            "", sd.get("instance_units"), "",
            env_dir=str(sd.get("env_dir") or "")))
    return out


def _expand_running_instances(template: str) -> list[str]:
    """Given a templated unit name like 'foo@.service', enumerate currently
    active instances via `systemctl list-units --state=active`."""
    if "@." not in template:
        return [template]
    pattern = template.replace("@.", "@*.")
    r = subprocess.run(
        ["systemctl", "list-units", "--type=service", "--no-legend",
         "--no-pager", "--state=active", pattern],
        capture_output=True, text=True,
    )
    out: list[str] = []
    for line in r.stdout.splitlines():
        parts = line.strip().split()
        if parts:
            out.append(parts[0])
    return out


def _any_unit_active(deploy: dict) -> tuple[bool, int, int]:
    """Returns (any_active, active_count, total_instance_count).

    `total_instance_count` is best-effort — for templated units we count
    only the active instances (we don't know "how many should there be"
    without parsing the operator's per-instance config), but for concrete
    units we always count exactly one.
    """
    units = _systemd_unit_names(deploy)
    if not units:
        return (False, 0, 0)
    active_n = 0
    total = 0
    for u in units:
        if "@." in u:
            instances = _expand_running_instances(u)
            active_n += len(instances)
            total += len(instances)
        else:
            total += 1
            r = subprocess.run(
                ["systemctl", "is-active", "--quiet", u],
                capture_output=True,
            )
            if r.returncode == 0:
                active_n += 1
    return (active_n > 0, active_n, total)


def _topology_enabled(topology, name: str) -> bool:
    """Read enabled flag for a component from a topology object.

    Returns False if the component isn't declared in the topology at all.
    """
    components = getattr(topology, "components", None)
    if components is None and isinstance(topology, dict):
        components = topology.get("components") or {}
    if not components:
        return False
    comp = components.get(name) if hasattr(components, "get") else None
    if comp is None:
        return False
    enabled = getattr(comp, "enabled", None)
    if enabled is None and hasattr(comp, "get"):
        enabled = comp.get("enabled")
    return bool(enabled)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _active_via_lifecycle(*candidate_names: str) -> tuple[bool, int, int]:
    """Fallback active-check for components without a deploy.toml.

    Tries each candidate name in turn against sigmond.lifecycle.resolve_units,
    which has a hardcoded shim for components like ka9q-radio (where the
    unit set isn't declared in a deploy.toml because the upstream C project
    doesn't carry sigmond contract metadata).  The catalog entry's name
    and its topology_alias both feed in here — radiod's catalog name is
    "radiod" but the shim is keyed under "ka9q-radio".
    """
    try:
        from sigmond.lifecycle import resolve_units
    except ImportError:
        return (False, 0, 0)
    for name in candidate_names:
        if not name:
            continue
        try:
            units = resolve_units([name], [name])
        except Exception:
            continue
        if not units:
            continue
        active_n = 0
        total = 0
        for u in units:
            if u.orphaned:
                continue
            total += 1
            r = subprocess.run(
                ["systemctl", "is-active", "--quiet", u.unit],
                capture_output=True,
            )
            if r.returncode == 0:
                active_n += 1
        return (active_n > 0, active_n, total)
    return (False, 0, 0)


@dataclass
class Ka9qWebActivity:
    """What ka9q_web_activity read: the units it checked and their state."""
    active: bool
    enabled: bool
    active_n: int
    total_n: int
    units: list
    # ka9q-web's native-build-failed marker stands: a build or migration
    # failed (or was killed), so the page is down whatever the units say.
    failed: bool = False
    hint: str = ""


KA9Q_WEB_LEGACY_UNIT = "ka9q-web.service"
# KJ6MKI's hand install: a socket of his own plus an nginx site.
KJ6MKI_SOCKET = "ka9q-web-ws.socket"
KJ6MKI_SITE_LINK = Path("/etc/nginx/sites-enabled/ka9q-web-ws")
NGINX_UNIT = "nginx.service"
# bin/smd's _NATIVE_BUILD_FAILED: one file per builder whose build failed.
NATIVE_BUILD_FAILED_DIR = Path("/var/lib/sigmond/native-build-failed")
KA9Q_WEB_FAILED_HINT = ("page down: build or migration failed - run "
                        "smd align --apply (or smd install ka9q-web)")


def ka9q_web_legacy_units() -> list:
    """The resident units an old-shape ka9q-web runs: ka9q-web.service for
    the first radiod plus ka9q-web@<id>.service for each further radiod.
    The old writer kept <id>.env in the same env_dir the 2.91 writer uses,
    so the env files name the @ instances."""
    from sigmond.lifecycle import expand_instance_units
    sd = (_read_shim_deploy("ka9q-web") or {}).get("systemd") or {}
    return [KA9Q_WEB_LEGACY_UNIT] + [
        r.unit for r in expand_instance_units(
            "", ["ka9q-web@{instance}.service"], "",
            env_dir=str(sd.get("env_dir") or ""))]


def ka9q_web_not_migrated(run=None) -> bool:
    """True while the station still serves ka9q-web in an old shape: the
    resident ka9q-web.service, or KJ6MKI's hand install (his
    ka9q-web-ws.socket, or his nginx site link), is enabled or active.  It
    runs that shape until `smd install ka9q-web` (or align) migrates it,
    whatever env files it already has."""
    run = run or subprocess.run
    if any(run(["systemctl", verb, "--quiet", unit],
               capture_output=True).returncode == 0
           for unit in (KA9Q_WEB_LEGACY_UNIT, KJ6MKI_SOCKET)
           for verb in ("is-enabled", "is-active")):
        return True
    return KJ6MKI_SITE_LINK.is_symlink() or KJ6MKI_SITE_LINK.exists()


def ka9q_web_activity(run=None) -> Ka9qWebActivity:
    """ka9q-web's running state, for compute_state and `smd component list`.

    ka9q-web 2.91 serves each radiod's page through ka9q-web-<rid>.socket
    (the shim's instance_units, one per env file) behind nginx.  It reads
    running while every socket AND nginx.service are active; a worker
    (ka9q-web-<rid>@<conn>.service) exists only during a connection, so
    none is asked about.  nginx counts in the totals but is never a
    lifecycle unit: `smd stop ka9q-web` leaves it alone.  ``enabled``: every
    socket is enabled.  nginx's own enablement is not read: an nginx that
    is active but not enabled reads running now and will not come back
    after a reboot.

    An upgraded station that has not migrated (ka9q-web.service still
    enabled or active) reports on the old shape instead: ka9q-web.service
    plus ka9q-web@<id>.service for every env file the old writer kept in
    the same directory.  Reading those env files as sockets would call a
    serving multi-radiod station down (AC0G-B1, AI6VN-PM, KFS-SE-NW,
    KFS-OMNI-SW).

    While ka9q-web's native-build-failed marker stands it never reads
    running: ``failed`` is set, with ``hint`` naming the fix."""
    kw = _ka9q_web_units_activity(run)
    if (NATIVE_BUILD_FAILED_DIR / "ka9q-web").exists():
        # After a failed or killed build or migration the units may all be
        # up and serve nothing (final review I2): never read running.
        return Ka9qWebActivity(False, kw.enabled, 0, kw.total_n, kw.units,
                               failed=True, hint=KA9Q_WEB_FAILED_HINT)
    return kw


def _ka9q_web_units_activity(run=None) -> Ka9qWebActivity:
    run = run or subprocess.run

    def _ok(verb, unit):
        return run(["systemctl", verb, "--quiet", unit],
                   capture_output=True).returncode == 0

    if ka9q_web_not_migrated(run):
        units = ka9q_web_legacy_units()
        up = [u for u in units if _ok("is-active", u)]
        enabled = _ok("is-enabled", KA9Q_WEB_LEGACY_UNIT)
        return Ka9qWebActivity(len(up) == len(units), enabled, len(up),
                               len(units), units)
    sockets = [u for u in _systemd_unit_names(_read_shim_deploy("ka9q-web") or {})
               if u.endswith(".socket")]
    if not sockets:
        return Ka9qWebActivity(False, False, 0, 0, [])
    up = [u for u in sockets if _ok("is-active", u)]
    nginx_up = _ok("is-active", NGINX_UNIT)
    enabled = all(_ok("is-enabled", u) for u in sockets)
    active_n = len(up) + int(nginx_up)
    total_n = len(sockets) + 1
    return Ka9qWebActivity(active_n == total_n, enabled, active_n, total_n,
                           sockets)


SYSTEMD_SYSTEM = Path("/etc/systemd/system")

# Ordered lifecycle, 1..6 — drives the progress display.
STAGES = ("available", "downloaded", "installed",
          "configured", "enabled", "running")
_STAGE_NEXT = {
    "available":  "smd install {n}",
    "downloaded": "smd install {n}",
    "installed":  "smd config init {n}",
    "configured": "smd enable {n}",
    "enabled":    "smd start {n}",
    "running":    "",
}


def stage_index(stage: str) -> int:
    """1-based position (available=1 .. running=6); 0 if unknown."""
    try:
        return STAGES.index(stage) + 1
    except ValueError:
        return 0


def progress_bar(stage: str, total: int = 6,
                 filled: str = "\u25cf", empty: str = "\u25cb") -> str:
    """A 6-segment progress glyph, filled up to the current stage."""
    n = stage_index(stage)
    return filled * n + empty * max(0, total - n)


def next_hint(stage: str, name: str) -> str:
    """The next command to run from this stage (empty when nothing left)."""
    tmpl = _STAGE_NEXT.get(stage, "")
    return tmpl.format(n=name) if tmpl else ""


def _needs_config(deploy) -> bool:
    """A component needs a 'configured' stage iff it declares a [contract.config]
    entry or a kind='render' install step (an operator-populated file)."""
    if not deploy:
        return False
    if (deploy.get("contract") or {}).get("config"):
        return True
    for step in (deploy.get("install") or {}).get("steps") or []:
        if isinstance(step, dict) and step.get("kind") == "render":
            return True
    return False


def _deployless_runs(name: str) -> bool:
    """Deploy-less components that are nonetheless long-running services."""
    return name in ("ka9q-radio", "ka9q-web", "radiod")


def applicable_stages(name: str, deploy=None, kind: str = None) -> list:
    """The lifecycle stages that actually apply to this component.

    Libraries/tools terminate at 'installed'; components with no systemd units
    skip enable/run; components with no config step skip 'configured'.  So the
    track length itself conveys how involved a package is.
    """
    base = ["available", "downloaded", "installed"]
    if kind == "library":
        # Editable source deps: cloning IS installing (no build/config/enable;
        # consumers pip-install -e from the clone).  Download == install.
        return ["available", "installed"]
    if deploy is None:
        deploy = _read_deploy_toml(name) or _read_shim_deploy(name)
    # instance_units count even with no instance yet: ka9q-web before its
    # first env file is still a service that enables and runs.
    has_units = ((bool(_systemd_unit_names(deploy))
                  or bool((deploy.get("systemd") or {}).get("instance_units")))
                 if deploy else _deployless_runs(name))
    stages = list(base)
    if _needs_config(deploy):
        stages.append("configured")
    if has_units:
        stages += ["enabled", "running"]
    return stages


def stage_progress(state: "ComponentState", track: list) -> tuple:
    """Return (pos, reached_stage, next_stage) within *track* — the furthest
    contiguous stage the component has satisfied."""
    satisfied = {
        "available":  True,
        "downloaded": state.cloned,
        "installed":  state.installed,
        "configured": state.configured,
        "enabled":    state.enabled,
        "running":    state.active,
    }
    pos = 0
    for i, stg in enumerate(track):
        if satisfied.get(stg, False):
            pos = i
        else:
            break
    nxt = track[pos + 1] if pos + 1 < len(track) else None
    return pos, track[pos], nxt


def _install_artifacts_present(name: str, deploy) -> bool:
    """'smd install ran' signal when no [build].produces is declared: a clone
    is not enough — look for real build/link artifacts."""
    base = GIT_BASE / name
    if (base / "venv").exists():
        return True
    for d in (Path("/usr/local/bin"), Path("/usr/local/sbin")):
        if (d / name).exists():
            return True
    if deploy is not None:
        for u in _systemd_unit_names(deploy):
            if (SYSTEMD_SYSTEM / u).exists():
                return True
        for step in (deploy.get("install") or {}).get("steps") or []:
            if isinstance(step, dict) and step.get("kind") == "link":
                dst = step.get("dst")
                if isinstance(dst, str) and Path(dst).exists():
                    return True
    return False


def _radiod_built(name: str) -> bool:
    """ka9q-radio's binary lives at /usr/local/sbin/radiod (name != binary)."""
    if name in ("ka9q-radio", "radiod"):
        return Path("/usr/local/sbin/radiod").exists()
    if name == "ka9q-web":
        # Binary alone is not enough: `make install` also ships the web
        # assets, and a flush that removes /usr/local/share/ka9q-web
        # while the binary survives leaves a server that 404s every
        # page (B4 2026-07-23).  Require both.
        return (Path("/usr/local/sbin/ka9q-web").exists()
                and Path("/usr/local/share/ka9q-web/html/radio.html").exists())
    return False


def compute_state(name: str, topology=None, alias: str = None) -> ComponentState:
    """Compute the lifecycle state for one component name.

    `topology` may be a sigmond.topology.Topology object or a dict-like
    structure with a `components` mapping.  When None, the component's
    `enabled` flag is reported as False (caller can pass a loaded
    topology if they want richer reporting).

    `alias` is the catalog entry's topology_alias when set — used as a
    second-chance lookup against sigmond.lifecycle's fallback shims.
    radiod's catalog name is "radiod" but the shim is keyed on
    "ka9q-radio" (the URL stem).  Without alias, components with a
    different catalog name vs lifecycle key would never match.
    """
    cloned = (GIT_BASE / name).exists()
    deploy = _read_deploy_toml(name) if cloned else None
    # Topology may key the entry under either the catalog name or the
    # topology_alias (radiod's catalog name is "radiod" but topology
    # has [component.ka9q-radio]).  Check both.
    enabled = False
    if topology is not None:
        enabled = (_topology_enabled(topology, name) or
                   (bool(alias) and _topology_enabled(topology, alias)))

    if not cloned:
        return ComponentState(
            name=name, cloned=False, installed=False, configured=False,
            enabled=enabled, active=False,
        )

    if deploy is None:
        # Component is cloned but doesn't ship a deploy.toml (radiod's
        # upstream ka9q-radio is the canonical example — no sigmond
        # install.sh, the binary lives at /usr/local/sbin/radiod from
        # an out-of-band ka9q-update build).  No filesystem fingerprint
        # we can verify against, so just trust the cloned state: assume
        # installed AND configured.  Display will show "enabled, stopped"
        # or "enabled, running" — the only states meaningful for a
        # build-it-yourself component.
        if name == "ka9q-web":
            kw = ka9q_web_activity()
            active, active_n, total_n = kw.active, kw.active_n, kw.total_n
        else:
            active, active_n, total_n = _active_via_lifecycle(name, alias)
        built = active or _install_artifacts_present(name, None) or _radiod_built(name)
        return ComponentState(
            name=name,
            cloned=True,
            installed=built,
            configured=built,
            enabled=enabled,
            active=active,
            active_unit_count=active_n,
            inactive_unit_count=max(0, total_n - active_n),
        )

    produces = _produces_paths(deploy)
    # Prefer the declared [build].produces fingerprint.  When absent (most
    # clients don't declare it), a clone alone is NOT "installed" — infer from
    # real build artifacts (venv / linked binary / linked units) instead.
    if produces:
        installed = all(p.exists() for p in produces)
    else:
        installed = _install_artifacts_present(name, deploy)

    renders = _render_dst_paths(deploy)
    # When there are no render steps declared, treat as configured by
    # default — the component declares no operator-supplied state.
    configured = (not renders) or all(p.exists() for p in renders)

    enabled = _topology_enabled(topology, name) if topology is not None else False

    active, active_n, total_n = _any_unit_active(deploy)

    # Reality wins: a component whose declared units are currently active
    # must be both installed AND configured by definition (systemd would
    # not be running it otherwise).  This bypasses brittle filesystem
    # fingerprinting for components like radiod whose binary lives outside
    # the source tree (/usr/local/sbin/radiod) and whose deploy.toml may
    # not declare [build].produces.
    if active:
        installed = True
        configured = True

    return ComponentState(
        name=name,
        cloned=cloned,
        installed=installed,
        configured=configured,
        enabled=enabled,
        active=active,
        active_unit_count=active_n,
        inactive_unit_count=max(0, total_n - active_n),
    )
