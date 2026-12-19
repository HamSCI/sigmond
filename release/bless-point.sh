#!/bin/bash
# bless-point.sh — bless a point release, vN.M.P, of sigmond.
#
# A point release moves one or two component pins from the release it follows
# (vN.M, or the previous point vN.M.(P-1)) and nothing else (docs/superpowers/specs/2026-11-29-fix-delivery-design.md).  It
# builds no image, so it skips the image rungs bless-release.sh guards.
# Stations take it through `smd align`; the next full release folds it in.
#
# sigmond's commit for vN.M.P is the head of origin/release/vN.M: one or more
# commits past the tag it follows that change release/components.toml and
# nothing else.  release/RELEASE.md, "Point releases", says how to make it.
#
# It refuses unless ALL of these hold:
#
#   0. the version is a point version vN.M.P, and the release it follows
#      (vN.M for P=1, else vN.M.(P-1)) has a Release on HamSCI/sigmond with a
#      manifest
#   1. origin/release/vN.M exists, descends from that release's tag, and
#      changes release/components.toml alone since it
#   2. the list at that head reads version vN.M.P and moves one or two pins
#      from that release's list, none of them a fixed row
#      (sigmond.release_point)
#   3. each moved pin sits on its repo's origin/main
#   4. sigmond's origin/main CHANGELOG.md holds exactly one
#      "## sigmond vN.M.P" heading, not marked (draft), with text under it
#   5. --canary names what ran the fix, and where
#   6. no tag vN.M.P exists on sigmond or the image repo, and no Release
#
# --exception "<reason>" (Michael, 2026-12-19, for v3.99.1: radiod's memory
# lock) lifts three rules for one release, and only when a person names why:
# the branch may change sigmond's code as well as the list (gate 1), and the
# list may move ka9q-radio (the one fixed row with an owner check) and more than two pins
# (gate 2).  A moved ka9q-radio must then equal the ka9q_radio_compat that the
# list's ka9q-python commit holds, its one owner (gate 3).  The reason goes
# into the Release notes.
#
# Dry-run by default.  --apply, after every gate passes and the operator types
# the version, tags sigmond at the head (annotated), tags the image repo at
# the appliance_commit vN.M's manifest names (align checks both), and publishes the Release on
# HamSCI/sigmond as Latest, with the point manifest as its one asset.
#
# Usage: bless-point.sh <vN.M.P> --canary "<stations, hours, the check>"
#                       [--exception "<why>"] [--apply]
#
# Env: SIGMOND_REPO (default: the checkout holding this script),
#      GH_REPO_SLUG (default HamSCI/sigmond), GH_IMAGE_SLUG (default
#      HamSCI/sigmond-proxmox).
set -uo pipefail

say() { printf '%s\n' "$*"; }
die() { say "REFUSED: $*"; exit 1; }

VERSION="" CANARY="" EXCEPTION="" APPLY=0
while [ $# -gt 0 ]; do
    case "$1" in
        --apply) APPLY=1 ;;
        --canary) shift; CANARY="${1:-}" ;;
        --exception) shift; EXCEPTION="${1:-}"
            [ -n "$EXCEPTION" ] || die "--exception needs the reason" ;;
        -h|--help) sed -n '2,45p' "$0"; exit 0 ;;
        -*) die "unknown option $1" ;;
        *) [ -z "$VERSION" ] || die "one version only"; VERSION="$1" ;;
    esac
    shift
done
[ -n "$VERSION" ] || die "usage: bless-point.sh <vN.M.P> --canary \"...\" [--apply]"

REPO="${SIGMOND_REPO:-$(cd "$(dirname "$0")/.." && pwd)}"
SLUG="${GH_REPO_SLUG:-HamSCI/sigmond}"
IMAGE_SLUG="${GH_IMAGE_SLUG:-HamSCI/sigmond-proxmox}"
PY="python3"; [ -x "$REPO/.venv/bin/python" ] && PY="$REPO/.venv/bin/python"
rp() { PYTHONPATH="$REPO/lib" "$PY" -m sigmond.release_point "$@"; }
WORK=$(mktemp -d "${TMPDIR:-/var/tmp}/bless-point.XXXXXX")
trap 'rm -rf "$WORK"' EXIT

# 0. a point version, and the Release it follows
BASE=$(rp base "$VERSION") || die "gate 0: $VERSION is not a point version"
PREV=$(rp prev "$VERSION") || die "gate 0: $VERSION is not a point version"
gh release view "$PREV" -R "$SLUG" >/dev/null 2>&1 || die "gate 0: no Release $PREV on $SLUG"
gh release download "$PREV" -R "$SLUG" -p '*manifest.txt' -O "$WORK/base.manifest" \
    >/dev/null 2>&1 || die "gate 0: Release $PREV has no manifest asset"
