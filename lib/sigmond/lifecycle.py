"""Sigmond lifecycle management — systemd unit resolution and control.

Implements §5 of CLIENT-CONTRACT.md: unit enumeration from deploy.toml,
templated-unit instance discovery, and lifecycle verb scope.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .paths import LIFECYCLE_LOCK


@dataclass(frozen=True)
class UnitRef:
    """Reference to a systemd unit managed by sigmond lifecycle."""
    component: str                  # "psk-recorder"
    unit: str                       # "psk-recorder@default.service"
    template: Optional[str]         # "psk-recorder@.service" or None (concrete units)
    instance: Optional[str]         # "default" or None (for concrete units)
    kind: str                       # "service" | "target" | "timer"
    source: str                     # "deploy.toml:/opt/git/sigmond/psk-recorder/deploy.toml"
                                    # or "fallback:hardcoded"
    orphaned: bool = False          # in known but not configured


def resolve_units(
    components: list[str],
    enabled_components: list[str],
    topology_toml_path: Optional[Path] = None,
) -> list[UnitRef]:
    """Resolve lifecycle-managed units for the given components.

    Args:
        components: Component names to resolve (e.g. ['psk-recorder', 'hf-timestd']).
        enabled_components: The full list of enabled components from topology.
                            Used to validate that requested components exist.
        topology_toml_path: Optional path to topology.toml for context (unused in v0.5
                            but kept for extensibility).

    Returns:
        A flat list of UnitRef, one per resolved unit (expanded for templated instances).
        Orphaned instances are included with orphaned=True.

    Raises:
        ValueError: If a component does not exist in enabled_components and is not
                    known to have a fallback shim.
    """
    units: list[UnitRef] = []
    seen_components = set()

    for comp in components:
        if comp not in enabled_components and not _has_fallback_shim(comp):
            raise ValueError(
                f"component '{comp}' not found in enabled components and no fallback shim exists"
            )
        seen_components.add(comp)
        units.extend(_resolve_component_units(comp))

    return units


def _resolve_optional_units(
    component: str, optional_units: list, source: str,
) -> list[UnitRef]:
    """Resolve host-local *singleton* concrete units (deploy.toml
    ``[systemd] optional_units``).

    Unlike plain ``units``, these are only managed on hosts where they are
    actually enabled — e.g. the WSPR merge-uploader (``wspr-uploader.service``)
    runs on one host while every host runs ``wspr-recorder@*`` decoders.
    Gating on ``systemctl is-enabled`` keeps decode-only hosts from
    false-alarming the unit as down in ``smd status`` or starting it via a
    component-wide ``smd start``.
    """
    refs: list[UnitRef] = []
    for unit in optional_units:
        try:
            r = subprocess.run(
                ['systemctl', 'is-enabled', unit],
                capture_output=True, text=True,
            )
        except OSError:
            continue
        if r.returncode != 0:        # disabled / not-found / masked → not this host's
            continue
        refs.append(
            UnitRef(
                component=component,
                unit=unit,
                template=None,
                instance=None,
                kind=_unit_kind(unit),
                source=source,
            )
        )
    return refs


def _resolve_component_units(component: str) -> list[UnitRef]:
    """Resolve all lifecycle-managed units for a single component."""
    units: list[UnitRef] = []

    # Attempt to load the component's deploy.toml
    deploy_toml = _find_deploy_toml(component)
    if deploy_toml is None:
        # Fall back to hardcoded shim
        return _load_fallback_shim(component)

    try:
        with open(deploy_toml, 'rb') as f:
            config = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        warnings.warn(f"failed to read {deploy_toml}: {exc}; using fallback", stacklevel=2)
        return _load_fallback_shim(component)

    systemd_config = config.get('systemd', {})
    concrete_units = systemd_config.get('units', [])
    templated_units = systemd_config.get('templated_units', [])

    # Normalize templated names found in 'units' → 'templated_units' with warning
    deprecated_templates = [u for u in concrete_units if '@' in u]
    if deprecated_templates:
        warnings.warn(
            f"{component}: templated unit names in 'units' key is deprecated; "
            f"move {deprecated_templates} to 'templated_units'",
            DeprecationWarning,
            stacklevel=2,
        )
        templated_units = list(set(templated_units) | set(deprecated_templates))
        concrete_units = [u for u in concrete_units if '@' not in u]

    source = f"deploy.toml:{deploy_toml}"

    # Process concrete units
    for unit in concrete_units:
        kind = _unit_kind(unit)
        units.append(
            UnitRef(
                component=component,
                unit=unit,
                template=None,
                instance=None,
                kind=kind,
                source=source,
            )
        )

    conf_dir = systemd_config.get('conf_dir', '')
    env_dir = systemd_config.get('env_dir', '')
    instances_from = systemd_config.get(
        'instances_from', CONFIG_RADIOD_DEFAULTS.get(component, ''))

    # Process templated units: expand per instance
    for template in templated_units:
        kind = _unit_kind(template)
        expanded = _expand_template(component, template, source, kind,
                                    conf_dir=conf_dir, env_dir=env_dir,
                                    instances_from=instances_from)
        units.extend(expanded)

    units.extend(expand_instance_units(
        component, systemd_config.get('instance_units', []), source,
        env_dir=env_dir))

    # Host-local singletons: only where enabled on this host.
    units.extend(_resolve_optional_units(
        component, systemd_config.get('optional_units', []), source))

    return units


# Clients that run one <client>@<radiod> per radiod named in their own config
# (2026-11-12): a checkout older than its deploy.toml `instances_from` key
# still gets its instances.  Without them `smd start` started nothing for
# codar-sounder and hfdl-recorder@default (AC1SN, W2NAF, UACNJ, AC0G/ND, SIGMA).
CONFIG_RADIOD_DEFAULTS = {
    "hfdl-recorder": "config-radiods",
    "codar-sounder": "config-radiods",
}
_PLACEHOLDER_STATUS = "<configure-via-config-init>"

# Clients whose /etc/<client>/*.toml are never per-instance configs, so
# instance discovery skips them.  hf-timestd's metrology instances live in
# metrology-channels/<instance>.env; its TOMLs are global (timestd-config,
# events).  Reading events.toml as an instance had `smd restart hf-timestd`
# start a phantom timestd-metrology@events that looped on its missing env
# file (AC0G/B4, 2026-11-13).
NO_INSTANCE_TOMLS = {"hf-timestd"}


def _config_radiods(component: str) -> set:
    """Radiod status names in /etc/<component>/<component>-config.toml's
    [[radiod]] blocks, the install-time placeholder left out."""
    cfg = Path(f"/etc/{component}") / f"{component}-config.toml"
    try:
        with open(cfg, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError, TypeError):
        return set()
    blocks = data.get("radiod") or []
    if isinstance(blocks, dict):
        blocks = [blocks]
    out = set()
    for b in blocks:
        st = str((b or {}).get("status", "")).strip() if isinstance(b, dict) else ""
        if st and st != _PLACEHOLDER_STATUS and not st.startswith("<"):
            out.add(st)
    return out


def _reporter_keyed_tomls(etc_dir: Path, component: str) -> set:
    """Stems of /etc/<component>/<KEY>.toml spelled as a reporter key
    (AC0G-B1A): the per-receiver configs `smd admin instance split`
    creates.  A radiod status name (lower case, dots) never matches."""
    from .instance import InvalidReporterId, validate_reporter_id

    def _is_key(stem: str) -> bool:
        # instance_split.is_reporter_key, inlined: lifecycle's importers
        # preload a fixed module list (tests/test_preload_modules.py).
        try:
            validate_reporter_id(stem)
        except InvalidReporterId:
            return False
        return "=" not in stem and not stem.endswith("-config")
    try:
        return {p.stem for p in etc_dir.glob("*.toml")
                if p.is_file() and _is_key(p.stem)}
    except (OSError, PermissionError):
        return set()


def env_file_instances(component: str, env_dir: str = "") -> set:
    """Instance names from ``<instance>.env`` files in /etc/<component>/env
    and, when given, ``env_dir`` -- the env-file half of `_expand_template`'s
    instance discovery, also used for ``instance_units``.

    /etc/<component>/ for service-user-owned components (e.g. hf-tec)
    is mode 0750; an unprivileged operator running `smd tui` can't even
    stat its children.  Python 3.12+ (and Debian's backport in 3.11.2)
    re-raises PermissionError from Path.exists() instead of swallowing
    it, which used to crash the Lifecycle screen for any component with
    a locked-down config dir.  Treat PermissionError the same as
    "directory not present".
    Every stem passes through unescape_systemd_instance: a shadow file
    spelled the way systemd spells the unit (env/AC0G\\x3dB4.env, literal
    backslash) names the SAME instance as env/AC0G=B4.env.  Taken raw, it
    became a second instance, escaped again to AC0G\\x5cx3dB4, and smd
    start launched a second daemon for the same reporter.
    """
    from .instance import unescape_systemd_instance

    configured = set()
    # A caller holding only a deploy dict (no component name) reads env_dir alone.
    env_dirs = [Path(f"/etc/{component}/env")] if component else []
    if env_dir:
        env_dirs.append(Path(env_dir))
    for env_path in env_dirs:
        try:
            env_exists = env_path.exists()
        except PermissionError:
            env_exists = False
        if env_exists:
            try:
                for env_file in env_path.glob("*.env"):
                    instance_name = unescape_systemd_instance(env_file.stem)
                    configured.add(instance_name)
            except PermissionError:
                pass
    return configured


def expand_instance_units(component: str, patterns, source: str,
                          env_dir: str = "") -> list[UnitRef]:
    """``instance_units`` (e.g. ``"ka9q-web-{instance}.socket"``): one
    concrete unit per instance `env_file_instances` finds.  Each name is
    its own unit, not a template instance, so the refs carry
    template=None and the instance they came from (ka9q-web 2.91: one
    ka9q-web-<rid>.socket per /etc/sigmond/ka9q-web/<rid>.env)."""
    from .instance import systemd_escape
    patterns = [p for p in (patterns or []) if isinstance(p, str) and p]
    if not patterns:
        return []
    instances = sorted(env_file_instances(component, env_dir))
    refs: list[UnitRef] = []
    for pattern in patterns:
        for instance in instances:
            unit = pattern.replace("{instance}", systemd_escape(instance))
            refs.append(UnitRef(component=component, unit=unit, template=None,
                                instance=instance, kind=_unit_kind(unit),
                                source=source))
    return refs


def _expand_template(
    component: str,
    template: str,
    source: str,
    kind: str,
    conf_dir: str = "",
    env_dir: str = "",
    instances_from: str = "",
) -> list[UnitRef]:
    """Expand a templated unit (e.g., 'psk-recorder@.service') into per-instance UnitRefs.

    ``instances_from = "config-radiods"`` adds one instance per radiod named
    in ``/etc/<component>/<component>-config.toml``'s ``[[radiod]] status``
    (placeholders skipped): hfdl-recorder and codar-sounder run one
    ``<client>@<radiod>`` per radiod they record.

    ``env_dir`` names a second directory of ``<instance>.env`` files to
    discover instances from, for a component whose unit writer keeps them
    outside ``/etc/<component>/env`` (ka9q-web@<id> reads
    ``/etc/sigmond/ka9q-web/<id>.env``; without this the lifecycle verbs
    never saw a second radiod's page, AI6VN-PM 2026-10-31).

    Returns:
        List of UnitRef for configured instances, with orphaned instances marked.
    """
    units: list[UnitRef] = []

    # Discover configured instances from env files (env_file_instances).
    # A locked-down /etc/<component> reads as absent there; discovery then
    # falls back to the systemctl-based query below, which works without
    # /etc read.
    from .instance import systemd_escape, unescape_systemd_instance

    configured = env_file_instances(component, env_dir)

    # Discover configured instances from a conf_dir (e.g. /etc/radio for radiod@):
    # "radiod@<instance>.conf" files and Phil's split "radiod@<instance>.conf.d/"
    # directories (radiod reads either).  Seeing only the files marked
    # KFS-OMNI's split-layout radiod orphaned and cost it its CPU pinning.
    if conf_dir:
        from .radiod_confs import radiod_conf_instances
        base = template.split('@')[0]  # "radiod@.service" -> "radiod"
        for raw in radiod_conf_instances(Path(conf_dir), base):
            instance_name = unescape_systemd_instance(raw)
            if instance_name:
                configured.add(instance_name)

    # Discover configured instances from per-instance TOML files at
    # /etc/<component>/<instance>.toml.  This is the per-instance
    # config layout used by psk-recorder / wspr-recorder /
    # hfdl-recorder / codar-sounder (MULTI-INSTANCE-ARCHITECTURE.md §4)
    # — the per-component CLI reads <instance>.toml first, falling
    # back to the legacy shared <component>-config.toml / config.toml.
    # We filter those legacy template-name files out so they don't
    # masquerade as instance configs.
    etc_dir = Path(f"/etc/{component}")
    try:
        etc_exists = etc_dir.exists()
    except PermissionError:
        etc_exists = False
    if etc_exists and component not in NO_INSTANCE_TOMLS:
        legacy_names = {
            "config.toml",
            f"{component}-config.toml",
        }
        try:
            for cfg in etc_dir.glob("*.toml"):
                if cfg.is_file() and cfg.name not in legacy_names:
                    stem = cfg.stem
                    # A *global* component-config file is not a per-instance
                    # config.  Besides the two legacy names above, the global
                    # config is conventionally named ``*-config.toml`` (e.g.
                    # hf-timestd ships ``timestd-config.toml``).  Treating it
                    # as an instance invents a phantom unit
                    # (timestd-metrology@timestd-config) AND, by making
                    # ``configured`` non-empty, falsely orphans the real
                    # systemd-discovered instances (CHU_*/WWV_*/SHARED_*).
                    # Instance names never end in ``-config``.
                    if stem and stem != "config" and not stem.endswith("-config"):
                        configured.add(unescape_systemd_instance(stem))
        except PermissionError:
            pass

    # Once a station runs one instance per receiver (`smd admin instance
    # split`), files named by reporter key (AC0G-B1A.toml) replace the
    # shared config's radiods.  A shared config still standing beside them
    # (moved back, or re-rendered by an install) must not start the
    # radiod-keyed units again: each would open its radiod's channels a
    # second time.
    if instances_from == "config-radiods" and not (
            component in CONFIG_RADIOD_DEFAULTS
            and _reporter_keyed_tomls(etc_dir, component)):
        configured |= _config_radiods(component)

    # systemctl reports instance names in ESCAPED form ('=' -> \x3d), while
    # env-file/config discovery above yields the raw form ('AC0G=B4').  Decode
    # the escapes so both spellings collapse to ONE instance — otherwise the
    # same unit shows up twice (raw = configured+active, escaped = phantom
    # "[orphaned]"), and lifecycle verbs re-feeding the escaped spelling to
    # systemctl get it escaped AGAIN (\x3d -> \x5cx3d), minting a genuinely
    # new bogus unit.  A truly double-escaped orphan still decodes to a name
    # (\x5cx3d -> \x3d) that is NOT among the configured instances, so real
    # orphans stay flagged.

    # Discover known instances from systemctl.  Use `list-units`
    # (without --all) + `list-unit-files` together:
    #   list-units      — currently-loaded, NOT-dead units (active
    #                     or failed; excludes inactive transients
    #                     that systemd has loaded as a side-effect
    #                     of `systemctl status psk-recorder@<typo>`).
    #   list-unit-files — persistently enabled instances, even when
    #                     currently stopped.
    # Pre-fix this query used `list-units --all` which also returned
    # the transient-inactive entries; that surfaced phantom instances
    # like `psk-recorder@sigmond-decode-health-collect.service` in
    # the TUI even though nothing on the system actually configures
    # such an instance.
    known = set(configured)
    pattern = template.replace('@.', '@*.')
    try:
        result = subprocess.run(
            ["systemctl", "list-units", pattern, "--output=json"],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            units_json = json.loads(result.stdout) if result.stdout.strip() else []
            for unit_info in units_json:
                unit_name = unit_info.get('unit') or unit_info.get('name', '')
                if '@' in unit_name and unit_name.endswith(f".{kind}"):
                    instance_name = unescape_systemd_instance(
                        unit_name.split('@')[1].rsplit('.', 1)[0])
                    known.add(instance_name)
    except (json.JSONDecodeError, subprocess.SubprocessError):
        pass
    try:
        result = subprocess.run(
            ["systemctl", "list-unit-files", pattern, "--no-legend",
             "--no-pager"],
            capture_output=True, text=True, check=False,
        )
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[1] == 'enabled':
                unit_name = parts[0]
                if '@' in unit_name and unit_name.endswith(f".{kind}"):
                    instance_name = unescape_systemd_instance(
                        unit_name.split('@')[1].rsplit('.', 1)[0])
                    if instance_name:    # skip the bare template "@"
                        known.add(instance_name)
    except subprocess.SubprocessError:
        pass

    # Create UnitRef for each known instance
    for instance in sorted(known):
        # `instance` holds the storage form (AC0G=B4); the unit carries
        # systemd's spelling (AC0G\x3dB4), so systemctl gets the name it
        # created and never warns "Invalid unit name".
        unit_name = template.replace('@.', f"@{systemd_escape(instance)}.")
        # Only orphan if sigmond owns instance config (env files exist) but
        # this instance isn't among them. If no env files exist the client
        # manages its own instances and nothing is orphaned.
        orphaned = bool(configured) and instance not in configured
        # A conf-driven template (radiod@ reads /etc/radio/radiod@<id>.conf)
        # cannot run an instance whose conf is gone: it exits 66 in a restart
        # loop.  Such an instance is orphaned even when no other conf exists,
        # so start/bringup never enable or start it (KJ6MKI, 2026-11-12:
        # radiod@rx888-wsprdaemon, enabled during install after the WD
        # handover moved its conf away, looped 59 times in 10 minutes).
        # (Any configuring source counts -- a conf, an env file or a TOML;
        # the bool(configured) guard above does not apply here.)
        if conf_dir and instance not in configured:
            orphaned = True
        units.append(
            UnitRef(
                component=component,
                unit=unit_name,
                template=template,
                instance=instance,
                kind=kind,
                source=source,
                orphaned=orphaned,
            )
        )

    return units


def _find_deploy_toml(component: str) -> Optional[Path]:
    """Locate a component's deploy.toml.

    Wave 2 promoted this lookup into ``sigmond.discover``; this thin
    wrapper preserves the in-module symbol so existing tests that
    monkeypatch ``sigmond.lifecycle._find_deploy_toml`` keep working.
    """
    from .discover import find_deploy_toml
    return find_deploy_toml(component)


def _has_fallback_shim(component: str) -> bool:
    """Check if a fallback shim exists for a non-contract component."""
    from .component_state import fallback_shim_path
    return fallback_shim_path(component) is not None


def _load_fallback_shim(component: str) -> list[UnitRef]:
    """Load the fallback shim deploy.toml for non-contract components."""
    from .component_state import fallback_shim_path
    shim_path = fallback_shim_path(component)
    if shim_path is None:
        return []

    try:
        with open(shim_path, 'rb') as f:
            config = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        warnings.warn(f"failed to read fallback shim {shim_path}: {exc}", stacklevel=2)
        return []

    units: list[UnitRef] = []
    systemd_config = config.get('systemd', {})
    concrete_units = systemd_config.get('units', [])
    templated_units = systemd_config.get('templated_units', [])

    source = f"fallback:{shim_path}"

    for unit in concrete_units:
        kind = _unit_kind(unit)
        units.append(
            UnitRef(
                component=component,
                unit=unit,
                template=None,
                instance=None,
                kind=kind,
                source=source,
            )
        )

    conf_dir = systemd_config.get('conf_dir', '')
    env_dir = systemd_config.get('env_dir', '')

    for template in templated_units:
        kind = _unit_kind(template)
        expanded = _expand_template(component, template, source, kind,
                                    conf_dir=conf_dir, env_dir=env_dir)
        units.extend(expanded)

    units.extend(expand_instance_units(
        component, systemd_config.get('instance_units', []), source,
        env_dir=env_dir))

    # Host-local singletons: only where enabled on this host.
    units.extend(_resolve_optional_units(
        component, systemd_config.get('optional_units', []), source))

    return units


def _unit_kind(unit_name: str) -> str:
    """Extract unit kind from unit name (e.g., 'foo.service' → 'service')."""
    if '.service' in unit_name:
        return 'service'
    elif '.timer' in unit_name:
        return 'timer'
    elif '.target' in unit_name:
        return 'target'
    elif unit_name.endswith('.socket'):
        return 'socket'
    else:
        return 'unknown'


# ---------------------------------------------------------------------------
# Lifecycle lock (CONTRACT §5.5)
# ---------------------------------------------------------------------------

#: Default bound (seconds) a systemd-started smd waits for a busy lifecycle
#: lock before giving up.  Overridable per-invocation via
#: ``SIGMOND_LOCK_WAIT_S`` (0 = never wait, i.e. today's immediate refusal).
_DEFAULT_SYSTEMD_LOCK_WAIT_S = 900


@contextlib.contextmanager
def lifecycle_lock(reason: str = "", *, wait_s=None, poll_s: float = 5.0,
                    sleep=time.sleep, clock=time.monotonic,
                    env=os.environ, isatty=None):
    """Acquire an exclusive flock on the lifecycle lock file.

    Every mutating verb (install, apply, start, stop, restart, reload,
    update) must hold this lock.  Read-only verbs (list, status) are
    lock-free.

    Uses LOCK_NB so a second ``smd`` fails immediately rather than
    queueing behind the first — that's the right answer for an operator
    at a terminal.  But a systemd-started ``smd`` (a timer/oneshot unit
    such as ``sigmond-storage-trim-all.service``) landing on a busy lock
    is not a conflict an operator can retry; it's invisible until the
    next scheduled run.  On 2026-09-26 AC0G-B4's storage-trim timer hit
    exactly this — the radiod consumer-restart hook held the lock — and
    failed outright instead of simply going next.  So: when
    ``INVOCATION_ID`` is set (systemd started us) AND stdin is not a TTY,
    and ``wait_s`` was left at its default (``None``), we poll for the
    lock instead of failing immediately, up to ``SIGMOND_LOCK_WAIT_S``
    seconds (default 900; 0 = never wait). Interactive use keeps today's
    immediate refusal. Passing ``wait_s`` explicitly (e.g. the radiod
    consumer-restart hook, which owns its own run-wide wait budget via
    ``_wait_lifecycle_lock`` and passes ``wait_s=0`` here so the two
    waits never nest) always wins over the environment-based decision.

    ``isatty`` defaults to ``None``, meaning "consult ``sys.stdin.isatty``,
    but lazily — at call time, not at import time".  A systemd-managed
    process's stdin can be closed or reassigned after this module was
    first imported, and binding the bound method once as a default
    argument (the old behaviour) would keep calling the STALE stdin
    object forever.  Whichever callable ends up in use (the default or an
    injected one), any exception it raises is treated as "not a tty"
    rather than propagated — a closed fd's ``.isatty()`` raising
    ``OSError`` must not crash a mutating ``smd`` invocation.
    """
    def _is_tty() -> bool:
        try:
            fn = isatty if isatty is not None else sys.stdin.isatty
            return bool(fn())
        except Exception:
            return False

    if wait_s is None:
        if 'INVOCATION_ID' in env and not _is_tty():
            raw_wait_s = env.get('SIGMOND_LOCK_WAIT_S', _DEFAULT_SYSTEMD_LOCK_WAIT_S)
            try:
                wait_s = int(raw_wait_s)
            except (TypeError, ValueError):
                print(
                    f"smd: SIGMOND_LOCK_WAIT_S={raw_wait_s!r} is not an "
                    f"integer — using the default {_DEFAULT_SYSTEMD_LOCK_WAIT_S}s",
                    file=sys.stderr,
                )
                wait_s = _DEFAULT_SYSTEMD_LOCK_WAIT_S
        else:
            wait_s = 0

    lock_path = LIFECYCLE_LOCK
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)

    start = clock()
    end = start + wait_s
    waited = False
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if wait_s <= 0 or clock() >= end:
                    if waited:
                        raise SystemExit(
                            f"smd: another lifecycle operation is still in "
                            f"progress after {wait_s} s (lock held on {lock_path})"
                        )
                    raise SystemExit(
                        f"smd: another lifecycle operation is in progress "
                        f"(lock held on {lock_path})"
                    )
                if not waited:
                    print(
                        "smd: waiting for the lifecycle lock "
                        "(held by another smd operation) …",
                        file=sys.stderr,
                    )
                    waited = True
                sleep(poll_s)
    except BaseException:
        # Any exception before the lock is ours — a give-up SystemExit,
        # or anything raised out of sleep() (KeyboardInterrupt on a real
        # time.sleep, or from an injected sleep) — must not leak this fd.
        os.close(fd)
        raise

    if waited:
        elapsed = clock() - start
        print(f"smd: lifecycle lock acquired after {elapsed:.0f} s",
              file=sys.stderr)
    try:
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


# ---------------------------------------------------------------------------
# Start ordering (CONTRACT §5.4)
# ---------------------------------------------------------------------------

# Baseline priorities sigmond can rely on when the catalog is unreachable
# or doesn't declare a value.  ``radiod`` has to start first regardless —
# every other client multicasts off it.  An explicit ``start_priority`` in
# any catalog entry (operator override or discovered deploy.toml) wins
# against the baseline.
_BASELINE_PRIORITIES: dict[str, int] = {
    'radiod':     0,
    'ka9q-radio': 0,
}
_DEFAULT_PRIORITY = 100


def _component_priorities() -> dict[str, int]:
    """Look up ``start_priority`` for every known component.

    For each catalog entry, an explicit ``start_priority`` wins; otherwise
    the baseline applies (radiod=0); otherwise the default (100).  Catalog
    failures degrade gracefully — ordering still produces a sensible
    result via the baseline.
    """
    priorities: dict[str, int] = dict(_BASELINE_PRIORITIES)
    try:
        from .catalog import load_catalog
        catalog = load_catalog()
    except Exception:
        return priorities

    for entry in catalog.values():
        if entry.start_priority is None:
            # Catalog didn't declare one — only the baseline (if it exists)
            # carries weight here.  Anything outside the baseline gets the
            # default at lookup time via dict.get(name, _DEFAULT_PRIORITY).
            continue
        priorities[entry.name] = entry.start_priority
        if entry.topology_alias:
            priorities[entry.topology_alias] = entry.start_priority
    return priorities


def order_units(
    units: list[UnitRef],
    coordination=None,
    priorities: Optional[dict[str, int]] = None,
) -> list[UnitRef]:
    """Order units for start, driven by per-component ``start_priority``.

    Each component's priority comes from the catalog (which Wave 2 sources
    primarily from each client's ``deploy.toml [client.lifecycle]
    start_priority`` field).  ``radiod`` ships priority 0 (always first);
    upload/forwarding services ship 900 (always last); everything
    else defaults to 100.

    Args:
        units: Flat list of resolved UnitRefs (already orphan-filtered).
        coordination: A ``Coordination`` object (from coordination.py).
            When two components share a priority, this provides a stable
            tiebreaker — declaration order from coordination.toml wins
            over alphabetical.
        priorities: Optional explicit priority map (component name → int).
            Tests pass this to avoid touching the on-disk catalog.

    Returns:
        New list with the same elements, reordered.
    """
    if not units:
        return []

    if priorities is None:
        priorities = _component_priorities()

    # Bucket units by component name.
    buckets: dict[str, list[UnitRef]] = {}
    for u in units:
        buckets.setdefault(u.component, []).append(u)

    # Tiebreaker order: components named in coordination.toml first
    # (declaration order), then alphabetical.
    coord_order: dict[str, int] = {}
    if coordination is not None and hasattr(coordination, 'clients'):
        for idx, ci in enumerate(coordination.clients):
            coord_order.setdefault(ci.client_type, idx)

    def _sort_key(name: str) -> tuple[int, int, str]:
        priority = priorities.get(name, _DEFAULT_PRIORITY)
        # Coordination-declared components win the secondary tier; they
        # get index 0..N. Anything else gets a sentinel after them.
        secondary = coord_order.get(name, len(coord_order) + 1)
        return (priority, secondary, name)

    ordered_names = sorted(buckets.keys(), key=_sort_key)

    result: list[UnitRef] = []
    for name in ordered_names:
        result.extend(buckets[name])
    return result
