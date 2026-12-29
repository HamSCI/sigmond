#!/usr/bin/env python3
"""pm-align — bring this Proxmox host forward to the latest blessed release, in place.

Run ON the Proxmox host (a PM), as root for --apply.  A PM carries no
sigmond, no git and no venv, so this is one stdlib file.  Dry run by
default: it says what differs from the release and changes nothing.

What it never touches, whatever the flags: the host's network (interfaces,
vmbr1, NAT, netfix/setnet), CPU/IRQ/cache tuning (host-apply, the fence,
irq-affinity, resctrl, grub, vfio; one exception: --apply adds the decoder
memory cap where a host has none), Proxmox packages (one exception: the
pairing step installs sudo on a host that has none), the hostname, the
VM's configuration, and the host's ssh key.  Those take a station off the
air; they stay with a reinstall or an explicit, separate act.

After the files land, --apply runs the installed wizard's --pair-vm, which
pairs the decoder VM with this host so that `smd remote` works in the VM.  A
failed pairing warns and sets exit 1; the heartbeat and tunnel steps still run.
A Ctrl-C during the pairing ends --apply there.  --status prints the outcome
the last pairing recorded on this host.

Design: sigmond docs/superpowers/specs/2026-09-24-smd-align-design.md §4.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

# Releases live on HamSCI/sigmond from v3.94 on (release-home design,
# 2026-11-20).  Older ones live only on the image repo, so a release
# HamSCI/sigmond does not have is looked for there -- on a 404 alone, never
# on a timeout or a 5xx, which could aim a host at an older latest.
# (pm-align runs on the Proxmox host and imports nothing from sigmond: these
# are its own copies of lib/sigmond/align.py's.)
RELEASE_SLUG = "HamSCI/sigmond"
# The image repo.  HamSCI/sigmond-appliance is its name before the rename;
# it goes when the mirror ends.
PROXMOX_SLUGS = ("HamSCI/sigmond-proxmox", "HamSCI/sigmond-appliance")


def releases_api(slug: str) -> str:
    return f"https://api.github.com/repos/{slug}/releases"


def releases_web(slug: str) -> str:
    # github.com's own release pages, read when the API refuses for its rate
    # limit (60 calls/h per address; a shared site address can spend it --
    # N8UR, 2026-11-15).
    return f"https://github.com/{slug}/releases"


def manifest_href_re(slug: str) -> "re.Pattern":
    return re.compile(r'href="(/' + re.escape(slug)
                      + r'/releases/download/([^"/]+)/[^"/]+\.manifest\.txt)"')


RELEASES_API = releases_api(RELEASE_SLUG)
RELEASES_WEB = releases_web(RELEASE_SLUG)
_RELEASE_TAG = re.compile(r"^v\d+\.\d+(\.\d+)?$")
RAW = "https://raw.githubusercontent.com/HamSCI"
PROXMOX_FILES = ("pm-heartbeat.py", "pm-heartbeat.service", "pm-heartbeat.timer",
                 "pm-heartbeat-setup.sh", "pm-align.py",
                 "pm-storage.py", "pm-storage.service", "pm-storage.timer",
                 "pm-memory.py", "pm-memory-boot.service", "pm-firmware.py",
                 "sigmond-host-resctrl.sh")
# Files a release may predate: a 404 leaves them absent.  pm-storage arrived
# with the storage ledger (v3.86); pm-heartbeat-setup.sh installs it from
# its own directory whenever the release carries it.
OPTIONAL_PROXMOX_FILES = ("pm-align.py", "pm-storage.py", "pm-storage.service",
                          "pm-storage.timer", "pm-memory.py", "pm-memory-boot.service",
                          "pm-firmware.py", "sigmond-host-resctrl.sh")
# pm-memory (v3.93) reports the BIOS graphics carve-out and the VM's memory
# against the install rule.  pm-align installs it and prints its one-line
# finding.  pm-align never changes the VM's configuration itself; from v3.96
# it installs pm-memory-boot.service, which sizes the VM at each host boot
# (enabled, never run on the spot: a host's memory changes only across a boot).
PM_MEMORY = "/usr/local/sbin/pm-memory"
PM_MEMORY_BOOT = "/etc/systemd/system/pm-memory-boot.service"
# pm-firmware (v3.96) reads what Linux can see of the BIOS settings in
# docs/station-firmware.md (virtualization, IOMMU, SMT, the TSC clock).  It
# only reads; pm-align prints its one line beside pm-memory's.
PM_FIRMWARE = "/usr/local/sbin/pm-firmware"
RECORD = "/etc/sigmond-appliance/host-aligned.json"
HANDOFF_ENV = "PM_ALIGN_HANDOFF"     # set on the run pm-align hands off to, after it replaced itself
# The satellite guard's host side (plan 2026-11-14-satellite-host-guard): sigmond-link
# and its units from sigmond at wizard_commit.  Optional: a 404 leaves them absent.
LINK_FILES = (("bin/sigmond-link", "/usr/local/sbin/sigmond-link", 0o755),
              ("systemd/sigmond-link.service", "/etc/systemd/system/sigmond-link.service", 0o644),
              ("systemd/sigmond-link.timer", "/etc/systemd/system/sigmond-link.timer", 0o644),
              ("systemd/sigmond-link-rac.service", "/etc/systemd/system/sigmond-link-rac.service", 0o644),
              ("systemd/sigmond-link-rac.timer", "/etc/systemd/system/sigmond-link-rac.timer", 0o644))
LINK_TOML = "/etc/sigmond/link.toml"
LINK_TIMERS = ("sigmond-link.timer", "sigmond-link-rac.timer")
PM_STORAGE_FILES = (("pm-storage.py", "/usr/local/sbin/pm-storage.py", 0o755),
                    ("pm-storage.service", "/etc/systemd/system/pm-storage.service", 0o644),
                    ("pm-storage.timer", "/etc/systemd/system/pm-storage.timer", 0o644))

# One parser reset for the guest agent: the byte 0xFF, then one sync request
# (sigmond tasks/plan-guest-agent-requests.md).  Proxmox writes a request
# that holds non-ASCII characters short, and the agent's parser can then wait
# for the missing bytes for good; this byte resets it.  The console panel,
# sigmond-wizard.sh and pm-heartbeat.py send the same bytes;
# tests/test_qga_reset.py holds the copies equal.
QGA_DIR = "/var/run/qemu-server"
QGA_RESET = b"\xff" + b'{"execute":"guest-sync-delimited","arguments":{"id":4242}}\n'
# Whoever resets the agent and gets its answer leaves one line here,
# "<UTC> <who>"; pm-heartbeat.py reports it.
QGA_NOTE = "/run/sigmond/qga-reset"
BACKUP_BASE = "/var/lib/pm-align/backup"
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_TIMEOUT = 30
_geteuid = os.geteuid

FRPC = "/usr/local/sbin/frpc"
FRPC_TOML = "/etc/sigmond/frpc-host.toml"
RAC_UNIT = "sigmond-rac-host.service"
RAC_NUMBER_FILE = "/etc/sigmond-appliance/rac-number"
FRPC_API = "http://127.0.0.1:7500/api/status"
TUNNEL_RESULT = "/var/lib/pm-align/tunnel-result.json"
BANDS = {"vm-ssh": 35800, "vm-web": 45800, "host-ssh": 50800, "host-ui": 55800,
         "vm-station": 48800, "vm-gmag": 49800, "vm-carrier": 41800}
CARRIER_CHANNEL = "vm-carrier"
LOCAL = {"vm-station": 12224, "vm-gmag": 12225, "vm-carrier": 12226}

HB_CONFIG = "/etc/pm-heartbeat/config.toml"
HB_DEFAULT = ("wd30.wsprdaemon.org", "38222")      # sigmond-wizard.sh:680, 687
HB_FILES = ("pm-heartbeat.py", "pm-heartbeat.service", "pm-heartbeat.timer",
            "pm-heartbeat-setup.sh")
HB_OPTIONAL_FILES = ("pm-storage.py", "pm-storage.service", "pm-storage.timer")
HB_REQUIRED_KEYS = ("station", "vmid", "dest_host")   # pm-heartbeat.py's own _REQUIRED_KEYS
HB_KEY_PATH = "/etc/pm-heartbeat/id_ed25519"          # pm-heartbeat-setup.sh's KEY_PATH default


class PmAlignError(Exception):
    """The target cannot be established or a source fails verification."""


class ReleaseNotFound(PmAlignError):
    """The repo holds no such release (a 404 on a /releases/ URL, or the
    release pages show none).  The one failure fetch_release falls back on."""


@dataclass
class Release:
    tag: str
    appliance_commit: str
    wizard_commit: str
    firstboot_sha256: str
    manifest_text: str
    # From v3.72 the build records the IPv6 relay's hash; older manifests do not.
    vm6proxy_sha256: Optional[str] = None
    # From v3.72 #23 the build records the IPv4 relay's hash too.
    vm4relay_sha256: Optional[str] = None
    # A release candidate (--manifest PATH --release-tag vX.Y): read from the
    # rig's local manifest before any GitHub Release exists.  Canary only.
    candidate: bool = False
    # The repo whose Release this is: RELEASE_SLUG or one of PROXMOX_SLUGS.
    source: str = "HamSCI/sigmond-proxmox"
    # A point release (bless-point) names its base release.  It moves no host
    # file: its firstboot and firstboot_sha256 are the base's, rendered with
    # the base's tag (render_tag).
    point_of: Optional[str] = None


def render_tag(rel: Release) -> str:
    """The tag firstboot's @@VERSION@@ was rendered with when the release was
    built: a point release's base tag, else its own."""
    return rel.point_of or rel.tag


def _point_of(pre: dict, name: str) -> Optional[str]:
    """The manifest's point_of, checked; None when it names none."""
    val = pre.get("point_of")
    if val is None:
        return None
    if not _RELEASE_TAG.match(val):
        raise PmAlignError(f"{name}: point_of {val!r} is not a release tag")
    return val


def label(rel: Release) -> str:
    """How every line names the target: the tag, or for a release candidate
    `CANDIDATE vX.Y (not blessed)`."""
    return f"CANDIDATE {rel.tag} (not blessed)" if rel.candidate else rel.tag


@dataclass
class Sources:
    firstboot: str
    wizard: str
    proxmox: dict = field(default_factory=dict)   # name -> bytes; absent names absent
    vm6proxy: Optional[bytes] = None              # None: the appliance commit has no relay
    vm4relay: Optional[bytes] = None              # None: the appliance commit has no IPv4 relay
    link: dict = field(default_factory=dict)      # LINK_FILES repo path -> bytes; absent names absent


def _get(url: str, urlopen: Callable) -> bytes:
    """GET ``url``.  On failure, raise PmAlignError with ``.status`` set to
    the HTTP status code when the failure was an HTTPError (e.g. 404), else
    None -- so a caller can distinguish "this commit doesn't carry the
    file" from a transient or server failure that must not be swallowed."""
    req = urllib.request.Request(url, headers={"User-Agent": "pm-align"})
    try:
        with urlopen(req, timeout=_TIMEOUT) as r:
            return r.read()
    except PmAlignError:
        raise
    except urllib.error.HTTPError as exc:
        err = PmAlignError(f"GET {url}: {exc}")
        err.status = exc.code
        err.rate_limited = exc.code in (403, 429) and _says_rate_limit(exc)
        raise err from exc
    except Exception as exc:
        err = PmAlignError(f"GET {url}: {exc}")
        err.status = None
        raise err from exc


def _says_rate_limit(exc) -> bool:
    if (exc.headers or {}).get("X-RateLimit-Remaining") == "0":
        return True
    try:
        body = exc.read(1 << 16) or b""
    except Exception:  # reading the error body is best-effort
        body = b""
    return b"rate limit" in body.lower()


def _final_url(url: str, urlopen: Callable) -> str:
    """Where ``url`` lands after its redirects."""
    req = urllib.request.Request(url, headers={"User-Agent": "pm-align"})
    try:
        with urlopen(req, timeout=_TIMEOUT) as r:
            return r.geturl()
    except PmAlignError:
        raise
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise ReleaseNotFound(f"HTTP 404 from {url}") from exc
        raise PmAlignError(f"GET {url}: {exc}") from exc
    except Exception as exc:
        raise PmAlignError(f"GET {url}: {exc}") from exc


