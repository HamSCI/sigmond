#!/bin/bash
# test-bless-instructions.sh — bless-release.sh gate 7 (the install instructions
# name this release), gate 8 (the changelog names this release), the three
# files --apply publishes beside the image, and the changelog section in the
# release notes.
#
# Hermetic.  Each scene builds scratch origins and checkouts for sigmond and
# for the image repo, a scratch rig directory and a fake remote tree.  Stub
# gh, rclone, ssh and scp stand in for the real ones: the rclone, ssh and scp
# stubs write into the fake remote tree, so a test can read back what a
# target received.  The scratch sigmond commits a symlink to this checkout's
# lib/, so the bless runs the real sigmond.release_list and
# sigmond.bare_metal_doc.  No network, no Drive, no wd30, no rig.
#
# ⛔ WHY THIS EXISTS.  On 2026-10-08 Michael set the policy: every build gets
# updated install instructions, and the bless carries them.  The rule had lived
# since the day before as one paragraph in docs/RELEASE.md, and nothing
# enforced it.  A paragraph that nothing enforces describes the last release,
# not the next.
# Gate 7 makes the bless refuse while INSTALL.md, the install page or
# docs/install-bare-metal.md still describe the previous release.  --apply then
# publishes INSTALL.md and the page beside the image.
#
# The timing is the subtle part.  The documents get their "Verified against"
# lines AFTER the hardware tests, in commits later than the ones the image
# built from.  So the gate must read origin/main of each repo.  Not the build's
# commits, which hold the previous release's words.  Not the working trees,
# which may differ from what the team pushed.  Every scene here is built that
# way: the build commits carry the v3.69 documents, and the current ones arrive
# in later commits that reach origin/main only after the checkouts are cloned.
#
# Gate 8 (Michael, 2026-11-18: every release carries a changelog; the bless
# refuses without it) follows the same timing in sigmond.  The build commit's
# CHANGELOG.md holds only the v3.69 section; the v3.70 section arrives later.
#
# publish-lib.sh belongs to the image repo.  The test takes it from PUBLISH_LIB,
# else from a sigmond-proxmox (or sigmond-appliance) checkout beside sigmond.
#
# Run it against a mutated copy to measure its power:
#
#   usage: [SHOW="ok apply"] ./test-bless-instructions.sh [path/to/bless-release.sh]
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
BLESS="${1:-$HERE/bless-release.sh}"
[ -f "$BLESS" ] || { echo "FATAL: no bless-release.sh at $BLESS"; exit 1; }
BLESS="$(cd "$(dirname "$BLESS")" && pwd)/$(basename "$BLESS")"
REAL_LIB="$(cd "$HERE/../lib" && pwd)"
[ -f "$REAL_LIB/sigmond/release_list.py" ] || { echo "FATAL: no sigmond lib at $REAL_LIB"; exit 1; }
# The repos directory: the parent of sigmond's main checkout (a worktree's
# common git dir sits in it).
_REPOS="$(dirname "$(dirname "$(git -C "$HERE" rev-parse --path-format=absolute --git-common-dir 2>/dev/null || echo "$HERE/../.git")")")"
LIB=""
for _c in "${PUBLISH_LIB:-}" "$_REPOS/sigmond-proxmox/publish-lib.sh" "$_REPOS/sigmond-appliance/publish-lib.sh" \
          "$HOME/appliance/repos/sigmond-proxmox/publish-lib.sh"; do
    [ -n "$_c" ] && [ -f "$_c" ] && { LIB="$_c"; break; }
done
[ -n "$LIB" ] || { echo "FATAL: no publish-lib.sh: set PUBLISH_LIB, or check out sigmond-proxmox beside sigmond"; exit 1; }
command -v script >/dev/null || { echo "FATAL: script(1) missing -- --apply needs a pty for its confirmation"; exit 1; }

T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=scratch GIT_AUTHOR_EMAIL=scratch@example.invalid
export GIT_COMMITTER_NAME=scratch GIT_COMMITTER_EMAIL=scratch@example.invalid

PASS=0; FAIL=0
ok()  { PASS=$((PASS+1)); printf '  ok    %s\n' "$1"; }
bad() { FAIL=$((FAIL+1)); printf '  FAIL  %s\n' "$1"; [ -n "${2:-}" ] && printf '        %s\n' "$2"; }
chk() { # chk <desc> <got> <want>
    if [ "$2" = "$3" ]; then ok "$1"; else bad "$1" "want: $3 | got: $2"; fi; }
has() { # has <desc> <haystack> <needle>
    case "$2" in *"$3"*) ok "$1" ;; *) bad "$1" "missing: $3 | in: ${2:0:300}" ;; esac; }
lacks() { # lacks <desc> <haystack> <needle>
    case "$2" in *"$3"*) bad "$1" "found: $3 | in: ${2:0:300}" ;; *) ok "$1" ;; esac; }

# ── stubs ───────────────────────────────────────────────────────────────────
mkdir -p "$T/bin"
cat > "$T/bin/gh" <<'EOF'
#!/bin/bash
echo "gh $*" >> "$STUB_CALLS"
case "${1:-} ${2:-}" in
    "repo view") echo "$3"; exit 0 ;;
    "release view") echo "release not found" >&2; exit 1 ;;
    "release create")
        a=("$@")
        for ((i=0; i<${#a[@]}; i++)); do
            [ "${a[$i]}" = "--notes-file" ] && cp "${a[$((i+1))]}" "$STUB_REMOTE/../notes.copy"
        done
        exit "${STUB_GH_CREATE_RC:-0}" ;;
esac
exit 0
EOF
# rclone: "remote:path" lands in $STUB_REMOTE/remote/path.  STUB_FAIL_PUT is a
# glob; a copyto whose destination matches it fails.
cat > "$T/bin/rclone" <<'EOF'
#!/bin/bash
echo "rclone $*" >> "$STUB_CALLS"
map() { echo "$STUB_REMOTE/${1/:/\/}"; }
op="$1"; shift
case "$op" in
    copyto)
        shift  # -q
        if [ -n "${STUB_FAIL_PUT:-}" ]; then
            # shellcheck disable=SC2053
            [[ "$2" == $STUB_FAIL_PUT ]] && { echo "stub: forced copyto failure" >&2; exit 1; }
        fi
        dst="$(map "$2")"; mkdir -p "$(dirname "$dst")"; cp "$1" "$dst" ;;
    moveto)
        shift
        src="$(map "$1")"; dst="$(map "$2")"
        [ -f "$src" ] || { echo "stub: no such file $1" >&2; exit 3; }
        mkdir -p "$(dirname "$dst")"; mv "$src" "$dst" ;;
    link) echo "https://drive.google.com/open?id=STUBID" ;;
    lsf)
        p=""; for x in "$@"; do case "$x" in --*) ;; *) p="$x" ;; esac; done
        d="$(map "$p")"; [ -d "$d" ] || exit 3; ls -1 "$d" ;;
    cat) f="$(map "$1")"; [ -f "$f" ] || exit 3; cat "$f" ;;
    deletefile) rm -f "$(map "$1")" ;;
    purge) rm -rf "$(map "$1")" ;;
