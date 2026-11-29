"""Per-reporter client instance model.

Implements MULTI-INSTANCE-ARCHITECTURE.md §3 (reporter ID format),
§4 (canonical file layout), and the file-side actions for §6
(`smd admin instance add` / `smd admin instance remove`).

An *instance* is one deployment context of a recorder client, keyed by
operator-meaningful reporter ID (e.g. `AC0G-B1`).  Each instance owns:

  /etc/<client>/<reporter_id>.toml                    (per-instance config)
  /etc/<client>/env/<reporter_id>.env                 (per-instance env)
  /etc/sigmond/clients/<client>@<reporter_id>.sources.toml
                                                      (per-instance sources)
  /var/lib/<client>/<reporter_id>/                    (state — systemd-managed)
  /var/log/<client>/<reporter_id>/                    (logs — systemd-managed)
  /run/<client>/<reporter_id>/                        (runtime — systemd-managed)

Sigmond writes config / env / sources stubs on `add`; the state/log/run
dirs are created automatically by systemd via StateDirectory= /
LogsDirectory= / RuntimeDirectory= when the unit first starts.
"""

from __future__ import annotations

import re
import shutil
import string
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .paths import SIGMOND_CONF


# ---------------------------------------------------------------------------
# Reporter ID — path-safe by construction (MULTI-INSTANCE-ARCHITECTURE.md §3)
# ---------------------------------------------------------------------------
#
# A reporter ID is the operator-meaningful identifier for one recording
# station (e.g. WSPRnet would credit spots to `AI6VN/P` or `AC0G/B1`).
# Sigmond stores the ID as path-safe ASCII so it can serve double duty
# as a filename stem, systemd `%i`, and shell argv: the WSPRnet slash
# is stored as `=` (a sentinel character no operator naturally enters
# in a callsign-shaped name).  Hyphens are passed through verbatim
# because real operators DO use hyphens — e.g. `W1ABC-5` (a member
# identifier where the `-5` is intentional, not a slash) or
# `KP4MD-RPI-4` (a hyphen-suffixed station name).  Translating those
# back to `/5` or `/RPI-4` at display time would be incorrect; the
# `=`-only convention avoids that ambiguity.
#
#   user types  →  stored as   →  displayed as
#   AC0G/B1        AC0G=B1        AC0G/B1
#   AC0G-B1        AC0G-B1        AC0G-B1
#   W1ABC-5        W1ABC-5        W1ABC-5
#   KP4MD-RPI-4    KP4MD-RPI-4    KP4MD-RPI-4
#   AI6VN/P        AI6VN=P        AI6VN/P
#
# `=` is also the convention `hs-uploader/transports/wsprdaemon.py`
# already uses for the per-rx tar path component
# (`call.replace("/", "=")`), so the storage form lines up with what
# wsprdaemon.org's gateway already expects.

REPORTER_ID_REGEX = re.compile(r"^[A-Z0-9][A-Z0-9=-]*[A-Z0-9]$")

# systemd escapes '=' in a template instance to \x3d (unit
# wspr-recorder@AC0G\x3dB4.service <-> instance AC0G=B4).  Escaping is NOT
# idempotent: systemd-escape 'AC0G\x3dB4' -> 'AC0G\x5cx3dB4', a brand-new
# unit — a field station ended up with BOTH wspr-recorder@AC0G=B4.service
# (active) and wspr-recorder@AC0G\x3dB4.service ([orphaned]) this way.
# Canonicalize by UNESCAPING first wherever an instance name may arrive in
# systemd-escaped form (systemctl listings, operator copy-paste of a unit
# name); escape at most once, right at the systemctl boundary.
_SYSTEMD_XHH_RE = re.compile(r"\\x([0-9a-fA-F]{2})")


def unescape_systemd_instance(name: str) -> str:
    """Decode systemd ``\\xHH`` escapes (``AC0G\\x3dB4`` -> ``AC0G=B4``).

    Idempotent on already-plain names (no ``\\xHH`` -> no-op).  Repeated
    application also collapses a double-escaped name step by step
    (``AC0G\\x5cx3dB4`` -> ``AC0G\\x3dB4`` -> ``AC0G=B4``)."""
    return _SYSTEMD_XHH_RE.sub(lambda m: chr(int(m.group(1), 16)), name)


class InvalidReporterId(ValueError):
    """Raised when a reporter ID doesn't satisfy REPORTER_ID_REGEX."""


def validate_reporter_id(reporter_id: str) -> None:
    """Raise InvalidReporterId if `reporter_id` is not path-safe.

    Path-safe = uppercase alphanumerics, ASCII hyphens, and the `=`
    sentinel (which represents a `/` in the user's original entry).
    No leading or trailing separator; min length 2.  See module
    docstring above for the storage/display invariant.
    """
    if not isinstance(reporter_id, str) or not reporter_id:
        raise InvalidReporterId(
            "reporter ID must be a non-empty string"
        )
    # fullmatch: `$` alone also matches before a trailing newline, so
    # AC0G\x0a (unescaped to "AC0G\n") would pass as AC0G.
    if not REPORTER_ID_REGEX.fullmatch(reporter_id):
        raise InvalidReporterId(
            f"reporter ID {reporter_id!r} is not path-safe; "
            f"must match {REPORTER_ID_REGEX.pattern} "
            f"(uppercase alphanumerics, hyphens, `=`; no leading/"
            f"trailing separator; min length 2).  Hint: enter the "
            f"slash form (`AC0G/B1`) — sigmond stores it internally "
            f"as `AC0G=B1` and re-displays the slash."
        )


def parse_user_reporter_id(user_input: str) -> str:
    """Convert a user's reporter-ID entry into the path-safe storage form.

    Users may type the WSPRnet/callsign form with a forward slash
    (e.g. `AC0G/B1`, `AI6VN/P`) or the direct storage form with
    hyphens-only (e.g. `W1ABC-5`).  We uppercase, strip whitespace,
    and substitute `/` with the `=` sentinel.  Hyphens — which are
    legitimate in callsigns like `W1ABC-5` — are left alone.

    Raises InvalidReporterId if the result isn't path-safe.  Inverse
    of `display_reporter_id`.
    """
    if not isinstance(user_input, str):
        raise InvalidReporterId("reporter ID must be a string")
    # Accept a systemd-escaped spelling (operator copy-pasted a unit name:
    # AC0G\x3dB4) — unescape BEFORE upper() (hex digits are lowercase) so
    # it canonicalizes to AC0G=B4 instead of failing validation, and so a
    # pre-escaped name can never flow onward and be escaped a second time.
    storage = unescape_systemd_instance(user_input.strip())
    storage = storage.upper().replace("/", "=")
    validate_reporter_id(storage)
    return storage


