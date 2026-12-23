"""Generate the single-host hs-uploader manifest from each client's deploy.toml.

The single-host uploader daemon (``hs-uploader.service``, user ``hsupload``,
one host key) drains every outbound path on a host by reading
``/etc/hs-uploader/pipelines.toml``.  Stage 6 stops hand-writing that file:
each client declares its outbound pipeline(s) in its own ``deploy.toml`` as
``[[hs_uploader.pipeline]]`` blocks — manifest-native pipeline shape (the same
``[[pipeline]]`` shape ``hs_uploader.pipeline_factory`` consumes) but with
``{placeholder}`` tokens for the per-site identity.  This module reads the
enabled clients' declarations, substitutes identity read from where it already
lives, and renders the host manifest.

Identity is read from the *current* authoritative configs — no new store:

* ``{call}`` / ``{call_pathsafe}`` — the wspr reporter id (e.g. ``AC0G/S`` ->
  ``AC0G_S``) from :func:`sigmond.instance.list_instances`, else
  coordination ``[host].call``.
* ``{grid}`` — coordination ``[host].grid``.
* ``{radiod_status}`` — first radiod status DNS in coordination.
* ``{sink_path}`` / ``{ssh_key_file}`` — fixed host paths.
* ``{station_id}`` / ``{instrument_id}`` — PSWS ids for the *declaring* client,
  via :data:`sigmond.psws.RECORDERS` (grape -> hf-timestd config, mag -> mag
  config).

A pipeline whose required identity is missing/placeholder is **skipped with a
warning** (mirrors ``upload_creds`` "upload info missing") rather than emitted
broken.  The rendered manifest reproduces the same derived watermark keys
(``source_id``/``dest_id``/``table``) as a correctly hand-written one, so the
daemon inherits its cursors with no backlog re-ship.

One pipeline is NOT client-declared: the fleet-heartbeat upload
(:func:`heartbeat_pipeline`) is a station-level product (sigmond#task-8/9/10),
so it is rendered straight from ``[heartbeat]`` in coordination.toml rather
than any client's ``deploy.toml``, and appended by :func:`generate` after
:func:`collect_pipelines`.
"""

from __future__ import annotations

import errno
import grp
import logging
import os
import re
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import psws, safe_write
from .catalog import load_catalog
from .coordination import Coordination, load_coordination
from .discover import find_deploy_toml
from .instance import display_reporter_id, list_instances, parse_user_reporter_id
from .topology import Topology, load_topology

logger = logging.getLogger(__name__)

MANIFEST_PATH = Path("/etc/hs-uploader/pipelines.toml")
# hs-uploader reads every pipeline file here beside the legacy manifest; in
# the gate form sigmond lands the heartbeat as SIGMOND_FILE (spec §3.6).
PIPELINES_D = MANIFEST_PATH.parent / "pipelines.d"
SIGMOND_FILE = "sigmond.toml"
PIPELINES_D_GROUP = "sigmond"
# The feature word that says the daemon gates every send (spec §9.3).
GATE_FEATURE = "gate"
#: hs-uploader reads the wsprdaemon transport's ``sender`` key (the older
#: ``receiver`` key still reads).
SENDER_FEATURE = "sender-key"
KEYS_DIR = Path("/etc/hs-uploader/keys")
SINK_PATH = "/var/lib/sigmond/sink.db"
# The interpreter hs-uploader.service runs (its unit's ExecStart venv).
HS_UPLOADER_PYTHON = Path("/opt/hs-uploader/venv/bin/python")
# hs-uploader's install creates this (tmpfiles); a venv alone can outlive it.
HS_UPLOADER_STATE_DIR = Path("/var/lib/hs-uploader")


def hs_uploader_installed(root: str = "/") -> bool:
    """True when hs-uploader's venv and its state directory both stand.

    sigma and AC0G-B2, 2026-11-05: a venv left from an earlier install
    outlived /var/lib/hs-uploader.  Taken alone as proof of an install, it
    sent apply into the manifest step before hs-uploader had a state
    directory, and it cancelled the first-install upload hold.
    """
    base = Path(root)
    py = base / str(HS_UPLOADER_PYTHON).lstrip("/")
    state = base / str(HS_UPLOADER_STATE_DIR).lstrip("/")
    return (py.exists() or py.is_symlink()) and state.is_dir()
PUMP_INTERVAL_SEC = 30

# Reporter-keyed clients whose per-instance reporter id is the host's upstream
# identity (display form, e.g. AC0G/S).  Single-rx hosts have exactly one.
_REPORTER_CLIENT = "wspr-recorder"


# --------------------------------------------------------------------------
# identity resolution (read from current configs)
# --------------------------------------------------------------------------


def _default_key_file() -> str:
    """The key sigmond picks with no site override: the ``_host``-suffixed
    name the single-host daemon uses, else the legacy shared name."""
    preferred = KEYS_DIR / "id_ed25519_host"
    legacy = KEYS_DIR / "id_ed25519"
    if legacy.exists() and not preferred.exists():
        return str(legacy)
    return str(preferred)


_SAID_KEY_OVERRIDE: set = set()


def installed_key_override(manifest: Optional[Path] = None) -> Optional[str]:
    """The installed manifest's ``[identity] ssh_key_file`` when it names a
    key file that exists and is not the one sigmond would pick, else None.

    ⛔ A site's key choice survives a render.  A station converted from
    WsprDaemon (wd-to-sigmond.sh) uploads with the key the WD gateways
    already know (``id_rsa_wsprdaemon``); KJ6MKI, 2026-11-12: a render
    switched it to ``id_ed25519_host``, which the gateways did not know, and
    every WSPR tar would have failed.  To move such a site to the default
    key, register the default key with the gateways and edit the installed
    manifest's ``ssh_key_file``; the next render keeps that."""
    path = manifest if manifest is not None else MANIFEST_PATH
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        return None
    ident = data.get("identity")
    configured = ident.get("ssh_key_file") if isinstance(ident, dict) else None
    if not isinstance(configured, str) or not configured.strip():
        return None
    configured = configured.strip()
    if configured == _default_key_file() or not Path(configured).is_file():
        return None
    return configured


def host_key_file() -> str:
    """The one host SSH key: the site's own choice in the installed
    manifest when it names an existing key (:func:`installed_key_override`),
    else :func:`_default_key_file`."""
    chosen = installed_key_override()
    if chosen is None:
        return _default_key_file()
    if chosen not in _SAID_KEY_OVERRIDE:
        _SAID_KEY_OVERRIDE.add(chosen)
        logger.info("uploader-manifest: keeping the site's ssh_key_file %s "
                    "from the installed manifest (default would be %s)",
                    chosen, _default_key_file())
    return chosen


def _first_radiod_status(coord: Coordination) -> Optional[str]:
    for r in coord.radiods.values():
        dns = r.effective_status_dns
        if dns:
            return dns
    return None


def reporter_call(coord: Coordination,
                  instances: Optional[list] = None) -> Optional[str]:
    """The host's upstream reporter id in display form (``AC0G/S``).

    The wspr-recorder instance's reporter id is canonical (one per
    radiod+antenna); a single-rx host has exactly one.  Falls back to the
    coordination ``[host].call`` when no wspr instance exists.

    An operator's ``[station] uploader_call`` wins over both: the name a
    machine uploads under is the operator's decision.  A host decoding for
    several radiods otherwise took the first reporter id in sort order
    (KFS-MAIN, 2026-11-12, would have uploaded as KFS/NW for four
    receivers)."""
    chosen = (getattr(coord.station, "uploader_call", "") or "").strip()
    if chosen:
        return chosen
    if instances is None:
        try:
            instances = list_instances()
        except Exception:  # pragma: no cover - defensive
            instances = []
    reporters = [display_reporter_id(i.reporter_id)
                 for i in instances if i.client == _REPORTER_CLIENT]
    if reporters:
        return sorted(reporters)[0]
    return coord.host.call or None


def _psws_station_for_host(coord: Coordination) -> Optional[str]:
    """The host PSWS station id for the base ``[identity]`` block.

    Coordination may carry it in ``[station].psws_id``; otherwise derive it
    from the first PSWS-capable client that has one configured (hf-timestd's
    GRAPE station on a typical host)."""
    sid = getattr(coord.station, "psws_id", "") or ""
    if sid:
        return sid
    for client in ("hamsci-physics", "hf-timestd", "mag-recorder"):
        try:
            st = psws.read_state(client)
        except Exception:
            continue
        if st.station:
            return st.station
    return None


def resolve_tokens(client: str, coord: Coordination,
                   call: Optional[str]) -> dict:
    """Substitution map for one client's pipeline declarations.

    Values are ``None`` when unresolved; a pipeline that *uses* an unresolved
    token is skipped by :func:`collect_pipelines`."""
    tokens: dict = {
        "call": call,
        "call_pathsafe": call.replace("/", "_") if call else None,
        "grid": coord.host.grid or None,
        "radiod_status": _first_radiod_status(coord),
        "sink_path": SINK_PATH,
        "ssh_key_file": host_key_file(),
    }
    if psws.is_psws_recorder(client):
        # PSWS knows this machine's own key, whatever [identity] keeps.
        tokens["ssh_key_file"] = psws.host_key()
        try:
            st = psws.read_state(client)
        except Exception:
            st = None
        tokens["station_id"] = (st.station or None) if st else None
        tokens["instrument_id"] = (st.instrument or None) if st else None
    return tokens


# --------------------------------------------------------------------------
# placeholder substitution
# --------------------------------------------------------------------------