say "ok   0  $VERSION follows $PREV (a point of $BASE)"

# 1. origin/release/vN.M: past the base tag, touching the list alone
git -C "$REPO" fetch -q --tags origin || die "gate 1: git fetch failed"
BRANCH="release/$BASE"
HEAD=$(git -C "$REPO" rev-parse -q --verify "refs/remotes/origin/$BRANCH^{commit}") \
    || die "gate 1: no origin/$BRANCH"
PREV_COMMIT=$(git -C "$REPO" rev-parse -q --verify "refs/tags/$PREV^{commit}") \
    || die "gate 1: no tag $PREV"
git -C "$REPO" merge-base --is-ancestor "$PREV_COMMIT" "$HEAD" \
    || die "gate 1: origin/$BRANCH does not descend from $PREV"
CHANGED=$(git -C "$REPO" diff --name-only "$PREV_COMMIT" "$HEAD")
echo "$CHANGED" | grep -qx "release/components.toml" \
    || die "gate 1: $PREV..origin/$BRANCH does not change release/components.toml"
if [ "$CHANGED" = "release/components.toml" ]; then
    say "ok   1  origin/$BRANCH ${HEAD:0:12} changes release/components.toml alone since $PREV"
elif [ -n "$EXCEPTION" ]; then
    say "ok   1  origin/$BRANCH ${HEAD:0:12} changes, by exception, since $PREV: $(echo $CHANGED)"
else
    die "gate 1: $PREV..origin/$BRANCH changes more than release/components.toml: $(echo $CHANGED)"
fi

# 2. the list moves one or two pins, none fixed
git -C "$REPO" show "$PREV_COMMIT:release/components.toml" > "$WORK/base.toml"
git -C "$REPO" show "$HEAD:release/components.toml" > "$WORK/point.toml"
MOVED=$(rp moved ${EXCEPTION:+--exception} --base-list "$WORK/base.toml" --point-list "$WORK/point.toml" 2>&1) \
    || die "gate 2: $MOVED"
say "ok   2  moves:"; while read -r n old new; do say "           $n ${old:0:9} -> ${new:0:9}"; done <<< "$MOVED"

# 3. each moved pin on its repo's origin/main; a moved ka9q-radio (exception
#    only) is the compat commit its owner, ka9q-python, names at the list's pin
KP=$(sed -n 's/^ka9q-python *= *"\([0-9a-f]*\)".*/\1/p' "$WORK/point.toml")
while read -r n _old new; do
    if [ "$n" = ka9q-radio ]; then
        compat=$(gh api "repos/HamSCI/ka9q-python/contents/ka9q_radio_compat?ref=$KP" \
                 --jq .content 2>/dev/null | base64 -d 2>/dev/null | grep -E '^[0-9a-f]{40}$' | head -1)
        [ "$compat" = "$new" ] \
            || die "gate 3: ka9q-radio ${new:0:9} is not ka9q-python ${KP:0:9}'s compat pin (${compat:0:9})"
        say "ok   3  $n ${new:0:9} = ka9q-python ${KP:0:9}'s compat pin"
        continue
    fi
    url=$(PYTHONPATH="$REPO/lib" "$PY" -c '
import sys
from sigmond.catalog import load_catalog
from sigmond.release_list import repo_urls
print(repo_urls(load_catalog()).get(sys.argv[1], ""))' "$n" 2>/dev/null)
    [ -n "$url" ] || die "gate 3: no repository known for $n"
    slug=$(echo "$url" | sed -E 's#^(https://github.com/|git@github.com:)##; s#\.git$##')
    st=$(gh api "repos/$slug/compare/$new...main" --jq .status 2>/dev/null) \
        || die "gate 3: cannot compare $n ${new:0:9} with $slug main"
    case "$st" in identical|ahead) ;; *) die "gate 3: $n ${new:0:9} is not on $slug main ($st)" ;; esac
    say "ok   3  $n ${new:0:9} on $slug main"
done <<< "$MOVED"

# 4. the changelog section
git -C "$REPO" show origin/main:CHANGELOG.md > "$WORK/CHANGELOG.md" 2>/dev/null \
    || die "gate 4: no CHANGELOG.md on origin/main"
N=$(grep -c "^## sigmond $VERSION\( \|$\)" "$WORK/CHANGELOG.md")
[ "$N" = 1 ] || die "gate 4: CHANGELOG.md holds $N \"## sigmond $VERSION\" headings, not 1"
grep -q "^## sigmond $VERSION .*(draft)" "$WORK/CHANGELOG.md" && die "gate 4: the $VERSION section is a draft"
awk -v h="## sigmond $VERSION" '
    $0 == h || index($0, h " ") == 1 { on = 1; next }
    on && /^## / { exit }
    on && /^---$/ { exit }
    on { print }' "$WORK/CHANGELOG.md" > "$WORK/section.md"