def display_reporter_id(reporter_id: str) -> str:
    """Render a reporter ID, in any of its three spellings, for a person.

    Takes the storage form (``AC0G=B4``), systemd's form
    (``AC0G\\x3dB4``) or the display form itself, and returns the
    display form (``AC0G/B4``).  It unescapes until nothing changes,
    so even a double-escaped name (``AC0G\\x5cx3dB4``) never puts a
    ``\\x3d`` on a screen.  Hyphens are user-intentional and stay.
    Inverse of `parse_user_reporter_id`.
    """
    prev = None
    name = reporter_id
    while name != prev:
        prev, name = name, unescape_systemd_instance(name)
    return name.replace("=", "/")


def legacy_instance_hint(name: str) -> str:
    """The one line smd prints when it falls back to a unit or an env file
    named exactly as the operator typed it: a legacy radiod-keyed
    instance (my-rx888, bee1-status.local) that predates reporter ids."""
    return f"legacy instance name {name}; run: smd admin instance migrate"


# Characters systemd keeps as they are in a unit's instance name: letters,
# digits, ':', '-', '_' and '.'.  systemctl escapes anything else as \xHH
# when it is handed an unescaped name, which is how every reporter-keyed
# unit on the stations got its name (psk-recorder@AC0G\x3dB4.service).
# A backslash is escaped too (\x5c), so systemd_escape() is the exact
# inverse of one unescape_systemd_instance() and a double-escaped orphan
# keeps its own name.  systemd-escape(1) is NOT this: it also turns '-'
# into \x2d (W1ABC-5 -> W1ABC\x2d5), a unit nobody enabled.
_UNIT_NAME_CHARS = frozenset(string.ascii_letters + string.digits + ":-_.")
_UNIT_SUFFIXES = (".service", ".timer", ".target", ".socket", ".path")


def systemd_escape(name: str) -> str:
    """Escape any instance name the way a unit name carries it.

    Takes a name already in storage form, or a legacy radiod-keyed
    name, and does not validate it.  ``AC0G=B4`` -> ``AC0G\\x3dB4``;
    ``W1ABC-5`` and ``bee1-status.local`` come back unchanged.  Pure
    Python; never calls systemd-escape(1).
    """
    out = []
    for ch in name:
        if ch in _UNIT_NAME_CHARS:
            out.append(ch)
        else:
            out.extend(f"\\x{b:02x}" for b in ch.encode("utf-8"))
    return "".join(out)


# ---------------------------------------------------------------------------
# Instance key — unit names and per-instance file names (rob, 2026-11-11)
# ---------------------------------------------------------------------------
#
# The storage form above (AC0G=B4) stays the reporter's IDENTITY: it is what
# coordination.toml holds and what display_reporter_id() turns back into
# AC0G/B4 for uploads.  But as a unit name it reads as AC0G\x3dB4, which no
# one can type.  So units and the files a unit reads by %i use the INSTANCE
# KEY: '/' (and '=') become '-', the way radiod's instances already read
# (radiod@AI6VN-1, psk-recorder@AI6VN-1).
#
#   identity (storage)   instance key   unit
#   AC0G=B4              AC0G-B4        psk-recorder@AC0G-B4.service
#   W1ABC-5              W1ABC-5        psk-recorder@W1ABC-5.service
#
# The key is lossy -- AC0G/B4 and a real AC0G-B4 share it -- which is why
# Michael kept '='.  Two things make that safe: each per-instance config
# carries the true id ([instance] reporter_id = "AC0G/B4"), which is what
# list_instances() reports and what every client uploads; and
# create_instance() refuses a second id with the same key on one station.
# Old "=" names are migrated by instance_rekey.py.

def instance_key(reporter_id: str) -> str:
    """Any spelling of a reporter id -> its instance key.

    ``AC0G=B4``, ``AC0G/B4``, ``AC0G\\x3dB4`` and ``AC0G-B4`` all give
    ``AC0G-B4``; ``W1ABC-5`` stays ``W1ABC-5``.  Raises InvalidReporterId
    when the result is not a valid id."""
    if not isinstance(reporter_id, str):
        raise InvalidReporterId("reporter ID must be a string")
    prev, name = None, reporter_id.strip()
    while name != prev:
        prev, name = name, unescape_systemd_instance(name)
    key = name.upper().replace("/", "-").replace("=", "-")
    validate_reporter_id(key)
    return key


def systemd_instance(reporter_id: str) -> str:
    """The instance part of a unit name, for a storage-form reporter ID.

    Validates first, so the display form, systemd's own spelling or
    lower case raise InvalidReporterId instead of being escaped into
    a unit nobody enabled.  ``AC0G=B4`` -> ``AC0G\\x3dB4``.
    """
    validate_reporter_id(reporter_id)
    return systemd_escape(instance_key(reporter_id))


def unit_instance(name: str) -> str:
    """The instance part of a unit for any name: a reporter id (any
    spelling) gives its key (``AC0G=B4`` -> ``AC0G-B4``); anything else (a
    legacy radiod-keyed ``my-rx888``) is escaped as systemd spells it."""
    try:
        return systemd_instance(name)
    except InvalidReporterId:
        return systemd_escape(name)


def unit_name(client: str, reporter_id: str, suffix: str = ".service") -> str:
    """``unit_name('psk-recorder', 'AC0G=B4')`` -> ``psk-recorder@AC0G-B4.service``."""
    return f"{client}@{systemd_instance(reporter_id)}{suffix}"


