"""sigmond.release_point -- a point release, vN.M.P: the list of the release it
follows (vN.M, or vN.M.(P-1)) with one or two component pins moved, and
nothing else.

A point release carries a fix to the stations between full releases
(docs/superpowers/specs/2026-11-29-fix-delivery-design.md).  It builds no image: stations take
it through `smd align`, and the next full release folds it in.  sigmond's own
commit for vN.M.P sits on the branch release/vN.M, one commit past the vN.M
tag that changes release/components.toml and nothing more; main may already
carry the next version's work.

This module holds the pure parts release/bless-point.sh relies on: which
pins may move, and the manifest the point Release publishes.  Standard
library only, like the rest of core smd.
"""
from __future__ import annotations

import argparse
import re
import sys
from typing import Optional

from sigmond.align import _preamble
from sigmond.doctor import _parse_manifest_components
from sigmond.release_list import (NATIVE_CONSTANTS, PROXMOX_ROW, ReleaseList,
                                  ReleaseListError, compare_manifest, load_list)

POINT_TAG_RE = re.compile(r"^(v\d+\.\d+)\.([1-9]\d*)$")

# The fix lane moves one or two pins; anything bigger waits for the train.
MAX_MOVED = 2

# Rows a point release may not move.  sigmond-proxmox is the image, and a
# point release has none.  The native rows are bin/smd constants, ka9q-radio
# comes from ka9q-python's ka9q_radio_compat and ft8_lib from psk-recorder's
# install.sh: each moves only with its owner, in a full release.
FIXED_ROWS = frozenset({PROXMOX_ROW, "ka9q-radio", "ft8_lib", *NATIVE_CONSTANTS})

# The fixed rows an exception may move: those bless-point.sh checks against
# their owner (ka9q-radio against ka9q-python's compat pin, gate 3).
EXCEPTION_ROWS = frozenset({"ka9q-radio"})

# Preamble lines that name the image.  The point Release ships none.
_IMAGE_LINES = ("image_sha256:",)


class PointError(ValueError):
    pass


def base_of(version: str) -> str:
    """The full release a point version builds on: v3.95.1 -> v3.95."""
    m = POINT_TAG_RE.match(version or "")
    if not m:
        raise PointError(f"{version!r} is not a point version like v3.95.1")
    return m.group(1)


def prev_of(version: str) -> str:
    """The release a point version follows: v3.95.1 -> v3.95, v3.95.2 -> v3.95.1.
    Each point release moves its pins from the one before it."""
    m = POINT_TAG_RE.match(version or "")
    if not m:
        raise PointError(f"{version!r} is not a point version like v3.95.1")
    p = int(m.group(2))
    return m.group(1) if p == 1 else f"{m.group(1)}.{p - 1}"


def moved_rows(base: ReleaseList, point: ReleaseList, *, exception: bool = False) -> dict:
    """The rows ``point`` moves from ``base``, the release it follows
    (prev_of), as {name: (old, new)}.

    Refuses a list that does not follow the base, one that adds or drops a
    row, one that moves a fixed row, and one that moves none or more than
    MAX_MOVED.  ``exception`` (bless-point.sh --exception, a reason a person
    gave) lifts the cap and frees the fixed rows in EXCEPTION_ROWS, whose
    owner bless-point.sh checks; the image and the rest stay fixed
    (v3.99.1, radiod's memory lock)."""
    if prev_of(point.version) != base.version:
        raise PointError(f"list version {point.version} does not follow {base.version} "
                         f"(it follows {prev_of(point.version)})")
    added = sorted(set(point.components) - set(base.components))
    dropped = sorted(set(base.components) - set(point.components))
    if added or dropped:
        raise PointError("a point release keeps the base's rows: "
                         + "; ".join(filter(None, (
                             added and "adds " + ", ".join(added),
                             dropped and "drops " + ", ".join(dropped)))))
    moved = {n: (base.components[n], point.components[n])
             for n in sorted(base.components) if base.components[n] != point.components[n]}
    if not moved:
        raise PointError(f"{point.version} moves no pin from {base.version}")
    fixed = sorted(set(moved) & (FIXED_ROWS - EXCEPTION_ROWS if exception else FIXED_ROWS))
    if fixed:
        raise PointError(f"a point release cannot move {', '.join(fixed)} "
                         "(the image, or a pin derived from another row)")
    if len(moved) > MAX_MOVED and not exception:
        raise PointError(f"{point.version} moves {len(moved)} pins; a point release moves "
                         f"at most {MAX_MOVED} ({', '.join(moved)})")
    return moved