esac
exit 0
EOF
# ssh: runs the command in a fake home directory for the host.
cat > "$T/bin/ssh" <<'EOF'
#!/bin/bash
echo "ssh $*" >> "$STUB_CALLS"
[ -n "${STUB_FAIL_SSH:-}" ] && exit 255
shift 2   # -o BatchMode=yes
h="$1"; cmd="$2"
home="$STUB_REMOTE/home-$h"; mkdir -p "$home"
cd "$home" && exec bash -c "$cmd"
EOF
# scp: copies into the fake home.  STUB_FAIL_SCP set = every scp fails.
cat > "$T/bin/scp" <<'EOF'
#!/bin/bash
echo "scp $*" >> "$STUB_CALLS"
[ -n "${STUB_FAIL_SCP:-}" ] && exit 1
shift 3   # -q -o BatchMode=yes
args=("$@"); dest="${args[-1]}"; unset 'args[-1]'
h="${dest%%:*}"; p="${dest#*:}"
dir="$STUB_REMOTE/home-$h/$p"; mkdir -p "$dir"
cp "${args[@]}" "$dir/"
EOF
chmod +x "$T"/bin/*

# ── fixtures ────────────────────────────────────────────────────────────────
inst() { # inst <status> <verified-against text>
    printf '# Sigmond Station -- Installation Guide\n\n> **Audience:** operator\n> **Status:** %s\n> **Verified against:** %s\n> **Canonical for:** burning and booting\n\nBody text.\n' "$1" "$2"; }
page() { # page <image file name>
    printf '<title>Installing a Sigmond Station</title>\n<p>Download <span>%s</span> and flash it.</p>\n' "$1"; }
bm_doc() { # bm_doc <verified-against text> <checkout version>: docs/install-bare-metal.md
    cat <<EOF
# Installing a station on your own Linux machine

> **Audience:** operator
> **Status:** current
> **Verified against:** $1

## 2. Install sigmond

\`\`\`bash
git clone https://github.com/HamSCI/sigmond /opt/git/sigmond/sigmond
cd /opt/git/sigmond/sigmond
git checkout $2
./install.sh
\`\`\`

## 3. Bring up the station

\`\`\`bash
smd bringup dasi2 --callsign AC0G --grid EM38ww \\
                  --release-list /opt/git/sigmond/sigmond/release/components.toml
\`\`\`
EOF
}

OLD_IMG=sigmond-v3.69-20261007-release.img
IMG=sigmond-v3.70-20261008-release.img
STEM="${IMG%.img}"
# cl_doc <section>... — a CHANGELOG.md: a title, the given sections, then v3.69's.
CL_PREV_SECTION='## sigmond-appliance v3.69 — blessed 2026-10-07

- The flasher checks the stick before it writes.'
cl_doc() { printf '# sigmond changelog\n\nNewest first.\n\n'; local x; for x in "$@" "$CL_PREV_SECTION"; do printf '%s\n\n' "$x"; done; }
# cl_sec <version> [heading suffix] — a good section for <version>.
cl_sec() { printf '## sigmond %s%s\n\n- Firstboot warns about the graphics carve-out.\n- The install page names the new image.' "$1" "${2- — blessed 2026-10-08}"; }
CL_OLD="$(cl_doc)"
OLD_INST="$(inst current 'sigmond-appliance v3.69 (1c63a35) with sigmond f01e86f, hardware install 2026-10-07')"
OLD_PAGE="$(page "$OLD_IMG")"
GOOD_INST="$(inst current 'sigmond v3.70 (4c976c8) with image repo 61f22db, hardware install 2026-10-08')"
GOOD_PAGE="$(page "$IMG")"

sc_reset() {
    SC_VERSION=v3.70; SC_DATE=20261008
    SC_INSTALL=""; SC_PAGE=""            # image repo commit 2, pushed to origin/main ("" = no change; DELETE = remove)
    SC_LOCAL_INSTALL=""; SC_LOCAL_PAGE=""  # an UNPUSHED commit in the image repo checkout
    SC_NOIMAGE=0; SC_NOPENDING=""
    SC_FLASHER=""                         # sigmond-flash-latest.sh in the image commit the build used ("" = none)
    SC_MAIN_FLASHER=""                    # a different flasher pushed to origin/main after the build ("" = none)
    SC_CL=DEFAULT                         # sigmond CHANGELOG.md pushed to origin/main (DEFAULT = a good section for SC_VERSION; DELETE = remove; KEEP = the build commit's v3.69-only file)
    SC_LOCAL_CL=""                        # sigmond CHANGELOG.md in an UNPUSHED commit
    SC_BM=DEFAULT                         # sigmond docs/install-bare-metal.md pushed to origin/main (DEFAULT = verified against and checking out SC_VERSION; DELETE = remove; else the text)
}

h40() { printf "$1%.0s" {1..40}; }
_a40="$(h40 a)"; _b40="$(h40 b)"; _c40="$(h40 c)"
# The rows the scratch image carries besides sigmond and the three natives.
OTHER_ROWS="callhash:$(h40 1) hf-timestd:$(h40 2) hs-uploader:$(h40 3) ka9q-python:$(h40 4) ka9q-radio:$(h40 5) psk-recorder:$(h40 6) wspr-recorder:$(h40 7)"

# mkscene <name> — builds $T/<name>/{px.git,px-seed,repo,sig.git,sig-seed,sig,rig,bless,remote,tmp}.
# repo is the image repo's checkout (PROXMOX_REPO), sig sigmond's (SIGMOND_REPO).
mkscene() {
    local n="$1" S="$T/$1" v="$SC_VERSION" d="$SC_DATE"
    local img="sigmond-$v-$d-release.img" stem="sigmond-$v-$d-release"
    mkdir -p "$S/rig/bare-metal" "$S/bless" "$S/remote" "$S/tmp"
    # The image repo: the commit the image built from carries the v3.69 words.
    git init -q -b main --bare "$S/px.git"
    git clone -q "$S/px.git" "$S/px-seed" 2>/dev/null
    (   cd "$S/px-seed" || exit 1
        printf '#!/bin/bash\necho firstboot @@VERSION@@\n' > firstboot-v3.sh
        mkdir -p docs
        printf '%s\n' "$OLD_INST" > INSTALL.md
        printf '%s\n' "$OLD_PAGE" > docs/install-page.html
        [ -n "$SC_FLASHER" ] && printf '%s\n' "$SC_FLASHER" > sigmond-flash-latest.sh
        git add -A && git commit -q -m "initial: firstboot and the v3.69 instructions"
        git push -q origin main 2>/dev/null
    )
    local px; px="$(git -C "$S/px-seed" rev-parse HEAD)"; echo "$px" > "$S/px.commit"
    # The bless's checkout, cloned at the build.  The instructions commit lands
    # on origin/main AFTER this clone, as it does on the rig: gate 1's fetch has
    # to bring it in before gate 7 reads it.
    git clone -q "$S/px.git" "$S/repo" 2>/dev/null
    (   cd "$S/px-seed" || exit 1
        if [ -n "$SC_INSTALL" ] || [ -n "$SC_PAGE" ]; then
            case "$SC_INSTALL" in
                '')     ;;
                DELETE) git rm -q INSTALL.md ;;
                *)      printf '%s\n' "$SC_INSTALL" > INSTALL.md ;;
            esac
            case "$SC_PAGE" in
                '')     ;;
                DELETE) git rm -q docs/install-page.html ;;
                *)      printf '%s\n' "$SC_PAGE" > docs/install-page.html ;;
            esac
            git add -A && git commit -q -m "docs: instructions for the new image"
            git push -q origin main 2>/dev/null
        fi
        if [ -n "$SC_MAIN_FLASHER" ]; then
            printf '%s\n' "$SC_MAIN_FLASHER" > sigmond-flash-latest.sh
            git add -A && git commit -q -m "sigmond-flash-latest.sh, after the build"
            git push -q origin main 2>/dev/null
        fi
    )
    if [ -n "$SC_LOCAL_INSTALL" ] || [ -n "$SC_LOCAL_PAGE" ]; then
        (   cd "$S/repo" || exit 1
            [ -n "$SC_LOCAL_INSTALL" ] && printf '%s\n' "$SC_LOCAL_INSTALL" > INSTALL.md
            [ -n "$SC_LOCAL_PAGE" ] && printf '%s\n' "$SC_LOCAL_PAGE" > docs/install-page.html
            git add -A && git commit -q -m "local only: never pushed"
        )
    fi
    # sigmond: the commit the image installed (pins, the list, lib/, the v3.69
    # changelog and bare-metal doc), then the release docs on origin/main.
    git init -q -b main --bare "$S/sig.git"
    git clone -q "$S/sig.git" "$S/sig-seed" 2>/dev/null
    (   cd "$S/sig-seed" || exit 1
        ln -s "$REAL_LIB" lib
        mkdir -p bin release docs
        printf "_WSJTX_COMMIT = '%s'\n_UBERSDR_COMMIT = '%s'\n" "$_b40" "$_c40" > bin/smd
        {   printf 'version = "%s"\n\n[components]\n' "$v"
            local p
            for p in wsjtx:$_b40 ubersdr_wsprd:$_c40 sigmond-proxmox:$px $OTHER_ROWS; do
                printf '%s = "%s"\n' "${p%%:*}" "${p#*:}"
            done
        } > release/components.toml
        printf '%s\n' "$CL_OLD" > CHANGELOG.md
        bm_doc "sigmond v3.69" v3.69 > docs/install-bare-metal.md
        git add -A && git commit -q -m "sigmond at the build"
        git push -q origin main 2>/dev/null
    )
    local sig; sig="$(git -C "$S/sig-seed" rev-parse HEAD)"
    git clone -q "$S/sig.git" "$S/sig" 2>/dev/null
    (   cd "$S/sig-seed" || exit 1
        case "$SC_CL" in
            KEEP)    ;;
            DELETE)  git rm -q CHANGELOG.md ;;
            DEFAULT) printf '%s\n' "$(cl_doc "$(cl_sec "$v")")" > CHANGELOG.md ;;
            *)       printf '%s\n' "$SC_CL" > CHANGELOG.md ;;
        esac
        case "$SC_BM" in
            DELETE)  git rm -q docs/install-bare-metal.md ;;
            DEFAULT) bm_doc "sigmond $v on 2026-10-08" "$v" > docs/install-bare-metal.md ;;
            *)       printf '%s\n' "$SC_BM" > docs/install-bare-metal.md ;;
        esac
        if [ -n "$(git status --porcelain)" ]; then
            git add -A && git commit -q -m "docs: changelog and bare-metal doc for the new release"
            git push -q origin main 2>/dev/null
        fi
    )
    if [ -n "$SC_LOCAL_CL" ]; then
        (   cd "$S/sig" || exit 1
            printf '%s\n' "$SC_LOCAL_CL" > CHANGELOG.md
            git add -A && git commit -q -m "local only: never pushed"
        )
    fi
    if [ "$SC_NOIMAGE" != 1 ]; then
        printf 'image bytes for %s\n' "$img" > "$S/rig/$img"
        (cd "$S/rig" && sha256sum "$img" > "$stem.sha256")
        local fb; fb="$(sed "s|@@VERSION@@|$v|g" "$S/px-seed/firstboot-v3.sh" | sha256sum | cut -d' ' -f1)"
        # Gate 9 reads the native_built_ lines against the scratch sigmond's
        # constants; gate 4 reads every row against its release list.
        {   printf 'image_version: %s\nappliance_commit: %s\nappliance_tag: %s\nfirstboot_sha256: %s\n%b\n' "$v" "$px" "$v" "$fb" "$SIGFIX_BUILT"
            echo "components (live):"
            printf '    %-16s %s\n' sigmond "${sig:0:9}" ubersdr_wsprd "${_c40:0:7}" wsjtx "${_b40:0:9}"
            local p r
            for p in $OTHER_ROWS; do r="${p#*:}"; printf '    %-16s %s\n' "${p%%:*}" "${r:0:9}"; done
        } > "$S/rig/$stem.manifest.txt"
        printf 'USB image under test: %s\nPHASE D PASS -- NESTED TEST COMPLETE\n' "$img" > "$S/rig/test-v3.log"
        # The bare-metal test passed at this sigmond commit, running the
        # commands of the doc origin/main holds (gate 10).
        local dg=""
        if git -C "$S/sig-seed" show HEAD:docs/install-bare-metal.md > "$S/bm.md" 2>/dev/null; then
            dg="$(PYTHONPATH="$REAL_LIB" python3 -m sigmond.bare_metal_doc digest --doc "$S/bm.md" 2>/dev/null)"
        fi
        printf 'bare_metal_record: 1\nversion: %s\nsigmond_commit: %s\ndoc_commands_sha256: %s\nrelease_list_check: PASS\nsmd_check_exit: 0\nradiod_consumers: PASS\nresult: PASS\nfinished_utc: 2026-10-08T12:00:00Z\n' \
            "$v" "$sig" "${dg:-none}" > "$S/rig/bare-metal/$v-20261008T120000Z.record"
        # Ubuntu 26.04's own record (gate 10u), alike.
        mkdir -p "$S/rig/bare-metal/ubuntu-26.04"
        cp "$S/rig/bare-metal/$v-20261008T120000Z.record" "$S/rig/bare-metal/ubuntu-26.04/"
    fi
    cp "$LIB" "$S/bless/publish-lib.sh"
    cat > "$S/bless/publish-targets.conf" <<'EOF'
rob   gdrive:sigmond-images             pending
mjh   gdrive,root_folder_id=ABC123:     pending
wd30  ssh:wd30:                         pending
bl    gdrive:blessed-only               blessed
EOF
    # The pending-stage targets hold the build in pending/ already.
    local t
    for t in "gdrive/sigmond-images" "gdrive,root_folder_id=ABC123" "home-wd30"; do
        case "$t" in home-wd30) case " $SC_NOPENDING " in *" wd30 "*) continue ;; esac ;; esac
        mkdir -p "$S/remote/$t/pending"
        if [ "$SC_NOIMAGE" != 1 ]; then
            cp "$S/rig/$img" "$S/rig/$stem.sha256" "$S/rig/$stem.manifest.txt" "$S/remote/$t/pending/"
        fi
    done
}

SIGFIX_BUILT="native_built_capture: ok\nnative_built_wsjtx: $_b40\nnative_built_ubersdr_wsprd: $_c40\nnative_provenance_wsjtx: $_b40\nnative_provenance_ubersdr_wsprd: $_c40"

# run_bless <scene> <apply 0|1> [phrase] — sets OUT (CR-stripped) and RC.
# --apply runs under script(1) because the confirmation reads /dev/tty and
# fails closed without one.  The typed phrase goes in through script's stdin.
run_bless() {
    local S="$T/$1" apply="$2" phrase="${3:-publish $SC_VERSION}"
    : > "$S/calls"
    local envs=(SIGMOND_REPO="$S/sig" PROXMOX_REPO="$S/repo" RIG_DIR="$S/rig" PUBLISH_LIB="$S/bless/publish-lib.sh"
                GH_REPO_SLUG=Scratch/sigmond STUB_REMOTE="$S/remote" STUB_CALLS="$S/calls" TMPDIR="$S/tmp" PATH="$T/bin:$PATH")
    if [ "$apply" = 1 ]; then
        OUT="$(cd "$S" && printf '%s\n' "$phrase" | env "${envs[@]}" \
            script -qefc "bash '$BLESS' $SC_VERSION --no-mirror --apply" /dev/null 2>&1)"
        RC=$?
    else
        OUT="$(cd "$S" && env "${envs[@]}" bash "$BLESS" "$SC_VERSION" --no-mirror 2>&1)"
        RC=$?
    fi
    OUT="$(printf '%s' "$OUT" | tr -d '\r')"
    # SHOW="ok apply" prints those scenes' output, for debugging a failure.
    case " ${SHOW:-} " in *" $1 "*) printf '%s\n' "$OUT" | sed 's/^/      | /' ;; esac
}
g7() { grep -F '[gate 7 (install instructions name this release)' <<<"$OUT" || true; }
g8() { grep -F '[gate 8 (changelog names this release)' <<<"$OUT" || true; }
leftover() { find "$T/$1/tmp" -mindepth 1 2>/dev/null | wc -l | tr -d ' '; }

# expect_fail <desc> <must-name...> — gate 7 FAILs, names each of the strings,
# the run exits 1, and nothing is left in TMPDIR.
G7=""
expect_g7_fail() { # <scene> <desc> <needle>...
    local s="$1" desc="$2"; shift 2
    G7="$(g7)"
    has "$desc: gate 7 FAILs" "$G7" " FAIL "
    local nd; for nd in "$@"; do has "$desc: detail names '$nd'" "$G7" "$nd"; done
    chk "$desc: the bless exits 1" "$RC" "1"
    lacks "$desc: no unbound variable" "$OUT" "unbound variable"
    chk "$desc: no temp files left" "$(leftover "$s")" "0"
}

# ═══════════════════════════════════════════════════════════════════════════
echo "gate 7: a correct INSTALL.md and page at origin/main"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; mkscene ok; run_bless ok 0
G7="$(g7)"
has   "gate 7 is reported, named as specified" "$G7" "7 (install instructions name this release)"
has   "gate 7 PASSes"                           "$G7" " PASS "
has   "the PASS detail names the image"         "$G7" "$IMG"
chk   "the bless exits 0"                       "$RC" "0"
has   "all gates pass"                          "$OUT" "ALL GATES PASS"
lacks "no unbound variable"                     "$OUT" "unbound variable"
chk   "no temp files left"                      "$(leftover ok)" "0"

echo "the dry run says what it would publish, and publishes nothing"
has   "dry-run line names the .INSTALL.md"      "$OUT" "$STEM.INSTALL.md"
has   "dry-run line names the .INSTALL.html"    "$OUT" "$STEM.INSTALL.html"
has   "the dry-run line sits in the DRY RUN section" "$(grep -F "$STEM.INSTALL.md" <<<"$OUT" | head -1)" "DRY RUN"
chk   "no rclone, ssh or scp call"              "$(grep -cE '^(rclone|ssh|scp) ' "$T/ok/calls")" "0"
chk   "no Release created"                      "$(grep -c 'release create' "$T/ok/calls")" "0"
chk   "nothing put in any target"               "$(find "$T/ok/remote" -name '*INSTALL*' | wc -l | tr -d ' ')" "0"

echo "gate 7: Status must read current"
sc_reset; SC_INSTALL="$(inst draft 'sigmond v3.70 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene draft; run_bless draft 0
expect_g7_fail draft "Status draft" "Status"
lacks "Status draft: does not blame Verified against" "$G7" "Verified against"
lacks "Status draft: does not blame the page"          "$G7" "install-page.html does not"
has   "Status draft: says what to do"                  "$G7" "release/RELEASE.md"

sc_reset; SC_INSTALL="$(inst 'not current' 'sigmond v3.70 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene notcur; run_bless notcur 0
expect_g7_fail notcur "Status 'not current'" "Status"

sc_reset; SC_INSTALL="$(inst 'currently being rewritten' 'sigmond v3.70 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene currently; run_bless currently 0
expect_g7_fail currently "Status 'currently ...'" "Status"

echo "gate 7: Verified against must name sigmond <VERSION>"
sc_reset; SC_INSTALL="$(inst current 'sigmond v3.69 (1c63a35) with sigmond f01e86f')"; SC_PAGE="$GOOD_PAGE"; mkscene prev; run_bless prev 0
expect_g7_fail prev "Verified against names the previous version" "Verified against"
lacks "previous version: does not blame Status" "$G7" "Status is not"

sc_reset; SC_INSTALL="$(inst current 'sigmond v3.7 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene near1; run_bless near1 0
expect_g7_fail near1 "near miss: v3.7 does not satisfy v3.70" "Verified against"

sc_reset; SC_INSTALL="$(inst current 'sigmond v3.701 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene near2; run_bless near2 0
expect_g7_fail near2 "near miss: v3.701 does not satisfy v3.70" "Verified against"

sc_reset; SC_INSTALL="$(inst current 'sigmond v3.70.1 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene near3; run_bless near3 0
expect_g7_fail near3 "near miss: v3.70.1 does not satisfy v3.70" "Verified against"

sc_reset; SC_INSTALL="$(inst current 'sigmond v3x70 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene near4; run_bless near4 0
expect_g7_fail near4 "near miss: the dot in the version is not a wildcard" "Verified against"

sc_reset; SC_INSTALL="$(inst current 'sigmond v3.70-rc1 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene near5; run_bless near5 0
expect_g7_fail near5 "near miss: v3.70-rc1 does not satisfy v3.70" "Verified against"

sc_reset; SC_INSTALL="$(inst current 'sigmond-appliance v3.70 (4c976c8)')"; SC_PAGE="$GOOD_PAGE"; mkscene noapp; run_bless noapp 0
expect_g7_fail noapp "'sigmond-appliance v3.70' is not 'sigmond v3.70'" "Verified against"

sc_reset; SC_VERSION=v3.7; SC_DATE=20261006
SC_INSTALL="$(inst current 'sigmond v3.70 (4c976c8)')"; SC_PAGE="$(page sigmond-v3.7-20261006-release.img)"; mkscene near6; run_bless near6 0
expect_g7_fail near6 "near miss, other direction: blessing v3.7 against a v3.70 line" "Verified against"

# The version may sit next to punctuation and still count as a whole token.
sc_reset; SC_INSTALL="$(inst current 'the nested rig test of sigmond v3.70, then hardware')"; SC_PAGE="$GOOD_PAGE"; mkscene punct1; run_bless punct1 0
has "a comma after the version still matches" "$(g7)" " PASS "
sc_reset; SC_INSTALL="$(inst current 'checked against sigmond v3.70.')"; SC_PAGE="$GOOD_PAGE"; mkscene punct2; run_bless punct2 0
has "a full stop after the version still matches" "$(g7)" " PASS "
sc_reset; SC_INSTALL="$(inst current '(sigmond v3.70)')"; SC_PAGE="$GOOD_PAGE"; mkscene punct3; run_bless punct3 0
has "parentheses around the version still match" "$(g7)" " PASS "

echo "gate 7: the page must name this image's exact file name"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$OLD_PAGE"; mkscene nopage; run_bless nopage 0
expect_g7_fail nopage "page still names the previous image" "install-page.html does not name"
lacks "page: does not blame Status"           "$G7" "Status is not"
lacks "page: does not blame Verified against" "$G7" "Verified against"

sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$(page sigmond-v3.70-20261007-release.img)"; mkscene nopage2; run_bless nopage2 0
expect_g7_fail nopage2 "page names v3.70 but another build date" "install-page.html does not name"

echo "gate 7: every failure is named when several hold"
sc_reset; SC_INSTALL="$OLD_INST"; SC_PAGE="$OLD_PAGE"; mkscene stale
# The v3.69 documents arrive in no new commit: origin/main still holds them, and
# they read Status: current -- so only the other two conditions fail.
run_bless stale 0
expect_g7_fail stale "documents still describe v3.69" "Verified against" "install-page.html does not name"
lacks "documents still describe v3.69: Status is not blamed" "$G7" "Status is not"
sc_reset; SC_INSTALL="$(inst draft 'sigmond v3.69')"; SC_PAGE="$OLD_PAGE"; mkscene all3; run_bless all3 0
expect_g7_fail all3 "all three wrong" "Status" "Verified against" "install-page.html does not name" "update INSTALL.md and docs/install-page.html in the image repo" "commit and push"

echo "gate 7: a missing file fails cleanly"
sc_reset; SC_INSTALL=DELETE; SC_PAGE="$GOOD_PAGE"; mkscene noinst; run_bless noinst 0
expect_g7_fail noinst "INSTALL.md absent from origin/main" "INSTALL.md is not readable"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE=DELETE; mkscene nopg; run_bless nopg 0
expect_g7_fail nopg "docs/install-page.html absent from origin/main" "install-page.html is not readable"
sc_reset; SC_INSTALL="$(printf '# No header lines at all\n\nBody.\n')"; SC_PAGE="$GOOD_PAGE"; mkscene nohdr; run_bless nohdr 0
expect_g7_fail nohdr "INSTALL.md without Status or Verified lines" "Status" "Verified against"

echo "gate 7: line-ending and quoting variants of a correct file"
sc_reset; SC_INSTALL="$(inst current 'sigmond v3.70 (4c976c8)' | sed 's/$/\r/')"; SC_PAGE="$GOOD_PAGE"; mkscene crlf; run_bless crlf 0
has "CRLF line endings pass" "$(g7)" " PASS "
sc_reset; SC_INSTALL="$(printf '# Guide\n\n**Status:** current\n**Verified against:** sigmond v3.70 (4c976c8)\n')"; SC_PAGE="$GOOD_PAGE"; mkscene plain; run_bless plain 0
has "lines without the '> ' quote prefix pass" "$(g7)" " PASS "

echo "gate 7 reads origin/main: not the working tree, not the tag"
# origin/main holds the previous words; the checkout carries correct ones in an
# unpushed commit.  The gate must fail.
sc_reset; SC_LOCAL_INSTALL="$GOOD_INST"; SC_LOCAL_PAGE="$GOOD_PAGE"; mkscene wtgood; run_bless wtgood 0
expect_g7_fail wtgood "origin/main stale, working tree correct" "Verified against" "install-page.html does not name"
chk "the working tree really differed from origin/main" \
    "$(git -C "$T/wtgood/repo" show origin/main:INSTALL.md | cmp -s - "$T/wtgood/repo/INSTALL.md" && echo same || echo differ)" "differ"
# The reverse: origin/main correct, the checkout carries stale words.  The gate
# must pass, and the tag's own tree (stale in every scene) must not matter.
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"
SC_LOCAL_INSTALL="$(inst draft 'sigmond v3.69')"; SC_LOCAL_PAGE="$OLD_PAGE"; mkscene wtbad; run_bless wtbad 0
has   "origin/main correct, working tree stale: gate 7 PASSes" "$(g7)" " PASS "
lacks "the tag's tree (v3.69 words) is not consulted"          "$(g7)" " FAIL "

echo "gate 7: no image"
sc_reset; SC_NOIMAGE=1; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; mkscene noimg; run_bless noimg 0
expect_g7_fail noimg "no image resolved" "no image to check the page against"
has "gate 3 still reports the missing image" "$OUT" "no image matching"

echo "gate 7: sigmond's docs/install-bare-metal.md names this release"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; mkscene bm_ok; run_bless bm_ok 0
has   "the PASS detail names the bare-metal doc" "$(g7)" "docs/install-bare-metal.md verified against and checks out v3.70"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_BM="$(bm_doc 'sigmond v3.69 on 2026-10-07' v3.70)"; mkscene bm_va; run_bless bm_va 0
expect_g7_fail bm_va "bare-metal doc verified against v3.69" "docs/install-bare-metal.md Verified against does not name 'sigmond v3.70'"
lacks "bare-metal doc: INSTALL.md is not blamed" "$G7" "INSTALL.md Verified"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_BM="$(bm_doc 'sigmond v3.701' v3.70)"; mkscene bm_near; run_bless bm_near 0
expect_g7_fail bm_near "bare-metal doc: v3.701 does not satisfy v3.70" "docs/install-bare-metal.md Verified against"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_BM="$(bm_doc 'sigmond v3.70' v3.69)"; mkscene bm_co; run_bless bm_co 0
expect_g7_fail bm_co "bare-metal doc checks out v3.69" "checks out 'v3.69', not v3.70"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_BM="$(bm_doc 'sigmond v3.70' v3.70 | sed '/^git checkout/d')"; mkscene bm_noco; run_bless bm_noco 0
expect_g7_fail bm_noco "bare-metal doc checks out no release" "checks out 'nothing', not v3.70"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_BM="$(bm_doc 'sigmond v3.70' v3.70 | sed '/^smd bringup/,/components.toml$/d')"; mkscene bm_shape; run_bless bm_shape 0
expect_g7_fail bm_shape "bare-metal doc without a bring-up command" "does not read as the bare-metal test reads it"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_BM=DELETE; mkscene bm_none; run_bless bm_none 0
expect_g7_fail bm_none "bare-metal doc absent from origin/main" "docs/install-bare-metal.md is not readable at sigmond origin/main"
has   "bare-metal doc absent: gate 10 cannot take the digest" "$(grep -F '[gate 10 (' <<<"$OUT")" "cannot take the digest"

# ═══════════════════════════════════════════════════════════════════════════
# Gate 8: the changelog names this release.  Every scene here gets a correct
# INSTALL.md and page, so gate 8 alone decides.
expect_g8_fail() { # <scene> <desc> <needle>...
    local s="$1" desc="$2"; shift 2
    G8="$(g8)"
    has "$desc: gate 8 FAILs" "$G8" " FAIL "
    local nd; for nd in "$@"; do has "$desc: detail names '$nd'" "$G8" "$nd"; done
    has "$desc: detail says commit and push" "$G8" "commit and push CHANGELOG.md in sigmond, then bless (release/RELEASE.md)"
    has "$desc: gate 7 still PASSes" "$(g7)" " PASS "
    chk "$desc: the bless exits 1" "$RC" "1"
    lacks "$desc: no unbound variable" "$OUT" "unbound variable"
    chk "$desc: no temp files left" "$(leftover "$s")" "0"
}
g8ok() { sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; }

echo "gate 8: a v3.70 section at origin/main"
g8ok; mkscene cl_ok; run_bless cl_ok 0
G8="$(g8)"
has   "gate 8 is reported, named as specified" "$G8" "8 (changelog names this release)"
has   "gate 8 PASSes"                           "$G8" " PASS "
has   "the PASS detail counts the section's lines" "$G8" "v3.70 section (2 line(s))"
chk   "the bless exits 0"                       "$RC" "0"
has   "all gates pass"                          "$OUT" "ALL GATES PASS"
has   "dry run names the .CHANGELOG.md"         "$(grep -F "$STEM.CHANGELOG.md" <<<"$OUT" | head -1)" "DRY RUN"
has   "dry run says the notes open with the section" "$OUT" "What's new"
chk   "nothing put in any target"               "$(find "$T/cl_ok/remote" -name '*CHANGELOG*' | wc -l | tr -d ' ')" "0"
chk   "no temp files left"                      "$(leftover cl_ok)" "0"

echo "gate 8: a missing file or section fails"
g8ok; SC_CL=DELETE; mkscene cl_nofile; run_bless cl_nofile 0
expect_g8_fail cl_nofile "CHANGELOG.md absent from origin/main" "CHANGELOG.md is not readable at origin/main" "create CHANGELOG.md"
g8ok; SC_CL=KEEP; mkscene cl_nosec; run_bless cl_nosec 0
expect_g8_fail cl_nosec "only the v3.69 section" "no '## sigmond v3.70' heading" "write the v3.70 section"

echo "gate 8: a draft heading fails"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 ' (draft)')")"; mkscene cl_draft; run_bless cl_draft 0
expect_g8_fail cl_draft "'(draft)' heading" "marked draft" "drop '(draft)'"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 ' — (Draft) for 2026-10-08')")"; mkscene cl_draft2; run_bless cl_draft2 0
expect_g8_fail cl_draft2 "'(Draft)' in other words and case" "marked draft"
# "(draft)" in the BODY, or in another version's heading, does not matter.
g8ok; SC_CL="$(cl_doc "## sigmond v3.71 (draft)

- not yet." "$(cl_sec v3.70)
- An earlier note said (draft) here.")"; mkscene cl_draftelse; run_bless cl_draftelse 0
has "a (draft) elsewhere does not fail v3.70" "$(g8)" " PASS "

echo "gate 8: an empty section fails"
g8ok; SC_CL="$(cl_doc '## sigmond v3.70 — blessed 2026-10-08


')"; mkscene cl_empty; run_bless cl_empty 0
expect_g8_fail cl_empty "heading with only blank lines under it" "no text under its heading" "write what changed"
g8ok; SC_CL="$(printf '# changelog\n\n## sigmond v3.70\n   \n')"; mkscene cl_emptyeof; run_bless cl_emptyeof 0
expect_g8_fail cl_emptyeof "heading at the end of the file, whitespace under it" "no text under its heading"

echo "gate 8: two headings for one version fail"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)" "$(cl_sec v3.70 ' — again')")"; mkscene cl_two; run_bless cl_two 0
expect_g8_fail cl_two "two v3.70 sections" "2 headings for sigmond v3.70" "merge them"

echo "gate 8: the version matches as a whole token"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.701)")"; mkscene cl_n1; run_bless cl_n1 0
expect_g8_fail cl_n1 "a v3.701 section does not name v3.70" "no '## sigmond v3.70' heading"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70.1)")"; mkscene cl_n2; run_bless cl_n2 0
expect_g8_fail cl_n2 "a v3.70.1 section does not name v3.70" "no '## sigmond v3.70' heading"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3x70)")"; mkscene cl_n3; run_bless cl_n3 0
expect_g8_fail cl_n3 "the dot in the version is not a wildcard" "no '## sigmond v3.70' heading"
g8ok; SC_CL="$(cl_doc "$(cl_sec 'v3.70-rc1')")"; mkscene cl_n4; run_bless cl_n4 0
expect_g8_fail cl_n4 "a v3.70-rc1 section does not name v3.70" "no '## sigmond v3.70' heading"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 '')" "$(cl_sec v3.701)" "$(cl_sec v3.7)")"; mkscene cl_n5; run_bless cl_n5 0
has "v3.70 beside v3.701 and v3.7 sections: one heading, PASS" "$(g8)" " PASS "
sc_reset; SC_VERSION=v3.7; SC_DATE=20261006
SC_INSTALL="$(inst current 'sigmond v3.7 (4c976c8)')"; SC_PAGE="$(page sigmond-v3.7-20261006-release.img)"
SC_CL="$(cl_doc "$(cl_sec v3.70)" "$(cl_sec v3.701)")"; mkscene cl_n6; run_bless cl_n6 0
expect_g8_fail cl_n6 "other direction: blessing v3.7 against v3.70 and v3.701 sections" "no '## sigmond v3.7' heading"
g8ok; SC_CL="$(cl_doc "## sigmond  v3.70

- two spaces." "### sigmond v3.70

- a level-3 heading.")"; mkscene cl_n7; run_bless cl_n7 0
expect_g8_fail cl_n7 "a doubled space or a level-3 heading is not the heading" "no '## sigmond v3.70' heading"

echo "gate 8: the section ends at the next '## ' heading, not at '### '"
g8ok; SC_CL="$(cl_doc '## sigmond v3.70

### Install
- Burn the new image.')"; mkscene cl_sub; run_bless cl_sub 0
has "a ### subheading stays inside the section" "$(g8)" "v3.70 section (2 line(s))"

echo "gate 8: CRLF line endings pass"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)" | sed 's/$/\r/')"; mkscene cl_crlf; run_bless cl_crlf 0
has "a CRLF CHANGELOG.md passes" "$(g8)" " PASS "
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 ' (draft)')" | sed 's/$/\r/')"; mkscene cl_crlfd; run_bless cl_crlfd 0
has "a CRLF draft heading still fails" "$(g8)" "marked draft"

echo "gate 8 reads origin/main: not the working tree, not the tag"
g8ok; SC_CL=KEEP; SC_LOCAL_CL="$(cl_doc "$(cl_sec v3.70)")"; mkscene cl_wtgood; run_bless cl_wtgood 0
expect_g8_fail cl_wtgood "origin/main lacks the section, working tree has it" "no '## sigmond v3.70' heading"
g8ok; SC_LOCAL_CL="$(cl_doc "$(cl_sec v3.70 ' (draft)')")"; mkscene cl_wtbad; run_bless cl_wtbad 0
has "origin/main correct, working tree a draft: gate 8 PASSes" "$(g8)" " PASS "

# ═══════════════════════════════════════════════════════════════════════════
echo "--apply: both files reach every target after the image does"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"
# Unpushed, different words in the checkout: the published bytes must come from origin/main.
SC_LOCAL_INSTALL="$(inst current 'sigmond v3.70 (LOCALONLY)')"; SC_LOCAL_PAGE="$(page "$IMG LOCALONLY")"
mkscene apply; run_bless apply 1
R="$T/apply/remote"
chk   "the bless exits 0"                         "$RC" "0"
has   "the Release was created"                   "$(cat "$T/apply/calls")" "release create"
lacks "gate 7 passed first (no BLOCKED)"          "$OUT" "BLOCKED"
chk   "no temp files left"                        "$(leftover apply)" "0"
for pair in "rob:$R/gdrive/sigmond-images" "mjh:$R/gdrive,root_folder_id=ABC123" "wd30:$R/home-wd30" "bl:$R/gdrive/blessed-only"; do
    lab="${pair%%:*}"; dir="${pair#*:}"
    chk "[$lab] the image sits in the blessed directory" "$([ -f "$dir/$IMG" ] && echo yes || echo no)" "yes"
    chk "[$lab] $STEM.INSTALL.md arrived, byte for byte from origin/main" \
        "$(git -C "$T/apply/px.git" show main:INSTALL.md | cmp -s - "$dir/$STEM.INSTALL.md" && echo same || echo differ)" "same"
    chk "[$lab] $STEM.INSTALL.html arrived, byte for byte from origin/main" \
        "$(git -C "$T/apply/px.git" show main:docs/install-page.html | cmp -s - "$dir/$STEM.INSTALL.html" && echo same || echo differ)" "same"
    chk "[$lab] the instructions are not in pending/" "$(ls "$dir/pending" 2>/dev/null | grep -c INSTALL)" "0"
    has "[$lab] the log names both files" "$OUT" "[$lab] instructions: $STEM.INSTALL.md, $STEM.INSTALL.html"
done
lacks "the working tree's words were not published" "$(cat "$R/gdrive/sigmond-images/$STEM.INSTALL.md")" "LOCALONLY"
# Order: the instructions follow the image at each target.
n_mv="$(grep -n "moveto -q gdrive:sigmond-images/pending/$IMG" "$T/apply/calls" | head -1 | cut -d: -f1)"
n_in="$(grep -n "copyto -q .*$STEM.INSTALL.md gdrive:sigmond-images/$STEM.INSTALL.md" "$T/apply/calls" | head -1 | cut -d: -f1)"
chk "[rob] promotion comes before the instructions upload" "$([ -n "$n_mv" ] && [ -n "$n_in" ] && [ "$n_mv" -lt "$n_in" ] && echo before || echo "mv=$n_mv in=$n_in")" "before"
n_up="$(grep -n "copyto -q .*$IMG gdrive:blessed-only/$IMG" "$T/apply/calls" | head -1 | cut -d: -f1)"
n_in="$(grep -n "copyto -q .*$STEM.INSTALL.md gdrive:blessed-only/$STEM.INSTALL.md" "$T/apply/calls" | head -1 | cut -d: -f1)"
chk "[bl] the image upload comes before the instructions upload" "$([ -n "$n_up" ] && [ -n "$n_in" ] && [ "$n_up" -lt "$n_in" ] && echo before || echo "up=$n_up in=$n_in")" "before"
# Not on the Release.
lacks "the Release call attaches no instructions" "$(grep 'release create' "$T/apply/calls")" "INSTALL"
lacks "the release notes mention no instructions" "$(cat "$T/apply/notes.copy" 2>/dev/null)" "INSTALL"
has   "the release notes were captured (the check above looked at something)" "$(cat "$T/apply/notes.copy" 2>/dev/null)" "## sigmond v3.70"

echo "--apply: a failed upload to one Drive warns, marks the target, and leaves the bless at exit 0"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; mkscene upfail
STUB_FAIL_PUT='gdrive:sigmond-images/*INSTALL.html'; export STUB_FAIL_PUT
run_bless upfail 1
unset STUB_FAIL_PUT
R="$T/upfail/remote"
chk   "the bless still exits 0"                     "$RC" "0"
has   "WARNING names the failing target"            "$OUT" "[rob] WARNING"
has   "WARNING says the instructions failed"        "$OUT" "install instructions"
has   "WARNING carries a by-hand command"           "$OUT" "[rob]   by hand"
has   "the by-hand command names the files"         "$(grep -F '[rob]   by hand' <<<"$OUT")" "$STEM.INSTALL.html"
has   "the final NOTE reports a partial publish"    "$OUT" "NOTE: some targets"
chk   "[rob] the image was still promoted"          "$([ -f "$R/gdrive/sigmond-images/$IMG" ] && echo yes || echo no)" "yes"
lacks "[rob] no 'instructions:' success line"       "$OUT" "[rob] instructions:"
for pair in "mjh:$R/gdrive,root_folder_id=ABC123" "wd30:$R/home-wd30" "bl:$R/gdrive/blessed-only"; do
    lab="${pair%%:*}"; dir="${pair#*:}"
    chk "[$lab] still received the .md"   "$([ -f "$dir/$STEM.INSTALL.md" ] && echo yes || echo no)" "yes"
    chk "[$lab] still received the .html" "$([ -f "$dir/$STEM.INSTALL.html" ] && echo yes || echo no)" "yes"
done
chk "no temp files left" "$(leftover upfail)" "0"

echo "--apply: a failed scp to the archive host warns the same way"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; mkscene scpfail
STUB_FAIL_SCP=1; export STUB_FAIL_SCP
run_bless scpfail 1
unset STUB_FAIL_SCP
chk "the bless still exits 0"             "$RC" "0"
has "WARNING names wd30"                  "$OUT" "[wd30] WARNING"
has "the other targets still report success" "$OUT" "[rob] instructions: $STEM.INSTALL.md, $STEM.INSTALL.html"
chk "[wd30] the image was still promoted" "$([ -f "$T/scpfail/remote/home-wd30/$IMG" ] && echo yes || echo no)" "yes"

echo "--apply: a target whose promotion failed gets no instructions"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_NOPENDING=wd30; mkscene nopromo; run_bless nopromo 1
chk   "the bless still exits 0"                  "$RC" "0"
has   "WARNING says wd30 could not be promoted"  "$OUT" "[wd30] WARNING: could not promote"
lacks "no instructions line for wd30"            "$OUT" "[wd30] instructions:"
chk   "[wd30] no instructions file written"      "$(find "$T/nopromo/remote/home-wd30" -name '*INSTALL*' 2>/dev/null | wc -l | tr -d ' ')" "0"
has   "[rob] still got its instructions"         "$OUT" "[rob] instructions:"

# ═══════════════════════════════════════════════════════════════════════════
# The flasher (Michael, 2026-11-03): sigmond-flash-latest.sh lives in each
# download folder under ONE fixed name, so the link the test sites hold never
# changes.  The bless re-uploads it from origin/main every time, after the image
# landed, so the folder's copy never goes stale.  rclone copyto onto the same
# name updates the Drive file in place, which keeps its id and so its link.
GOOD_FLASHER='#!/bin/bash
echo "flash the newest image"'
echo "--apply: the flasher reaches every target, from the image commit, under its fixed name"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$GOOD_FLASHER"; mkscene flash; run_bless flash 1
R="$T/flash/remote"
chk   "the bless exits 0" "$RC" "0"
for pair in "rob:$R/gdrive/sigmond-images" "mjh:$R/gdrive,root_folder_id=ABC123" "wd30:$R/home-wd30" "bl:$R/gdrive/blessed-only"; do
    lab="${pair%%:*}"; dir="${pair#*:}"
    chk "[$lab] sigmond-flash-latest.sh arrived, byte for byte from the image commit" \
        "$(git -C "$T/flash/px.git" show "$(cat "$T/flash/px.commit")":sigmond-flash-latest.sh | cmp -s - "$dir/sigmond-flash-latest.sh" && echo same || echo differ)" "same"
    chk "[$lab] no versioned copy of the flasher" "$(ls "$dir" | grep -c 'flash-latest' )" "1"
    has "[$lab] the log names the flasher" "$OUT" "[$lab] flasher: sigmond-flash-latest.sh"
done
n_mv="$(grep -n "moveto -q gdrive:sigmond-images/pending/$IMG" "$T/flash/calls" | head -1 | cut -d: -f1)"
n_fl="$(grep -n "copyto -q .*sigmond-flash-latest.sh gdrive:sigmond-images/sigmond-flash-latest.sh" "$T/flash/calls" | head -1 | cut -d: -f1)"
chk "[rob] the image lands before the flasher" "$([ -n "$n_mv" ] && [ -n "$n_fl" ] && [ "$n_mv" -lt "$n_fl" ] && echo before || echo "mv=$n_mv fl=$n_fl")" "before"
chk "no temp files left" "$(leftover flash)" "0"

echo "--apply: a flasher pushed to origin/main after the build is not what ships"
MAIN_FLASHER='#!/bin/bash
echo "pushed after the tests: never reviewed"'
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$GOOD_FLASHER"; SC_MAIN_FLASHER="$MAIN_FLASHER"; mkscene flashmain; run_bless flashmain 1
R="$T/flashmain/remote"; PXC="$(cat "$T/flashmain/px.commit")"
FSHA="$(git -C "$T/flashmain/px.git" show "$PXC:sigmond-flash-latest.sh" | sha256sum | cut -d' ' -f1)"
chk   "the bless exits 0" "$RC" "0"
chk   "origin/main really holds another flasher" \
      "$(git -C "$T/flashmain/px.git" show main:sigmond-flash-latest.sh | cmp -s - <(git -C "$T/flashmain/px.git" show "$PXC:sigmond-flash-latest.sh") && echo same || echo differ)" "differ"
for pair in "rob:$R/gdrive/sigmond-images" "bl:$R/gdrive/blessed-only"; do
    lab="${pair%%:*}"; dir="${pair#*:}"
    chk "[$lab] the published flasher is the image commit's" "$(cat "$dir/sigmond-flash-latest.sh")" "$GOOD_FLASHER"
done
has   "before the prompt, the sha256 and the commit are named" "$(sed -n '1,/Type exactly/p' <<<"$OUT")" "sigmond-flash-latest.sh from image commit ${PXC:0:12}, sha256 $FSHA"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$GOOD_FLASHER"; SC_MAIN_FLASHER="$MAIN_FLASHER"; mkscene flashdry; run_bless flashdry 0
PXD="$(cat "$T/flashdry/px.commit")"
has   "the dry run names the commit and sha256" "$OUT" "DRY RUN -- and sigmond-flash-latest.sh from image commit ${PXD:0:12} (sha256 $FSHA)"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$GOOD_FLASHER"; SC_MAIN_FLASHER="$MAIN_FLASHER"; mkscene flashput
STUB_FAIL_PUT='gdrive:sigmond-images/sigmond-flash-latest.sh'; export STUB_FAIL_PUT
run_bless flashput 1
unset STUB_FAIL_PUT
has   "a failed flasher upload: the by-hand line names the image commit" "$(grep -F '[rob]   by hand' <<<"$OUT")" "git show $(cat "$T/flashput/px.commit"):sigmond-flash-latest.sh"

echo "--apply: no flasher at the image commit is a NOTE, not a failure"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; mkscene noflash; run_bless noflash 1
chk   "the bless exits 0" "$RC" "0"
has   "the log says the flasher was not refreshed" "$OUT" "no sigmond-flash-latest.sh at image commit"
chk   "nothing named flash-latest was uploaded" "$(grep -c 'flash-latest' "$T/noflash/calls")" "0"

echo "--apply: a flasher that fails bash -n is not published"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER='#!/bin/bash
if then fi ('; mkscene badflash; run_bless badflash 1
chk   "the bless exits 0" "$RC" "0"
has   "the log warns" "$OUT" "fails bash -n -- not publishing it"
chk   "nothing named flash-latest was uploaded" "$(grep -c 'flash-latest' "$T/badflash/calls")" "0"

# A changed flasher must carry a higher FLASH_VERSION than the copy already in
# the folder: copies people hold only replace themselves when the number goes up.
V1='#!/bin/bash
FLASH_VERSION=2026.11.11.3
echo one'
V1B='#!/bin/bash
FLASH_VERSION=2026.11.11.3
echo one, changed'
V2='#!/bin/bash
FLASH_VERSION=2026.11.13.1
echo two'
seed_flasher() { # seed_flasher <scene> <content> — a copy already published in every folder
    local d
    for d in "gdrive/sigmond-images" "gdrive,root_folder_id=ABC123" "home-wd30" "gdrive/blessed-only"; do
        mkdir -p "$T/$1/remote/$d"; printf '%s\n' "$2" > "$T/$1/remote/$d/sigmond-flash-latest.sh"
    done
}
echo "--apply: a changed flasher without a FLASH_VERSION bump is not published"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$V1B"; mkscene nobump; seed_flasher nobump "$V1"; run_bless nobump 1
chk   "the bless exits 0" "$RC" "0"
has   "the log warns about the bump" "$OUT" "differs from the copy already published but its FLASH_VERSION (2026.11.11.3) is not above"
chk   "nothing named flash-latest was uploaded" "$(grep -c 'copyto.*flash-latest' "$T/nobump/calls")" "0"
chk   "[rob] the published copy is untouched" "$(cat "$T/nobump/remote/gdrive/sigmond-images/sigmond-flash-latest.sh")" "$V1"

echo "--apply: a lower FLASH_VERSION is not published either"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$V1"; mkscene lower; seed_flasher lower "$V2"; run_bless lower 1
has   "the log warns" "$OUT" "is not above that copy's (2026.11.13.1)"
chk   "nothing named flash-latest was uploaded" "$(grep -c 'copyto.*flash-latest' "$T/lower/calls")" "0"

echo "--apply: a bumped flasher is published, and the log names its version"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$V2"; mkscene bumped; seed_flasher bumped "$V1"; run_bless bumped 1
has   "the log names the version" "$OUT" "[rob] flasher: sigmond-flash-latest.sh 2026.11.13.1"
chk   "[rob] the new copy arrived" "$(cat "$T/bumped/remote/gdrive/sigmond-images/sigmond-flash-latest.sh")" "$V2"
lacks "no bump warning" "$OUT" "is not above"

echo "--apply: the same bytes again (a re-run) are published without complaint"
sc_reset; SC_INSTALL="$GOOD_INST"; SC_PAGE="$GOOD_PAGE"; SC_FLASHER="$V1"; mkscene samefl; seed_flasher samefl "$V1"; run_bless samefl 1
has   "the log names the flasher" "$OUT" "[rob] flasher: sigmond-flash-latest.sh 2026.11.11.3"
lacks "no bump warning" "$OUT" "is not above"

echo "--apply: a failing gate 7 blocks everything"
sc_reset; mkscene blocked; run_bless blocked 1
chk   "the bless exits 1"                 "$RC" "1"
has   "BLOCKED"                           "$OUT" "BLOCKED"
chk   "no Release created"                "$(grep -c 'release create' "$T/blocked/calls")" "0"
chk   "nothing moved or uploaded"         "$(grep -cE '^(rclone|ssh|scp) ' "$T/blocked/calls")" "0"
chk   "no temp files left"                "$(leftover blocked)" "0"

# ═══════════════════════════════════════════════════════════════════════════
echo "--apply: the notes open with the changelog section; <stem>.CHANGELOG.md reaches every target"
g8ok; SC_LOCAL_CL="$(cl_doc "$(cl_sec v3.70 ' — LOCALONLY')")"; mkscene cl_apply; run_bless cl_apply 1
R="$T/cl_apply/remote"; NOTESC="$(cat "$T/cl_apply/notes.copy" 2>/dev/null)"
chk   "the bless exits 0"                           "$RC" "0"
has   "the notes carry a What's new heading"        "$NOTESC" "### What's new"
has   "the notes carry the section's first line"    "$NOTESC" "- Firstboot warns about the graphics carve-out."
has   "the notes carry the section's last line"     "$NOTESC" "- The install page names the new image."
has   "the notes link the full changelog"           "$NOTESC" "Full changelog: https://github.com/Scratch/sigmond/blob/main/CHANGELOG.md"
lacks "the notes do not repeat the section heading" "$NOTESC" "blessed 2026-10-08"
lacks "the notes carry no other version's section" "$NOTESC" "The flasher checks the stick"
lacks "the working tree's section was not used"     "$NOTESC" "LOCALONLY"
n_wn="$(grep -n "^### What's new" <<<"$NOTESC" | cut -d: -f1)"
n_ver="$(grep -n '^- Version: ' <<<"$NOTESC" | cut -d: -f1)"
n_log="$(grep -n '^### sigmond commits' <<<"$NOTESC" | cut -d: -f1)"
chk   "What's new comes before the generated record and the commits" \
      "$([ -n "$n_wn" ] && [ -n "$n_ver" ] && [ -n "$n_log" ] && [ "$n_wn" -lt "$n_ver" ] && [ "$n_ver" -lt "$n_log" ] && echo before || echo "wn=$n_wn ver=$n_ver log=$n_log")" "before"
has   "the confirmation showed the section"         "$OUT" "- Firstboot warns about the graphics carve-out."
WANT_CL="$(printf '%s\n\n%s\n' "$(cl_sec v3.70)" "Full changelog: https://github.com/Scratch/sigmond/blob/main/CHANGELOG.md")"
for pair in "rob:$R/gdrive/sigmond-images" "mjh:$R/gdrive,root_folder_id=ABC123" "wd30:$R/home-wd30" "bl:$R/gdrive/blessed-only"; do
    lab="${pair%%:*}"; dir="${pair#*:}"
    chk "[$lab] $STEM.CHANGELOG.md holds the v3.70 section and the link" "$(cat "$dir/$STEM.CHANGELOG.md" 2>/dev/null)" "$WANT_CL"
    chk "[$lab] the changelog is not in pending/" "$(ls "$dir/pending" 2>/dev/null | grep -c CHANGELOG)" "0"
    has "[$lab] the log names the changelog" "$OUT" "[$lab] changelog: $STEM.CHANGELOG.md"
done
n_mv="$(grep -n "moveto -q gdrive:sigmond-images/pending/$IMG" "$T/cl_apply/calls" | head -1 | cut -d: -f1)"
n_cl="$(grep -n "copyto -q .*$STEM.CHANGELOG.md gdrive:sigmond-images/$STEM.CHANGELOG.md" "$T/cl_apply/calls" | head -1 | cut -d: -f1)"
chk "[rob] promotion comes before the changelog upload" "$([ -n "$n_mv" ] && [ -n "$n_cl" ] && [ "$n_mv" -lt "$n_cl" ] && echo before || echo "mv=$n_mv cl=$n_cl")" "before"
lacks "the Release call attaches no changelog file" "$(grep 'release create' "$T/cl_apply/calls")" "CHANGELOG"
chk   "no temp files left" "$(leftover cl_apply)" "0"

echo "--apply: the published file keeps the section's own bytes"
g8ok; SC_CL="$(cl_doc '## sigmond v3.70 — blessed 2026-10-08

### Install
- Burn the new image.

### Fixes
- The panel shows the right version.')"; mkscene cl_bytes; run_bless cl_bytes 1
chk "[rob] subheadings and blank lines survive" "$(cat "$T/cl_bytes/remote/gdrive/sigmond-images/$STEM.CHANGELOG.md")" "## sigmond v3.70 — blessed 2026-10-08

### Install
- Burn the new image.

### Fixes
- The panel shows the right version.

Full changelog: https://github.com/Scratch/sigmond/blob/main/CHANGELOG.md"

echo "dry run: the same leak shows before anyone types --apply (v3.103, 2026-12-29)"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Uploads now go to 192.168.1.14 first.")"; mkscene cl_dryleak; run_bless cl_dryleak 0
chk   "dry run with a leak exits 1"    "$RC" "1"
has   "dry run: FATAL names the leak"  "$OUT" "hard-stop leak shape"
has   "dry run: the hit line is shown" "$OUT" "Uploads now go to 192.168.1.14 first."
lacks "dry run: no offer to publish"   "$OUT" "Re-run with --apply to publish"
chk   "dry run: no temp files left"    "$(leftover cl_dryleak)" "0"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Uploads go first.")"; mkscene cl_cleandry; run_bless cl_cleandry 0
chk   "clean dry run exits 0"          "$RC" "0"
has   "clean dry run says it looked"   "$OUT" "self-check"
has   "clean dry run offers --apply"   "$OUT" "Re-run with --apply to publish"
chk   "clean dry run creates nothing"  "$(grep -cE 'release create|^(rclone|ssh|scp) ' "$T/cl_cleandry/calls")" "0"
echo "--apply: a hard-stop leak in the changelog section refuses the bless"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Uploads now go to 192.168.1.14 first.")"; mkscene cl_leakip; run_bless cl_leakip 1
chk   "the bless exits 1"              "$RC" "1"
has   "FATAL names the leak"           "$OUT" "hard-stop leak shape"
has   "the hit line is shown"          "$OUT" "Uploads now go to 192.168.1.14 first."
has   "the remedy names CHANGELOG.md"  "$OUT" "this is CHANGELOG.md's v3.70 section on origin/main"
lacks "the remedy does not blame the tag" "$OUT" "is poisoned"
chk   "no Release created"             "$(grep -c 'release create' "$T/cl_leakip/calls")" "0"
chk   "nothing moved or uploaded"      "$(grep -cE '^(rclone|ssh|scp) ' "$T/cl_leakip/calls")" "0"
chk   "no temp files left"             "$(leftover cl_leakip)" "0"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Log in as ops@station to check.")"; mkscene cl_leakat; run_bless cl_leakat 1
chk   "user@host: the bless exits 1"   "$RC" "1"
has   "user@host: matched as such"     "$OUT" "a user@host reference"
chk   "user@host: no Release created"  "$(grep -c 'release create' "$T/cl_leakat/calls")" "0"
# Site notation, callsign@grid (docs/GLOSSARY.md), is public and no address:
# v3.96's first --apply refused on commit 95dec26's subject "(AC0G@EM38)".
# The exemption covers that one shape; a host behind it still refuses.
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- A site is a callsign and a grid (AC0G@EM38); AC0G/B1A@EM38ww W2NAF@FN20 too.")"; mkscene cl_site
# The FLAGGED tier still asks for a reading (AC0G/B1A looks like a path);
# that tier takes the deliberate phrase, the hard stop took nothing.
run_bless cl_site 1 "I reviewed 1 flagged lines, publish v3.70"
chk   "callsign@grid: the bless exits 0"     "$RC" "0"
lacks "callsign@grid: no leak reported"      "$OUT" "hard-stop leak shape"
chk   "callsign@grid: the Release is created" "$(grep -c 'release create' "$T/cl_site/calls")" "1"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Site AC0G@EM38, reached as ops@station.")"; mkscene cl_sitemix; run_bless cl_sitemix 1
chk   "callsign@grid beside user@host: the bless exits 1" "$RC" "1"
has   "callsign@grid beside user@host: matched"           "$OUT" "a user@host reference"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Reach it at AC0G@EM38.lan for now.")"; mkscene cl_sitehost; run_bless cl_sitehost 1
chk   "callsign@grid with a domain: the bless exits 1"   "$RC" "1"
has   "callsign@grid with a domain: matched"             "$OUT" "a user@host reference"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Log in as root@EM38 first.")"; mkscene cl_sitelower; run_bless cl_sitelower 1
chk   "lowercase user before a grid-shaped host: the bless exits 1" "$RC" "1"
# The two shape names themselves, user@host and callsign@grid, are placeholders a
# commit about this very scanner uses (d7ca7a34's subject; v3.97's first --apply
# refused on it).  As whole words they name no account and no host; any longer
# token still refuses.
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- bless-release: callsign@grid site notation is no user@host leak")"; mkscene cl_names; run_bless cl_names 1
chk   "placeholder names: the Release is created"   "$(grep -c 'release create' "$T/cl_names/calls")" "1"
chk   "placeholder names: the bless exits 0"        "$RC" "0"
lacks "placeholder names: no leak reported"         "$OUT" "hard-stop leak shape"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Reach it as user@hostname now.")"; mkscene cl_namelong; run_bless cl_namelong 1
chk   "user@hostname is no placeholder: the bless exits 1" "$RC" "1"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Reach it as user@host.lan now.")"; mkscene cl_namedom; run_bless cl_namedom 1
chk   "user@host.lan is no placeholder: the bless exits 1" "$RC" "1"
# Gate 8 itself does not scan: the leak check after the gates refuses, dry run or not.
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Uploads now go to 192.168.1.14 first.")"; mkscene cl_leakdry; run_bless cl_leakdry 0
has   "dry run: gate 8 passes a section the --apply leak check will refuse" "$(g8)" " PASS "

echo "--apply: a leak in the section HEADING refuses too (the heading is published in <stem>.CHANGELOG.md)"
# The notes carry only the body, so these shapes reach the scan only through
# the published file.  A review of 3789ffb found the heading went out unscanned.
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 ' — tested at 10.0.0.5')")"; mkscene cl_hdip; run_bless cl_hdip 1
has   "heading IP: gate 8 passed first"        "$OUT" "[gate 8 (changelog names this release)]            PASS"
chk   "heading IP: the bless exits 1"          "$RC" "1"
has   "heading IP: FATAL"                      "$OUT" "hard-stop leak shape"
has   "heading IP: names the published file and the line" "$OUT" "$STEM.CHANGELOG.md line 1: ## sigmond v3.70 — tested at 10.0.0.5"
has   "heading IP: remedy names CHANGELOG.md"  "$OUT" "this is CHANGELOG.md's v3.70 section on origin/main (its heading or its text)"
lacks "heading IP: the notes never carried it" "$(grep -F 'line ' <<<"$OUT" | grep -vF "$STEM.CHANGELOG.md line")" "10.0.0.5"
chk   "heading IP: no Release created"         "$(grep -c 'release create' "$T/cl_hdip/calls")" "0"
chk   "heading IP: nothing moved or uploaded"  "$(grep -cE '^(rclone|ssh|scp) ' "$T/cl_hdip/calls")" "0"
chk   "heading IP: no temp files left"         "$(leftover cl_hdip)" "0"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 ' — checked by ops@station')")"; mkscene cl_hdat; run_bless cl_hdat 1
chk   "heading user@host: the bless exits 1"   "$RC" "1"
has   "heading user@host: matched as such"     "$OUT" "a user@host reference"
chk   "heading user@host: no Release created"  "$(grep -c 'release create' "$T/cl_hdat/calls")" "0"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 ' — tested on b4-prox')")"; mkscene cl_hdflag; run_bless cl_hdflag 1
has   "heading flagged: the heading line is flagged" "$OUT" "## sigmond v3.70 — tested on b4-prox"
has   "heading flagged: as a hostname shape"   "$OUT" "a hyphenated hostname-shaped token"
has   "heading flagged: the plain phrase is not enough" "$OUT" "confirmation not given"
chk   "heading flagged: the bless exits 1"     "$RC" "1"
chk   "heading flagged: no Release created"    "$(grep -c 'release create' "$T/cl_hdflag/calls")" "0"
# The deliberate phrase does publish it: the flag asks for a reading, not a refusal.
run_bless_phrase() { run_bless "$1" 1 "$2"; }  # <scene> <phrase>
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70 ' — tested on b4-prox')")"; mkscene cl_hdflag2
run_bless_phrase cl_hdflag2 "I reviewed 1 flagged lines, publish v3.70"
chk   "heading flagged, deliberate phrase: the bless exits 0" "$RC" "0"
has   "heading flagged, deliberate phrase: the Release was created" "$(cat "$T/cl_hdflag2/calls")" "release create"
has   "heading flagged, deliberate phrase: the heading was published as written" \
      "$(head -1 "$T/cl_hdflag2/remote/gdrive/sigmond-images/$STEM.CHANGELOG.md" 2>/dev/null)" "## sigmond v3.70 — tested on b4-prox"

echo "--apply: a flagged shape in the section demands the deliberate confirmation"
g8ok; SC_CL="$(cl_doc "$(cl_sec v3.70)
- Config moved to /etc/sigmond/fleet.toml.")"; mkscene cl_flag; run_bless cl_flag 1
has   "the line is flagged"                      "$OUT" "Config moved to /etc/sigmond/fleet.toml."
has   "as a path"                                "$OUT" "an absolute Unix path"
has   "the plain phrase is not enough"           "$OUT" "confirmation not given"
chk   "the bless exits 1"                        "$RC" "1"
chk   "no Release created"                       "$(grep -c 'release create' "$T/cl_flag/calls")" "0"

echo "--apply: a failed changelog upload warns and leaves the bless at exit 0"
g8ok; mkscene cl_upfail
STUB_FAIL_PUT='gdrive:sigmond-images/*CHANGELOG.md'; export STUB_FAIL_PUT
run_bless cl_upfail 1
unset STUB_FAIL_PUT
R="$T/cl_upfail/remote"
chk   "the bless still exits 0"                   "$RC" "0"
has   "WARNING names the target and the changelog" "$OUT" "[rob] WARNING: could not publish the changelog"
has   "the by-hand recipe names the file"         "$(grep -F '[rob]   by hand' <<<"$OUT")" "$STEM.CHANGELOG.md"
has   "the by-hand recipe names the link"         "$(grep -F '[rob]   by hand' <<<"$OUT")" "Full changelog: https://github.com/Scratch/sigmond/blob/main/CHANGELOG.md"
has   "the final NOTE reports a partial publish"  "$OUT" "NOTE: some targets"
has   "[rob] still got its instructions"          "$OUT" "[rob] instructions: $STEM.INSTALL.md, $STEM.INSTALL.html"
lacks "[rob] no 'changelog:' success line"        "$OUT" "[rob] changelog:"
chk   "[mjh] still received the changelog"        "$([ -f "$R/gdrive,root_folder_id=ABC123/$STEM.CHANGELOG.md" ] && echo yes || echo no)" "yes"
has   "the Release was created"                   "$(cat "$T/cl_upfail/calls")" "release create"

echo "--apply: a target whose promotion failed gets no changelog"
g8ok; SC_NOPENDING=wd30; mkscene cl_nopromo; run_bless cl_nopromo 1
chk   "[wd30] no changelog file written" "$(find "$T/cl_nopromo/remote/home-wd30" -name '*CHANGELOG*' 2>/dev/null | wc -l | tr -d ' ')" "0"
lacks "no changelog line for wd30"       "$OUT" "[wd30] changelog:"

echo "--apply: a failing gate 8 blocks everything"
g8ok; SC_CL=KEEP; mkscene cl_blocked; run_bless cl_blocked 1
chk   "the bless exits 1"         "$RC" "1"
has   "BLOCKED"                   "$OUT" "BLOCKED"
chk   "no Release created"        "$(grep -c 'release create' "$T/cl_blocked/calls")" "0"
chk   "nothing moved or uploaded" "$(grep -cE '^(rclone|ssh|scp) ' "$T/cl_blocked/calls")" "0"
chk   "no temp files left"        "$(leftover cl_blocked)" "0"

echo
printf '%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