def display_unit_name(unit: str) -> str:
    """A unit name as a person should read it.

    ``psk-recorder@AC0G\\x3dB4.service`` -> ``psk-recorder@AC0G/B4.service``.
    A unit without an instance, a radiod-keyed instance, and a glob
    such as ``wspr-recorder@*`` come back unchanged.  For screens and
    messages only: what it returns is not a unit name systemctl knows.
    """
    if "@" not in unit:
        return unit
    head, _, rest = unit.partition("@")
    for suffix in _UNIT_SUFFIXES:
        if rest.endswith(suffix):
            return f"{head}@{display_reporter_id(rest[:-len(suffix)])}{suffix}"
    return f"{head}@{display_reporter_id(rest)}"


# Back-compat alias.  `to_wsprnet_form` previously did a mechanical
# first-hyphen → slash conversion (which mis-translated hyphenated
# callsigns like `W1ABC-5` → `W1ABC/5`).  The new convention stores
# slashes as `=` and reverts them at display time, so this is now
# identical to display_reporter_id.  Callers may use either name.
to_wsprnet_form = display_reporter_id


# ---------------------------------------------------------------------------
# Canonical file layout (§4)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class InstancePaths:
    """Resolved canonical paths for one instance."""
    client: str
    reporter_id: str

    config: Path        # /etc/<client>/<reporter_id>.toml
    env: Path           # /etc/<client>/env/<reporter_id>.env
    sources: Path       # /etc/sigmond/clients/<client>@<reporter_id>.sources.toml
    state_dir: Path     # /var/lib/<client>/<reporter_id>/  (systemd-managed)
    log_dir: Path       # /var/log/<client>/<reporter_id>/  (systemd-managed)
    run_dir: Path       # /run/<client>/<reporter_id>/      (systemd-managed)
    unit_name: str      # <client>@<systemd form>.service, e.g. psk-recorder@AC0G\x3dB4.service
    unit_template: str  # <client>@.service (in client repo's systemd/ dir)


def instance_paths(client: str, reporter_id: str, *,
                   etc_root: Optional[Path] = None) -> InstancePaths:
    """Resolve all canonical paths for (client, reporter_id).

    Does NOT touch the filesystem; just returns the path objects.
    Reporter ID is validated; raises InvalidReporterId on a bad name.
    ``etc_root`` re-roots the config, env and sources files (tests); the
    default is the host's /etc.
    """
    validate_reporter_id(reporter_id)
    if not client or "/" in client or client.startswith("."):
        raise ValueError(f"bad client name: {client!r}")
    etc = Path("/etc") if etc_root is None else Path(etc_root)
    conf = SIGMOND_CONF if etc_root is None else etc / "sigmond"
    etc_client = etc / client
    key = instance_key(reporter_id)     # files and the unit use the key
    return InstancePaths(
        client=client,
        reporter_id=reporter_id,
        config=etc_client / f"{key}.toml",
        env=etc_client / "env" / f"{key}.env",
        sources=conf / "clients" / f"{client}@{key}.sources.toml",
        state_dir=Path("/var/lib") / client / key,
        log_dir=Path("/var/log") / client / key,
        run_dir=Path("/run") / client / key,
        unit_name=unit_name(client, reporter_id),
        unit_template=f"{client}@.service",
    )


# ---------------------------------------------------------------------------
# Instance enumeration (`smd admin instance list`)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Instance:
    """A discovered instance: paths plus an existence summary."""
    paths: InstancePaths
    has_config: bool
    has_env: bool
    has_sources: bool

    @property
    def client(self) -> str:
        return self.paths.client

    @property
    def reporter_id(self) -> str:
        return self.paths.reporter_id


def _safe_exists(path: Path) -> bool:
    """Path.exists() that swallows PermissionError.

    `/etc/<client>/` for service-user-owned components (hf-tec,
    mag-recorder, hf-timestd, …) is mode 0750; an unprivileged
    operator running `smd tui` can't stat its children.  Python 3.12+
    (and Debian's 3.11.2 backport) re-raises PermissionError from
    Path.exists() instead of returning False, which would crash
    list_instances() rather than degrade.  Treat "can't tell" as
    "yes" — the caller is enumerating files we found a different way
    (e.g. by systemctl unit name), so the path is presumed present.
    """
    try:
        return path.exists()
    except PermissionError:
        return True