# A placeholder is a lowercase identifier in braces: ``{station_id}``.  Any
# other brace content in a declaration (``{}``, ``{Not A Token}``) is literal
# data and must survive substitution untouched.
_PLACEHOLDER_RE = re.compile(r"\{([a-z_][a-z0-9_]*)\}")


def _subst(obj, tokens: dict, used: set, missing: set):
    if isinstance(obj, str):
        out = obj
        for tok, val in tokens.items():
            ph = "{" + tok + "}"
            if ph in out:
                used.add(tok)
                if val is None:
                    missing.add(tok)
                else:
                    out = out.replace(ph, val)
        # A token the map never OFFERED is just as unresolved as one it
        # offered as None -- and more dangerous, because nothing upstream
        # noticed it was needed.  (2026-08-24: the GRAPE pipeline moved to
        # hamsci-physics, which is not a psws.RECORDERS client, so
        # resolve_tokens() omitted station_id/instrument_id entirely; the
        # literal "{station_id}" reached the manifest and the daemon sftp'd
        # to a user by that name for two days.)  Treat both the same.
        for tok in _PLACEHOLDER_RE.findall(out):
            used.add(tok)
            missing.add(tok)
        return out
    if isinstance(obj, list):
        return [_subst(x, tokens, used, missing) for x in obj]
    if isinstance(obj, dict):
        return {k: _subst(v, tokens, used, missing) for k, v in obj.items()}
    return obj