def point_manifest(base_text: str, base: ReleaseList, point: ReleaseList,
                   sigmond_commit: str, *, exception: bool = False) -> str:
    """The manifest the point Release publishes, written from the base's.

    ``base`` is the release the point follows: vN.M or the previous point.
    The preamble names the point version and records ``point_of``, the full
    release vN.M; the
    wizard files come from the point's sigmond commit; the image lines go,
    since no image carries this version.  appliance_commit stays: the
    Proxmox host's files do not change.  The components block takes the
    point's sigmond commit and moved pins.  The base's "what each is at"
    tail goes, since it describes the base's rows."""
    moved = moved_rows(base, point, exception=exception)
    full = base_of(point.version)
    tag = _preamble(base_text, "appliance_tag") or _preamble(base_text, "image_version")
    if tag != base.version:
        raise PointError(f"base manifest names {tag!r}, not {base.version}")
    rows = _parse_manifest_components(base_text)
    if rows is None:
        raise PointError("base manifest has no readable components block")
    for mm in compare_manifest(base, base_text):
        raise PointError(f"base manifest row {mm.component} {mm.have!r} does not match the "
                         f"{base.version} list ({(mm.want or '')[:12]}): {mm.note}")
    if "sigmond" not in rows:
        raise PointError("base manifest has no sigmond row")
    if not re.fullmatch(r"[0-9a-f]{40}", sigmond_commit or ""):
        raise PointError(f"sigmond commit {sigmond_commit!r} is not a full commit")

    new_rows = dict(rows)
    new_rows["sigmond"] = sigmond_commit[:9]
    for name, (_old, new) in moved.items():
        new_rows[name] = new[:9]

    out = []
    in_block = done = False
    for line in base_text.splitlines():
        if done:
            break
        key = line.split(":", 1)[0]
        if not in_block:
            if key == "point_of":
                continue                  # the previous point's; written anew
            if key in ("image_version", "appliance_tag"):
                out.append(f"{key}: {point.version}")
                if key == "appliance_tag":
                    out.append(f"point_of: {full}")
                continue
            if key == "wizard_commit":
                out.append(f"wizard_commit: {sigmond_commit}")
                continue
            if line.startswith(_IMAGE_LINES):
                continue
            out.append(line)
            if line.strip() == "components (live):":
                in_block = True
                width = max(len(n) for n in new_rows)
                for name in sorted(new_rows):
                    out.append(f"    {name:<{width}} {new_rows[name]}")
            continue
        if line.startswith("    ") and line.strip():
            continue          # the base's row, written above
        out.append("")
        done = True
    if not in_block:
        raise PointError("base manifest has no components block")
    if "point_of:" not in "\n".join(out):
        out.insert(1, f"point_of: {full}")
    return "\n".join(out).rstrip("\n") + "\n"


def main(argv: list) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m sigmond.release_point")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("base", help="print the full release a point version builds on")
    b.add_argument("version")
    pv = sub.add_parser("prev", help="print the release a point version follows")
    pv.add_argument("version")
    m = sub.add_parser("moved", help="print the rows the point list moves")
    m.add_argument("--base-list", required=True)
    m.add_argument("--point-list", required=True)
    m.add_argument("--exception", action="store_true",
                   help="a named exception: fixed rows (not the image) and more than two may move")
    w = sub.add_parser("manifest", help="write the point Release's manifest")
    w.add_argument("--base-list", required=True)
    w.add_argument("--point-list", required=True)
    w.add_argument("--base-manifest", required=True)
    w.add_argument("--sigmond-commit", required=True)
    w.add_argument("--exception", action="store_true",
                   help="the same named exception as moved --exception")
    args = ap.parse_args(argv)
    try:
        if args.cmd in ("base", "prev"):
            print((base_of if args.cmd == "base" else prev_of)(args.version))
            return 0
        base, point = load_list(args.base_list), load_list(args.point_list)
        if args.cmd == "moved":
            for name, (old, new) in moved_rows(base, point, exception=args.exception).items():
                print(f"{name} {old} {new}")
            return 0
        try:
            with open(args.base_manifest, encoding="utf-8") as f:
                text = f.read()
        except (OSError, UnicodeDecodeError) as e:
            raise PointError(f"cannot read manifest {args.base_manifest}: {e}")
        sys.stdout.write(point_manifest(text, base, point, args.sigmond_commit,
                                        exception=args.exception))
        return 0
    except (PointError, ReleaseListError) as e:
        print(f"release_point: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