def _preamble(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([a-z_0-9]+):\s*(\S+)\s*$", line)
        if m and m.group(1) not in out:
            out[m.group(1)] = m.group(2)
    return out


def fetch_release(tag: Optional[str] = None, *, urlopen: Callable = urllib.request.urlopen) -> Release:
    """The blessed release ``tag`` (default: the latest) and its manifest preamble.

    Reads HamSCI/sigmond first.  Only when it answers "no such release"
    (ReleaseNotFound) does it try each of PROXMOX_SLUGS in turn; any other
    failure raises at once.  Within each repo it asks the GitHub API first;
    when the API refuses for its rate limit, reads the same release from
    github.com's pages instead."""
    for slug in (RELEASE_SLUG, *PROXMOX_SLUGS):
        try:
            tag_name, manifest_url = _release_in(slug, tag, urlopen)
            break
        except ReleaseNotFound:
            continue
    else:
        raise ReleaseNotFound(f"no such release: {tag or 'latest'} -- none on "
                              f"{', '.join((RELEASE_SLUG, *PROXMOX_SLUGS))}")
    text = _get(manifest_url, urlopen).decode("utf-8", "replace")
    pre = _preamble(text)
    if pre.get("image_version", pre.get("appliance_tag")) != tag_name:
        raise PmAlignError(f"release {tag_name}: manifest says image_version "
                           f"{pre.get('image_version', pre.get('appliance_tag'))!r}")
    for key in ("appliance_commit", "wizard_commit"):
        if not _FULL_SHA.match(pre.get(key, "")):
            raise PmAlignError(f"release {tag_name}: {key} {pre.get(key)!r} is not a full commit")
    if not re.match(r"^[0-9a-f]{64}$", pre.get("firstboot_sha256", "")):
        raise PmAlignError(f"release {tag_name}: firstboot_sha256 missing or malformed")
    for key in ("vm6proxy_sha256", "vm4relay_sha256"):
        val = pre.get(key)
        if val is not None and not re.match(r"^[0-9a-f]{64}$", val):
            raise PmAlignError(f"release {tag_name}: {key} {val!r} is malformed")
    return Release(tag_name, pre["appliance_commit"], pre["wizard_commit"],
                   pre["firstboot_sha256"], text, pre.get("vm6proxy_sha256"),
                   pre.get("vm4relay_sha256"), source=slug,
                   point_of=_point_of(pre, f"release {tag_name}"))


def _release_in(slug: str, tag: Optional[str], urlopen: Callable) -> tuple:
    """(tag, manifest URL) of ``tag`` (or the latest) on ``slug``; raises
    ReleaseNotFound when that repo has none."""
    try:
        return _release_from_api(slug, tag, urlopen)
    except PmAlignError as exc:
        if not getattr(exc, "rate_limited", False):
            raise
        return _release_from_web(slug, tag, urlopen, str(exc))


def load_candidate(path: str, tag: str) -> Release:
    """A release candidate from the rig's local manifest file at ``path``,
    named ``tag`` (--release-tag; the tag does not exist on GitHub yet).

    The same preamble checks as fetch_release: full appliance_commit and
    wizard_commit, a well-formed firstboot_sha256 and relay hashes, and an
    image_version equal to ``tag``.  fetch_sources then reads the same raw
    files at those commits and checks firstboot against its hash, so a
    candidate meets every check a blessed release does except the Release
    itself."""
    if not _RELEASE_TAG.match(tag or ""):
        raise PmAlignError(f"--release-tag {tag!r} is not a release tag (vX.Y or vX.Y.Z)")
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise PmAlignError(f"cannot read candidate manifest {path}: {exc}") from exc
    name = f"CANDIDATE {tag} (not blessed)"
    pre = _preamble(text)
    if pre.get("image_version") != tag:
        raise PmAlignError(f"{name}: manifest says image_version "
                           f"{pre.get('image_version')!r}, not {tag}")
    for key in ("appliance_commit", "wizard_commit"):
        if not _FULL_SHA.match(pre.get(key, "")):
            raise PmAlignError(f"{name}: {key} {pre.get(key)!r} is not a full commit")
    if not re.match(r"^[0-9a-f]{64}$", pre.get("firstboot_sha256", "")):
        raise PmAlignError(f"{name}: firstboot_sha256 missing or malformed")
    for key in ("vm6proxy_sha256", "vm4relay_sha256"):
        val = pre.get(key)
        if val is not None and not re.match(r"^[0-9a-f]{64}$", val):
            raise PmAlignError(f"{name}: {key} {val!r} is malformed")
    return Release(tag, pre["appliance_commit"], pre["wizard_commit"],
                   pre["firstboot_sha256"], text, pre.get("vm6proxy_sha256"),
                   pre.get("vm4relay_sha256"), candidate=True,
                   point_of=_point_of(pre, name))


def _release_from_api(slug: str, tag: Optional[str], urlopen: Callable) -> tuple:
    """(tag, manifest URL) from the GitHub API's release record on ``slug``.
    The API answers 404 for a missing tag, for /latest on a repo with no
    release, and for a repo that does not exist: all ReleaseNotFound."""
    api = releases_api(slug)
    url = f"{api}/tags/{tag}" if tag else f"{api}/latest"
    try:
        meta = json.loads(_get(url, urlopen))
    except PmAlignError as exc:
        if getattr(exc, "status", None) == 404:
            raise ReleaseNotFound(f"HTTP 404 from {url}") from exc
        raise
    if meta.get("draft") or meta.get("prerelease"):
        raise PmAlignError(f"release {meta.get('tag_name')} is a draft or prerelease")
    tag_name = meta.get("tag_name") or ""
    asset = next((a for a in meta.get("assets", [])
                  if a.get("name", "").endswith(".manifest.txt")), None)
    if asset is None:
        raise PmAlignError(f"release {tag_name} publishes no manifest asset")
    return tag_name, asset["browser_download_url"]


def _release_from_web(slug: str, tag: Optional[str], urlopen: Callable, why: str) -> tuple:
    """(tag, manifest URL) from ``slug``'s github.com pages, for when the API
    is rate-limited.

    /releases/latest redirects to the newest release that is neither draft
    nor prerelease, so it proves the latest blessed.  On a repo with no
    release it lands on /releases itself: ReleaseNotFound, as is a 404.
    Any other landing refuses.  Nothing on these pages proves a named older
    tag is no prerelease, so a named tag must be the latest, unless its
    asset page answers 404, which proves the repo has no such release."""
    web = releases_web(slug)
    landed = _final_url(f"{web}/latest", urlopen)
    if landed.rstrip("/") == web:
        raise ReleaseNotFound(f"{why}; {slug} has no release ({web}/latest led to {landed!r})")
    prefix = f"{web}/tag/"
    latest = landed[len(prefix):] if landed.startswith(prefix) else ""
    if not _RELEASE_TAG.match(latest):
        raise PmAlignError(f"{why}; {web}/latest led to {landed!r}, not a release")
    if tag is not None and tag != latest:
        try:
            _get(f"{web}/expanded_assets/{tag}", urlopen)
        except PmAlignError as exc:
            if getattr(exc, "status", None) == 404:
                raise ReleaseNotFound(f"{why}; {slug} has no release {tag}") from exc
            # absence unproven: refuse as below, never fall back
        raise PmAlignError(f"{why}; without the API only the latest release ({latest}) can "
                           f"be read, not {tag} -- try again after the reset")
    # /latest just named this release; a 404 on its asset page cannot prove
    # it absent, so that stays a plain PmAlignError.
    page = _get(f"{web}/expanded_assets/{latest}", urlopen).decode("utf-8", "replace")
    links = sorted({href for href, t in manifest_href_re(slug).findall(page) if t == latest})
    if len(links) != 1:
        raise PmAlignError(f"{why}; release {latest}'s asset list names "
                           f"{len(links)} manifests, not one")
    return latest, "https://github.com" + links[0]


def render_wizard(text: str, vmid: int) -> str:
    """The build's VMID rendering (sigmond-appliance build-usb-v3.sh:262-263),
    with this host's VMID rather than a fixed 100."""
    return (text.replace("SIGMOND_VMID:-120", f"SIGMOND_VMID:-{vmid}")
                .replace('"SIGMOND_VMID", "120"', f'"SIGMOND_VMID", "{vmid}"'))


def fetch_sources(rel: Release, *, vmid: int, urlopen: Callable = urllib.request.urlopen) -> Sources:
    """firstboot-v3.sh at appliance_commit, rendered with the build's tag
    (render_tag: a point release's base) and checked
    against firstboot_sha256; the wizard and PROXMOX_FILES at wizard_commit.
    A 404 fetching pm-align.py or a pm-storage file means that commit
    predates it and it is simply absent; any other failure, on pm-align.py or any other name,
    raises.  sigmond-vm6proxy comes from appliance_commit the same way: a 404
    leaves it absent, and a manifest that names vm6proxy_sha256 must match."""
    raw_fb = _get_image_file(rel, "firstboot-v3.sh", urlopen).decode("utf-8")
    firstboot = raw_fb.replace("@@VERSION@@", render_tag(rel))
    got = hashlib.sha256(firstboot.encode("utf-8")).hexdigest()
    if got != rel.firstboot_sha256:
        raise PmAlignError(f"firstboot-v3.sh at {rel.appliance_commit[:8]} hashes {got[:12]}…, "
                           f"manifest firstboot_sha256 {rel.firstboot_sha256[:12]}… — refused")
    base = f"{RAW}/sigmond/{rel.wizard_commit}/scripts/proxmox"
    wizard = render_wizard(_get(f"{base}/sigmond-wizard.sh", urlopen).decode("utf-8"), vmid)
    proxmox = {}
    for name in PROXMOX_FILES:
        try:
            proxmox[name] = _get(f"{base}/{name}", urlopen)
        except PmAlignError as exc:
            if name in OPTIONAL_PROXMOX_FILES and getattr(exc, "status", None) == 404:
                continue
            raise
    link = {}
    for repo_path, _dest, _mode in LINK_FILES:
        try:
            link[repo_path] = _get(f"{RAW}/sigmond/{rel.wizard_commit}/{repo_path}", urlopen)
        except PmAlignError as exc:
            if getattr(exc, "status", None) == 404:
                continue
            raise
    return Sources(firstboot, wizard, proxmox, _fetch_vm6proxy(rel, urlopen),
                   _fetch_appliance_file(rel, "sigmond-vm4relay", rel.vm4relay_sha256, urlopen),
                   link)


def _get_image_file(rel: Release, name: str, urlopen: Callable) -> bytes:
    """``name`` in the image repo at appliance_commit: HamSCI/sigmond-proxmox,
    then HamSCI/sigmond-appliance (its name before the rename), moving on
    only on a 404.  Any other failure raises at once."""
    last = None
    for slug in PROXMOX_SLUGS:
        try:
            return _get(f"{RAW}/{slug.split('/', 1)[1]}/{rel.appliance_commit}/{name}", urlopen)
        except PmAlignError as exc:
            if getattr(exc, "status", None) != 404:
                raise
            last = exc
    raise last


def _fetch_vm6proxy(rel: Release, urlopen: Callable) -> Optional[bytes]:
    return _fetch_appliance_file(rel, "sigmond-vm6proxy", rel.vm6proxy_sha256, urlopen)


def _fetch_appliance_file(rel: Release, name: str, sha: Optional[str],
                          urlopen: Callable) -> Optional[bytes]:
    """``name`` at appliance_commit.  A 404 leaves it absent unless the
    manifest names its hash; a named hash must match."""
    key = name.replace("sigmond-", "") + "_sha256"
    try:
        body = _get_image_file(rel, name, urlopen)
    except PmAlignError as exc:
        if getattr(exc, "status", None) == 404 and sha is None:
            return None
        raise
    if sha is not None:
        got = hashlib.sha256(body).hexdigest()
        if got != sha:
            raise PmAlignError(f"{name} at {rel.appliance_commit[:8]} hashes {got[:12]}..., "
                               f"manifest {key} {sha[:12]}... - refused")
    return body


_HEREDOC_START = re.compile(r"""^\s*cat\s+>\s*"?(/[^"\s]+)"?\s+<<\s*(['"]?)([A-Za-z_][A-Za-z0-9_]*)\2\s*$""")


def extract_heredocs(text: str, *, quoted_only: bool = True) -> dict:
    """{absolute path: body} for every top-level ``cat > PATH <<'DELIM'``.

    A quoted delimiter makes the body literal — the same bytes on every host —
    which is what makes it code.  An unquoted one substitutes site values, so
    it is skipped unless ``quoted_only`` is False (relay_units reads the
    wizard's unquoted templates that way).  A start line inside another
    heredoc's body is part of that body, never a heredoc of its own.  The
    closing delimiter must stand alone at column 0, as bash requires."""
    out = {}
    lines = text.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        m = _HEREDOC_START.match(lines[i].rstrip("\n"))
        if not m:
            i += 1
            continue
        path, quote, delim = m.group(1), m.group(2), m.group(3)
        j = i + 1
        while j < len(lines) and lines[j].rstrip("\n") != delim:
            j += 1
        if j >= len(lines):
            raise PmAlignError(f"heredoc for {path} (<<{delim}) never closes")
        if quote or not quoted_only:
            out[path] = "".join(lines[i + 1:j])
        i = j + 1
    return out


@dataclass
class HostFile:
    path: str
    content: bytes
    mode: int
    source: str
    create_only: bool = False     # written only when absent (a host's own settings stay)


@dataclass
class Change:
    file: HostFile
    state: str          # current | changed | missing


FIRSTBOOT_FILES = {                          # path -> mode
    "/usr/local/lib/sigmond-net.sh": 0o644,
    "/usr/local/sbin/sigmond-issue": 0o755,
    "/etc/systemd/system/sigmond-issue.service": 0o644,
    "/etc/systemd/system/sigmond-issue.timer": 0o644,
}
WIZARD_HEREDOCS = {
    "/usr/local/bin/sigmond-vm": 0o755,
    "/usr/local/lib/sigmond/vm-port-relay.py": 0o755,
}
# The remote-access switch and its units (sigmond tasks/plan-remote-access.md).
# A wizard from before v3.71 carries none of them, and `--release` may name
# such a release, so nothing here is ever required.
WIZARD_HEREDOCS_SINCE_V371 = {
    "/usr/local/sbin/sigmond-rac-switch": 0o755,
    "/etc/systemd/system/sigmond-rac-register.service": 0o644,
    "/etc/systemd/system/sigmond-rac-register.timer": 0o644,
    "/etc/systemd/system/sigmond-rac-pair.service": 0o644,
    "/etc/systemd/system/sigmond-rac-pair.timer": 0o644,
    "/etc/systemd/system/sigmond-rac-pair.path": 0o644,
}
# The on-site check (sigmond tasks/spec-smd-check-v372.md).  A wizard from
# before v3.72 does not write it, so it is never required either.
WIZARD_HEREDOCS_SINCE_V372 = {
    "/usr/local/bin/sigmond-check": 0o755,
}
# The root menu at the station console and the login hook that offers it
# (v3.82 row 3).  A wizard from before v3.82 writes neither.
WIZARD_HEREDOCS_SINCE_V382 = {
    "/usr/local/sbin/sigmond-console-menu": 0o755,
    "/etc/profile.d/sigmond-console-menu.sh": 0o644,
}
# With the station sign-in work the wizard also writes sigmond-add-key, the command behind the
# console menu's "Let someone log in with a key" (key logins to the VM without
# a password; hamsci-ops docs/security/2026-12-23-hardening-stage1-plan.md).
WIZARD_HEREDOCS_SIGN_IN = {
    "/usr/local/sbin/sigmond-add-key": 0o755,
    "/usr/local/sbin/sigmond-password-recorded": 0o755,
    "/usr/local/sbin/sigmond-password-reset": 0o755,
}

SETUP = "/usr/local/sbin/sigmond-setup"
PAIR_FLAG = "--pair-vm"
# Where the wizard's pairing records its outcome, one line: `paired <UTC>` or
# `not-paired <UTC> <reason>` (sigmond-wizard.sh, rac_pair_record).
PAIRING_RECORD = "/etc/sigmond-appliance/rac-pairing"
NO_PRIVATE_LINK = ("this host has no private link to its decoder VM (the pre-v3.4x layout); "
                   "smd remote needs that link")
VM6PROXY = "/usr/local/sbin/sigmond-vm6proxy"
VM6PROXY_DENY = "IPAddressDeny=any"
VM6PROXY_FILTER = "VM6PROXY_FILTER=2"
VM6PROXY_FILTER_RE = re.compile(r"^VM6PROXY_FILTER=2$", re.M)
VM6PROXY_DROPIN = "/etc/systemd/system/sigmond-vm6proxy@.socket.d/10-allow-local.conf"
VM6PROXY_CURRENT = ("ipv6 relay: every socket unit carries IPAddressDeny=any and the allow-list "
                    "drop-in is present")
VM6PROXY_PORTS = ("8000:8000", "8081:8081", "8082:8082", "8765:8765", "2222:22")
# Which DNAT rule names the VM's address: ka9q-web first, every host has it.
VM6PROXY_DNAT_PORTS = (8081, 8000, 2222)
VM4RELAY = "/usr/local/sbin/sigmond-vm4relay"
VM4RELAY_FILTER = "VM4RELAY_FILTER=2"
VM4RELAY_FILTER_RE = re.compile(r"^VM4RELAY_FILTER=2$", re.M)
VM4RELAY_CHAIN = "SIGMOND-VM4"
# The FORWARD guard (v3.72 #24), in the mangle table: FORWARD's first rule,
# and the guard's rules, as `iptables -t mangle -S` prints them.
VM4RELAY_FJUMP = "-A FORWARD -o vmbr1 -j SIGMOND-VM4F"
VM4RELAY_GUARD = ("-A SIGMOND-VM4F -m conntrack --ctstate RELATED,ESTABLISHED -j RETURN",
                  "-A SIGMOND-VM4F -m conntrack --ctstate DNAT -j RETURN",
                  "-A SIGMOND-VM4F -j DROP")
NO_VM_ADDRESS = ("cannot read the VM's address: /etc/network/interfaces has no vmbr1 stanza "
                 "whose address is the first host of a /29 or /30")
VM4RELAY_UNITS = ("/etc/systemd/system/sigmond-vm4relay.service",
                  "/etc/systemd/system/sigmond-vm4relay.timer")
# The five rules firstboot wrote before v3.72 #23: no interface, no source.
VM4RELAY_PAIRS = {("8000", "8000"), ("8081", "8081"), ("8082", "8082"), ("8765", "8765"), ("2222", "22")}
_VM4_OLD_RULE = re.compile(r"^-A PREROUTING -p tcp -m tcp --dport (\d+) -j DNAT "
                           r"--to-destination (\d{1,3}(?:\.\d{1,3}){3}):(\d+)$")
# `sigmond-vm4relay remove` leaves this mark; pm-align then leaves it removed.
VM4RELAY_REMOVED = "/etc/sigmond-appliance/vm4relay-removed"
_RELAY_ENV_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
RELAYS = (("ssh", 12222, 22), ("web", 12223, 8081),
          ("station", 12224, 8000), ("gmag", 12225, 8082),
          ("carrier", 12226, 8089))
NOT_TOUCHED = (
    "network: /etc/network/*, vmbr1 + NAT + sysctl, sigmond-netfix / sigmond-setnet "
    "and their unit (sigmond-netfix.service).  One exception: sigmond-vm4relay install "
    "comments out the five unrestricted DNAT post-up lines of the vmbr1 stanza "
    "(exact lines; the original is kept as /etc/network/interfaces.pre-vm4relay), "
    "and replaces the five unrestricted DNAT rules with its own chain",
    "tuning: grub, vfio, kernel modules, initramfs, radiod-vm-fence, host IRQ affinity, "
    "resctrl (CAT), and the VM's CPU-pinning hookscript (/var/lib/vz/snippets/*).  One "
    "exception: the decoder memory cap, added live and to the boot line of "
    "sigmond-host-resctrl.service on a host that has none (nothing restarts)",
    "Proxmox itself and every apt package (one exception: on a host with no sudo, "
    "the pairing step installs sudo, which its one sudoers line needs)",
    "the hostname, /etc/pve, and the VM's own configuration (qm set, of any kind)",
    "the host's ssh key (/root/.ssh/id_ed25519) — it is the RAC identity",
)


def relay_units(wizard: str, vmid: int) -> list:
    """The 8 relay units, rendered from the wizard's own SOCKEOF/SVCEOF
    templates — so a unit the wizard changes, pm-align changes the same way."""
    tmpl = extract_heredocs(wizard, quoted_only=False)
    sock = tmpl.get("/etc/systemd/system/sigmond-vm-$RNAME-relay.socket")
    svc = tmpl.get("/etc/systemd/system/sigmond-vm-$RNAME-relay@.service")
    if sock is None or svc is None:
        raise PmAlignError("the release's wizard carries no relay unit templates")
    out = []
    for name, lport, vport in RELAYS:
        def render(t):
            return (t.replace("$RNAME", name).replace("$RLPORT", str(lport))
                     .replace("$RVPORT", str(vport)).replace("$VMID", str(vmid)))
        out.append(HostFile(f"/etc/systemd/system/sigmond-vm-{name}-relay.socket",
                            render(sock).encode(), 0o644, "wizard relay template"))
        out.append(HostFile(f"/etc/systemd/system/sigmond-vm-{name}-relay@.service",
                            render(svc).encode(), 0o644, "wizard relay template"))
    return out


def desired_files(src: Sources, vmid: int, notes: Optional[list] = None) -> list:
    """The refresh set (plan Decision 2): what the release says these host
    files hold.  Nothing outside it is ever written.  When `notes` is a list,
    a wizard that carries some but not all of the six v3.71 remote-access
    files adds one line that names the missing ones."""
    fb = extract_heredocs(src.firstboot)
    wz = extract_heredocs(src.wizard)
    out = []
    for path, mode in FIRSTBOOT_FILES.items():
        if path not in fb:
            raise PmAlignError(f"the release's firstboot no longer writes {path}")
        out.append(HostFile(path, fb[path].encode(), mode, "firstboot-v3.sh"))
    out.append(HostFile("/usr/local/sbin/sigmond-setup", src.wizard.encode(), 0o755,
                        "sigmond-wizard.sh"))
    for path, mode in WIZARD_HEREDOCS.items():
        if path not in wz:
            raise PmAlignError(f"the release's wizard no longer writes {path}")
        out.append(HostFile(path, wz[path].encode(), mode, "sigmond-wizard.sh"))
    carried = [path for path in WIZARD_HEREDOCS_SINCE_V371 if path in wz]
    for path in carried:
        out.append(HostFile(path, wz[path].encode(), WIZARD_HEREDOCS_SINCE_V371[path],
                            "sigmond-wizard.sh"))
    if notes is not None and 0 < len(carried) < len(WIZARD_HEREDOCS_SINCE_V371):
        missing = [Path(path).name for path in WIZARD_HEREDOCS_SINCE_V371 if path not in wz]
        notes.append(f"this release's wizard carries {len(carried)} of the "
                     f"{len(WIZARD_HEREDOCS_SINCE_V371)} remote-access files ({', '.join(missing)})")
    for path, mode in {**WIZARD_HEREDOCS_SINCE_V372, **WIZARD_HEREDOCS_SINCE_V382,
                       **WIZARD_HEREDOCS_SIGN_IN}.items():
        if path in wz:
            out.append(HostFile(path, wz[path].encode(), mode, "sigmond-wizard.sh"))
    out.extend(relay_units(src.wizard, vmid))
    if "pm-align.py" in src.proxmox:
        out.append(HostFile("/usr/local/sbin/pm-align", src.proxmox["pm-align.py"], 0o755,
                            "scripts/proxmox/pm-align.py"))
    # pm-storage reports the host's thin pools to the storage ledger.  It used to arrive only
    # through the heartbeat's setup script, and the wizard has turned heartbeats off since v3.84,
    # so a host set up since then never got it (KFS-MAIN 2026-11-10: "host pool report missing").
    for name, path, mode in PM_STORAGE_FILES:
        if name in src.proxmox:
            out.append(HostFile(path, src.proxmox[name], mode, f"scripts/proxmox/{name}"))
    if "pm-memory.py" in src.proxmox:
        out.append(HostFile(PM_MEMORY, src.proxmox["pm-memory.py"], 0o755,
                            "scripts/proxmox/pm-memory.py"))
        if "pm-memory-boot.service" in src.proxmox:
            out.append(HostFile(PM_MEMORY_BOOT, src.proxmox["pm-memory-boot.service"], 0o644,
                                "scripts/proxmox/pm-memory-boot.service"))
    if "pm-firmware.py" in src.proxmox:
        out.append(HostFile(PM_FIRMWARE, src.proxmox["pm-firmware.py"], 0o755,
                            "scripts/proxmox/pm-firmware.py"))
    if src.vm6proxy is not None:
        if vm6proxy_restricts(src.vm6proxy):
            out.append(HostFile(VM6PROXY, src.vm6proxy, 0o755, "sigmond-appliance/sigmond-vm6proxy"))
        elif notes is not None:
            notes.append(f"this release's sigmond-vm6proxy does not restrict the relay to local "
                         f"networks (no {VM6PROXY_FILTER} line); pm-align keeps this host's copy and "
                         f"never runs that one")
    if src.vm4relay is not None:
        if vm4relay_restricts(src.vm4relay):
            out.append(HostFile(VM4RELAY, src.vm4relay, 0o755, "sigmond-appliance/sigmond-vm4relay"))
        elif notes is not None:
            notes.append(f"this release's sigmond-vm4relay has no {VM4RELAY_FILTER} line; "
                         f"pm-align keeps this host's copy and never runs that one")
    # The satellite guard's host side: inert until the VM's own [link_schedule]
    # turns it on (follow_vm).  link.toml is written only where none exists,
    # so a hand-made one (AI6VN-1-PM, AI6VN-2-PM) stays as it is.
    for repo_path, dest, mode in LINK_FILES:
        if repo_path in src.link:
            out.append(HostFile(dest, src.link[repo_path], mode, f"sigmond/{repo_path}"))
    if "bin/sigmond-link" in src.link:
        out.append(HostFile(LINK_TOML, link_toml_text(vmid), 0o644, "pm-align", create_only=True))
    return out


def link_toml_text(vmid: int) -> bytes:
    return (f"# sigmond-link on this Proxmox host (written by pm-align).  It follows VM {int(vmid)}'s\n"
            "# [link_schedule] through the guest agent; only the host-only keys below stay the host's.\n"
            f"follow_vm = {int(vmid)}\n"
            "[link_schedule]\n"
            "# Host jobs that only reach the internet; skipped during a gap.\n"
            'gated_units = ["apt-daily.service", "apt-daily-upgrade.service"]\n').encode()


# -- the IPv6 relay (v3.72 #15) ----------------------------------------------
#
# The decoder VM is IPv4-only.  The host forwards its ports over IPv4 with
# iptables DNAT, which cannot cross address families, so sigmond-vm6proxy
# relays them over IPv6 in userspace.  Up to v3.71 only the IPv6-only gateway
# installed it; pm-align brings it to every host already in the field.

def vm6proxy_ports(text: str) -> list:
    """The ports the relay listens on, from the script's own PORTS line."""
    m = re.search(r'^PORTS="([^"]*)"', text, re.M)
    pairs = m.group(1).split() if m else list(VM6PROXY_PORTS)
    return [int(p.split(":", 1)[0]) for p in pairs if p.split(":", 1)[0].isdigit()]


def vm6proxy_restricts(body) -> bool:
    """True when this relay script carries the filter generation pm-align
    demands: the exact whole line VM6PROXY_FILTER=2.  Allow without Deny
    filters nothing, and every relay before the restriction (back to
    2afd8f0) writes socket units without Deny: running one would open ssh on
    2222 to the IPv6 internet (final review, 2026-10-15).  The Deny substring
    is not enough either: bee0083..314db67 carry it with a blanket fc00::/7
    in the allow list (re-review).  Nor is the manifest hash: ab22aeb's build
    recorded vm6proxy_sha256 for a script with no Deny."""
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    return VM6PROXY_FILTER_RE.search(body) is not None


def _vm6proxy_missing(root: Path, text: str) -> list:
    """Socket units that are not current: absent, or without IPAddressDeny=any.
    Without the allow-list drop-in every one counts, since then the units
    allow localhost and link-local alone and the host's own networks
    cannot reach the pages."""
    dropin = _under(root, VM6PROXY_DROPIN).exists()
    out = []
    for p in vm6proxy_ports(text):
        name = f"sigmond-vm6proxy@{p}.socket"
        try:
            ok = dropin and VM6PROXY_DENY in _under(root, f"/etc/systemd/system/{name}").read_text()
        except OSError:
            ok = False
        if not ok:
            out.append(name)
    return out


def _nat_rules(run) -> Optional[str]:
    """`iptables -t nat -S`, every chain; None when it cannot be read.  -w:
    wait for the xtables lock rather than misread a busy table."""
    try:
        r = run(["iptables", "-w", "-t", "nat", "-S"], capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    return (r.stdout or "") if r.returncode == 0 else None


def vm_dnat_target(run) -> Optional[str]:
    """The VM address the host's IPv4 DNAT rules send its ports to -- the
    same rules sigmond-check reads: in PREROUTING (before v3.72 #23) or in
    sigmond-vm4relay's SIGMOND-VM4 chain.  None when there is no such rule (a
    host whose VM sits on the LAN) or iptables cannot be read."""
    text = _nat_rules(run)
    if text is None:
        return None
    # The address most of the relay's port pairs go to: an operator's own
    # DNAT of one port to another host must not pass for the VM.
    score = {}
    for line in text.splitlines():
        if not (line.startswith("-A PREROUTING ") or line.startswith(f"-A {VM4RELAY_CHAIN} ")):
            continue
        m = re.search(r"--dport (\d+)\s(?:.*\s)?-j DNAT --to-destination (\d+\.\d+\.\d+\.\d+):(\d+)(?:\s|$)", line)
        if m and (m.group(1), m.group(3)) in VM4RELAY_PAIRS:
            score.setdefault(m.group(2), set()).add(m.group(1))
    if not score:
        return None
    return max(sorted(score), key=lambda ip: len(score[ip]))


def vm6proxy_step(root: Path, *, run, script_changed: bool = False) -> str:
    """Install the relay's units when any is missing, or when this apply
    wrote a new /usr/local/sbin/sigmond-vm6proxy (``script_changed``): the
    units then need the new script's text, e.g. the local-networks-only
    allow list (2026-10-15).  "current" when neither holds (nothing runs, so
    no socket is rewritten or restarted); "installed (...)", "skipped:
    <why>" or "failed: <why>".  Never raises.  The install itself rewrites
    only units whose text changed and restarts only those sockets."""
    try:
        text = _under(root, VM6PROXY).read_text()
    except OSError:
        return "skipped: no sigmond-vm6proxy on this host (this release does not carry it)"
    if _no_private_link(root):
        return f"skipped: no private link to the VM ({NO_PRIVATE_LINK})"
    missing = _vm6proxy_missing(root, text)
    if not missing and not script_changed:
        return "current"
    if not vm6proxy_restricts(text):
        return (f"refused: {VM6PROXY} on this host predates the local-networks-only "
                f"restriction (no {VM6PROXY_FILTER} line); running it could open the VM's ports, "
                f"ssh on 2222 included, to the IPv6 internet")
    # The VM is the vmbr1 peer.  Never an address read from DNAT rules: on
    # a host without the private link those are the operator's own.
    vm = _vm_from_interfaces(root)
    if vm is None:
        return f"refused: {NO_VM_ADDRESS}"
    try:
        # A minimal environment: nothing of the caller's (no PYTHON*, no test
        # hooks) reaches a script that runs as root.
        r = run([VM6PROXY, "install"], capture_output=True, text=True, timeout=120,
                env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C",
                     "SIGMOND_MGMT_VM": vm})
    except Exception as exc:
        return f"failed: raised {exc!r}"
    if r.returncode != 0:
        lines = [ln.strip() for ln in ((r.stdout or "") + (r.stderr or "")).splitlines() if ln.strip()]
        return f"failed: exit {r.returncode}: {' | '.join(lines[-2:]) or 'no output'}"
    why = (f"{len(missing)} unit(s) were missing" if missing
           else "the relay script changed")
    return f"installed ({why}; relays to {vm})"


def _apply_vm6proxy(root: Path, run, changes: list) -> None:
    """The relay step of --apply.  A failure warns and never fails --apply."""
    script_changed = any(c.file.path == VM6PROXY and c.state != "current" for c in changes)
    out = vm6proxy_step(root, run=run, script_changed=script_changed)
    if out.startswith("failed") or out.startswith("refused"):
        _say(f"  ipv6 relay: WARN - {out}")
        _say(f"  the VM's pages answer over IPv4 only until it installs; retry: "
             f"SIGMOND_MGMT_VM=<VM address> {VM6PROXY} install")
    elif out == "current":
        _say(f"  {VM6PROXY_CURRENT}")
    else:
        _say(f"  ipv6 relay: {out}")


# -- the IPv4 relay (v3.72 #23) ----------------------------------------------
#
# sigmond-vm4relay moves the VM's DNAT rules into SIGMOND-VM4, entered from the
# uplink only, for RFC 1918 and the prefixes an administrator lists in
# /etc/sigmond/vm4relay-allow.conf; its install also
# removes the five old unrestricted rules and comments out the post-up lines
# that would bring them back at boot.

def vm4relay_restricts(body) -> bool:
    """True when this script carries the exact whole line VM4RELAY_FILTER=2."""
    if isinstance(body, bytes):
        body = body.decode("utf-8", "replace")
    return VM4RELAY_FILTER_RE.search(body) is not None


def _vm4relay_live_state(text: str, vm: str) -> tuple:
    """(entered, old): whether PREROUTING jumps to SIGMOND-VM4, and how many
    of the five old unrestricted rules -- DNAT to ``vm`` -- are live."""
    entered = old = 0
    for line in text.splitlines():
        if line.startswith("-A PREROUTING ") and line.endswith(f" -j {VM4RELAY_CHAIN}"):
            entered = 1
        m = _VM4_OLD_RULE.match(line)
        if m and m.group(2) == vm and (m.group(1), m.group(3)) in VM4RELAY_PAIRS:
            old += 1
    return bool(entered), old


_VM4_OLD_LINE = re.compile(r"^\s*post-up iptables -t nat -C PREROUTING -p tcp --dport (\d+) -j DNAT "
                           r"--to-destination (\d{1,3}(?:\.\d{1,3}){3}):(\d+) 2>/dev/null \|\| "
                           r"iptables -t nat -A PREROUTING -p tcp --dport \1 -j DNAT "
                           r"--to-destination \2:\3\s*$")


def _vm4relay_old_lines(root: Path, vm: str) -> int:
    """How many of the old DNAT post-up lines to ``vm`` /etc/network/interfaces
    still carries (they put the unrestricted rules back at boot)."""
    try:
        text = _under(root, "/etc/network/interfaces").read_text(errors="replace")
    except OSError:
        return 0
    n = 0
    for line in text.splitlines():
        m = _VM4_OLD_LINE.match(line)
        if m and m.group(2) == vm and (m.group(1), m.group(3)) in VM4RELAY_PAIRS:
            n += 1
    return n


def _vm_from_interfaces(root: Path) -> Optional[str]:
    """The VM's address from the vmbr1 stanza in /etc/network/interfaces: a
    /29 since 2026-11 (room for a radiod-only VM at .3), a /30 on hosts
    installed before.  The host holds the link's first address, the decoder
    VM the second.  None when the file, the stanza or that address cannot be
    read, the prefix is neither, or the host's address is not the first of
    its network: the caller refuses then, never guesses."""
    try:
        text = _under(root, "/etc/network/interfaces").read_text(errors="replace")
    except OSError:
        return None
    m = re.search(r"^iface vmbr1 inet static\s*$(.*?)(?=^(?:iface|auto|allow-|source|mapping)\b|\Z)",
                  text, re.M | re.S)
    if not m:
        return None
    a = re.search(r"^\s*address\s+(\S+)\s*$", m.group(1), re.M)
    if not a:
        return None
    try:
        host = ipaddress.IPv4Interface(a.group(1))
    except ValueError:
        return None
    if host.network.prefixlen not in (29, 30) or int(host.ip) != int(host.network.network_address) + 1:
        return None
    return str(host.ip + 1)


def _guard_state(run) -> Optional[bool]:
    """True when mangle FORWARD's first rule leads into the v3.72 #24 guard
    and the guard holds exactly its three rules; None when iptables cannot be
    read.  The guard lives in mangle: it runs before filter FORWARD, where
    Tailscale and pve-firewall put their own rules."""
    try:
        r = run(["iptables", "-w", "-t", "mangle", "-S"], capture_output=True, text=True, timeout=30)
    except Exception:
        return None
    if r.returncode != 0:
        return None
    lines = (r.stdout or "").splitlines()
    fwd = [ln for ln in lines if ln.startswith("-A FORWARD ")]
    guard = tuple(ln for ln in lines if ln.startswith("-A SIGMOND-VM4F "))
    return (bool(fwd) and fwd[0] == VM4RELAY_FJUMP
            and sum(ln.endswith(" -j SIGMOND-VM4F") for ln in fwd) == 1
            and guard == VM4RELAY_GUARD)


def vm4relay_step(root: Path, *, run, script_changed: bool = False) -> str:
    """Run `sigmond-vm4relay install` when its units are missing, when this
    apply wrote a new script, when PREROUTING does not enter the chain, or
    when an old unrestricted rule is live.  "current" otherwise (nothing
    runs); "installed (...)", "skipped: <why>", "refused: <why>" or
    "failed: <why>".  Never raises."""
    try:
        text = _under(root, VM4RELAY).read_text()
    except OSError:
        return "skipped: no sigmond-vm4relay on this host (this release does not carry it)"
    if _no_private_link(root):
        return f"skipped: no private link to the VM ({NO_PRIVATE_LINK})"
    # The VM is the vmbr1 peer, never an address read from DNAT rules.
    vm = _vm_from_interfaces(root)
    if vm is None:
        return f"refused: {NO_VM_ADDRESS}"
    if _under(root, VM4RELAY_REMOVED).exists():
        nat = _nat_rules(run)
        old = _vm4relay_live_state(nat, vm)[1] if nat is not None else 0
        lines = _vm4relay_old_lines(root, vm)
        guarded = _guard_state(run)
        why = []
        if guarded is None:
            why.append("the mangle table cannot be read, so the FORWARD guard is unchecked")
        elif not guarded:
            why.append(f"FORWARD to the VM's link is not guarded (sudo {VM4RELAY} refresh "
                       f"puts the guard back)")
        if old or lines:
            why.append(f"{old} unrestricted DNAT rule(s) to {vm} are live and "
                       f"/etc/network/interfaces carries {lines} old DNAT post-up line(s) "
                       f"(sudo {VM4RELAY} install restricts them)")
        if why:
            return f"warn: removed by the operator ({VM4RELAY_REMOVED}), but " + "; and ".join(why)
        return (f"skipped: removed by the operator ({VM4RELAY_REMOVED}); "
                f"not reinstalled (sudo {VM4RELAY} install brings it back)")
    if not vm4relay_restricts(text):
        return (f"refused: {VM4RELAY} on this host has no {VM4RELAY_FILTER} line; "
                f"pm-align does not run it")
    nat = _nat_rules(run)
    if nat is None:
        return "failed: cannot read the nat table (iptables -t nat -S)"
    entered, old = _vm4relay_live_state(nat, vm)
    guarded = _guard_state(run)
    if guarded is None:
        return "failed: cannot read the mangle table (iptables -t mangle -S)"
    lines = _vm4relay_old_lines(root, vm)
    units_missing = [u for u in VM4RELAY_UNITS if not _under(root, u).exists()]
    why = []
    if old:
        why.append(f"{old} unrestricted DNAT rule(s) live")
    if lines:
        why.append(f"/etc/network/interfaces still carries {lines} old DNAT post-up line(s)")
    if not entered:
        why.append(f"PREROUTING does not enter {VM4RELAY_CHAIN}")
    if not guarded:
        why.append("FORWARD to the VM's link is not guarded")
    if units_missing:
        why.append(f"{len(units_missing)} unit(s) missing")
    if script_changed:
        why.append("the relay script changed")
    if not why:
        return "current"
    try:
        r = run([VM4RELAY, "install"], capture_output=True, text=True, timeout=120,
                env={"PATH": _RELAY_ENV_PATH, "LANG": "C", "SIGMOND_MGMT_VM": vm})
    except Exception as exc:
        return f"failed: raised {exc!r}"
    if r.returncode != 0:
        lines = [ln.strip() for ln in ((r.stdout or "") + (r.stderr or "")).splitlines() if ln.strip()]
        return f"failed: exit {r.returncode}: {' | '.join(lines[-2:]) or 'no output'}"
    return f"installed ({'; '.join(why)}; relays to {vm})"


def _apply_vm4relay(root: Path, run, changes: list) -> None:
    """The IPv4 relay step of --apply.  A failure warns and never fails --apply."""
    script_changed = any(c.file.path == VM4RELAY and c.state != "current" for c in changes)
    out = vm4relay_step(root, run=run, script_changed=script_changed)
    if out.startswith("warn"):
        _say(f"  ipv4 relay: WARN - {out[len('warn: '):]}")
    elif out.startswith("failed") or out.startswith("refused"):
        _say(f"  ipv4 relay: WARN - {out}")
        _say(f"  until it installs, the VM's ports keep their old IPv4 rules; retry: "
             f"SIGMOND_MGMT_VM=<VM address> {VM4RELAY} install")
    elif out == "current":
        _say(f"  ipv4 relay: PREROUTING enters {VM4RELAY_CHAIN}, FORWARD to the VM's link is "
             f"guarded, no unrestricted rule is live, and its units are present")
    else:
        _say(f"  ipv4 relay: {out}")


def _dry_run_vm4relay_note(root: Path, src: Sources) -> tuple:
    """(message, pending) for the dry-run IPv4 relay line, from files only (a
    dry run may not be root, and iptables needs root)."""
    try:
        on_host = _under(root, VM4RELAY).read_bytes()
    except OSError:
        on_host = None
    carried = src.vm4relay if src.vm4relay is not None and vm4relay_restricts(src.vm4relay) else None
    body = carried if carried is not None else on_host
    if body is None:
        return "ipv4 relay: this release does not carry sigmond-vm4relay", False
    if _no_private_link(root):
        return f"ipv4 relay: skipped: {NO_PRIVATE_LINK}", False
    if _under(root, VM4RELAY_REMOVED).exists():
        return "ipv4 relay: removed by the operator; not reinstalled", False
    if not vm4relay_restricts(body):
        return (f"ipv4 relay: WARN - {VM4RELAY} has no {VM4RELAY_FILTER} line; "
                f"--apply will not run it"), False
    vm = _vm_from_interfaces(root)
    if vm is None:
        return f"ipv4 relay: WARN - {NO_VM_ADDRESS}; --apply will not run it", False
    missing = [u for u in VM4RELAY_UNITS if not _under(root, u).exists()]
    changed = carried is not None and on_host != carried
    lines = _vm4relay_old_lines(root, vm)
    if missing or changed or lines:
        extra = (f"; /etc/network/interfaces still carries {lines} old DNAT post-up line(s)"
                 if lines else "")
        return (f"ipv4 relay: --apply would install it ({VM4RELAY} install: the VM's ports "
                f"from the station's own network only, the old unrestricted rules removed{extra})"), True
    return ("ipv4 relay: units present; --apply checks the live rules (it needs root)"), False


def _dry_run_vm6proxy_note(root: Path, src: Sources) -> tuple:
    """(message, pending) for the dry-run relay line.  Reads files only: a dry
    run may not be root, and iptables needs root."""
    try:
        on_host = _under(root, VM6PROXY).read_bytes()
    except OSError:
        on_host = None
    # The script --apply would leave on the host: the release's when it
    # restricts, else the host's own (desired_files never carries one that
    # does not).
    carried = src.vm6proxy if src.vm6proxy is not None and vm6proxy_restricts(src.vm6proxy) else None
    body = carried if carried is not None else on_host
    if body is None:
        return "ipv6 relay: this release does not carry sigmond-vm6proxy", False
    text = body.decode("utf-8", "replace")
    missing = _vm6proxy_missing(root, text)
    changed = carried is not None and on_host is not None and on_host != carried
    if not missing and not changed:
        return VM6PROXY_CURRENT, False
    if not vm6proxy_restricts(text):
        return (f"ipv6 relay: WARN - {VM6PROXY} predates the local-networks-only restriction; "
                f"--apply will not run it"), False
    if _no_private_link(root):
        return f"ipv6 relay: skipped: {NO_PRIVATE_LINK}", False
    if not missing:
        return (f"ipv6 relay: --apply would re-run install (the relay script changed, "
                f"so its units may too: {VM6PROXY} install)"), True
    return (f"ipv6 relay: --apply would install it ({len(missing)} of "
            f"{len(vm6proxy_ports(text))} units missing: {VM6PROXY} install)"), True


def _under(root: Path, path: str) -> Path:
    return Path(root) / path.lstrip("/")


def plan_files(desired: list, root: Path) -> list:
    out = []
    for f in desired:
        p = _under(root, f.path)
        try:
            state = "current" if f.create_only or p.read_bytes() == f.content else "changed"
            if f.create_only:
                p.stat()
        except FileNotFoundError:
            state = "missing"
        out.append(Change(f, state))
    return out


def host_vmid(root: Path) -> int:
    """The decoder VM's id, from the existing ssh relay unit (every host since
    v3.3x has it); 100, the v3 convention, when it cannot be read."""
    p = _under(root, "/etc/systemd/system/sigmond-vm-ssh-relay@.service")
    try:
        m = re.search(r"^Environment=SIGMOND_VMID=(\d+)\s*$", p.read_text(), re.M)
        if m:
            return int(m.group(1))
    except OSError:
        pass
    return 100


def topology_note(root: Path) -> Optional[str]:
    try:
        text = _under(root, "/etc/network/interfaces").read_text()
    except OSError:
        return None
    if re.search(r"^\s*(auto|iface)\s+vmbr1\b", text, re.M):
        return None
    return ("the decoder VM sits on the LAN (pre-v3.4x topology); current installs put it "
            "behind the host on vmbr1 — pm-align does not move it (a reinstall-class change)")


def apply_files(changes: list, root: Path, backup_dir: Path) -> list:
    """Write every changed or missing file: the old bytes to ``backup_dir``
    first (same relative path), then the new ones via a temp file and
    os.replace, so a reader never sees half a file."""
    written = []
    for ch in changes:
        if ch.state == "current":
            continue
        dest = _under(root, ch.file.path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            bk = _under(backup_dir, ch.file.path)
            bk.parent.mkdir(parents=True, exist_ok=True)
            bk.write_bytes(dest.read_bytes())
        tmp = dest.with_name(dest.name + ".pm-align-new")
        tmp.write_bytes(ch.file.content)
        os.chmod(tmp, ch.file.mode)
        os.replace(tmp, dest)
        written.append(ch.file.path)
    return written


def enable_new_relays(changes: list, *, run) -> list:
    """daemon-reload once any unit changed; then enable --now each relay
    socket, and pm-storage's timer, that did not exist before, and enable
    (not --now) pm-memory-boot: run on the spot it would queue a resize on a
    running VM.  A unit that already existed keeps its state — --rac-off may
    have stopped a socket on purpose, and an operator may have stopped
    pm-storage."""
    units = [c for c in changes if c.state != "current"
             and c.file.path.startswith("/etc/systemd/system/")]
    if not units:
        return []
    run(["systemctl", "daemon-reload"], capture_output=True, text=True, timeout=60)
    enabled = []
    for c in units:
        name = Path(c.file.path).name
        if c.state == "missing" and name == "pm-memory-boot.service":
            r = run(["systemctl", "enable", name], capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                enabled.append(name)
            else:
                _say(f"  WARN: systemctl enable {name} failed: {(r.stderr or '').strip()}")
            continue
        if c.state == "missing" and (name == "pm-storage.timer" or name in LINK_TIMERS or (
                name.startswith("sigmond-vm-") and name.endswith("-relay.socket"))):
            r = run(["systemctl", "enable", "--now", name], capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                enabled.append(name)
            else:
                _say(f"  WARN: systemctl enable --now {name} failed: {(r.stderr or '').strip()}")
    return enabled


def write_record(root: Path, rel: Release, written: list, now: str, *, tunnel: str = "n/a") -> Path:
    """``tunnel`` is the tunnel step's outcome as known AT WRITE TIME:
    "pending" when --apply is about to launch it, "n/a" when there is
    nothing to launch, "refused" when the plan itself was invalid.  The
    real outcome (applied/rolled-back/failed/...), known only after the
    detached step runs, is merged in later by _merge_tunnel_result --
    write_record must never claim it up front."""
    p = _under(root, RECORD)
    p.parent.mkdir(parents=True, exist_ok=True)
    doc = {"release": rel.tag, "appliance_commit": rel.appliance_commit,
           "wizard_commit": rel.wizard_commit, "at": now, "files_written": written,
           "tunnel": tunnel}
    # A candidate says so; a blessed alignment writes the record afresh,
    # so the mark leaves with the next blessed run.
    if rel.candidate:
        doc["candidate"] = True
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    os.replace(tmp, p)
    return p


def _merge_tunnel_result(root: Path, outcome: str, *, run) -> None:
    """Merge {"tunnel": outcome} into the existing alignment record, if
    any, and re-push it to the VM.  Called after --tunnel-step writes
    TUNNEL_RESULT.  Entirely informational: a missing record, an
    unparsable one, or a push failure must never affect --tunnel-step's
    own exit code."""
    p = _under(root, RECORD)
    try:
        doc = json.loads(p.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(doc, dict):
        return
    doc["tunnel"] = outcome
    tmp = p.with_name(p.name + ".tmp")
    try:
        tmp.write_text(json.dumps(doc, indent=2) + "\n")
        os.replace(tmp, p)
    except OSError as exc:
        # --tunnel-step has already written TUNNEL_RESULT by the time this
        # runs (main() writes it first) -- that IS the real outcome; this
        # merge into the record is a courtesy copy, and an OSError here
        # (e.g. a permissions hiccup, a full filesystem) must never crash
        # --tunnel-step out from under the outcome it already landed.
        _say(f"  WARN: could not update {RECORD} with the tunnel outcome: {exc!r}")
        return
    try:
        push_record(p, host_vmid(root), run=run)
    except BaseException:
        pass


def push_record(record_path: Path, vmid: int, *, run) -> bool:
    """Copy the host record into the VM at the same path, via the guest
    agent (the way the wizard stamps the version, sigmond-wizard.sh:985).

    The record on the HOST (``record_path``, already written by
    ``write_record``) is what --apply and --status report from; this is
    only a courtesy copy for ``smd align`` to read on the VM side. A
    wedged or absent guest agent must never raise here in a way that
    ``_apply_record_push`` cannot turn into an informational line --
    this function itself only reports what the agent actually said."""
    b64 = base64.b64encode(record_path.read_bytes()).decode()
    cmd = (f"mkdir -p /etc/sigmond-appliance && echo {b64} | base64 -d "
           f"> {RECORD}.tmp && mv {RECORD}.tmp {RECORD}")
    argv = ["qm", "guest", "exec", str(vmid), "--timeout", "30", "--", "bash", "-lc", cmd]
    r = run(argv, capture_output=True, text=True, timeout=60)
    # One reset before the verdict: a deaf agent hears again at once, and
    # nothing inside the VM restarts.
    if r.returncode != 0 and "guest agent is not running" in (r.stderr or "") \
            and _qga_reset(vmid):
        _note_reset("pm-align")
        r = run(argv, capture_output=True, text=True, timeout=60)
    return r.returncode == 0 and re.search(r'"exitcode"\s*:\s*0\b', r.stdout or "") is not None


def _qga_reset(vmid) -> bool:
    """One parser reset for the VM's guest agent; True when it answered."""
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(4)
            s.connect(f"{QGA_DIR}/{vmid}.qga")
            s.sendall(QGA_RESET)
            # The agent may answer in pieces (an error for the stray byte, the
            # byte, then the sync's answer): read until 4242 arrives or the
            # one overall deadline passes.
            end, got = time.monotonic() + 4, b""
            while b"4242" not in got:
                left = end - time.monotonic()
                if left <= 0:
                    return False
                s.settimeout(left)
                data = s.recv(4096)
                if not data:
                    return False
                got += data
            return True
    except OSError:
        return False


def _note_reset(who: str) -> None:
    """Leave the one line a reset that worked leaves.  Never raises."""
    try:
        os.makedirs(os.path.dirname(QGA_NOTE), exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(QGA_NOTE, "w", encoding="ascii") as fh:
            fh.write(f"{stamp} {who}\n")
    except OSError:
        pass


def _apply_record_push(record: Path, vmid: int, *, run) -> str:
    """"yes" or "no — <why>" for --apply's informational VM-copy line.

    Never raises and never signals failure back to the caller: the
    record on the host is what matters (already written before this
    runs); a guest agent that is wedged, absent, or on a VM that isn't
    up yet must not turn into a failed --apply."""
    try:
        ok = push_record(record, vmid, run=run)
    except BaseException as exc:
        return f"no — raised {exc!r}"
    return "yes" if ok else "no — the guest agent did not confirm the copy"


_PROXY_NAME_RE = re.compile(r'^name\s*=\s*"([^"]+)"\s*$', re.M)


def declared_proxies(toml_text: str) -> list:
    return _PROXY_NAME_RE.findall(toml_text)


def _remote_ports(toml_text: str) -> dict:
    """{proxy name: remotePort} by reading each [[proxies]] block in order.

    Uses the SAME name regex as ``declared_proxies`` (``_PROXY_NAME_RE``) --
    they used to disagree (this one had no end anchor), so a name line with
    trailing text was seen by one parser and not the other."""
    out, name = {}, None
    for line in toml_text.splitlines():
        m = _PROXY_NAME_RE.match(line)
        if m:
            name = m.group(1)
        m = re.match(r'^remotePort\s*=\s*(\d+)', line)
        if m and name:
            out[name] = int(m.group(1))
            name = None
    return out


def _check_proxy_names_agree(toml_text: str) -> Optional[str]:
    """None if the two parsers agree on a non-empty set that includes a
    -vm-ssh proxy; otherwise a detail string naming the disagreement, for
    tunnel_apply to refuse on before writing anything."""
    declared = set(declared_proxies(toml_text))
    ported = set(_remote_ports(toml_text))
    if declared == ported and declared and any(n.endswith("-vm-ssh") for n in declared):
        return None
    return (f"{FRPC_TOML} proxy names disagree between declared_proxies "
            f"{sorted(declared)} and _remote_ports {sorted(ported)} — refused")


def tunnel_plan(toml_text: str, rac_marker: Optional[str]):
    """(new text, [names added]).  The RAC number is the marker's, and must
    agree with the vm-ssh proxy's remotePort − 35800; without a marker the
    port decides.  Only a missing vm-station / vm-gmag / vm-carrier block is appended."""
    ports = _remote_ports(toml_text)
    ssh = next(((n, p) for n, p in ports.items() if n.endswith("-vm-ssh")), None)
    if ssh is None:
        raise PmAlignError(f"{FRPC_TOML} declares no -vm-ssh proxy — not a sigmond host tunnel")
    site = ssh[0][: -len("-vm-ssh")]
    from_port = ssh[1] - BANDS["vm-ssh"]
    rac = from_port
    if rac_marker and rac_marker.strip():
        try:
            rac = int(rac_marker.strip())
        except ValueError as exc:
            raise PmAlignError(f"{RAC_NUMBER_FILE} contains a non-integer RAC number "
                               f"{rac_marker.strip()!r}") from exc
        if rac != from_port:
            raise PmAlignError(f"RAC number {rac} (rac-number) disagrees with the vm-ssh port "
                               f"{ssh[1]} (RAC {from_port}) — refused")
    names = set(declared_proxies(toml_text))
    added, blocks = [], []
    for ch in ("vm-station", "vm-gmag", "vm-carrier"):
        name = f"{site}-{ch}"
        if name in names:
            continue
        added.append(name)
        blocks.append(f'\n[[proxies]]\nname = "{name}"\ntype = "tcp"\nlocalIP = "127.0.0.1"\n'
                      f'localPort = {LOCAL[ch]}\nremotePort = {BANDS[ch] + rac}\n')
    if not added:
        return toml_text, []
    text = toml_text if toml_text.endswith("\n") else toml_text + "\n"
    return text + "".join(blocks), added


def proxies_running(api_json: str, user: str, names) -> bool:
    try:
        doc = json.loads(api_json or "{}")
    except ValueError:
        return False
    names = list(names)
    if not names:
        return False
    status = {p.get("name"): p.get("status") for p in doc.get("tcp", [])}
    return all(status.get(f"{user}.{n}") == "running" for n in names)


def _fetch_status() -> str:
    try:
        with urllib.request.urlopen(FRPC_API, timeout=5) as r:
            return r.read().decode()
    except Exception:
        # Any transient failure (connection, a truncated/invalid HTTP
        # response, undecodable bytes) reads as "not running yet", never
        # as an exception a caller must handle.
        return ""


def _wait_running(user, names, *, fetch_status, sleep, wait_s) -> bool:
    deadline = wait_s
    while True:
        if proxies_running(fetch_status(), user, names):
            return True
        if deadline <= 0:
            return False
        sleep(5)
        deadline -= 5


def _read_rac_marker(root: Path) -> Optional[str]:
    try:
        return _under(root, RAC_NUMBER_FILE).read_text()
    except OSError:
        return None


_ROLLBACK_ATTEMPTS = 4          # the first attempt, then up to 3 retries


def _rollback(path: Path, backup: Path, old_names: list, user: str, run, fetch_status,
             sleep, wait_s: int, reason: str) -> dict:
    """Restore the previous config and restart, tolerating a second failure
    at each step so it can never mask ``reason`` (the first failure) and a
    second exception can never skip the restore that follows it.  Called
    only once the live file has already been swapped to the new
    (unconfirmed) config, so every path here ends in either "rolled-back"
    (old tunnel back and running) or "failed" (needs hands).

    frpc's loginFailExit defaults true, so the FIRST login after a restart
    can itself fail even on a config that is fine -- one restart+wait is
    not reliable.  If the wait comes back False (not raised), the restart
    is retried up to _ROLLBACK_ATTEMPTS - 1 more times, each attempt
    guarded exactly like the first: any raised exception (restart or
    check) still returns "failed" immediately, never looping past it."""
    try:
        os.replace(backup, path)
    except BaseException as exc:
        return {"outcome": "failed",
                "detail": f"{reason}; restoring the previous config raised {exc!r} — needs hands"}
    for attempt in range(1, _ROLLBACK_ATTEMPTS + 1):
        try:
            run(["systemctl", "restart", RAC_UNIT], capture_output=True, text=True, timeout=60)
        except BaseException as exc:
            return {"outcome": "failed",
                    "detail": f"{reason}; previous config restored but the restart raised {exc!r} — "
                              "needs hands"}
        try:
            up = _wait_running(user, old_names, fetch_status=fetch_status, sleep=sleep,
                               wait_s=wait_s)
        except BaseException as exc:
            return {"outcome": "failed",
                    "detail": f"{reason}; previous config restored but checking it raised {exc!r} — "
                              "needs hands"}
        if up:
            return {"outcome": "rolled-back",
                    "detail": f"{reason}; previous tunnel restored and running"}
    return {"outcome": "failed",
            "detail": f"{reason}; previous tunnel restored but NOT all running after "
                      f"{_ROLLBACK_ATTEMPTS} attempts — needs hands"}


def _write_private(path: Path, text: str) -> None:
    """Write ``text`` to ``path``, ending at mode 0o600 -- a
    write_text()-then-chmod pattern briefly creates the file at the
    process's (umask-masked) default mode first, which for the frpc config
    (it carries an auth token in ``user``) is a real, if brief, window of
    exposure.  ``os.open``'s mode only applies when it CREATES the file, so
    a pre-existing file at a wider mode (e.g. left over at 0o644) would
    keep it; the explicit fchmod narrows that case too."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "w") as f:
        f.write(text)


def tunnel_apply(root: Path, *, run, fetch_status=_fetch_status, sleep=time.sleep,
                 wait_s: int = 90) -> dict:
    """Add the missing channels to the host tunnel, or leave it exactly as it was.

    In order: (a) refuse to touch a tunnel the operator switched off
    (``sigmond-setup --rac-off`` disables the unit but keeps the config);
    (b) refuse unless every currently-declared proxy is already running —
    installing on top of an already-broken tunnel would misattribute the
    break; (c) plan, verify with frpc, then install, restart, and require
    EVERY declared proxy "running" within ``wait_s`` — guaranteed rollback:
    from the install onward, any exception (the rename itself, a raised
    restart, a raised status fetch, a decode failure) is treated exactly
    like "didn't come up" and drives the same restore-and-recheck path, so
    the live file is never left on an unconfirmed config and no exception
    ever escapes this function once the backup has been written."""
    path = _under(root, FRPC_TOML)
    old = path.read_text()

    # (a) active check
    r = run(["systemctl", "is-active", RAC_UNIT], capture_output=True, text=True, timeout=30)
    if (getattr(r, "stdout", "") or "").strip() != "active":
        return {"outcome": "skipped", "detail": "tunnel is off — not changed"}

    m = re.search(r'^user\s*=\s*"([^"]*)"', old, re.M)
    if not m:
        return {"outcome": "failed", "detail": f"{FRPC_TOML} declares no user — cannot verify proxies"}
    user = m.group(1)
    mismatch = _check_proxy_names_agree(old)
    if mismatch:
        return {"outcome": "failed", "detail": mismatch}
    old_names = declared_proxies(old)

    # (b) baseline check
    if not proxies_running(fetch_status(), user, old_names):
        return {"outcome": "failed", "detail": "tunnel not fully up before the change — refused"}

    # (c) plan / verify / install / restart / wait, with guaranteed rollback
    new, added = tunnel_plan(old, _read_rac_marker(root))
    if not added:
        return {"outcome": "current", "detail": "every channel already declared"}
    cand = path.with_name(path.name + ".pm-align-new")
    _write_private(cand, new)
    rv = run([FRPC, "verify", "-c", str(cand)], capture_output=True, text=True, timeout=30)
    if rv.returncode != 0:
        cand.unlink()
        return {"outcome": "failed", "detail": f"frpc verify refused: {(rv.stderr or rv.stdout).strip()}"}
    backup = path.with_name(path.name + ".pm-align-prev")
    _write_private(backup, old)
    try:
        os.replace(cand, path)
        run(["systemctl", "restart", RAC_UNIT], capture_output=True, text=True, timeout=60)
        if _wait_running(user, declared_proxies(new), fetch_status=fetch_status, sleep=sleep,
                         wait_s=wait_s):
            return {"outcome": "applied", "detail": f"added {', '.join(added)}; every channel running"}
        reason = f"{', '.join(added)} did not come up"
    except BaseException as exc:
        reason = f"installing {', '.join(added)} raised {exc!r}"
        # If the rename itself is what failed, cand is still sitting there
        # (os.replace is atomic: it either completes or leaves both files
        # exactly as before) — clean up the litter. Restoring the backup
        # below is harmless either way: when the install never happened,
        # path already holds `old`, and backup holds those same bytes.
        try:
            if cand.exists():
                cand.unlink()
        except OSError:
            pass
    return _rollback(path, backup, old_names, user, run, fetch_status, sleep, wait_s, reason)


def write_tunnel_result(root: Path, out: dict, now: str) -> Path:
    p = _under(root, TUNNEL_RESULT)
    p.parent.mkdir(parents=True, exist_ok=True)
    doc = dict(out)
    doc["at"] = now
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(doc, indent=2) + "\n")
    os.replace(tmp, p)
    return p


def heartbeat_args(root: Path, *, opt_in: bool, vmid: int, dest: Optional[str]):
    """Arguments for the release's pm-heartbeat-setup.sh, or None to skip.

    Configured before: re-run with its own station and destination (the
    setup script is idempotent and keeps its key) -- ``opt_in``/``dest``
    are then irrelevant, they only steer the never-configured path.  Never
    configured: only with --heartbeat, as the wizard asks first; the
    station is the configured reporter plus "-pm" (sigmond-wizard.sh:941)."""
    cfg = _under(root, HB_CONFIG)
    if cfg.exists():
        try:
            doc = tomllib.loads(cfg.read_text())
        except tomllib.TOMLDecodeError as exc:
            raise PmAlignError(f"{HB_CONFIG} is not valid TOML: {exc}")
        missing = [k for k in HB_REQUIRED_KEYS if doc.get(k) in (None, "")]
        if missing:
            raise PmAlignError(f"{HB_CONFIG} is missing required key(s): {', '.join(missing)}")
        key_path = doc.get("key_path", HB_KEY_PATH)
        if key_path != HB_KEY_PATH:
            raise PmAlignError(f"{HB_CONFIG} key_path is {key_path!r}, not {HB_KEY_PATH!r} — "
                               "re-running with a different key would silently de-authorize "
                               "this host on the fleetboard server")
        args = ["--station", str(doc["station"]), "--vmid", str(doc["vmid"]),
                "--dest-host", str(doc["dest_host"]), "--dest-port", str(doc.get("dest_port", 22))]
        if doc.get("expect_cat") is True:
            args.append("--expect-cat")
        return args
    if not opt_in:
        return None
    try:
        reporter = _under(root, "/etc/sigmond-appliance/.configured").read_text().split()[0]
    except (OSError, IndexError):
        raise PmAlignError("--heartbeat: no configured reporter in "
                           "/etc/sigmond-appliance/.configured — run sigmond-setup first")
    host, port = (dest.rsplit(":", 1) if dest else HB_DEFAULT)
    return ["--station", f"{reporter}-pm", "--vmid", str(vmid),
            "--dest-host", host, "--dest-port", str(port)]


def heartbeat_step(root: Path, src: Sources, argv_tail: list, *, run, tmpdir: Path) -> str:
    """Stage the release's heartbeat files in ``tmpdir`` (the setup script
    installs from its own directory) and run its setup.  ``tmpdir`` is the
    caller's to create and remove; this function only writes into it."""
    tmpdir.mkdir(parents=True, exist_ok=True)
    for name in HB_FILES:
        if name not in src.proxmox:
            return f"skipped: the release carries no {name}"
        p = tmpdir / name
        p.write_bytes(src.proxmox[name])
        os.chmod(p, 0o755 if name.endswith((".sh", ".py")) else 0o644)
    for name in HB_OPTIONAL_FILES:
        if name in src.proxmox:
            p = tmpdir / name
            p.write_bytes(src.proxmox[name])
            os.chmod(p, 0o755 if name.endswith((".sh", ".py")) else 0o644)
    existed = _under(root, HB_CONFIG).exists()
    r = run([str(tmpdir / "pm-heartbeat-setup.sh"), *argv_tail],
            capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:]
        return f"failed: {tail[0] if tail else 'exit ' + str(r.returncode)}"
    return "re-run" if existed else "set up"


def _can_pair(wizard: str) -> bool:
    """True when this wizard text carries the `--pair-vm` branch (v3.71 on);
    a comment that merely mentions the flag does not count."""
    return f"    {PAIR_FLAG})" in wizard


def _no_private_link(root: Path) -> bool:
    """True on a host whose decoder VM sits on the LAN (the pre-v3.4x layout):
    the pairing needs the host's private /30 link to the VM, so it can never
    pair there."""
    return topology_note(root) is not None


def pairing_step(root: Path, *, run, warn=None) -> str:
    """Pair the decoder VM with this host, or re-assert the pairing, by
    running the installed wizard's own `--pair-vm` (sigmond
    tasks/plan-remote-access.md section 2).  The VM then holds one key that
    can run one script here, and its operator can type `smd remote off`.

    "paired", only when the wizard's last line says `paired: `;
    "skipped: <why>" when the installed wizard predates v3.71, when this host
    has no private link to its VM, or when another run holds the pairing's
    lock and does the work; or "failed: <why>": the wizard's last line
    (and, when that line is not its `NOT paired:` answer, the last line of its
    stderr), or `unexpected answer: ...` for an exit 0 that never said paired.
    Before it starts the wizard, which can run some minutes with its output
    captured, it prints one line saying so.  The wizard may print `WARN: <text>`
    before its answer (its re-assertion units did not start): `warn(text)`
    receives each one.  Never raises for a wizard that ran."""
    try:
        text = _under(root, SETUP).read_text()
    except OSError:
        return "skipped: no sigmond-setup on this host"
    if not _can_pair(text):
        return "skipped: this release's wizard cannot pair (it predates v3.71)"
    if _no_private_link(root):
        return f"skipped: {NO_PRIVATE_LINK}"
    _say(f"  pairing: running {SETUP} {PAIR_FLAG} (it can take some minutes)")
    r = run([SETUP, PAIR_FLAG], capture_output=True, text=True, timeout=900)
    out = [ln for ln in (r.stdout or "").splitlines() if ln.strip()]
    err = [ln for ln in (r.stderr or "").splitlines() if ln.strip()]
    last = out[-1] if out else ""
    if warn is not None:
        for line in out:
            _, found, why = line.partition("WARN: ")
            if found:
                warn(why.strip())
    if r.returncode == 0:
        if "another pairing is running" in last:
            return "skipped: another pairing is running on this host; it does the work"
        if "paired: " in last and "NOT paired" not in last:
            return "paired"
        return f"failed: unexpected answer: {last.strip() or 'no output'}"
    why = last.strip()
    if err and "NOT paired:" not in last:
        why = f"{why} | {err[-1].strip()}" if why else err[-1].strip()
    return f"failed: {why or 'exit ' + str(r.returncode)}"


def _apply_pairing(root: Path, run) -> int:
    """The pairing step of --apply.  A failure is a WARN and makes --apply's
    exit code 1; it never stops the heartbeat and tunnel steps that follow.
    A WARN the wizard printed shows beside the outcome and changes nothing.
    A KeyboardInterrupt passes through: the admin who presses Ctrl-C here
    stops --apply, and neither the heartbeat step nor the tunnel step runs."""
    def warn(text):
        _say(f"  pairing: WARN — {text}")

    try:
        out = pairing_step(root, run=run, warn=warn)
    except Exception as exc:
        out = f"failed: raised {exc!r}"
    if out.startswith("failed"):
        warn(out)
        _say(f"  until it pairs, `smd remote` in the VM cannot reach this host; retry: {SETUP} {PAIR_FLAG}")
        return 1
    if out == "paired":
        _say("  pairing: the decoder VM can run smd remote on, smd remote off and smd remote status")
    else:
        _say(f"  pairing: {out}")
    return 0


def _say(msg=""):
    print(msg, flush=True)


def _launch_tunnel_step(root: Path, run) -> int:
    """Launch ``--tunnel-step`` detached via systemd-run so it (and the frpc
    restart it may do) survives this ssh session dropping.  Runs from the
    just-installed /usr/local/sbin/pm-align when the file step wrote one,
    else this process's own script.  Returns the rc to propagate from
    --apply: 0 if launched, 1 if systemd-run itself failed."""
    installed = _under(root, "/usr/local/sbin/pm-align")
    script = installed if installed.exists() else Path(__file__).resolve()
    r = run(["systemd-run", "--unit", "pm-align-tunnel", "--collect", "--quiet",
             sys.executable, str(script), "--tunnel-step"],
            capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        _say(f"  tunnel: systemd-run failed: {(r.stderr or r.stdout or '').strip()}")
        return 1
    return 0


def _tunnel_decision(root: Path):
    """(kind, added, note) -- the single read of what the tunnel step would
    do, shared by the dry-run note, --apply's tunnel step, and the record's
    `tunnel` field so all three agree:
      "absent"  -- no host tunnel configured
      "refused" -- tunnel_plan raised (e.g. a RAC-number disagreement);
                   ``note`` is the PmAlignError text
      "current" -- every channel already declared
      "pending" -- ``added`` lists the channels a launch would install
    """
    tpath = _under(root, FRPC_TOML)
    if not tpath.exists():
        return "absent", [], None
    try:
        _, added = tunnel_plan(tpath.read_text(), _read_rac_marker(root))
    except PmAlignError as exc:
        return "refused", [], str(exc)
    if tpath.is_symlink():
        # Multi-gateway layout: frpc-host.toml points at the wizard's
        # frpc-host-<gw>.toml, and tunnel_apply skips it (the legacy unit is
        # inactive), so a missing vm-carrier could never be installed here and
        # would read "pending" forever.  The next wizard registration writes it.
        carrier = f"-{CARRIER_CHANNEL}"
        deferred = [n for n in added if n.endswith(carrier)]
        added = [n for n in added if not n.endswith(carrier)]
        if deferred and not added:
            return "current", [], f"{CARRIER_CHANNEL} arrives with the next wizard registration"
    if not added:
        return "current", [], None
    return "pending", added, None


_TUNNEL_RECORD_VALUE = {"absent": "n/a", "current": "n/a", "refused": "refused", "pending": "pending"}


def _apply_tunnel(root: Path, run) -> int:
    """The tunnel step of --apply: skip if there's no host tunnel, refuse if
    the plan disagrees with the RAC number, else launch it detached."""
    kind, added, note = _tunnel_decision(root)
    if kind == "absent":
        _say("  tunnel: no host tunnel configured — skipped")
        return 0
    if kind == "refused":
        _say(f"  tunnel: REFUSED — {note}")
        return 0
    if kind == "current":
        _say("  tunnel: every channel declared")
        if note:
            _say(f"  tunnel: info — {note}")
        return 0
    tres = _under(root, TUNNEL_RESULT)
    if tres.exists():
        try:
            os.replace(tres, tres.with_name(tres.name + ".prev"))
        except OSError as exc:
            _say(f"  WARN: could not move aside the stale {TUNNEL_RESULT}: {exc!r} — continuing")
    rc = _launch_tunnel_step(root, run)
    if rc == 0:
        _say("  tunnel: adding " + ", ".join(added) + " — running detached (pm-align-tunnel).")
        _say("  This ssh session may drop while the tunnel restarts. Reconnect in ~5 minutes "
             "(longer if it rolls back), then: pm-align --status")
    else:
        # write_record already stamped "pending" for this apply (the record
        # is written before this function runs) -- the launch itself never
        # happened, so leaving "pending" would misreport a launch in flight
        # forever. Merge the real outcome in, the same informational path
        # --tunnel-step uses once it finishes.
        _merge_tunnel_result(root, "launch-failed", run=run)
    return rc


def _apply_heartbeat(root: Path, src: Sources, *, run, vmid: int, opt_in: bool,
                     dest: Optional[str]) -> int:
    """The heartbeat step of --apply: skip when never configured and not
    opted in, else stage the release's own setup script into a scratch
    dir (removed after, success or failure) and run it.  A "failed: ..."
    result is a WARN and makes --apply's exit code 1; "skipped: ..." (the
    release carries no heartbeat files) is informational only -- neither
    stops the tunnel step that follows."""
    try:
        hb = heartbeat_args(root, opt_in=opt_in, vmid=vmid, dest=dest)
    except PmAlignError as exc:
        _say(f"  heartbeat: REFUSED — {exc}")
        return 1
    if hb is None:
        _say("  heartbeat: not set up — add --heartbeat to set it up")
        return 0
    tmpdir = Path(tempfile.mkdtemp(prefix="pm-align-hb-"))
    try:
        out = heartbeat_step(root, src, hb, run=run, tmpdir=tmpdir)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    if out.startswith("failed"):
        _say(f"  heartbeat: WARN — {out}")
        return 1
    _say(f"  heartbeat: {out}")
    if out == "set up":
        pub = _under(root, "/etc/pm-heartbeat/id_ed25519.pub")
        try:
            _say(f"  heartbeat pubkey: {pub.read_text().strip()}")
        except OSError:
            pass
        _say("  authorize it on the fleetboard server (server/heartbeat/authorize-stations.sh)")
    return 0


SELF_PATH = "/usr/local/sbin/pm-align"


def _self_change(changes: list) -> Optional["Change"]:
    """The refresh of pm-align itself, if this run would write one."""
    return next((c for c in changes if c.file.path == SELF_PATH and c.state != "current"), None)


def _hand_off(mine: "Change", root: Path, run, now, argv: list) -> int:
    """--apply when the release carries a different pm-align: write that file
    alone (backed up like any other), then run it with the same arguments and
    return its exit.  The old code never plans the rest -- it would miss what
    only the new code knows (B4, 2026-12-05: the vm-carrier relay, with the
    host recorded as aligned anyway).  HANDOFF_ENV stops a second handoff."""
    backup_dir = _under(root, f"{BACKUP_BASE}/{now.strftime('%Y%m%dT%H%M%SZ')}")
    for path in apply_files([mine], root, backup_dir):
        _say(f"  wrote {path}")
    _say(f"  backup: {backup_dir}")
    me = _under(root, SELF_PATH)
    _say(f"  pm-align replaced itself: the new code finishes the run ({me})")
    r = run([sys.executable, str(me), *argv], env=dict(os.environ, **{HANDOFF_ENV: "1"}))
    return r.returncode


def _do_apply(changes: list, rel: Release, root: Path, run, now, *, src: Sources, vmid: int,
             heartbeat_opt_in: bool, heartbeat_dest: Optional[str]) -> int:
    """The --apply steps, in order: files, relays, record, push to VM,
    the decoder memory cap, pairing, heartbeat, then the tunnel launch LAST (it may drop the
    operator's ssh session)."""
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    backup_dir = _under(root, f"{BACKUP_BASE}/{stamp}")
    written = apply_files(changes, root, backup_dir)
    enable_new_relays(changes, run=run)
    _apply_vm4relay(root, run, changes)
    _apply_vm6proxy(root, run, changes)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    tunnel_kind, _, _ = _tunnel_decision(root)
    record = write_record(root, rel, written, now_iso, tunnel=_TUNNEL_RECORD_VALUE[tunnel_kind])
    for path in written:
        _say(f"  wrote {path}")
    _say(f"  backup: {backup_dir}")
    _say(f"  record: {record}" + (f" (marks {label(rel)})" if rel.candidate else ""))
    # Always push, even when nothing above changed and the record already
    # existed -- the VM may have been reinstalled since the last alignment.
    _say(f"  recorded (VM copy: {_apply_record_push(record, vmid, run=run)})")
    cap_msg, cap_rc = decoder_cap_apply(root, src, vmid, backup_dir, run=run)
    _say(f"  {cap_msg}")
    pair_rc = _apply_pairing(root, run)
    hb_rc = _apply_heartbeat(root, src, run=run, vmid=vmid, opt_in=heartbeat_opt_in,
                             dest=heartbeat_dest)
    tunnel_rc = _apply_tunnel(root, run)
    return max(cap_rc, pair_rc, hb_rc, tunnel_rc)


def _dry_run_tunnel_note(root: Path) -> tuple:
    """(message, pending) for the dry-run tunnel status line."""
    kind, added, note = _tunnel_decision(root)
    if kind == "absent":
        return "tunnel: no host tunnel configured", False
    if kind == "refused":
        return f"tunnel: REFUSED — {note}", True
    if kind == "current":
        msg = "tunnel: every channel declared"
        if note:
            msg += f"\n  tunnel: info — {note}"
        return msg, False
    return f"tunnel: would add {', '.join(added)}", True


def _dry_run_heartbeat_note(root: Path) -> str:
    """The dry-run heartbeat status line.  Purely a read of whether the
    host has ever been configured -- opt_in/dest only matter to --apply."""
    if _under(root, HB_CONFIG).exists():
        return "heartbeat: configured (re-run on --apply)"
    return "heartbeat: not set up — add --heartbeat to set it up"


def _pairing_note(root: Path) -> str:
    """One line: what the last pairing on this host recorded, or that none
    did.  The file's first line, printable characters only."""
    try:
        first = _under(root, PAIRING_RECORD).read_text(errors="replace").splitlines()[0]
    except (OSError, IndexError):
        first = ""
    shown = "".join(ch for ch in first if ch.isprintable() and ch != "\ufffd")[:300].strip()
    if not shown:
        return f"pairing: no pairing recorded ({PAIRING_RECORD})"
    return f"pairing ({PAIRING_RECORD}): {shown}"


# The decoder memory cap.  A WSPR decode burst competes with radiod's FFT for
# memory; on an uncapped host the FFT can fall so far behind that the RX888's
# buffer overwrites itself (AI6VN-1, 2026-12-16: 79 garbled blocks in 16 min,
# none in 93 min at 8 GB/s).  New installs get the cap from host-apply.sh.
# This adds it to an older host: a separate resctrl group, made live, plus two
# words on the boot line.  It never restarts sigmond-host-resctrl.service --
# that steps the guest's clock by about 2 s.
RESCTRL = "/sys/fs/resctrl"
RESCTRL_UNIT = "/etc/systemd/system/sigmond-host-resctrl.service"
RESCTRL_SCRIPT = "/usr/local/sbin/sigmond-host-resctrl.sh"
SNIPPETS = "/var/lib/vz/snippets"
NO_DECODER_CAP = "/etc/sigmond-appliance/no-decoder-cap"   # the operator's "no"


class _CapRefused(Exception):
    """This host's layout is not one the cap can be added to safely."""


def _resctrl_write(path: Path, text: str) -> None:
    path.write_text(text)


def _resctrl_rmdir(path: Path) -> None:
    os.rmdir(path)


def _cpus(text: str) -> set:
    """A kernel CPU list ("0-3,8") as a set."""
    out = set()
    for part in text.strip().split(","):
        if part:
            first, _, last = part.partition("-")
            out.update(range(int(first), int(last or first) + 1))
    return out


def _cpu_list(cpus) -> str:
    return ",".join(str(c) for c in sorted(cpus))


def _cap_gbps(root: Path, cpus: set) -> int:
    """2 GB/s per physical decoder core, never under 8: what both measured CPUs
    came to (5560U 8, 5825U 12), and host-apply.sh's decoder_cap_default.
    4 GB/s doubled the decode time on a 5560U (2026-11-06)."""
    cores = {_under(root, f"/sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list")
             .read_text().strip() for c in cpus}
    return max(8, 2 * len(cores))


def _decoder_cap(root: Path, src: Sources, vmid: int) -> tuple:
    """(state, message, todo).  state is "ok" (nothing to do) or "add"; raises
    _CapRefused on a layout it does not recognise.  Reads only."""
    r = _under(root, RESCTRL)
    if _under(root, NO_DECODER_CAP).exists():
        return "ok", f"off by the operator ({NO_DECODER_CAP})", None
    info = _under(root, "/proc/cpuinfo")
    words = set(info.read_text().split()) if info.exists() else set()
    if "AuthenticAMD" not in words or "mba" not in words:
        return "ok", "not available (needs an AMD CPU with mba)", None
    if not (r / "radiod").is_dir():
        return "ok", "not added: this host has no cache split for radiod", None

    unit = _under(root, RESCTRL_UNIT).read_text()
    lines = re.findall(r"^ExecStart=.*$", unit, re.M)
    boot = lines[0].split() if len(lines) == 1 else []
    if len(boot) not in (4, 6) or boot[0] != f"ExecStart={RESCTRL_SCRIPT}":
        raise _CapRefused(f"the boot line in {RESCTRL_UNIT} is not one pm-align knows")
    if (r / "decoders").is_dir():
        m = re.search(r"MB:0=(\d+)", (r / "decoders/schemata").read_text())
        if len(boot) != 6 or not m:
            raise _CapRefused("a decoders group is live but the boot line or its limit is missing")
        return "ok", f"{int(m.group(1)) / 8:g} GB/s, live and at boot", None
    if len(boot) == 6:
        return "ok", f"{boot[5]} GB/s, set for the next host boot", None

    if len(list(_under(root, SNIPPETS).glob("cpu-pin-*.sh"))) != 1:
        raise _CapRefused("this host does not have exactly one pinned VM")
    hook = _under(root, f"{SNIPPETS}/cpu-pin-{vmid}.sh").read_text()
    pins = {k: [int(x) for x in v.split()] for k, v in
            re.findall(r"^(WORKER_CPUS|RADIOD_CPUS|VCPU_TO_PCPU)=\(([0-9 ]*)\)", hook, re.M)}
    pcpu = pins["VCPU_TO_PCPU"]
    decoders = {pcpu[g] for g in pins["WORKER_CPUS"]}
    radiod = {pcpu[g] for g in pins["RADIOD_CPUS"]}
    if not decoders or not radiod or decoders & radiod:
        raise _CapRefused("the pinning gives the decoders no CPUs of their own")
    if not (radiod == _cpus(boot[1]) == _cpus((r / "radiod/cpus_list").read_text())):
        raise _CapRefused("the pinning, the boot line and the live cache split name "
                          "different CPUs for radiod")
    # rmdir of a decoders group drops its CPUs into the default group, not
    # back into others (KPH1-PM, 12-21); both sit outside radiod's cache.
    outside = _cpus((r / "others/cpus_list").read_text()) | _cpus((r / "cpus_list").read_text())
    if not (decoders <= _cpus(boot[2]) and decoders <= outside):
        raise _CapRefused("the decoders' CPUs are not all in the cache split's other half")

    top = re.search(r"^\s*MB:0=(\d+)\s*$", (r / "schemata").read_text(), re.M)
    if (r / "info/MB/bandwidth_gran").read_text().strip() != "1" or not top \
            or int(top.group(1)) <= 100 \
            or "mba_MBps" in _under(root, "/proc/mounts").read_text():
        raise _CapRefused("resctrl does not count memory in AMD's 1/8 GB/s here")
    l3 = re.search(r"^\s*(L3:.*\S)\s*$", (r / "others/schemata").read_text(), re.M)
    if not l3:
        raise _CapRefused("the cache split's other half shows no L3 share")
    script = None
    if b"DECODER_MB_GBPS" not in _under(root, RESCTRL_SCRIPT).read_bytes():
        script = src.proxmox.get("sigmond-host-resctrl.sh")
        if not script or b"DECODER_MB_GBPS" not in script:
            raise _CapRefused("the host's boot script cannot set a cap, and neither can "
                              "the release's")
    gbps = _cap_gbps(root, decoders)
    return "add", f"{gbps} GB/s on CPUs {_cpu_list(decoders)}", {
        "gbps": gbps, "decoders": decoders, "l3": l3.group(1), "script": script,
        "unit": unit.replace(lines[0], f"{lines[0].rstrip()} {_cpu_list(decoders)} {gbps}")}


def _decoder_cap_or_refusal(root: Path, src: Sources, vmid: int) -> tuple:
    try:
        return _decoder_cap(root, src, vmid)
    except _CapRefused as exc:
        return "refused", f"REFUSED — {exc}", None
    except (OSError, ValueError, KeyError, IndexError) as exc:
        return "refused", f"REFUSED — cannot read this host's CPU layout: {exc!r}", None


def decoder_cap_note(root: Path, src: Sources, vmid: int) -> tuple:
    """(message, pending) for the dry run."""
    state, msg, _ = _decoder_cap_or_refusal(root, src, vmid)
    if state == "add":
        return f"decoder memory cap: --apply would hold the decoders to {msg}", True
    return f"decoder memory cap: {msg}", state == "refused"


def decoder_cap_apply(root: Path, src: Sources, vmid: int, backup_dir: Path, *, run) -> tuple:
    """(message, rc).  Live first; the boot line only once the live group holds."""
    state, msg, todo = _decoder_cap_or_refusal(root, src, vmid)
    if state != "add":
        return f"decoder memory cap: {msg}", int(state == "refused")
    r = _under(root, RESCTRL)
    group = r / "decoders"
    others = _cpus((r / "others/cpus_list").read_text())
    try:
        group.mkdir()
        # Limits first, CPUs last: the decoders never run in radiod's cache.
        _resctrl_write(group / "schemata", todo["l3"] + "\n")
        _resctrl_write(group / "schemata", f"MB:0={todo['gbps'] * 8}\n")
        _resctrl_write(group / "cpus_list", _cpu_list(todo["decoders"]) + "\n")
        files = [HostFile(RESCTRL_UNIT, todo["unit"].encode(), 0o644, "decoder cap")]
        if todo["script"]:
            files.insert(0, HostFile(RESCTRL_SCRIPT, todo["script"], 0o755, "decoder cap"))
        apply_files([Change(f, "changed") for f in files], root, backup_dir)
    except OSError as exc:
        detail = f"FAILED — {exc}; the decoders are back as they were"
        try:
            if group.exists():
                _resctrl_rmdir(group)      # its CPUs fall to the default group
            _resctrl_write(r / "others/cpus_list", _cpu_list(others) + "\n")
        except OSError as undo:
            detail = f"FAILED — {exc}; putting the decoders back failed too: {undo} — needs hands"
        return f"decoder memory cap: {detail}", 1
    run(["systemctl", "daemon-reload"], capture_output=True, text=True)
    return f"decoder memory cap: {msg}, live now and at every boot", 0


def _brief_note(root: Path, run, tool: str, prefix: str) -> Optional[str]:
    """A host tool's one --brief line, or None when the tool is not installed
    or says nothing recognisable.  Read-only.  A failure here never fails
    pm-align."""
    path = _under(root, tool)
    if not path.exists():
        return None
    try:
        r = run(["python3", str(path), "--brief"], capture_output=True, text=True, timeout=60)
    except Exception:                                          # noqa: BLE001
        return None
    line = (r.stdout or "").strip().splitlines()
    return line[0] if line and line[0].startswith(prefix) else None


def _memory_note(root: Path, run) -> Optional[str]:
    """pm-memory's line: the BIOS graphics carve-out and the VM's memory."""
    return _brief_note(root, run, PM_MEMORY, "memory:")


def _firmware_note(root: Path, run) -> Optional[str]:
    """pm-firmware's line: the BIOS settings Linux can see."""
    return _brief_note(root, run, PM_FIRMWARE, "firmware:")


def _host_notes(root: Path, run) -> None:
    for note in (_memory_note(root, run), _firmware_note(root, run)):
        if note:
            _say(f"  {note}")


def _print_status(root: Path) -> None:
    _say(_pairing_note(root))
    tpath = _under(root, TUNNEL_RESULT)
    _say(f"tunnel result ({tpath}):")
    _say(tpath.read_text().rstrip("\n") if tpath.exists() else "  none yet")
    _say("  detached step log: journalctl -u pm-align-tunnel")
    rpath = _under(root, RECORD)
    _say(f"alignment record ({rpath}):")
    _say(rpath.read_text().rstrip("\n") if rpath.exists() else "  none yet")


def main(argv=None, *, root: Path = Path("/"), urlopen: Callable = urllib.request.urlopen,
         run=None, now=None) -> int:
    """Exit 0 aligned (or --apply/--tunnel-step succeeded), 1 alignment
    available (or --apply's pairing step failed, or --tunnel-step did not
    fully come up), 2 target could not be established, or --apply refused
    (not root)."""
    run = run or subprocess.run
    now = now or datetime.now(timezone.utc)
    ap = argparse.ArgumentParser(prog="pm-align", description=__doc__.splitlines()[0])
    target = ap.add_mutually_exclusive_group()
    target.add_argument("--release", help="a blessed tag (default: the latest)")
    target.add_argument("--manifest", metavar="PATH",
                        help="align to an UNBLESSED release candidate: the rig's local "
                             "release manifest (canary hosts, before the bless); needs "
                             "--release-tag")
    ap.add_argument("--release-tag", dest="release_tag", metavar="vX.Y",
                    help="with --manifest: the candidate's tag")
    ap.add_argument("--apply", action="store_true",
                    help="write the refresh set, as root, then pair the decoder VM with this "
                         "host (on a host with no sudo that installs sudo)")
    ap.add_argument("--tunnel-step", action="store_true", dest="tunnel_step",
                    help=argparse.SUPPRESS)
    ap.add_argument("--status", action="store_true",
                    help="print the last alignment and tunnel-step results")
    ap.add_argument("--heartbeat", action="store_true",
                    help="set up the host heartbeat if this host has never had one")
    ap.add_argument("--heartbeat-dest", dest="heartbeat_dest", metavar="HOST:PORT",
                    help="override the heartbeat destination (only used the first time "
                         "the heartbeat is set up; an existing config keeps its own)")
    args = ap.parse_args(argv)

    if args.heartbeat_dest is not None:
        host, sep, port = args.heartbeat_dest.rpartition(":")
        if not sep or not port.isdigit():
            _say(f"pm-align: --heartbeat-dest must be HOST:PORT, got {args.heartbeat_dest!r}")
            return 2

    if (args.manifest is None) != (args.release_tag is None):
        _say("pm-align: --manifest and --release-tag go together")
        return 2

    if args.status:
        _print_status(root)
        return 0

    if args.tunnel_step:
        try:
            out = tunnel_apply(root, run=run)
        except BaseException as exc:
            # Belt and braces: tunnel_apply's own guaranteed-rollback path
            # should already catch everything it can, but a result file
            # must exist however this ends, so nothing gets read as "still
            # running" when it silently died instead.
            out = {"outcome": "failed", "detail": f"tunnel_apply raised {exc!r} — needs hands"}
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        write_tunnel_result(root, out, now_iso)
        _merge_tunnel_result(root, out["outcome"], run=run)
        _say(json.dumps(out))
        return 0 if out["outcome"] in ("applied", "current", "skipped") else 1

    vmid = host_vmid(root)
    try:
        if args.manifest is not None:
            rel = load_candidate(args.manifest, args.release_tag)
        else:
            rel = fetch_release(args.release, urlopen=urlopen)
        src = fetch_sources(rel, vmid=vmid, urlopen=urlopen)
        notes = []
        changes = plan_files(desired_files(src, vmid, notes), root)
    except PmAlignError as exc:
        _say(f"pm-align: cannot establish the target — {exc}")
        return 2
    _say(f"pm-align: this host against {label(rel)} (VM {vmid})")
    for ch in changes:
        _say(f"  {ch.state:8} {ch.file.path}   ({ch.file.source})")
    note = topology_note(root)
    if note:
        _say(f"  topology: {note}")
    for line in notes:
        _say(f"  note: {line}")
    _say("  not touched, by design:")
    for line in NOT_TOUCHED:
        _say(f"    - {line}")
    pending = [c for c in changes if c.state != "current"]
    if args.apply:
        if _geteuid() != 0:
            _say("pm-align --apply: run as root")
            return 2
        mine = _self_change(changes)
        if mine is not None and not os.environ.get(HANDOFF_ENV):
            return _hand_off(mine, root, run, now,
                             list(sys.argv[1:] if argv is None else argv))
        rc = _do_apply(changes, rel, root, run, now, src=src, vmid=vmid,
                       heartbeat_opt_in=args.heartbeat, heartbeat_dest=args.heartbeat_dest)
        _host_notes(root, run)
        return rc
    tunnel_msg, tunnel_pending = _dry_run_tunnel_note(root)
    _say(f"  {tunnel_msg}")
    _say(f"  {_dry_run_heartbeat_note(root)}")
    vm4_msg, vm4_pending = _dry_run_vm4relay_note(root, src)
    _say(f"  {vm4_msg}")
    vm6_msg, vm6_pending = _dry_run_vm6proxy_note(root, src)
    _say(f"  {vm6_msg}")
    cap_msg, cap_pending = decoder_cap_note(root, src, vmid)
    _say(f"  {cap_msg}")
    if _can_pair(src.wizard):
        if _no_private_link(root):
            _say(f"  pairing: skipped: {NO_PRIVATE_LINK}")
        else:
            _say(f"  pairing: --apply pairs the decoder VM with this host, or re-asserts it ({SETUP} {PAIR_FLAG})")
    _host_notes(root, run)
    _say(f"  summary: {len(pending)} file(s) to refresh; re-run with --apply as root")
    return 1 if (pending or tunnel_pending or vm4_pending or vm6_pending or cap_pending) else 0


if __name__ == "__main__":
    sys.exit(main())