def _pipeline_decls(deploy_path: Path) -> list:
    """Read the ``[[hs_uploader.pipeline]]`` array from a client deploy.toml."""
    try:
        with open(deploy_path, "rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("uploader-manifest: cannot read %s: %s", deploy_path, exc)
        return []
    block = data.get("hs_uploader") or {}
    decls = block.get("pipeline") or []
    return decls if isinstance(decls, list) else []


# --------------------------------------------------------------------------
# the pskreporter producer split (tasks/spec-key-split-v373.md §5.1)
# --------------------------------------------------------------------------

# The store schema from which hs-uploader keys a sqlite source by producer.
SPLIT_STORE_VERSION = 2
# The pipeline psk-recorder and meteor-scatter both declare today.
SHARED_PSK_PIPELINE = "psk-pskreporter"
# Each producer's own pipeline and the modes it ships.  The clients' deploy.toml
# keep declaring the shared block (D17 answer 2); sigmond rewrites it.
PSK_PRODUCERS = {
    "psk-recorder": ("psk-recorder-pskreporter", ["ft8", "ft4"]),
    "meteor-scatter": ("meteor-scatter-pskreporter", ["msk144"]),
}


class ProbeFailed(Exception):
    """The capability probe of the installed hs-uploader failed or timed out,
    so sigmond cannot tell which manifest form the daemon reads."""


def _split_for_producer(rendered: dict, client: str) -> dict:
    """The shared ``psk-pskreporter`` block, rewritten as ``client``'s own
    pipeline: its name, ``source.producer``, and the block's ``extra_where``
    with the mode clause narrowed to the producer's modes.  Every other key
    and clause copies unchanged."""
    name, modes = PSK_PRODUCERS[client]
    out = dict(rendered, name=name)
    source = dict(out.get("source") or {})
    where = []
    replaced = False
    for clause in source.get("extra_where") or []:
        if (isinstance(clause, list) and len(clause) == 3
                and clause[0] == "mode" and str(clause[1]).upper() == "IN"):
            where.append(["mode", clause[1], list(modes)])
            replaced = True
        else:
            where.append(clause)
    if not replaced:
        where.append(["mode", "IN", list(modes)])
    source["extra_where"] = where
    source["producer"] = client
    out["source"] = source
    return out


@dataclass(frozen=True)
class _Proxied:
    """One upstream a station can hand to the WD servers.

    ``carrier`` is the pipeline whose transport gains the flag (the tar
    that already carries the spots); ``direct`` is the pipeline that
    stops existing because the server now does its job.
    """
    flag: str
    carrier: str
    direct: str
    call_attr: str


PROXIED_SERVICES = (
    _Proxied(flag="forward_to_wsprnet",
             carrier="wspr-wsprdaemon", direct="wspr-wsprnet",
             call_attr="wsprnet_call"),
)

_WARNED_PROXY_RETIRED = False


def apply_proxying(pipelines: list, coord: Coordination) -> list:
    """Hand wsprnet posting to the WD servers: flag the tar, drop the direct post.

    Every station does this.  Its WSPR spots already travel in the
    wsprdaemon tar, and wsprdaemon.org forwards a copy to wsprnet.org
    under each spot's own reporter id.  The old [station] wsprnet_proxy
    key is retired: a set value draws one warning per process and changes
    nothing.

    ⛔ THE TWO HALVES MUST MOVE TOGETHER, AND ONLY TOGETHER.  Dropping the
    direct pipeline without flagging the tar leaves nobody posting: the
    station stops, the server never starts, and the spots simply stop
    appearing on the upstream with nothing anywhere reporting an error.
    So if the carrier pipeline is absent — a client disabled, a rename, a
    deploy.toml that no longer declares it — this REFUSES to drop the
    direct one and says so at ERROR.  A station that keeps posting for
    itself is merely not saving bandwidth; the other way round loses data.

    ⚠ No ``false`` ever renders.  The flag reads true on every station
    that carries the tar, so there is no per-station "off" to express.
    """
    global _WARNED_PROXY_RETIRED
    if getattr(coord.station, "wsprnet_proxy", False) \
            and not _WARNED_PROXY_RETIRED:
        _WARNED_PROXY_RETIRED = True
        logger.warning(
            "uploader-manifest: [station] wsprnet_proxy is retired and "
            "ignored — every station's WSPR spots reach wsprnet.org "
            "through wsprdaemon.org")
    out = list(pipelines)
    for svc in PROXIED_SERVICES:
        carrier = next((p for p in out if p.get("name") == svc.carrier), None)
        if carrier is None or not isinstance(carrier.get("transport"), dict):
            if not any(p.get("name") == svc.direct for p in out):
                # Nothing to keep: a station that renders neither pipeline
                # (no wspr-recorder, no wspr-wsprnet) has nothing to refuse.
                continue
            logger.error(
                "uploader-manifest: the %s pipeline is not being rendered "
                "— keeping %s so this station still posts for itself; "
                "nothing would post otherwise",
                svc.carrier, svc.direct)
            continue
        transport = dict(carrier["transport"])
        transport[svc.flag] = True
        # ⛔ NO IDENTITY IS SENT, ON PURPOSE.  The server posts under the
        # spot's own rx_sign, which IS this station's reporter id — the
        # same call the direct pipeline used — so switching to the proxy
        # cannot change who the spots are credited to.
        #
        # ⚠ [station] wsprnet_call looks like the key to use here and is
        # NOT.  The direct wsprnet pipeline never read it either: that
        # transport takes [identity] call, which comes from the reporter
        # id.  Found set to "AC0G" on AC0G/B4 while the station posted as
        # "AC0G/B4" — honouring it here would have silently moved a live
        # station's wsprnet credit the moment it opted in.  A site that
        # genuinely needs a different wsprnet identity sets it once on the
        # server, in wsprnet_reporters.json, where it is visible to the
        # person who would have to debug it.
        stale = (getattr(coord.station, svc.call_attr, "") or "").strip()
        mine = (coord.station.reporter_id or coord.host.call or "").strip()
        if stale and mine and stale != mine:
            logger.warning(
                "uploader-manifest: [station] %s is %r but this station "
                "reports as %r; %s is read by NO upload path, direct or "
                "proxied — spots stay credited to %r",
                svc.call_attr, stale, mine, svc.call_attr, mine)
        out = [dict(p, transport=transport) if p is carrier else p
               for p in out]
        before = len(out)
        out = [p for p in out if p.get("name") != svc.direct]
        logger.info("uploader-manifest: %s proxied by the WD servers — "
                    "%s flagged, %s %s", svc.flag, svc.carrier,
                    svc.direct,
                    "dropped" if len(out) < before else "was not present")
    return out


# --------------------------------------------------------------------------
# merge_into: receivers reported under one call, merged on the server (§7c)
# --------------------------------------------------------------------------

# The pipeline whose transport carries the merge declaration, and the four
# keys hs-uploader's pipeline_factory._wsprnet_proxy_kw reads from it.
MERGE_CARRIER = "wspr-wsprdaemon"
MERGE_KEYS = ("wsprnet_reporter_call", "wsprnet_reporter_grid",
              "psk_reporter_call", "psk_reporter_grid")


class MergeError(ValueError):
    """A merge declaration the render refuses to carry."""


def merge_target(receivers: list, site_grid: str) -> Optional[tuple]:
    """``(call, grid)`` this host's uploading receivers merge into, or
    ``None`` when none says ``merge_into``.

    ⚠ One merge target per host for now: the manifest keys are one value
    per pipeline, and this host's tar is one pipeline.  So a host whose
    uploading receivers name different targets, or mix merged and
    unmerged receivers, raises MergeError naming them.  A receiver that
    does not upload sends no spots and is not counted.  The call is
    upper-cased; ``merge_grid`` defaults to ``site_grid``."""
    up = [r for r in receivers if r.uploads]
    merged = [r for r in up if r.merge_into.strip()]
    if not merged:
        return None
    unmerged = [r.reporter_id for r in up if not r.merge_into.strip()]
    if unmerged:
        raise MergeError(
            f"merge_into: {', '.join(r.reporter_id for r in merged)} merge "
            f"but {', '.join(unmerged)} upload as themselves on the same "
            f"host; one merge target per host — give every uploading "
            f"receiver the same merge_into, or none")
    targets: dict = {}
    for r in merged:
        t = (r.merge_into.strip().upper(),
             r.merge_grid.strip() or (site_grid or "").strip())
        targets.setdefault(t, []).append(r.reporter_id)
    if len(targets) > 1:
        raise MergeError(
            "merge_into: one merge target per host, found "
            + "; ".join(f"{c}/{g or 'no grid'} ({', '.join(ids)})"
                        for (c, g), ids in targets.items()))
    (call, grid), ids = next(iter(targets.items()))
    if not grid:
        raise MergeError(
            f"merge_into {call} ({', '.join(ids)}): no merge_grid and the "
            f"site has no grid; set merge_grid or [station] grid_square")
    return call, grid


def merge_problems(receivers: list, site_grid: str) -> list:
    """One message per merge declaration the render would refuse."""
    msgs = [f"{r.reporter_id}: merge_grid {r.merge_grid!r} without "
            f"merge_into does nothing; set merge_into or drop merge_grid"
            for r in receivers if r.merge_grid.strip()
            and not r.merge_into.strip()]
    try:
        merge_target(receivers, site_grid)
    except MergeError as e:
        msgs.append(str(e))
    return msgs


def apply_merge(pipelines: list, target: Optional[tuple]) -> list:
    """Write ``target``'s call and grid into the tar pipeline's transport.

    ⛔ NO TARGET WRITES NOTHING.  Absent is what hs-uploader reads as "this
    receiver reports as itself" (``_wsprnet_proxy_kw``: an absent key stays
    absent), so an unmerged station's manifest must not change by a byte.
    One identity serves wsprnet and pskreporter (Rob, 2026-10-30): the same
    call and grid go into both pairs of keys."""
    if target is None:
        return list(pipelines)
    carrier = next((p for p in pipelines if p.get("name") == MERGE_CARRIER),
                   None)
    if carrier is None or not isinstance(carrier.get("transport"), dict):
        # Nothing to carry the declaration; the receivers' spots do not
        # travel in a tar from here either, so nothing is lost.
        logger.error("uploader-manifest: merge_into %s is declared but the "
                     "%s pipeline is not being rendered — no merge "
                     "declaration leaves this host", target[0], MERGE_CARRIER)
        return list(pipelines)
    call, grid = target
    transport = dict(carrier["transport"],
                     wsprnet_reporter_call=call, wsprnet_reporter_grid=grid,
                     psk_reporter_call=call, psk_reporter_grid=grid)
    logger.info("uploader-manifest: receivers merge into %s/%s on the WD "
                "servers", call, grid)
    return [dict(p, transport=transport) if p is carrier else p
            for p in pipelines]


def _units_env(client: str, topology) -> list:
    """``[(unit, env)]`` for the enabled client's instances.  Raises
    OSError when they cannot be read."""
    from . import inprocess_senders as ips
    if client not in set(topology.enabled_components()):
        return []
    return [(u, ips._systemctl_show(u))
            for u in ips._instance_units(client, topology)]


def two_merges_problems(receivers: list, topology) -> list:
    """⛔ A station merges in one place, never both (Rob: "either/or, not
    both").  ``merge_into`` on any receiver beside a non-empty
    ``WD_MERGE_REPORTERS`` (wspr-recorder's station-side merge) on this
    host is an error.  An environment that cannot be read is a warning:
    nothing here can tell."""
    if not any(r.merge_into.strip() for r in receivers):
        return []
    try:
        rows = _units_env("wspr-recorder", topology)
    except OSError as exc:
        logger.warning("uploader-manifest: cannot read wspr-recorder "
                       "environment (%s) — cannot check WD_MERGE_REPORTERS "
                       "against merge_into", exc)
        return []
    from .instance import display_unit_name
    return [f"{display_unit_name(u)}: WD_MERGE_REPORTERS="
            f"{env['WD_MERGE_REPORTERS'].strip()} merges on the station, and "
            f"merge_into merges on the server; a station merges in one "
            f"place — empty WD_MERGE_REPORTERS or drop merge_into"
            for u, env in rows
            if (env.get("WD_MERGE_REPORTERS") or "").strip()]


def delivery_mismatches(receivers: list, topology) -> list:
    """One message per merged receiver's psk-recorder or meteor-scatter
    instance whose environment does not deliver via the server.

    ⚠ Sigmond does not own these files at render time (``smd admin upload``
    and the sink lever step write them), so this only reports.  A sink
    switch below ``upload`` lowers them on purpose (``server-raw``,
    ``off``); the message says so rather than call that wrong."""
    from . import inprocess_senders as ips
    from .instance import parse_user_reporter_id, unit_name
    want = {
        "psk-recorder": (
            lambda env: ips._psk_delivery_pipelines(env) == ("server-merge",),
            "PSK_DELIVERY_PIPELINES=server-merge"),
        "meteor-scatter": (
            lambda env: ips._ms_delivery_mode(env) == "deposit",
            "METEOR_SCATTER_DELIVERY_MODE=deposit"),
    }
    merged = {}
    for r in receivers:
        if r.merge_into.strip():
            try:
                merged[parse_user_reporter_id(r.reporter_id)] = r
            except ValueError:
                continue
    if not merged:
        return []
    msgs = []
    for client, (ok, setting) in want.items():
        try:
            rows = dict(_units_env(client, topology))
        except OSError as exc:
            logger.warning("uploader-manifest: cannot read %s environment "
                           "(%s) — cannot check its delivery", client, exc)
            continue
        for key, r in merged.items():
            unit = unit_name(client, key)
            if unit in rows and not ok(rows[unit]):
                msgs.append(
                    f"{client}@{r.reporter_id}: merges into "
                    f"{r.merge_into.strip().upper()} but its env does not "
                    f"say {setting} (unless a sink switch below upload "
                    f"lowered it on purpose)")
    return msgs


def merge_report(receivers: list, site_grid: str, topology=None,
                 manifest_path: Optional[Path] = None) -> dict:
    """What `smd admin merge show` prints; reads, never writes.

    ``rendered`` is what the next render puts on the tar pipeline
    (``{}`` for nothing), ``installed`` what the installed manifest's tar
    pipeline carries now, ``refused`` the render's refusal (``""`` when it
    renders), and ``warnings`` the env checks.  ``topology`` ``None``
    skips the checks that read the host's units."""
    rows = [{"reporter_id": r.reporter_id,
             "merge_into": r.merge_into.strip().upper(),
             "merge_grid": r.merge_grid.strip(),
             "grid": (r.merge_grid.strip() or site_grid or "")
                     if r.merge_into.strip() else "",
             "uploads": r.uploads} for r in receivers]
    rendered: dict = {}
    refused = "; ".join(merge_problems(receivers, site_grid))
    warnings: list = []
    if not refused:
        target = merge_target(receivers, site_grid)
        if target is not None:
            rendered = dict(zip(MERGE_KEYS, (target[0], target[1]) * 2))
            if topology is not None:
                refused = "; ".join(two_merges_problems(receivers, topology))
    if topology is not None:
        warnings = delivery_mismatches(receivers, topology)
    installed: dict = {}
    path = manifest_path or MANIFEST_PATH
    try:
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
        tar = next((p for p in doc.get("pipeline", [])
                    if isinstance(p, dict) and p.get("name") == MERGE_CARRIER),
                   {})
        t = tar.get("transport") if isinstance(tar, dict) else None
        if isinstance(t, dict):
            installed = {k: t[k] for k in MERGE_KEYS if k in t}
    except (OSError, ValueError, UnicodeError):
        pass
    return {"receivers": rows, "rendered": rendered, "installed": installed,
            "refused": refused, "warnings": warnings,
            "manifest": str(path)}


def _load_merge_receivers() -> list:
    from . import site_profile as _sp
    from .receivers import ReceiverError, load_receivers
    try:
        return load_receivers(_sp.SITE_PROFILE_PATH)
    except (ReceiverError, OSError, UnicodeError) as e:
        # ⚠ Refuse rather than render without the declaration: dropping
        # it would move a merged station's credit back to each receiver.
        raise MergeError(f"site-profile.toml receiver list unreadable "
                         f"({e}); cannot tell what merges") from None


# (pipeline, missing words) already warned about: the condition persists
# across render cycles, and one line says it all.
_WARNED_MISSING_FEATURES: set = set()
# Clients already warned about as running outside topology (one line each
# per process: the render and the suppressed listing both collect).
_WARNED_HIDDEN: set = set()


def _client_is_running(client: str, deploy=None) -> bool:
    """True when any systemd unit the client's deploy.toml declares is active."""
    deploy = deploy or find_deploy_toml(client)
    if not deploy:
        return False
    try:
        with open(deploy, "rb") as fh:
            data = tomllib.load(fh)
        from .component_state import _any_unit_active
        return bool(_any_unit_active(data)[0])
    except Exception:
        return False


def warn_hidden_pipelines(topology, is_running=None) -> list:
    """Warn once per catalogued client that declares upload pipelines and
    runs on this host but is not enabled in topology (sigmond honours
    topology, so those pipelines render nowhere).  A client that does not
    run says nothing.  Returns the names warned about."""
    try:
        catalog = load_catalog()
    except Exception:
        return []
    enabled = set(topology.enabled_components())
    warned: list = []
    for name, entry in catalog.items():
        alias = getattr(entry, "topology_alias", None)
        if name in enabled or (alias and alias in enabled):
            continue
        deploy = find_deploy_toml(name)
        if not deploy:
            continue
        decls = _pipeline_decls(deploy)
        if not decls:
            continue
        try:
            running = (is_running(name) if is_running
                       else _client_is_running(name, deploy))
        except Exception:
            running = False
        if running:
            warned.append(name)
            if name in _WARNED_HIDDEN:
                continue
            _WARNED_HIDDEN.add(name)
            logger.warning(
                "uploader-manifest: %s runs on this host but is not enabled "
                "in topology, so its %d upload pipeline(s) are not rendered; "
                "run: smd enable %s", name, len(decls), name)
    return warned


def collect_pipelines(topology: Optional[Topology] = None,
                      coord: Optional[Coordination] = None,
                      *, store_version: int,
                      receivers: Optional[list] = None,
                      features: Optional[frozenset] = None,
                      check_features: bool = True,
                      is_running: Optional[Callable[[str], bool]] = None) -> list:
    """Every enabled client's outbound pipeline(s), placeholders substituted.

    Returns a list of pipeline dicts ready for :func:`render_manifest`.  A
    pipeline whose required identity is unresolved is skipped with a warning.
    Each dict carries ``client``: the client whose deploy.toml declared it.

    ``store_version`` is the store schema the installed hs-uploader reports
    (:func:`hs_uploader_store_version`).  From :data:`SPLIT_STORE_VERSION`
    on, a ``psk-pskreporter`` block becomes its declaring producer's own
    pipeline (spec §5.1).  Below it, the shared pipeline renders as before,
    with one warning that hs-uploader lags sigmond.

    ``receivers`` is the site profile's [[receiver]] list (``None`` loads
    it).  Their ``merge_into`` goes onto the tar pipeline
    (:func:`apply_merge`); a declaration the render refuses raises
    :class:`MergeError`, so the caller keeps the manifest it has.

    ``features`` is what the installed hs-uploader offers
    (:func:`hs_uploader_features`).  A declaration's ``requires_features``
    must be a subset of it (``None`` counts as empty); otherwise the
    pipeline is skipped with one warning per (pipeline, missing words),
    since an older daemon would carry it wrongly.  The key never reaches
    the rendered dict.  ``check_features=False`` skips that test and its
    warning, for a listing of declared pipelines that renders nothing.

    ``is_running`` (client name -> bool; default: a systemd query) lets a
    client that runs yet is not enabled in topology draw one warning, since
    its pipelines render nowhere (:func:`warn_hidden_pipelines`).  A listing
    (``check_features=False``) neither queries systemd nor warns."""
    topology = topology or load_topology()
    coord = coord or load_coordination()
    if receivers is None:
        receivers = _load_merge_receivers()
    target = merge_target(receivers, coord.host.grid)
    if target is not None:
        clash = two_merges_problems(receivers, topology)
        if clash:
            raise MergeError("; ".join(clash))
    call = reporter_call(coord)
    split = store_version >= SPLIT_STORE_VERSION
    warned_lag = False

    pipelines: list = []
    by_name: dict = {}
    for client in topology.enabled_components():
        deploy = find_deploy_toml(client)
        if not deploy:
            continue
        decls = _pipeline_decls(deploy)
        if not decls:
            continue
        tokens = resolve_tokens(client, coord, call)
        for decl in decls:
            used: set = set()
            missing: set = set()
            rendered = _subst(decl, tokens, used, missing)
            name = rendered.get("name") or f"{client}-pipeline"
            required = rendered.pop("requires_features", None)
            if required is None:
                required = []
            elif isinstance(required, str):
                required = [required]
            elif not isinstance(required, (list, tuple)):
                raise MergeError(
                    f"pipeline {name} ({client}): requires_features must be "
                    f"a list of feature words, got {type(required).__name__}")
            lacking = (sorted(set(required) - (features or frozenset()))
                       if check_features else [])
            if lacking:
                key = (name, tuple(lacking))
                if key not in _WARNED_MISSING_FEATURES:
                    _WARNED_MISSING_FEATURES.add(key)
                    logger.warning(
                        "uploader-manifest: skipping pipeline %s (%s) — "
                        "hs-uploader lacks feature(s): %s; update hs-uploader",
                        name, client, ", ".join(lacking))
                continue
            if missing:
                hint = ""
                if (psws.is_psws_recorder(client)
                        and {"station_id", "instrument_id"} & missing):
                    cfg = psws.RECORDERS[client]["config"]
                    if not Path(cfg).exists():
                        # KJ6MKI, 2026-11-12: `smd config psws` was set, but
                        # it renders into existing configs only.
                        hint = (f" ({cfg} does not exist yet: run `smd config "
                                f"init {client}`, then render again)")
                logger.warning(
                    "uploader-manifest: skipping pipeline %s (%s) — "
                    "unresolved identity: %s%s",
                    name, client, ", ".join(sorted(missing)), hint)
                continue
            if name == SHARED_PSK_PIPELINE and client in PSK_PRODUCERS:
                if split:
                    rendered = _split_for_producer(rendered, client)
                    name = rendered["name"]
                elif not warned_lag:
                    logger.warning(
                        "uploader-manifest: hs-uploader lags sigmond (store "
                        "schema %d, the producer split needs %d) — rendering "
                        "the shared %s pipeline; update hs-uploader",
                        store_version, SPLIT_STORE_VERSION, SHARED_PSK_PIPELINE)
                    warned_lag = True
            rendered = _pin_psws_key(rendered, client)
            rendered = dict(rendered, client=client)
            # Dedup by name: below the split, two clients declare the SAME
            # shared pipeline (psk-recorder + meteor-scatter both declare
            # psk-pskreporter because MSK144 rides the psk.spots stream).
            # Emit it once; warn if the resolved bodies actually differ
            # (keep the first).  ``client`` names the first declarer.
            if name in by_name:
                if ({k: v for k, v in rendered.items() if k != "client"}
                        != {k: v for k, v in by_name[name].items()
                            if k != "client"}):
                    logger.warning(
                        "uploader-manifest: pipeline %s declared twice with "
                        "differing bodies (%s); keeping the first", name, client)
                continue
            by_name[name] = rendered
            pipelines.append(rendered)
    if check_features:
        warn_hidden_pipelines(topology, is_running)
    return apply_cycle_gate(apply_receivers(
        apply_sender_key(apply_merge(apply_proxying(pipelines, coord), target),
                         features),
        declared_receivers(receivers, call)), wspr_receivers(receivers))


def _pin_psws_key(rendered: dict, client: str) -> dict:
    """A PSWS pipeline names the PSWS key on its own transport when the
    manifest's ``[identity]`` keeps a different one (a site override,
    :func:`installed_key_override`); otherwise it inherits, as before.
    A declaration that names its own ``ssh_key_file`` keeps it.

    ⛔ KJ6MKI, 2026-11-12: [identity] kept ``id_rsa_wsprdaemon`` for the WD
    gateways, and grape-psws, naming no key, inherited it; PSWS knows only
    the station's ``id_ed25519_host``, so every GRAPE upload would fail."""
    if not psws.is_psws_recorder(client):
        return rendered
    t = rendered.get("transport")
    if not isinstance(t, dict) or t.get("ssh_key_file"):
        return rendered
    if not str(t.get("type", "")).startswith("psws"):
        return rendered
    if installed_key_override() is None:
        return rendered
    return dict(rendered, transport=dict(t, ssh_key_file=psws.host_key()))


def apply_sender_key(pipelines: list, features: Optional[frozenset]) -> list:
    """Name the wsprdaemon transport's ``receiver`` key ``sender``.

    The key names the machine that ships the tars (tar names, and the
    fallback for a row with no source tags), not an HF receiver: each row is
    filed under the reporter id and radiod of the source it came from.  KFS-
    MAIN (2026-11-12) ships for four sources under one name.  Clients'
    deploy.toml templates still say ``receiver``; the rendered manifest says
    ``sender`` only when the installed hs-uploader offers ``sender-key``,
    since an older one would ignore the key and lose the name.  Pure: the
    caller's dicts are not changed."""
    if not features or SENDER_FEATURE not in features:
        return pipelines
    out = []
    for p in pipelines:
        t = p.get("transport")
        if isinstance(t, dict) and "receiver" in t and "sender" not in t:
            t = {("sender" if k == "receiver" else k): v for k, v in t.items()}
            p = dict(p, transport=t)
        out.append(p)
    return out


#: hs-uploader's wsprdaemon_tar key for the receivers a transporter carries
#: (hs-uploader a8faec7; written to the tar's routing.json default.receivers).
RECEIVERS_KEY = "receivers"


def declared_receivers(receivers: list, sender: Optional[str]) -> list:
    """The reporter ids (display form, sorted) a station declares it
    carries rows for, or ``[]``.

    A transporter (AC0G-B2, KFS-MAIN) or a station with several receivers
    ships rows filed under reporter ids other than its own sender name, and
    wsprdaemon-server's sigmondb ingest accepts those only when the tar
    declares them (tasks/transporter-reporters/2026-11-18-design.md).  So
    the list is every [[receiver]]'s reporter id once any of them differs
    from ``sender``; otherwise none, so a single-receiver station's tars
    stay byte-identical."""
    ids: dict = {}
    for r in receivers or ():
        rid = getattr(r, "reporter_id", "") or ""
        if not rid.strip():
            continue
        try:
            k = parse_user_reporter_id(rid)
        except ValueError:
            continue
        ids.setdefault(k, display_reporter_id(k))
    if not ids:
        return []
    try:
        own = parse_user_reporter_id(sender) if sender else None
    except ValueError:
        own = None
    if set(ids) == {own}:
        return []
    return sorted(ids.values())


def apply_receivers(pipelines: list, ids: list) -> list:
    """Put ``receivers = ids`` on every wsprdaemon_tar transport: the WSPR
    tar and the codar/hfdl sigmondb tars alike, since the server checks the
    declaration per tar.  No ids writes nothing.  Pure."""
    if not ids:
        return list(pipelines)
    out = []
    for p in pipelines:
        t = p.get("transport")
        if isinstance(t, dict) and t.get("type") == "wsprdaemon_tar":
            p = dict(p, transport=dict(t, **{RECEIVERS_KEY: list(ids)}))
        out.append(p)
    return out


#: hs-uploader's wspr_cycle key for the receivers whose noise rows must all
#: land before a cycle ships (``pipeline_factory``; matched on ``rx_call``).
EXPECTED_REPORTERS_KEY = "expected_reporters"


def wspr_receivers(receivers: list) -> list:
    """The reporter ids (display form, sorted) of the uploading receivers
    that run wspr-recorder into this station's sink, when there are two or
    more; otherwise ``[]``.

    ⛔ AC0G-B2, 2026-11-18: B1A and B1B commit each cycle about a second
    apart.  Without the list the wspr_cycle source shipped a cycle on the
    first receiver's commit and its cursor passed the second's rows, so
    wsprdaemon.org got 275 of B1A's ~1,400 spots in 3 h.  A receiver that
    runs no wspr-recorder never writes a noise row, so naming it would hold
    every cycle to the backstop; one receiver alone has nothing to race."""
    from .bringup import _REPORTER_KEYED
    from .receivers import effective_clients
    ids: dict = {}
    for r in receivers or ():
        if not r.uploads:
            continue
        if "wspr-recorder" not in effective_clients(r, _REPORTER_KEYED):
            continue
        try:
            k = parse_user_reporter_id(r.reporter_id)
        except ValueError:
            continue
        ids.setdefault(k, display_reporter_id(k))
    return sorted(ids.values()) if len(ids) >= 2 else []


def apply_cycle_gate(pipelines: list, ids: list) -> list:
    """Put ``expected_reporters = ids`` on every wspr_cycle source, so the
    cycle waits for each receiver (or the backstop).  A source that names
    its own list keeps it.  No ids writes nothing.  Pure."""
    if not ids:
        return list(pipelines)
    out = []
    for p in pipelines:
        s = p.get("source")
        if (isinstance(s, dict) and s.get("type") == "wspr_cycle"
                and not s.get(EXPECTED_REPORTERS_KEY)):
            p = dict(p, source=dict(s, **{EXPECTED_REPORTERS_KEY: list(ids)}))
        out.append(p)
    return out


def heartbeat_pipeline(coord: Coordination) -> Optional[dict]:
    """The station-level heartbeat pipeline (sigmond#task-8..10,
    PRODUCER-THREAT-MODEL.md), rendered from ``[heartbeat]`` in
    coordination.toml rather than a client's ``deploy.toml`` — the
    heartbeat is a station product, no client declares it.

    Returns ``None`` (skipped with the same warning discipline
    :func:`collect_pipelines` uses for unresolved identity) when
    ``[heartbeat]`` is absent, ``enabled`` is false, or ``station``/``host``
    is missing/empty.  Otherwise a pipeline dict shaped for
    :func:`render_manifest` / ``hs_uploader.pipeline_factory`` — the
    ``heartbeat_sftp`` transport keys (``host``/``port``/``sftp_user``/
    ``remote_path``) are a cross-repo contract with hs-uploader; do not
    rename."""
    hb = coord.heartbeat
    if not hb.enabled:
        return None
    # [fleet] participate = false stops the heartbeat too: a station that
    # opts out of the fleet forgoes fleet support (design 2026-12-06 item 4),
    # and the heartbeat is that support's channel.
    if not _participates(coord):
        return None
    missing = [k for k, v in (("station", hb.station), ("host", hb.host))
              if not v]
    if missing:
        logger.warning(
            "uploader-manifest: skipping pipeline %s (%s) — "
            "unresolved identity: %s",
            "heartbeat", "coordination.heartbeat", ", ".join(missing))
        return None
    return {
        "name": "heartbeat",
        # No client declares the heartbeat; sigmond renders it.
        "client": "sigmond",
        "source": {
            "type": "filetree",
            "root": "/var/lib/sigmond/heartbeat",
            "patterns": ["*.json"],
            "table": "station.heartbeat",
            "retention": "delete_on_ack",
        },
        "transport": {
            "type": "heartbeat_sftp",
            "host": hb.host,
            "port": hb.port,
            "sftp_user": hb.sftp_user,
            "remote_path": hb.remote_path,
        },
        # Matches the RetryPolicy() default hs_uploader.pipeline_factory
        # falls back to when a pipeline omits [retry] — and the explicit
        # values psk-recorder/meteor-scatter declare for their own
        # pipelines (wspr's 900.0 cap is a documented drain-mode special
        # case, not the norm).
        "retry": {"base": 2.0, "cap_sec": 300.0},
    }


_SIGMOND_FILE_HEADER = [
    "# HamSCI station heartbeat and report -- GENERATED by sigmond.",
    "# hs-uploader reads each file in pipelines.d/ beside pipelines.toml.  This",
    "# one carries the station heartbeat and the station's own report, which",
    "# no sink switch governs (governed = false).  Its transports take the SSH",
    "# key from pipelines.toml's [identity].  Regenerate with:",
    "#   smd admin uploader manifest --write",
    "# DO NOT hand-edit -- changes are overwritten on the next apply.",
]


DRIFT_PIPELINE = "sigmond-sigmondb-drift"
DRIFT_FEATURE = "sigmondb-tar"
# hs-uploader that maps sigmondb.station_drift to its chirp/ leaf; an older
# one logs "no chirp/ mapping" and drops every drift row (final review C2).
DRIFT_TABLE_FEATURE = "sigmondb-station-drift"
DRIFT_FEATURES = frozenset({DRIFT_FEATURE, DRIFT_TABLE_FEATURE})

STATUS_PIPELINE = "sigmond-sigmondb-status"
# hs-uploader that maps sigmondb.station_status to its chirp-status leaf.
STATUS_TABLE_FEATURE = "sigmondb-station-status"
STATUS_FEATURES = frozenset({DRIFT_FEATURE, STATUS_TABLE_FEATURE})


def _participates(coord: Coordination) -> bool:
    """``[fleet] participate`` (default true): false keeps the station's
    own products (its report, its heartbeat) on the station."""
    return bool(getattr(getattr(coord, "fleet", None), "participate", True))


def drift_pipeline(coord: Coordination,
                   features: Optional[frozenset]) -> Optional[dict]:
    """The station report's pipeline: sigmondb.station_drift, producer
    sigmond, to wsprdaemon-server in the same tar the codar and hfdl
    sigmondb pipelines use.  ``None`` unless hs-uploader offers both
    ``sigmondb-tar`` (an older daemon would carry the tar wrongly) and
    ``sigmondb-station-drift`` (an older daemon drops the table's rows),
    or when ``[fleet] participate`` is false.

    The report belongs to the station, not to a receiver: the tar files
    under the station designator (AC0G-B1), never a reporter id, so a radio
    host with no receiver of its own reports too.  It accepts schema 1 and
    2 rows (2026-12-08: schema 2 is the station's own report)."""
    if not DRIFT_FEATURES <= (features or frozenset()):
        return None
    if not _participates(coord):
        return None
    from .coordination import station_designator
    call = station_designator(coord)
    if not call:
        return None
    return {
        "name": DRIFT_PIPELINE,
        "client": "sigmond",
        "batch_limit": 5000,
        "source": {
            "type": "sqlite",
            "database": "sigmondb",
            "table": "station_drift",
            "accepted_schema_versions": [1, 2],
            "producer": "sigmond",
        },
        "transport": {
            "type": "wsprdaemon_tar",
            "name": f"wsprdaemon-tar-sftp:{DRIFT_PIPELINE}",
            "servers": ["gw1.wsprdaemon.org", "gw2.wsprdaemon.org"],
            "version": "4.0",
            "receiver": call.replace("/", "_"),
            "compression": "bz2",
            "tar_root": "wsprdaemon",
            "primary_table_name": "sigmondb.station_drift",
            "tar_tag": "chirp-drift",
            "ftp_fallback": {
                "servers": ["gw2.wsprdaemon.org"],
                "ftp_user": "noisegraphs",
                "remote_path": "upload",
            },
        },
        "retry": {"base": 2.0, "cap_sec": 900.0},
    }


def status_pipeline(coord: Coordination,
                    features: Optional[frozenset]) -> Optional[dict]:
    """The station's five-minute status row: sigmondb.station_status,
    producer sigmond, in the same tar as the drift row.  Same shape as
    :func:`drift_pipeline`; ``None`` unless hs-uploader offers
    ``sigmondb-tar`` and ``sigmondb-station-status``, or when
    ``[fleet] participate`` is false.  No sink switch governs it (the
    status says how the station runs, not what its clients hold)."""
    if not STATUS_FEATURES <= (features or frozenset()):
        return None
    if not _participates(coord):
        return None
    from .coordination import station_designator
    call = station_designator(coord)
    if not call:
        return None
    return {
        "name": STATUS_PIPELINE,
        "client": "sigmond",
        "governed": False,
        "batch_limit": 5000,
        "source": {
            "type": "sqlite",
            "database": "sigmondb",
            "table": "station_status",
            "accepted_schema_versions": [1],
            "producer": "sigmond",
        },
        "transport": {
            "type": "wsprdaemon_tar",
            "name": f"wsprdaemon-tar-sftp:{STATUS_PIPELINE}",
            "servers": ["gw1.wsprdaemon.org", "gw2.wsprdaemon.org"],
            "version": "4.0",
            "receiver": call.replace("/", "_"),
            "compression": "bz2",
            "tar_root": "wsprdaemon",
            "primary_table_name": "sigmondb.station_status",
            "tar_tag": "chirp-status",
            "ftp_fallback": {
                "servers": ["gw2.wsprdaemon.org"],
                "ftp_user": "noisegraphs",
                "remote_path": "upload",
            },
        },
        "retry": {"base": 2.0, "cap_sec": 900.0},
    }


def sigmond_pipeline_file(coord: Coordination,
                          features: Optional[frozenset] = None
                          ) -> Optional[str]:
    """The text of ``pipelines.d/sigmond.toml`` for the gate form (spec §3.6):
    the :func:`heartbeat_pipeline` entry with ``governed = false`` and no
    ``start_at``, then (with ``DRIFT_FEATURES`` in ``features``) the
    :func:`drift_pipeline` entry, each as a ``[[pipeline]]`` table of the
    file, and nothing else, so part 1's file rules accept it.  ``None``
    when the station renders neither; the file then has no reason to
    exist."""
    entries = []
    hb = heartbeat_pipeline(coord)
    if hb is not None:
        entry = {"name": hb["name"], "client": hb["client"], "governed": False}
        entry.update((k, v) for k, v in hb.items() if k not in entry)
        entry["source"] = {k: v for k, v in entry["source"].items()
                           if k != "start_at"}
        entries.append(entry)
    dr = drift_pipeline(coord, features)
    if dr is not None:
        entry = {"name": dr["name"], "client": dr["client"], "governed": False}
        entry.update((k, v) for k, v in dr.items() if k not in entry)
        entries.append(entry)
    st = status_pipeline(coord, features)
    if st is not None:
        entry = {"name": st["name"], "client": st["client"], "governed": False}
        entry.update((k, v) for k, v in st.items() if k not in entry)
        entries.append(entry)
    if not entries:
        return None
    lines = list(_SIGMOND_FILE_HEADER)
    for entry in entries:
        lines.append("")
        _emit("pipeline", entry, lines, array=True)
    return "\n".join(lines) + "\n"


def build_identity(coord: Coordination, call: Optional[str]) -> dict:
    ident: dict = {}
    if call:
        ident["call"] = call
    if coord.host.grid:
        ident["grid"] = coord.host.grid
    sid = _psws_station_for_host(coord)
    if sid:
        ident["station_id"] = sid
    ident["ssh_key_file"] = host_key_file()
    return ident


# --------------------------------------------------------------------------
# TOML serialization (stdlib has no writer; the manifest shape is bounded)
# --------------------------------------------------------------------------


def _toml_value(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    raise TypeError(f"cannot serialize {type(v).__name__} to TOML: {v!r}")


def _emit(header: Optional[str], d: dict, lines: list, *, array: bool = False) -> None:
    if header is not None:
        lines.append(f"[[{header}]]" if array else f"[{header}]")
    scalars = [(k, v) for k, v in d.items() if not isinstance(v, dict)]
    tables = [(k, v) for k, v in d.items() if isinstance(v, dict)]
    for k, v in scalars:
        lines.append(f"{k} = {_toml_value(v)}")
    for k, v in tables:
        lines.append("")
        sub = f"{header}.{k}" if header else k
        _emit(sub, v, lines)


def render_manifest(pipelines: list, identity: dict,
                    *, pump_interval_sec: int = PUMP_INTERVAL_SEC,
                    banner: Optional[list] = None) -> str:
    """Render the full ``pipelines.toml`` text from resolved pieces.
    ``banner`` (comment lines) is appended to the header — see
    :func:`policy_banner`."""
    lines: list = [
        "# HamSCI single-host uploader manifest — GENERATED by sigmond.",
        "# Source: each enabled client's deploy.toml [[hs_uploader.pipeline]]",
        "# blocks, with per-site identity substituted. Regenerate with:",
        "#   smd admin uploader manifest --write",
        "# Drained by `hs-uploader serve` (hs-uploader.service, user hsupload).",
        "# DO NOT hand-edit — changes are overwritten on the next apply.",
    ]
    lines.extend(banner or [])
    lines.append("")
    _emit("identity", identity, lines)
    lines.append("")
    _emit("daemon", {"pump_interval_sec": pump_interval_sec}, lines)
    for p in pipelines:
        lines.append("")
        _emit("pipeline", p, lines, array=True)
    return "\n".join(lines) + "\n"


def _run_daemon_python(argv: list, *, python: Path, stdin: Optional[str],
                       timeout: float):
    """Run the daemon's interpreter with `argv`, safe for root (rulings C23,
    C14-2).

    ``-I`` (isolated mode) keeps the working directory, PYTHONPATH and
    every other PYTHON* variable, and the user site directory, off the
    child's ``sys.path``; the daemon's venv still finds hs-uploader through
    its own editable install.  ``cwd="/"`` starts the child where no
    account can plant a package.  So neither a ``hs_uploader/`` in the
    caller's directory nor one named by the caller's PYTHONPATH runs as
    root.  `stdin` goes to the child as text; without it the child
    reads an empty stdin, never the caller's.  Raises OSError or
    subprocess.SubprocessError (a timeout included); callers decide what
    that means."""
    import subprocess
    kw = (dict(input=stdin) if stdin is not None
          else dict(stdin=subprocess.DEVNULL))
    return subprocess.run([str(python), "-I", *argv], capture_output=True,
                          text=True, timeout=timeout, cwd="/", **kw)


def run_hs_uploader(args: list, *, stdin: Optional[str] = None,
                    timeout: float = 20,
                    python: Path = HS_UPLOADER_PYTHON):
    """Run ``hs-uploader <args>`` through the daemon's own interpreter.

    The one runner for every hs-uploader call sigmond makes (the probes,
    ``sink status``, ``sink set``, ``sink mark-carried``; spec §9.1): the
    interpreter the service runs, as ``python -I -m hs_uploader.cli`` from
    ``cwd="/"``, with a timeout and optional text on stdin (Ruling 11:
    data passes on stdin, never through a file root writes).  Returns the
    CompletedProcess, output captured as text.  Raises OSError or
    subprocess.SubprocessError, a timeout included."""
    return _run_daemon_python(["-m", "hs_uploader.cli", *args],
                              python=python, stdin=stdin, timeout=timeout)


def hs_uploader_store_version(python: Path = HS_UPLOADER_PYTHON) -> Optional[int]:
    """The store schema version the hs-uploader that the service runs
    supports, from ``hs-uploader capabilities`` (spec §5.1).

    Asks the service's own interpreter, through :func:`run_hs_uploader`.
    Returns the integer it prints; ``0`` when the subcommand does not
    exist (an older hs-uploader, whose argparse refuses it with exit 2);
    ``None`` when the probe failed, timed out or printed something else."""
    import subprocess
    try:
        r = run_hs_uploader(["capabilities"], python=python)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode == 2 and "invalid choice" in (r.stderr or ""):
        return 0
    if r.returncode != 0:
        return None
    try:
        return int((r.stdout or "").strip())
    except ValueError:
        return None


def hs_uploader_features(python: Path = HS_UPLOADER_PYTHON
                         ) -> Optional[frozenset]:
    """The feature words the hs-uploader that the service runs offers, from
    ``hs-uploader capabilities --features`` (spec §7.2).

    Asks the service's own interpreter, through :func:`run_hs_uploader`.
    Returns the set of non-empty lines, unknown words kept.  A v3.73-v3.76
    hs-uploader refuses the flag (or the subcommand) with exit 2, which
    reads as the empty set.  Any other failure, or a timeout, returns
    ``None``.  The manifest step asks once, first (spec §7.4)."""
    import subprocess
    try:
        r = run_hs_uploader(["capabilities", "--features"], python=python)
    except (OSError, subprocess.SubprocessError):
        return None
    err = r.stderr or ""
    if r.returncode == 2 and ("unrecognized arguments" in err
                              or "invalid choice" in err):
        return frozenset()
    if r.returncode != 0:
        return None
    return frozenset(w.strip() for w in (r.stdout or "").splitlines()
                     if w.strip())


def hs_uploader_supports_discard(python: Path = HS_UPLOADER_PYTHON) -> bool:
    """Whether the hs-uploader that the service runs understands a
    pipeline's ``discard = true``.

    It must, or discard turns dangerous: an older hs-uploader ignores the
    unknown key and SHIPS the pipeline.  So sigmond asks the service's own
    interpreter, not this checkout, and treats any doubt as "no".  The
    import runs with ``-I`` from ``/``, as every hs-uploader call does, so
    a planted ``hs_uploader/`` in the caller's directory cannot answer."""
    import subprocess
    try:
        r = _run_daemon_python(["-c", "import hs_uploader.transports.discard"],
                               python=python, stdin=None, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def effective_mode(coord: Coordination, *, supports_discard=None) -> str:
    """The mode the manifest actually renders: the policy's, except that
    ``discard`` falls back to ``hold`` when hs-uploader cannot honour it.
    Hold ships nothing too, so the fallback can only keep data, never send
    it.  Serves only part 1's form: the gate form renders every client
    pipeline whatever ``[uploads]`` says (spec §7.4)."""
    mode = coord.uploads.mode
    if mode != "discard":
        return mode
    ok = (hs_uploader_supports_discard() if supports_discard is None
          else supports_discard)
    return "discard" if ok else "hold"


def policy_banner(coord: Coordination, mode: Optional[str] = None) -> list:
    """Header lines announcing the uploads policy (sigmond#53), or ``[]``
    when outbound uploads are enabled.  Rendered into the manifest so the
    file itself explains why it is heartbeat-only or discarding — the next
    person to open it must not mistake policy for a rendering bug.  Serves
    only part 1's form; the gate form carries no banner (spec §7.4)."""
    up = coord.uploads
    mode = mode or up.mode
    if mode == "upload":
        return []
    why = f" ({up.reason})" if up.reason else ""
    if mode == "discard":
        return [
            "#",
            "# *** SITE SINK OFF: DATA PIPELINES ACK WITHOUT SENDING ***",
            f"# coordination.toml [uploads] mode = \"discard\" sets the site sink switch to off{why}",
            "# Nothing leaves this host except the heartbeat, and no backlog builds.",
            "# `smd sink upload` sends the GRAPE and magnetometer packages for today and",
            "# yesterday (UTC), even if built while off.  Older packages stay on the",
            "# station, and nothing else recorded while off ships.",
            "#   smd sink upload    (then the manifest regenerates)",
        ]
    lines = [
        "#",
        "# *** SITE SINK HOLD (LEGACY): DATA PIPELINES NOT RENDERED ***",
        f"# coordination.toml [uploads] enabled = false{why}",
        "# Only the station heartbeat leaves this host.  Clients keep FT8 spots",
        "# for one hour and WSPR spots for 24 hours.",
        "#   smd sink upload    (then the manifest regenerates; what is still stored ships)",
    ]
    if up.mode == "discard":
        lines[2:2] = ["# The site sink switch reads off ([uploads] mode = \"discard\"), but",
                      "# the hs-uploader this host runs cannot discard, so sigmond renders",
                      "# the legacy hold instead."]
    return lines


def suppressed_pipelines(topology: Optional[Topology] = None,
                         coord: Optional[Coordination] = None,
                         *, store_version: Optional[int] = None) -> list:
    """Names of the client pipelines the uploads policy is holding back or
    discarding — ``[]`` when uploads are enabled.  Lets the command layer
    print, by name, what the policy actually affects.

    ``store_version`` picks the split or shared names (see
    :func:`collect_pipelines`); ``None`` probes the installed hs-uploader.
    The list only informs, so a failed probe names the shared pipeline
    rather than raising."""
    topology = topology or load_topology()
    coord = coord or load_coordination()
    if coord.uploads.mode == "upload":
        return []
    if store_version is None:
        store_version = hs_uploader_store_version()
        if store_version is None:
            store_version = 0
    # A listing renders nothing: it names every declared pipeline and
    # neither filters by feature nor logs the feature warning.
    return [p["name"] for p in collect_pipelines(
        topology, coord, store_version=store_version, check_features=False)]


def drop_inprocess_pipelines(pipelines: list, senders: set,
                             *, store_version: int) -> list:
    """Leave out, per D13 (spec §5.3), each pskreporter daemon pipeline whose
    producer sends in-process.  Only a split manifest has a pipeline of the
    producer's own to remove.  In the shared form one pipeline serves both
    producers, so it stays (a double post beats a silent loss) and one
    warning says so."""
    drop = set()
    for producer, dest in sorted(senders):
        if dest != "pskreporter" or producer not in PSK_PRODUCERS:
            continue
        if store_version >= SPLIT_STORE_VERSION:
            drop.add(PSK_PRODUCERS[producer][0])
            logger.info("uploader-manifest: %s runs its own pskreporter "
                        "sender — leaving out pipeline %s",
                        producer, PSK_PRODUCERS[producer][0])
        else:
            logger.warning(
                "uploader-manifest: %s runs its own in-process pskreporter "
                "sender, but the shared %s pipeline serves both producers "
                "(store schema %d) — keeping it; spots may post twice until "
                "hs-uploader updates", producer, SHARED_PSK_PIPELINE,
                store_version)
    return [p for p in pipelines if p.get("name") not in drop]


def server_delivered_producers(topology, *, units_env=None) -> set:
    """Each enabled producer whose every instance hands its pskreporter
    spots to the WD servers: psk-recorder reading ``server-merge`` alone,
    meteor-scatter reading ``deposit``.  Their rows carry
    ``forward_to_pskreporter = 1`` and wd30 posts them; a direct daemon
    pipeline for such a producer is a route nobody chose.

    ⛔ KJ6MKI, 2026-11-12: `smd config upload ... --via server-merge` and
    `--via deposit` said "WD servers only", yet `smd sink upload` rendered
    both direct pipelines, and one pump posted 500 spots straight to
    pskreporter.info.  Any doubt keeps the pipeline, as D13 does: an
    environment that cannot be read, no instances, or one instance on
    another route (``server-raw``, which a sink lever writes below upload,
    or ``direct``)."""
    from . import inprocess_senders as ips
    read = units_env or _units_env
    rules = {
        "psk-recorder":
            lambda env: ips._psk_delivery_pipelines(env) == ("server-merge",),
        "meteor-scatter":
            lambda env: ips._ms_delivery_mode(env) == "deposit",
    }
    out = set()
    for client, via_server in rules.items():
        try:
            rows = read(client, topology)
        except OSError as exc:
            logger.warning("uploader-manifest: cannot read %s environment "
                           "(%s) — keeping its direct pskreporter pipeline",
                           client, exc)
            continue
        if rows and all(via_server(env) for _unit, env in rows):
            out.add(client)
    return out


def drop_server_delivered_pipelines(pipelines: list, producers: set,
                                    *, store_version: int) -> list:
    """Leave out each producer's own pskreporter pipeline when it delivers
    via the WD servers (:func:`server_delivered_producers`).  Below the
    split one shared pipeline serves both producers; it goes only when
    both do."""
    if not producers:
        return pipelines
    if not any(p.get("name") == MERGE_CARRIER for p in pipelines):
        for producer in sorted(producers):
            logger.error(
                "uploader-manifest: %s delivers via the WD servers but no "
                "wspr-wsprdaemon pipeline carries its rows — keeping its "
                "direct pipeline; enable wspr-recorder", producer)
        return pipelines
    drop = set()
    if store_version >= SPLIT_STORE_VERSION:
        for producer in sorted(producers):
            if producer in PSK_PRODUCERS:
                drop.add(PSK_PRODUCERS[producer][0])
    elif set(PSK_PRODUCERS) <= producers:
        drop.add(SHARED_PSK_PIPELINE)
    for name in sorted(drop & {p.get("name") for p in pipelines}):
        logger.info("uploader-manifest: leaving out direct pipeline %s — "
                    "its spots go via the WD servers", name)
    return [p for p in pipelines if p.get("name") not in drop]


def _server_delivered(topology, pipelines: list) -> set:
    """:func:`server_delivered_producers`, asked only when a pskreporter
    pipeline is in play."""
    names = {SHARED_PSK_PIPELINE} | {v[0] for v in PSK_PRODUCERS.values()}
    if not any(p.get("name") in names for p in pipelines):
        return set()
    return server_delivered_producers(topology)


def _inprocess_pairs(topology, pipelines: list) -> set:
    """The D13 pairs, asked only when a pskreporter pipeline is in play."""
    names = {SHARED_PSK_PIPELINE} | {v[0] for v in PSK_PRODUCERS.values()}
    if not any(p.get("name") in names for p in pipelines):
        return set()
    from .inprocess_senders import inprocess_senders
    return inprocess_senders(topology)


def _radiod_only(role: Optional[str]) -> bool:
    """True on a radiod-only host (``role`` None reads the role file)."""
    from . import station_role
    if role is None:
        role = station_role.role()
    return role == station_role.RADIOD_ONLY


def manifest_call(coord: Coordination, *, role: Optional[str] = None
                  ) -> Optional[str]:
    """hs-uploader's ``[identity] call``: the reporter call on a station
    that decodes; the station designator on a radiod-only host, which
    speaks for no receiver and uploads only its own report."""
    if _radiod_only(role):
        from .coordination import station_designator
        return station_designator(coord)
    return reporter_call(coord)


def generate(topology: Optional[Topology] = None,
             coord: Optional[Coordination] = None,
             *, supports_discard=None,
             store_version: Optional[int] = None,
             features: Optional[frozenset] = None,
             role: Optional[str] = None) -> str:
    """Full pipeline: collect declarations + identity, render the manifest.

    ``store_version`` is the installed hs-uploader's store schema
    (:func:`collect_pipelines`).  ``None`` probes it once, and only when
    the mode renders client pipelines; a probe that fails or times out
    raises :class:`ProbeFailed`, so the caller keeps the manifest it has
    rather than render a form the daemon may not read.

    ``upload`` renders every client pipeline.  ``hold`` (``enabled =
    false``, sigmond#53) renders the heartbeat alone, with a loud banner.
    ``discard`` renders every client pipeline with ``discard = true``:
    hs-uploader acks each batch against the real destination's cursor and
    ships nothing.  The heartbeat never obeys the policy."""
    topology = topology or load_topology()
    coord = coord or load_coordination()
    radiod_only = _radiod_only(role)
    call = manifest_call(coord, role=role)
    reason = f": {coord.uploads.reason}" if coord.uploads.reason else ""
    mode = effective_mode(coord, supports_discard=supports_discard)
    if radiod_only:
        # A radiod-only host runs no client: its manifest holds sigmond's
        # own pipelines (heartbeat, report) and nothing else.
        pipelines = []
    elif mode in ("upload", "discard"):
        # Only a render of client pipelines needs the store version; a
        # hold renders the heartbeat alone, so a failed probe cannot
        # block it (ruling 9).
        if store_version is None:
            store_version = hs_uploader_store_version()
            if store_version is None:
                raise ProbeFailed(
                    f"cannot ask {HS_UPLOADER_PYTHON} for `hs-uploader "
                    "capabilities` (failed or timed out)")
        pipelines = collect_pipelines(topology, coord,
                                      store_version=store_version,
                                      features=features)
        pipelines = drop_inprocess_pipelines(
            pipelines, _inprocess_pairs(topology, pipelines),
            store_version=store_version)
        pipelines = drop_server_delivered_pipelines(
            pipelines, _server_delivered(topology, pipelines),
            store_version=store_version)
    if mode == "upload" or radiod_only:
        pass
    elif mode == "discard":
        pipelines = [dict(p, discard=True) for p in pipelines]
        logger.warning("uploader-manifest: SITE SINK OFF%s — data pipelines "
                       "ack without sending", reason)
    else:
        pipelines = []
        if coord.uploads.mode == "discard":
            logger.error(
                "uploader-manifest: the site sink switch reads off ([uploads] mode = "
                "discard), but %s cannot import hs_uploader.transports.discard — "
                "rendering the legacy hold (heartbeat only) instead; update "
                "hs-uploader", HS_UPLOADER_PYTHON)
        else:
            logger.warning(
                "uploader-manifest: SITE SINK HOLD (LEGACY) ([uploads] enabled = "
                "false%s) — rendering heartbeat only", reason)
    hb_pipeline = heartbeat_pipeline(coord)
    if hb_pipeline is not None:
        pipelines.append(hb_pipeline)
    # The station report, like the heartbeat, obeys no sink switch: it
    # goes after the policy above, so hold and discard never reach it.
    dr_pipeline = drift_pipeline(coord, features)
    if dr_pipeline is not None:
        pipelines.append(dr_pipeline)
    identity = build_identity(coord, call)
    return render_manifest(pipelines, identity, banner=policy_banner(coord, mode))


# --------------------------------------------------------------------------
# the two render forms (spec §7.4) and pipelines.d/sigmond.toml (spec §3.6)
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RenderResult:
    """What one render produces: the legacy manifest's text, and the text
    of ``pipelines.d/sigmond.toml``, or ``None`` when that file must not
    exist (part 1's form, or no heartbeat)."""
    legacy_text: str
    sigmond_file: Optional[str]


# The gate form's header note, in place of part 1's policy banner.  It names
# no switch state, so the bytes stay the same whatever the switches read.
_GATE_BANNER = [
    "#",
    "# The sink switches in sinks/ decide what each pipeline sends; this file",
    "# renders every client pipeline.  The station heartbeat lives in",
    "# pipelines.d/sigmond.toml.  See `smd sink status`.",
]


def gate_form(features: Optional[frozenset], marker_stands: bool) -> bool:
    """True when the daemon gates and the carry-over finished: the probe
    offered ``gate`` and the marker stands.  A failed probe (``None``)
    never counts as ``gate``: sigmond cannot tell what the daemon reads, so
    it renders part 1's form (spec §7.4)."""
    return (features is not None and GATE_FEATURE in features
            and marker_stands is True)


def generate_forms(topology: Optional[Topology] = None,
                   coord: Optional[Coordination] = None,
                   *, features: Optional[frozenset], marker_stands: bool,
                   supports_discard=None,
                   store_version: Optional[int] = None,
                   role: Optional[str] = None) -> RenderResult:
    """Render the manifest in the form the daemon reads (spec §7.4).

    With ``gate`` among `features` and the marker standing: every client
    pipeline with its ``client``, no ``discard``, no hold, no policy
    banner, and the heartbeat moved out to ``pipelines.d/sigmond.toml``
    (:func:`sigmond_pipeline_file`) with ``governed = false``.  The legacy
    bytes then do not depend on ``[uploads]`` or any switch.  D13 still
    holds: a producer's daemon pskreporter pipeline stays out while its
    in-process sender runs.

    Otherwise (no ``gate``, the empty set, a failed probe, or ``gate``
    with the marker absent): exactly :func:`generate`'s part 1 render,
    the heartbeat in the legacy manifest, and ``sigmond_file = None``.

    ``store_version`` ``None`` probes it, as :func:`generate` does; a
    probe that fails raises :class:`ProbeFailed`."""
    if not gate_form(features, marker_stands):
        # generate() loads what it is not given, as it always has.
        return RenderResult(
            generate(topology=topology, coord=coord,
                     supports_discard=supports_discard,
                     store_version=store_version, features=features,
                     role=role),
            None)
    topology = topology or load_topology()
    coord = coord or load_coordination()
    if _radiod_only(role):
        return RenderResult(
            render_manifest([], build_identity(coord, manifest_call(coord, role=role)),
                            banner=_GATE_BANNER),
            sigmond_pipeline_file(coord, features))
    if store_version is None:
        store_version = hs_uploader_store_version()
        if store_version is None:
            raise ProbeFailed(
                f"cannot ask {HS_UPLOADER_PYTHON} for `hs-uploader "
                "capabilities` (failed or timed out)")
    pipelines = collect_pipelines(topology, coord,
                                  store_version=store_version,
                                  features=features)
    pipelines = drop_inprocess_pipelines(
        pipelines, _inprocess_pairs(topology, pipelines),
        store_version=store_version)
    pipelines = drop_server_delivered_pipelines(
        pipelines, _server_delivered(topology, pipelines),
        store_version=store_version)
    identity = build_identity(coord, reporter_call(coord))
    return RenderResult(
        render_manifest(pipelines, identity, banner=_GATE_BANNER),
        sigmond_pipeline_file(coord, features))


def _open_dir_nofollow(name: str, dir_fd: int) -> int:
    """Open directory `name` inside `dir_fd`, refusing a symlink there."""
    try:
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                       | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENOTDIR):
            try:
                link = stat.S_ISLNK(os.stat(name, dir_fd=dir_fd,
                                            follow_symlinks=False).st_mode)
            except OSError:
                link = False
            if link:
                raise OSError(e.errno, f"{name}: a symlink; refusing to "
                              "work through it") from None
        raise


def _pipelines_dir_fd(d: Path, *, create: bool) -> Optional[int]:
    """An O_NOFOLLOW descriptor on `d`, creating it root:sigmond 0755 when
    `create` and missing; ``None`` when missing and not `create`.

    The parent is opened without following a link at its last component,
    and `d` is made and opened relative to that descriptor; a new
    directory gets its owner and mode by ``fchown``/``fchmod`` on its own
    descriptor, never by path.  An existing directory keeps its owner and
    mode: hs-uploader's installer may have made it."""
    pfd = safe_write._open_parent(d.parent)
    try:
        created = False
        if create:
            try:
                os.mkdir(d.name, 0o700, dir_fd=pfd)
                created = True
            except FileExistsError:
                pass
        try:
            dfd = _open_dir_nofollow(d.name, pfd)
        except FileNotFoundError:
            if create:
                raise
            return None
    finally:
        os.close(pfd)
    if created:
        try:
            if os.geteuid() == 0:
                os.fchown(dfd, 0, grp.getgrnam(PIPELINES_D_GROUP).gr_gid)
            os.fchmod(dfd, 0o755)
        except BaseException:
            os.close(dfd)
            raise
    return dfd


def land_sigmond_file(text: Optional[str], dir: Path = PIPELINES_D) -> bool:
    """Make ``<dir>/sigmond.toml`` hold `text`, or remove it for ``None``
    (spec §3.6; plan Ruling 14).  Returns whether anything changed.

    - A missing `dir` is created root:sigmond 0755 (an update in place
      never re-runs hs-uploader's installer, so nothing else makes it); a
      symlink at `dir` is refused, never followed.
    - The file is written 0644 through :func:`safe_write.write_owned`: a
      temporary file and a rename.  A symlink planted at the file refuses
      the write (raises OSError) and stays untouched.  Same bytes and
      mode: nothing written, ``False``.
    - ``None`` unlinks the file through the directory's descriptor; a
      missing file or directory is no change, and no directory is made.
    """
    d = Path(dir)
    if text is None:
        dfd = _pipelines_dir_fd(d, create=False)
        if dfd is None:
            return False
        try:
            try:
                os.unlink(SIGMOND_FILE, dir_fd=dfd)
            except FileNotFoundError:
                return False
            os.fsync(dfd)
            return True
        finally:
            os.close(dfd)
    dfd = _pipelines_dir_fd(d, create=True)
    try:
        try:
            st = os.stat(SIGMOND_FILE, dir_fd=dfd, follow_symlinks=False)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            raise OSError(errno.ELOOP, f"{d / SIGMOND_FILE}: a symlink; "
                          "refusing to replace it")
    finally:
        os.close(dfd)
    path = d / SIGMOND_FILE
    if st is not None and stat.S_IMODE(st.st_mode) == 0o644:
        try:
            same = safe_write.read_nofollow(path) == text
        except OSError:
            same = False    # a hard link, say: replace it by rename
        if same:
            return False
    safe_write.write_owned(path, text, mode=0o644)
    return True