def _list_units_for_client(client: str) -> list[str]:
    """systemctl-based fallback when /etc/<client>/ is unreadable.

    Returns the reporter_id portion of every `<client>@<reporter>.service`
    currently loaded or persistently enabled.  Works without any
    /etc read access.
    """
    import subprocess
    rids: set[str] = set()
    pattern = f"{client}@*.service"
    for sub_args in (
        ["list-units", pattern, "--no-legend", "--no-pager", "--plain"],
        ["list-unit-files", pattern, "--no-legend", "--no-pager"],
    ):
        try:
            r = subprocess.run(
                ["systemctl", *sub_args],
                capture_output=True, text=True, check=False, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode != 0:
            continue
        for line in (r.stdout or "").splitlines():
            unit = line.split()[0] if line.split() else ""
            if not unit.endswith(".service"):
                continue
            base = unit[: -len(".service")]
            if "@" not in base:
                continue
            cli, _, rid = base.partition("@")
            if cli != client or not rid:
                continue
            # systemd lists the instance in its own spelling (AC0G\x3dB4);
            # validate and return the storage form (AC0G=B4).
            rid = unescape_systemd_instance(rid)
            try:
                validate_reporter_id(rid)
            except InvalidReporterId:
                continue
            rids.add(rid)
    return sorted(rids)


def list_instances(catalog_clients: Optional[list[str]] = None) -> list[Instance]:
    """Walk /etc/<client>/<reporter_id>.toml across known clients.

    `catalog_clients`: list of client names to consider; if None,
    walks every /etc/<X>/ directory and reports each *.toml file
    whose stem is a valid reporter ID.  Defaults to None.

    Returns instances sorted by (client, reporter_id).  Files whose
    stems aren't valid reporter IDs (e.g. the legacy
    `wspr-recorder-config.toml` shape) are silently skipped — those
    are pre-multi-instance deployments that haven't been migrated
    yet, handled by `smd admin instance migrate`.

    Operator-callable: when /etc/<client>/ is service-user-owned
    (mode 0750 — hf-tec, mag-recorder, hf-timestd, …) the glob
    silently returns nothing for an unprivileged caller.  In that
    case we fall back to a systemctl unit enumeration so the operator
    still sees their instances in `smd tui` Configuration without
    needing root.
    """
    results: list[Instance] = []
    etc = Path("/etc")

    if catalog_clients is None:
        try:
            client_dirs = [
                p for p in etc.iterdir()
                if p.is_dir() and not p.name.startswith(".")
            ] if etc.exists() else []
        except (PermissionError, OSError):
            client_dirs = []
    else:
        client_dirs = [etc / c for c in catalog_clients]

    for client_dir in client_dirs:
        try:
            is_dir = client_dir.is_dir()
        except (PermissionError, OSError):
            is_dir = True   # presumed present; we'll fall back to systemctl below
        if not is_dir:
            continue
        client = client_dir.name

        # Primary path: glob /etc/<client>/*.toml.
        rids_seen: set[str] = set()
        try:
            cfg_files = sorted(client_dir.glob("*.toml"))
        except (PermissionError, OSError):
            cfg_files = []
        for cfg in cfg_files:
            stem = cfg.stem
            try:
                validate_reporter_id(stem)
            except InvalidReporterId:
                continue
            # The file is named by the instance key (AC0G-B4); the id it
            # stands for is the [instance] reporter_id inside it (AC0G/B4).
            # A variant (AC0G-ND-F32.toml) shares its base's reporter id;
            # listing it would show one reporter twice.
            if config_variant(cfg):
                continue
            rid = config_reporter_id(cfg) or stem
            rids_seen.add(instance_key(rid))
            paths = instance_paths(client, rid)
            results.append(Instance(
                paths=paths,
                has_config=_safe_exists(paths.config),
                has_env=_safe_exists(paths.env),
                has_sources=_safe_exists(paths.sources),
            ))

        # Fallback path: directory unreadable (or no .toml found yet but
        # the operator may have units enabled via `smd admin instance add`'s
        # systemd step).  systemctl works without /etc read access.
        if not cfg_files:
            for rid in _list_units_for_client(client):
                if instance_key(rid) in rids_seen:
                    continue
                paths = instance_paths(client, rid)
                results.append(Instance(
                    paths=paths,
                    has_config=_safe_exists(paths.config),
                    has_env=_safe_exists(paths.env),
                    has_sources=_safe_exists(paths.sources),
                ))

    results.sort(key=lambda i: (i.client, i.reporter_id))
    return results


def config_reporter_id(cfg: Path) -> Optional[str]:
    """The storage-form id a per-instance config names in ``[instance]
    reporter_id`` (``"AC0G/B4"`` -> ``AC0G=B4``), or None when the file is
    unreadable or carries none."""
    try:
        data = tomllib.loads(Path(cfg).read_text())
    except (OSError, ValueError):
        return None
    inst = data.get("instance") if isinstance(data, dict) else None
    rid = inst.get("reporter_id") if isinstance(inst, dict) else None
    if not isinstance(rid, str) or not rid.strip():
        return None
    try:
        return parse_user_reporter_id(rid)
    except InvalidReporterId:
        return None


def instance_stem(name: str) -> str:
    """The per-instance file stem for any name: a reporter id (any
    spelling) gives its key (``AC0G=B4`` -> ``AC0G-B4``); anything else (a
    legacy radiod-keyed ``my-rx888``) comes back unescaped, as it is."""
    try:
        return instance_key(name)
    except InvalidReporterId:
        return unescape_systemd_instance(name.strip())


def identity_for_key(client: str, name: str,
                     etc_root: Optional[Path] = None) -> str:
    """The storage-form id behind an instance key read off a unit or file
    name.  ``AC0G-B4`` -> ``AC0G=B4`` when /etc/<client>/AC0G-B4.toml says
    ``reporter_id = "AC0G/B4"``; a legacy ``AC0G=B4`` / ``AC0G\\x3dB4``
    decodes by itself; otherwise the name, unescaped (W1ABC-5, my-rx888)."""
    raw = unescape_systemd_instance(name.strip())
    if "=" in raw:
        try:
            return parse_user_reporter_id(raw)
        except InvalidReporterId:
            return raw
    etc = Path("/etc") if etc_root is None else Path(etc_root)
    try:
        rid = config_reporter_id(etc / client / f"{instance_stem(raw)}.toml")
    except PermissionError:
        rid = None
    return rid or raw


def get_instance(client: str, reporter_id: str) -> Optional[Instance]:
    """Return Instance for (client, reporter_id) if any file exists.

    Returns None if no per-instance file (config / env / sources)
    is present — i.e., the instance has not been created.
    """
    paths = instance_paths(client, reporter_id)
    has_config = paths.config.exists()
    has_env = paths.env.exists()
    has_sources = paths.sources.exists()
    if not (has_config or has_env or has_sources):
        return None
    return Instance(
        paths=paths,
        has_config=has_config,
        has_env=has_env,
        has_sources=has_sources,
    )


# ---------------------------------------------------------------------------
# File scaffolding (`smd admin instance add` / `remove`)
# ---------------------------------------------------------------------------

# Header lines written into each stub file so an operator opening one
# in an editor knows what created it and what it's for.
def _stub_header(client: str, reporter_id: str, kind: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"# {kind} for {client}@{display_reporter_id(reporter_id)}\n"
        f"# Created by `smd admin instance add` on {ts}.\n"
        f"# See docs/MULTI-INSTANCE-ARCHITECTURE.md for the canonical "
        f"layout.\n"
    )


def _config_stub(client: str, reporter_id: str) -> str:
    # The config VALUE is the real reporter id (slash form) — clients stamp
    # it into spot rows and upload it verbatim.  Only filenames and unit
    # instance names use the '=' storage spelling.
    return (
        _stub_header(client, reporter_id, "Per-instance config")
        + "\n"
        f"[instance]\n"
        f'reporter_id = "{display_reporter_id(reporter_id)}"\n'
        "\n"
        "# Source-keys this instance consumes from.  Use\n"
        '#   smd admin sources add ' + client + '@'
        + display_reporter_id(reporter_id) + ' <kind>:<id>\n'
        "# to populate.  See `smd admin sources list` for what's discoverable.\n"
        "sources = []\n"
        "\n"
        "[instance.metadata]\n"
        '# antenna  = "loop"            # operator description\n'
        '# sdr      = "rx888-mk2"       # SDR model / serial / friendly name\n'
        "\n"
        "# Client-specific sections follow.  Run `smd admin instance edit\n"
        f"# {client} {display_reporter_id(reporter_id)}` to invoke the client's config flow.\n"
    )


def _config_from_shared(client: str, reporter_id: str, shared_body: str) -> str:
    """Seed a per-instance config from the client's shared config.toml.

    The per-instance config is the complete source of truth (no inheritance,
    MULTI-INSTANCE-ARCHITECTURE.md §5), so we keep the full shared body
    (bands, radiod status, channel defaults, …) and prepend the [instance]
    block — the same shape the migration path produces.  Guards against a
    shared config that already carries its own [instance] table.
    """
    if "[instance]" in shared_body:
        return shared_body
    instance_block = (
        "[instance]\n"
        # Real reporter id (slash form) — see _config_stub.
        f'reporter_id = "{display_reporter_id(reporter_id)}"\n'
        "sources = []\n"
        "\n"
    )
    return (
        _stub_header(client, reporter_id, "Per-instance config")
        + "# Seeded from the client's shared config.\n\n"
        + instance_block
        + shared_body
    )


def _instance_env_defaults(client: str, reporter_id: str) -> "dict[str, str]":
    """Greenfield per-instance env defaults the client declares in its
    deploy.toml ``[contract.instance_env]`` table.

    sigmond seeds these KEY=VALUE pairs into a new instance's env file so a
    sigmond-managed (greenfield) host gets the client's intended runtime
    mode without hand-editing.  Example: wspr-recorder declares
    ``WD_DECODE_VIA_DB = "1"`` because a sigmond host has no legacy
    ``wd-decode@*`` chain, so decode must run in-process or no spots are
    ever produced.  Returns {} when the client declares none / has no
    deploy.toml.

    Values may contain placeholders that sigmond substitutes per instance:
      ``{reporter_id}``    → the path-safe storage form (e.g. ``AC0G=S``)
      ``{reporter_call}``  → the display / on-air form (e.g. ``AC0G/S``)
    This is how a client gets a correct on-air identity by construction:
    wspr-recorder declares ``WD_RECEIVER_CALL = "{reporter_call}"`` so the
    internal ``=`` storage form never leaks to wsprnet (the upload path
    sends the receiver call verbatim — see display_reporter_id).
    """
    deploy = Path("/opt/git/sigmond") / client / "deploy.toml"
    try:
        with open(deploy, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    raw = (data.get("contract") or {}).get("instance_env") or {}
    subs = {
        "reporter_id": reporter_id,
        "reporter_call": display_reporter_id(reporter_id),
    }
    out: "dict[str, str]" = {}
    for k, v in raw.items():
        # TOML may type `1` / `true` as int/bool; env files are strings.
        sval = ("1" if v else "0") if isinstance(v, bool) else str(v)
        for token, repl in subs.items():
            sval = sval.replace("{" + token + "}", repl)
        out[k] = sval
    return out


def _env_stub(client: str, reporter_id: str) -> str:
    body = (
        _stub_header(client, reporter_id, "Per-instance env")
        + "\n"
        f"# Loaded by the {client} unit for {display_reporter_id(reporter_id)} via\n"
        f"#   EnvironmentFile=-/etc/{client}/env/{reporter_id}.env\n"
    )
    defaults = _instance_env_defaults(client, reporter_id)
    if defaults:
        body += (
            "# Seeded from the client's deploy.toml [contract.instance_env]\n"
            "# (greenfield defaults \u2014 safe to edit).\n"
        )
        for k, v in defaults.items():
            body += f"{k}={v}\n"
    else:
        body += "# Empty by default; add KEY=VALUE lines as the client requires.\n"
    return body


def _sources_stub(client: str, reporter_id: str) -> str:
    return (
        _stub_header(client, reporter_id, "Per-instance sources selection")
        + "\n"
        "# Rendered by `smd admin sources apply` from the instance config's\n"
        "# `sources = [...]` list.  Don't hand-edit; use\n"
        f"#   smd admin sources add {client}@{display_reporter_id(reporter_id)} <kind>:<id>\n"
        f"#   smd admin sources remove {client}@{display_reporter_id(reporter_id)} <kind>:<id>\n"
        # Key is `selected`: ClientSources.load reads that.  The stub wrote
        # `selections` until 2026-11-05, a key nothing read.
        "selected = []\n"
    )


class InstanceExists(RuntimeError):
    """Raised by create_instance when any per-instance file already exists."""


def create_instance(
    client: str,
    reporter_id: str,
    *,
    force: bool = False,
    dry_run: bool = False,
    etc_root: Optional[Path] = None,
) -> InstancePaths:
    """Initialize the per-instance config/env/sources files.

    Does NOT enable or start the systemd unit (per spec §6).  Does
    NOT create state/log/run dirs — systemd handles those via
    StateDirectory= / LogsDirectory= / RuntimeDirectory= when the
    unit first starts.

    Raises InstanceExists if any of the three files exist and
    `force=False`.  With `force=True`, existing files are left in
    place; only missing files are created.

    With `dry_run=True`, returns the paths that WOULD be created
    without touching the filesystem.
    """
    paths = (instance_paths(client, reporter_id) if etc_root is None
             else instance_paths(client, reporter_id, etc_root=etc_root))

    # Two ids, one key (AC0G/B4 and AC0G-B4): refuse, even with --force,
    # rather than let the second instance take over the first one's files.
    if paths.config.exists():
        owner = config_reporter_id(paths.config)
        if owner and owner != parse_user_reporter_id(reporter_id):
            raise InvalidReporterId(
                f"{display_reporter_id(reporter_id)} and "
                f"{display_reporter_id(owner)} would both be "
                f"{client}@{instance_key(reporter_id)} on this station "
                f"({paths.config} belongs to {display_reporter_id(owner)}); "
                "rename one of them")

    existing = [
        p for p in (paths.config, paths.env, paths.sources)
        if p.exists()
    ]
    if existing and not force:
        existing_list = ", ".join(str(p) for p in existing)
        raise InstanceExists(
            f"instance {client}@{reporter_id} already has files: "
            f"{existing_list}.  Use --force to keep them and create "
            f"only missing files, or `smd admin instance remove` first."
        )

    if dry_run:
        return paths

    # Per-client config dir must exist (created by `smd install`)
    paths.config.parent.mkdir(parents=True, exist_ok=True)
    # env subdir
    paths.env.parent.mkdir(parents=True, exist_ok=True)
    # sigmond's clients dir
    paths.sources.parent.mkdir(parents=True, exist_ok=True)

    if not paths.config.exists():
        # Prefer seeding from the client's shared config so the per-instance
        # file is complete (bands, radiod binding, …) — a bare stub fails the
        # client's checks (e.g. psk-recorder: "No usable [[radiod]] blocks").
        # Resolve the shared path per client: it is NOT always config.toml
        # (psk/hfdl/codar use <client>-config.toml).  Falls back to the stub
        # when no shared config exists yet.
        shared = shared_config_path(client, etc_root=etc_root)
        if shared.exists():
            paths.config.write_text(
                _config_from_shared(client, reporter_id, shared.read_text()))
        else:
            paths.config.write_text(_config_stub(client, reporter_id))
    if not paths.env.exists():
        paths.env.write_text(_env_stub(client, reporter_id))
    if not paths.sources.exists():
        paths.sources.write_text(_sources_stub(client, reporter_id))

    return paths


# ---------------------------------------------------------------------------
# Variants: a second instance beside the station's own, for a side-by-side test
# ---------------------------------------------------------------------------
#
# A variant records the same radiod under the same reporter id as the
# station's own instance (Geminids 2026: meteor-scatter F32 I/Q against the
# 16-bit control, Michael 11-29).  Its files and unit take the key plus the
# variant, upper case (AC0G-ND -> AC0G-ND-F32); its config is the base
# instance's own with ``variant = "f32"`` in [instance].  The client gives the
# variant its meaning; meteor-scatter keeps a variant's spool, log and archive
# apart and never delivers its spots.  Sigmond's part: build it from the base,
# keep it out of list_instances (it is not a second reporter), and keep the
# routing migration from putting it on the wsprdaemon.org route.

VARIANT_REGEX = re.compile(r"^[a-z0-9]{1,8}$")


class InstanceMissing(RuntimeError):
    """Raised by create_variant when the base instance has no config."""


def variant_key(reporter_id: str, variant: str) -> str:
    """``variant_key('AC0G=ND', 'f32')`` -> ``AC0G-ND-F32``."""
    v = (variant or "").strip().lower()
    if not VARIANT_REGEX.match(v):
        raise InvalidReporterId(
            f"variant {variant!r}: use 1-8 lower-case letters or digits")
    return f"{instance_key(reporter_id)}-{v.upper()}"


def config_variant(cfg: Path) -> Optional[str]:
    """The ``[instance] variant`` a per-instance config names, or None."""
    try:
        data = tomllib.loads(Path(cfg).read_text())
    except (OSError, ValueError):
        return None
    inst = data.get("instance") if isinstance(data, dict) else None
    v = inst.get("variant") if isinstance(inst, dict) else None
    return v.strip().lower() if isinstance(v, str) and v.strip() else None


_INSTANCE_HEADER_RE = re.compile(r"^\[instance\][ \t]*(#.*)?$", re.MULTILINE)


def _with_variant(text: str, variant: str) -> str:
    """``text`` with ``variant = "<v>"`` as the first key of [instance]."""
    m = _INSTANCE_HEADER_RE.search(text)
    if m is None:
        raise InvalidReporterId("the base config has no [instance] table")
    return f'{text[:m.end()]}\nvariant = "{variant}"{text[m.end():]}'


def create_variant(
    client: str,
    reporter_id: str,
    variant: str,
    *,
    force: bool = False,
    dry_run: bool = False,
    etc_root: Optional[Path] = None,
) -> tuple:
    """Write ``<key>-<VARIANT>.toml`` and its env file from the base
    instance's own.  Returns (config path, env path).

    The base config must exist (InstanceMissing otherwise).  A variant config
    already there raises InstanceExists, unless ``force``: then a config that
    lacks the variant key gains it (ND's and B2's F32 configs were written by
    hand on 11-29, before variants existed) and nothing else changes."""
    v = (variant or "").strip().lower()
    key = variant_key(reporter_id, v)
    base = (instance_paths(client, reporter_id) if etc_root is None
            else instance_paths(client, reporter_id, etc_root=etc_root))
    config = base.config.parent / f"{key}.toml"
    env = base.env.parent / f"{key}.env"
    if not base.config.exists():
        raise InstanceMissing(
            f"{client}@{display_reporter_id(reporter_id)} has no config "
            f"({base.config}); a variant copies the station's own instance, "
            "so add that first")
    if config.exists():
        if not force:
            raise InstanceExists(
                f"{config} already exists.  Use --force to add the variant "
                "key to it, if it lacks one, and leave the rest.")
        if dry_run or config_variant(config) == v:
            return config, env
        config.write_text(_with_variant(config.read_text(), v))
        return config, env
    seeded = _with_variant(base.config.read_text(), v)
    if dry_run:
        return config, env
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    config.write_text(
        f"# Variant {v} of {client}@{display_reporter_id(reporter_id)}: a "
        f"side-by-side instance.\n"
        f"# Created by `smd admin instance add --variant {v}` on {ts}, from "
        f"{base.config.name}.\n"
        f"# The client gives the variant its meaning; it never delivers "
        f"spots.\n\n" + seeded)
    if not env.exists():
        env.parent.mkdir(parents=True, exist_ok=True)
        body = base.env.read_text() if base.env.exists() else ""
        env.write_text(
            f"# Variant {v}: copied from {base.env.name} on {ts}.  The client "
            f"ignores any delivery setting here.\n" + body)
    return config, env


def remove_instance(
    client: str,
    reporter_id: str,
    *,
    purge: bool = False,
    dry_run: bool = False,
) -> list[Path]:
    """Remove per-instance files (config/env/sources) and optionally
    the state/log/run dirs (`--purge`).

    Does NOT stop or disable the systemd unit; the caller is
    responsible for that ordering.

    Returns the list of paths that WERE removed (or that WOULD be
    removed with `dry_run=True`).  Best-effort: missing files are
    silently skipped.
    """
    paths = instance_paths(client, reporter_id)

    file_targets = [paths.config, paths.env, paths.sources]
    dir_targets: list[Path] = []
    if purge:
        dir_targets = [paths.state_dir, paths.log_dir, paths.run_dir]

    removed: list[Path] = []
    for f in file_targets:
        if f.exists() and not f.is_dir():
            removed.append(f)
            if not dry_run:
                try:
                    f.unlink()
                except OSError:
                    pass
    for d in dir_targets:
        if d.exists() and d.is_dir():
            removed.append(d)
            if not dry_run:
                try:
                    shutil.rmtree(d)
                except OSError:
                    pass

    return removed


# ---------------------------------------------------------------------------
# Migration (`smd admin instance migrate`)
# (MULTI-INSTANCE-ARCHITECTURE.md §6 + §10 Phase 8)
# ---------------------------------------------------------------------------

# Clients that are templated (`<client>@.service`) and need migration.
# mag-recorder is intentionally excluded (singleton service, not a template);
# its template conversion happens out-of-band.
_TEMPLATED_RECORDER_CLIENTS = (
    "psk-recorder",
    "wspr-recorder",
    "hfdl-recorder",
    "codar-sounder",
)


@dataclass(frozen=True)
class MigrationCandidate:
    """A legacy <client>@<old>.service that needs migration.

    `old_instance` is the systemd `%i` (typically a radiod id like
    `my-rx888`).  `signals` lists which evidence sources flagged this
    candidate ("env_file", "systemd_unit", or both).
    """
    client: str
    old_instance: str
    has_env_file: bool
    has_systemd_unit: bool
    unit_active: bool

    @property
    def unit_name(self) -> str:
        return f"{self.client}@{systemd_escape(self.old_instance)}.service"

    @property
    def display_name(self) -> str:
        """`old_instance` as a person should read it.

        A legacy radiod-keyed name (``my-rx888``) comes back as it is.  A
        name that still carries an escape after the one unescape detection
        applied (``AC0G\\x3dB4``, from the double-escaped orphan
        ``AC0G\\x5cx3dB4``) is a stray copy of a reporter-keyed instance:
        it reads ``AC0G/B4 (double-escaped copy)``, never the raw escape.
        """
        name = self.old_instance
        if unescape_systemd_instance(name) != name:
            return f"{display_reporter_id(name)} (double-escaped copy)"
        return name

    @property
    def dropdown_label(self) -> str:
        """The TUI's label for this candidate: ``my-rx888 (legacy)``, or
        ``AC0G/B4 (double-escaped copy)`` (see `display_name`)."""
        if self.display_name != self.old_instance:
            return self.display_name
        return f"{self.old_instance} (legacy)"


def detect_migration_candidates() -> list[MigrationCandidate]:
    """Walk env files + systemctl-listed units; surface candidates.

    Combines two signals:
      1. /etc/<client>/env/<name>.env where <name> isn't a valid
         reporter_id and <client> is a templated recorder.
      2. systemctl-loaded `<client>@<name>.service` units where
         <name> isn't a valid reporter_id.

    Returns a deduped + sorted list.
    """
    import subprocess

    found: dict[tuple[str, str], MigrationCandidate] = {}

    # Source 1 — per-instance env files
    for client in _TEMPLATED_RECORDER_CLIENTS:
        env_dir = Path("/etc") / client / "env"
        if not env_dir.is_dir():
            continue
        for env_file in sorted(env_dir.glob("*.env")):
            # An env file named in systemd's spelling (a shadow some older
            # smd wrote: AC0G\x3dB4.env) is the same reporter-keyed instance.
            name = unescape_systemd_instance(env_file.stem)
            try:
                validate_reporter_id(name)
                continue                # already reporter-keyed; skip
            except InvalidReporterId:
                pass
            key = (client, name)
            found[key] = MigrationCandidate(
                client=client, old_instance=name,
                has_env_file=True,
                has_systemd_unit=False,
                unit_active=False,
            )

    # Source 2 — systemctl loaded units (templated `<client>@<name>.service`)
    try:
        result = subprocess.run(
            ["systemctl", "list-units", "--all", "--no-legend",
             "--no-pager", "--plain", "--type=service"],
            capture_output=True, text=True, check=False, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        result = None

    if result is not None and result.returncode == 0:
        for line in (result.stdout or "").splitlines():
            cols = line.split(None, 4)
            if len(cols) < 4:
                continue
            unit_name, load, active, _sub = cols[0], cols[1], cols[2], cols[3]
            if not unit_name.endswith(".service"):
                continue
            base = unit_name[:-len(".service")]
            if "@" not in base:
                continue
            client, _, name = base.partition("@")
            if client not in _TEMPLATED_RECORDER_CLIENTS:
                continue
            if not name:
                continue
            # systemd lists the live reporter-keyed unit as AC0G\x3dB4;
            # unescaped it validates, so it is not a legacy candidate.
            name = unescape_systemd_instance(name)
            try:
                validate_reporter_id(name)
                continue                # already reporter-keyed
            except InvalidReporterId:
                pass
            key = (client, name)
            existing = found.get(key)
            unit_active = (active == "active")
            if existing:
                found[key] = MigrationCandidate(
                    client=client, old_instance=name,
                    has_env_file=existing.has_env_file,
                    has_systemd_unit=True,
                    unit_active=unit_active,
                )
            else:
                found[key] = MigrationCandidate(
                    client=client, old_instance=name,
                    has_env_file=False,
                    has_systemd_unit=True,
                    unit_active=unit_active,
                )

    return sorted(found.values(),
                  key=lambda c: (c.client, c.old_instance))


# ---------------------------------------------------------------------------
# Per-candidate migration
# ---------------------------------------------------------------------------

def shared_config_path(client: str, *, etc_root: Optional[Path] = None) -> Path:
    """The client's shared (pre-instance) config, the seed for a new
    instance.  Not always config.toml: psk/hfdl/codar use
    <client>-config.toml."""
    path = _LEGACY_SHARED_CONFIG.get(client, Path("/etc") / client / "config.toml")
    if etc_root is None:
        return path
    return Path(etc_root) / path.relative_to("/etc")


# Legacy shared config path per client (matches the resolve_config_path
# DEFAULT_CONFIG_PATH in each client repo's config.py).
_LEGACY_SHARED_CONFIG = {
    "psk-recorder":   Path("/etc/psk-recorder/psk-recorder-config.toml"),
    "wspr-recorder":  Path("/etc/wspr-recorder/config.toml"),
    "hfdl-recorder":  Path("/etc/hfdl-recorder/hfdl-recorder-config.toml"),
    "codar-sounder":  Path("/etc/codar-sounder/codar-sounder-config.toml"),
    "meteor-scatter": Path("/etc/meteor-scatter/meteor-scatter-config.toml"),
}


def _migration_config_header(client: str, old: str, reporter_id: str) -> str:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    legacy = _LEGACY_SHARED_CONFIG.get(client, Path("(unknown legacy path)"))
    return (
        f"# Per-instance config for {client}@{display_reporter_id(reporter_id)}\n"
        f"# Created by `smd admin instance migrate` on {ts}\n"
        f"# (migrated from legacy unit {client}@{old}.service).\n"
        f"#\n"
        f"# This file is a copy of {legacy} with an [instance]\n"
        f"# block prepended.  Per-instance config currently contains the\n"
        f"# FULL shared content; operators may trim unrelated\n"
        f"# [[radiod]] / [[band]] / [[source]] blocks that don't apply\n"
        f"# to this reporter.  See docs/MULTI-INSTANCE-ARCHITECTURE.md\n"
        f"# for the canonical layout.\n"
        f"\n"
        f"[instance]\n"
        # Real reporter id (slash form) — see _config_stub.
        f'reporter_id = "{display_reporter_id(reporter_id)}"\n'
        f"\n"
        f"[instance.metadata]\n"
        f'# antenna  = "loop"            # operator description\n'
        f'# sdr      = "rx888-mk2"       # SDR model / serial / friendly name\n'
        f"\n"
        f"# --- Original shared-config content follows ---\n"
        f"\n"
    )


def migrate_one_instance(
    client: str,
    old_instance: str,
    reporter_id: str,
    *,
    dry_run: bool = True,
) -> list[str]:
    """Perform the per-candidate migration steps in order.

    Returns a list of step descriptions for the operator's log.
    With `dry_run=True`, no filesystem or systemd changes happen —
    just reports what WOULD be done.

    Steps (per spec §6):
      1. stop + disable old <client>@<old>.service
      2. create per-instance config (copy shared + prepend [instance])
      3. mv env file
      4. mv data dir (/var/lib/<client>/<old> → /var/lib/<client>/<reporter>)
      5. mv log dir (/var/log/<client>/<old> → /var/log/<client>/<reporter>)
      6. mv systemd drop-in dir
      7. daemon-reload
      8. enable + start new unit

    Raises InvalidReporterId on bad reporter_id; all other failures
    are accumulated into the returned step list (best-effort).
    """
    import subprocess

    validate_reporter_id(reporter_id)
    new_paths = instance_paths(client, reporter_id)
    old_unit = f"{client}@{systemd_escape(old_instance)}.service"
    new_unit = new_paths.unit_name

    old_env = Path("/etc") / client / "env" / f"{old_instance}.env"
    old_state = Path("/var/lib") / client / old_instance
    old_log = Path("/var/log") / client / old_instance
    old_dropin = Path("/etc/systemd/system") / f"{old_unit}.d"
    new_dropin = Path("/etc/systemd/system") / f"{new_unit}.d"

    steps: list[str] = []

    def _do(desc: str, func) -> None:
        steps.append(("would " if dry_run else "") + desc)
        if dry_run:
            return
        try:
            func()
        except Exception as exc:
            steps.append(f"  ERROR: {exc}")

    def _run(*cmd: str) -> None:
        result = subprocess.run(
            list(cmd), capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"{' '.join(cmd)} exit {result.returncode}: "
                f"{(result.stderr or '').strip()}"
            )

    # 1. Stop + disable old unit
    _do(f"systemctl stop {old_unit}",
        lambda: _run("systemctl", "stop", old_unit))
    _do(f"systemctl disable {old_unit}",
        lambda: _run("systemctl", "disable", old_unit))

    # 2. Create per-instance config from shared (if not already present)
    if new_paths.config.exists():
        steps.append(f"per-instance config {new_paths.config} already exists; skip")
    else:
        legacy_shared = _LEGACY_SHARED_CONFIG.get(client)
        if legacy_shared is None or not legacy_shared.exists():
            steps.append(
                f"WARN: no legacy shared config for {client} at "
                f"{legacy_shared} — per-instance config not created. "
                f"Operator must create {new_paths.config} manually."
            )
        else:
            def _write_config():
                new_paths.config.parent.mkdir(parents=True, exist_ok=True)
                header = _migration_config_header(client, old_instance, reporter_id)
                body = legacy_shared.read_text()
                new_paths.config.write_text(header + body)
            _do(f"create {new_paths.config} from {legacy_shared} + [instance] block",
                _write_config)

    # Steps 3-6 never overwrite.  A double-escaped orphan (AC0G\x5cx3dB4)
    # arrives as old_instance AC0G\x3dB4; its stray env file and dirs sit
    # beside the live instance's own, and moving one onto the other would
    # replace the live env file or nest one data dir inside the other.
    # The operator resolves those by hand; smd counts the WARN as a failure.
    def _mv(src: Path, dst: Path, make_parent: bool = False) -> None:
        if not src.exists():
            return
        if dst.exists():
            steps.append(f"WARN: {dst} already exists; not moving {src} "
                         f"onto it — resolve by hand")
            return

        def _move():
            if dst.exists():        # appeared since the check above
                raise FileExistsError(f"{dst} already exists; {src} not moved")
            if make_parent:
                dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dst))
        _do(f"mv {src} → {dst}", _move)

    # 3. mv env file
    _mv(old_env, new_paths.env, make_parent=True)

    # 4. mv data dir
    _mv(old_state, new_paths.state_dir)

    # 5. mv log dir
    _mv(old_log, new_paths.log_dir)

    # 6. mv systemd drop-in dir
    _mv(old_dropin, new_dropin)

    # 7. systemctl daemon-reload
    _do("systemctl daemon-reload",
        lambda: _run("systemctl", "daemon-reload"))

    # 8. Enable + start new unit
    _do(f"systemctl enable --now {new_unit}",
        lambda: _run("systemctl", "enable", "--now", new_unit))

    return steps