grep -q '[^[:space:]]' "$WORK/section.md" || die "gate 4: the $VERSION section is empty"
say "ok   4  CHANGELOG.md has the $VERSION section"

# 5. the canary
[ -n "$CANARY" ] || die "gate 5: --canary must say what ran the fix, where, and for how long"
say "ok   5  canary: $CANARY"

# 6. nothing by this name yet
[ -z "$(git -C "$REPO" ls-remote --tags origin "refs/tags/$VERSION")" ] \
    || die "gate 6: tag $VERSION already exists on sigmond's origin"
git -C "$REPO" rev-parse -q --verify "refs/tags/$VERSION" >/dev/null \
    && die "gate 6: a local tag $VERSION exists"
gh api "repos/$IMAGE_SLUG/git/refs/tags/$VERSION" >/dev/null 2>&1 \
    && die "gate 6: tag $VERSION already exists on $IMAGE_SLUG"
gh release view "$VERSION" -R "$SLUG" >/dev/null 2>&1 && die "gate 6: Release $VERSION exists"
say "ok   6  no tag or Release named $VERSION"

# The manifest and the notes
APPLIANCE=$(sed -n 's/^appliance_commit: *//p' "$WORK/base.manifest" | head -1)
[[ "$APPLIANCE" =~ ^[0-9a-f]{40}$ ]] || die "the $PREV manifest has no full appliance_commit"
MANIFEST="$WORK/sigmond-$VERSION-$(date -u +%Y%m%d)-point.manifest.txt"
rp manifest ${EXCEPTION:+--exception} --base-list "$WORK/base.toml" --point-list "$WORK/point.toml" \
    --base-manifest "$WORK/base.manifest" --sigmond-commit "$HEAD" > "$MANIFEST" \
    || die "the point manifest could not be written"
{
    say "A point release of sigmond $BASE: the $PREV list with these pins moved, and nothing else."
    say "No new image; stations take it with \`smd align\`."
    say ""
    while read -r n old new; do say "- **$n** ${old:0:9} -> ${new:0:9}"; done <<< "$MOVED"
    say ""
    say "## What's new"
    cat "$WORK/section.md"
    say ""
    say "**Canary:** $CANARY"
    if [ -n "$EXCEPTION" ]; then
        say ""
        say "**Exception to the point-release rules:** $EXCEPTION"
        say "Changed on release/$BASE since $PREV: $(echo $CHANGED)"
    fi
} > "$WORK/notes.md"

say ""
say "---- manifest ($(basename "$MANIFEST")) ----"
sed -n '/^components (live):/,$!p' "$MANIFEST" | sed 's/^/  /'
say "  (components block: $(grep -c '^    ' "$MANIFEST") rows)"
say "---- notes ----"
sed 's/^/  /' "$WORK/notes.md"
say ""
say "sigmond tag $VERSION -> ${HEAD:0:12} (origin/$BRANCH)"
say "$IMAGE_SLUG tag $VERSION -> ${APPLIANCE:0:12} (the $BASE appliance_commit)"

if [ "$APPLY" != 1 ]; then
    say ""
    say "Dry run: every gate passed.  --apply tags both repos and publishes the Release."
    exit 0
fi

say ""
printf 'Type %s to tag and publish: ' "$VERSION"
read -r answer
[ "$answer" = "$VERSION" ] || die "not confirmed"

git -C "$REPO" tag -a "$VERSION" "$HEAD" -m "sigmond $VERSION (point release of $BASE)" \
    || die "git tag failed"
git -C "$REPO" push -q origin "refs/tags/$VERSION" || die "pushing the sigmond tag failed"
say "tagged sigmond $VERSION"
gh api -X POST "repos/$IMAGE_SLUG/git/refs" -f "ref=refs/tags/$VERSION" -f "sha=$APPLIANCE" \
    >/dev/null || die "tagging $IMAGE_SLUG failed (the sigmond tag is pushed; tag the image repo, then rerun the publish by hand)"
say "tagged $IMAGE_SLUG $VERSION"
gh release create "$VERSION" -R "$SLUG" --title "sigmond $VERSION" --notes-file "$WORK/notes.md" \
    --latest --verify-tag "$MANIFEST" || die "gh release create failed (both tags are pushed)"
say "published: $(gh release view "$VERSION" -R "$SLUG" --json url --jq .url)"
