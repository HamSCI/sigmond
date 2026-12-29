# Native binaries in sigmond client repos

Some sigmond clients depend on native (C / C++ / Fortran) executables or
libraries that don't ship via apt or PyPI: `dumphfdl` for `hfdl-recorder`,
`mag-usb` for `mag-recorder`, `wsprd` / `jt9` for `wspr-recorder`,
PHaRLAP for `hf-timestd`. This doc defines the convention every client
should use to manage them.

The goal is a **single, predictable layout** that lets `install.sh` do
the right thing on a fresh host without operator intervention, while
keeping the door open for a from-source rebuild on architectures or
distros the prebuilt doesn't cover.

## TL;DR — the contract

Inside each client repo:

```
<repo>/bin/<binary>                  # prebuilt, committed to git
<repo>/bin/<binary>.provenance       # YAML sidecar (see schema below)
<repo>/scripts/build-<binary>.sh     # idempotent from-source build
<repo>/scripts/install.sh            # uses the prebuilt; falls back to build
```

`install.sh` decides between the prebuilt and the from-source build using
the rules in [§ install.sh fallback contract](#installsh-fallback-contract).
The prebuilt is always the fast path; the build script is always the
escape hatch.

## When to ship prebuilt vs build-on-install

Decide per binary on three axes. There's no universal answer — `mag-usb`
and `dumphfdl` correctly land on different sides.

| Axis | Favors prebuilt | Favors build-fresh |
|---|---|---|
| Build cost | > 5 min wall clock, > 3 system packages, or pulls multiple upstream git repos | seconds, standard build-essential |
| Upstream churn | source is pinned / rarely changes | tracks upstream master closely |
| Architecture spread | x86_64 only, on stock Debian | likely to run on ARM / RPi / non-Debian |
| Repo size impact | binary ≲ 10 MB | binary > 50 MB (then use git-lfs or release-asset fetch) |

If two axes favor prebuilt, ship prebuilt **and** keep the build script.
If two axes favor build-fresh, ship the build script only.

Current sigmond clients:

| Client | Binary | Decision | Why |
|---|---|---|---|
| `hfdl-recorder` | `dumphfdl` (+ libacars, liquid-dsp) | **both** (prebuilt + script) | ~15 min build, 3 upstream clones, 10+ apt deps |
| `wspr-recorder` | `wsprd`, `jt9` | **both** (prebuilt + script) | two implementations, one selected — see "Two builds of the same two binaries" |
| `mag-recorder` | `mag-usb` | **both** (prebuilt + script) | small build but likely RPi target (ARM); ship x86_64 prebuilt, build-fresh covers ARM |
| `hf-timestd` | PHaRLAP | **external only** | closed-source (DST), can't redistribute — operator-staged via the client's `scripts/install-pharlap.sh` (or baked into the **controlled** DASI2 golden image as single-licensee internal use). GCC/gfortran-built static libs in 4.7.4 — no Intel Fortran, no MATLAB MCR. |
| `hf-timestd` | pyLAP | **build-on-install (pinned)** | open fork (`HamSCI/PyLap`) built into the venv; pin (`PYLAP_REF`) lives in the client's `scripts/ensure-pylap.sh` — the single idempotent builder run by both `install.sh` and `deploy.toml` `[build].steps`, so clones self-heal raytracing after a venv rebuild. Stand-alone: paths derive from the script's own location, no sigmond required. |

`iri2020` is a pip-installable git dep handled by `uv` — it doesn't fit
the binary `.provenance` contract, but the same *pin the source* principle
applies: it's pinned via `@<sha>` in hf-timestd's `pyproject.toml` and
locked in its `uv.lock`.

## Upstream C projects sigmond builds itself

`ka9q-radio` (radiod, plus the in-tree `fobos` driver) and `ka9q-web`
(2.91, which needs no library of its own) are a different case from the
client binaries above: their source repos are **upstream** and not
sigmond-owned (`ka9q/ka9q-radio`, `wa2n-code/ka9q-web`), so sigmond cannot commit a prebuilt binary +
provenance sidecar *into* them. sigmond builds them from source on the
host instead (`_install_radiod_native`, `_install_ka9q_web_native` in
`bin/smd`).

The mag-usb principles still apply — only the **location** of the pin and
provenance moves out of the (un-ownable) upstream repo and into sigmond:

| Principle | Client-binary case | Upstream-built case |
|---|---|---|
| Pin the source | `.provenance` `upstream.sha` committed in the client repo | a pinned commit SHA in sigmond (`release/components.toml` for ka9q-web, ka9q-radio pin) — never a bare branch / HEAD |
| Record provenance | `bin/<binary>.provenance` committed to git | written to `/var/lib/sigmond/build-manifest/<component>.toml` after the build |
| Idempotent build | `scripts/build-<binary>.sh` | the `_install_*_native` / `_build_*` helpers (they sha-check before rebuilding) |
| Verify on host | `install.sh` provenance check | surfaced in `smd admin diag` (cf. the `ka9q_python_compat` cross-repo pin rule) |

### Current compliance

| Component | Native dep | Source | Pinned? | Provenance? | Gap to close |
|---|---|---|---|---|---|
| `ka9q-radio` | radiod + `fobos` driver | `ka9q/ka9q-radio` (fobos in-tree) | tracks upstream | no | `fobos` disabled by default; `libfobos` is proprietary/external, so it stays opt-in |
| `ka9q-web` | none (2.91 drops libonion; nginx serves the page) | `wa2n-code/ka9q-web` | **yes** — by the release list (`release/components.toml`) | **yes** — `build-manifest/ka9q-web.toml` | pin (release list) + manifest.  `smd admin diag` does not drift-check it (`_expected_build_pins` lists only wsjtx and ubersdr); align's staleness check compares the build manifest's recorded commit with the checkout |
| `wspr-recorder`, `psk-recorder` | `wsprd`, `jt9` (WSJT-X) | `WSJTX/wsjtx` | **yes** — `_WSJTX_COMMIT` | **yes** — `build-manifest/wsjtx-decoders.toml` | ✓ the FALLBACK since 2026-10-24 |
| `wspr-recorder`, `psk-recorder` | `wsprd`, `jt9` (UberSDR) | `madpsy/ubersdr_wsprd` (below) | **yes** — `_UBERSDR_COMMIT` | **yes** — `build-manifest/ubersdr-decoders.toml` | ✓ the DEFAULT; selection gated on a parity check |

**The UberSDR pin is back on madpsy.**  From 2026-11-25 to 2026-12-21
`_UBERSDR_REPO` named Rob's fork, `rrobinett/ubersdr_wsprd`, and
`_UBERSDR_COMMIT` its 668cfd2: madpsy main 1ff0079 plus `wsprd -I DIR` and
`jt9 --carrier-dir DIR` (carrier IQ wavs).  madpsy merged that work as
e8c2c52 (#8), so the pin moved back to madpsy's main, 3bfa5e8.
From v3.101 the pin is madpsy main 88e8f6a.  madpsy merged Rob's PR #9 on
2026-12-24 as e9f01498: `jt9 --fst4w` sizes its sample buffer to the file's
period instead of 30 minutes (about 41 MB less per jt9, identical decodes).
88e8f6a adds two madpsy commits: a bound for periods under 15 s, and a
build.sh that builds in Ubuntu 24.04 Docker, which sigmond's own cmake build
does not use.  3bfa5e8
holds everything 668cfd2 held, plus `jt9 -s` honouring `--nn`, the rjtty
JTTY receiver and the WebAssembly builds.  None of those changes what our
clients run.

The UberSDR build and `smd align --apply` point a checkout's origin at
`_UBERSDR_REPO` before they fetch, and so does an install or bring-up step
under `--release-list` (`_native_repoint_origin`, one `origin repointed`
line, idempotent).  It rewrites any origin that differs from the constant,
so every checkout now points back at madpsy.

madpsy merged #8 as a new commit, so 668cfd2 sits on no madpsy branch, and
an older release list still names it.  A branch fetch never brings it.  When
the checkout of the pin fails after the usual fetch, the build fetches the
pin by its sha and tries once more.  GitHub serves a fork's commit by sha
from the parent repo's URL (checked 2026-12-21 with
`git fetch https://github.com/madpsy/ubersdr_wsprd.git 668cfd2…`).  An
older smd carries its own `_UBERSDR_REPO`, the fork, so a rollback to such a
release repoints the checkout to the fork and finds 668cfd2 there.

ka9q-web was the first migration: it is pinned in `release/components.toml`
and `_build_ka9q_web` writes
`/var/lib/sigmond/build-manifest/ka9q-web.toml` after each build.  ka9q-web 2.91
runs under nginx and systemd socket activation (one socket per radiod, one
worker per browser, at most five browsers per page), so the build needs no
libonion.  A leftover `/opt/git/sigmond/onion` checkout shows as a stray. The
`smd admin diag` now compares each installed build manifest against the current
pins (`_diag_build_manifests` / `_expected_build_pins`) — the
upstream-built analogue of `install.sh`'s provenance check — and warns
with a rebuild hint on drift. The remaining work is applying the same
pin + manifest + diag treatment to any future upstream-built dep. The
principles are identical to mag-usb; only the storage location differs
because we don't own the source repo.

### Two builds of the same two binaries

`wsprd` and `jt9` are the one case where sigmond builds **two
implementations of the same binary** and chooses between them, so the
layout differs from everything above:

    /usr/local/libexec/sigmond/decoders/ubersdr/{wsprd,jt9}
    /usr/local/libexec/sigmond/decoders/wsjtx/{wsprd,jt9}
    /usr/local/bin/{wsprd,jt9}  ->  ../libexec/sigmond/decoders/<selected>/…

Neither owns `/usr/local/bin`.  Clients resolve both by name off PATH
(`shutil.which`), so selection is one atomic symlink swap: no client
change, and a fallback costs no rebuild.  `[decoders] implementation` in
`coordination.toml` picks one (default `ubersdr`); `smd admin decoders
[--select IMPL]` shows and switches it.

Selection is **gated on a parity check**, not merely preceded by one.
UberSDR's binaries claim byte-identical output to WSJT-X's, and the build
proves that with upstream's own comparison against WSJT-X's stored outputs
before installing.  A build that does not match is not installed, and
`_select_decoders` refuses it even if it somehow is.  The reason is the
shape of the failure: a wrong decoder does not crash, it decodes slightly
differently, and the station keeps uploading for as long as nobody looks.

The one exception is the operator's: `[decoders] operator_override = true`
in `coordination.toml` (WWV-2, 2026-11-16, whose operator chose an ubersdr
build whose parity check had failed).  Then `_select_decoders` selects the
chosen build with a warning that names its parity state, `_build_decoders`
never falls back while the chosen binaries are on disk, an absent
`implementation` means "the build that is live now", and `smd check`'s
WSPR line and `smd admin decoders` say the build is held
(`sigmond.decoder_choice`).

⛔ **No `-march=native` on the UberSDR build**, deliberately — the inverse
of the `-fbounds-check` rule for the WSJT-X build, and the same cause.
Upstream sets `-ffp-contract=off` on every decoder source so each multiply
and add rounds exactly as WSJT-X rounds it; that is what makes the output
identical.  Its `x86-64-v3` default is already tuned, and `_decoder_x86_arch`
drops to the compiler baseline on a CPU without AVX2/FMA/BMI2 — there a v3
binary does not run slowly, it dies with SIGILL, which looks from the
client's side exactly like a decoder that decodes nothing.

Full design: `tasks/decoder-ubersdr-migration.md`.

`smd update` holds these pinned sources at their pin. `wsjtx` and
`ubersdr_wsprd` carry no `.pin` file, because sigmond's build checks the
commit out. So
`smd update` reads their pins from the same constants the builds use
(`_native_build_pins` in `bin/smd`). A checkout at its pin shows as
`HELD — pinned by sigmond's native build`; the plan pulls nothing and
restarts nothing for it. `smd update --unpin` does not release it, because
a pull would move the source off the commit the installed library was built
from.

A checkout off its pin gets its build. When a sigmond commit moves a pin,
the checkout and the installed binary both still hold the old commit.
`smd update` then plans one step for the build that owns the source, for
example `[native-build] ubersdr-decoders` with the line
`rebuild ubersdr-decoders: pin 529ec5d → 5eeeb53`. The build fetches the
new pin, checks it out, rebuilds, and writes its build manifest. `smd doctor` reports a
checkout off its pin as `off-pin` (or `detached`, on a detached HEAD).

The step runs `smd admin native-build --apply` as the `bin/smd` on disk, not
as the smd process that planned the update. The update may have pulled
sigmond a moment earlier, and only the pulled file knows the new pin.
sigmond's `install.sh` runs the same command at its end. An older smd that
pulls a newer sigmond runs the newer `install.sh`, so the newer pin still
lands in that one `smd update --apply`. At the pin, the command does
nothing. Move a pin by bumping the constant.

A checkout at its pin can still need its build. UberSDR's parity check
refuses to install a build that decodes differently, and then the checkout
sits at the new pin while the old decoders stay installed. So the command
also compares the pin with the commit the installed build records: the
decoders' `.provenance` marker first, then the build manifest. `smd admin
diag` checks the same manifests. A source with no build record at all
stays held, because a host that never built UberSDR's decoders should not
retry the build on every update.

The update runs the command as root, through `sudo -n` when the operator
runs `smd update` as themselves. A failed build leaves a marker named for
its builder, such as `/var/lib/sigmond/native-build-failed/ubersdr-decoders`.
`smd doctor` reports each marker. Only that builder's own success removes
its marker, or a full run (no builder named) that finds the builder not
due. If `install.sh`'s run of the command dies before it can write a
marker, `install.sh` records an `install` marker through `smd admin
native-build --mark-failed`; only a full run that succeeds removes that
one. The recorders' group can write `/var/lib/sigmond`, so smd writes and
removes these markers through `sigmond.safe_write`, which never follows a
link: a link planted at a marker gets replaced, and its target stays as it
was.

Only root creates the marker directory. `install.sh`'s run of the command
makes it, root:root 0755 whatever root's umask. Root then uses the
directory only while root owns it, and reads, writes and removes each
marker relative to one open descriptor on it, never by path. smd run by
another user never creates the directory, and never deletes a marker with a
path-based `rm`. When it lacks permission, it runs itself again as root
(`sudo -n`, with `--mark-failed` or `--clear-failed`), through the same
code. After a ka9q-web rebuild, the command prints a
reminder to restart ka9q-web; it does not restart the viewer itself.  Workers
start per browser from the installed binary, so a rebuilt binary serves the
next browser to connect.

`smd align --apply` runs these builds too, so a station need not wait for
`smd update`.  It runs the UberSDR decoder build and the
wsjtx build when each falls due, and a dry run lists each as `native rebuild
due`.  It also rebuilds ka9q-radio and ka9q-web whose binary trails the
checkout.  The dry run names a radiod rebuild `REBUILDS and RESTARTS radiod`,
with the reason.  A radiod rebuilt but not yet restarted leaves a restart due.
ka9q-web writes its build record only after a real build.  align never builds
a ka9q-radio that the site profile marks `locally_managed`.  An align that
runs under an older smd skips the native rebuilds and says so.  On a station
still on the old resident ka9q-web, align also migrates it to nginx and
sockets, and retries on every run until the migration succeeds.  A ka9q-web build
that fails leaves the old binary running and a failure marker for `smd
doctor`; align finishes the rest of the alignment and exits 1.

Git in these checkouts runs as the tree's owner, never as root. `smd
install` elevates itself, so on v3.85 and earlier images each build's
`git clone` ran as root and left wsjtx and ubersdr_wsprd root-owned.
A build running as root now clones as `sigmond`. Before it fetches, it gives
a root-owned or split-owned tree back to `sigmond:sigmond`, the owner
`install.sh` gives `/opt/git/sigmond`.

## Every pin comes from the release, and `smd update --latest`

Michael, 2026-11-20: "Any pinning or version specifications should reside
in the base repo and not vary per station."  The image, a bare-metal
install and `smd align` carry a station to one sigmond version, and all
three land the pins sigmond's own code names.  No station keeps a pin of
its own.

- **wsjtx and ubersdr_wsprd** build from the constants in `bin/smd`
  (`_WSJTX_COMMIT`, `_UBERSDR_COMMIT`).  Every lookup goes through
  `_native_pin()`, so builds, `smd update`, `smd doctor` and the drift report
  agree on one commit.
- **ka9q-web** (2.91, `wa2n-code/ka9q-web`; no libonion) has no constant and
  is not in `_native_pin()`.  Its commit is the one `release/components.toml`
  names: `smd install --release-list` passes it to the build as its ref, and
  `smd align` reads the same list.
- **ka9q-radio has one owner: ka9q-python.**  Its pin comes from
  ka9q-python's compat commit (`sync_types.py --apply`), never from
  track-main.  ka9q-python follows main like any component, so an image
  gets the newest ka9q-radio that ka9q-python was validated against.
- **Pinned on purpose:** wsjtx and ft8_lib (fallback decoders,
  `provenance.PINNED_ON_PURPOSE`).  Only a hand-bumped pin moves them;
  `smd version` shows them as `pinned`.
- **`/etc/sigmond/component-pins.toml`** retired in v3.94.  Image builds
  from 2026-11-11 wrote it under `SIGMOND_TRACK_MAIN=1`, and until v3.94 an
  entry in it won over the constant: SIGMA, KFS-MAIN and AC1SN held
  ubersdr_wsprd at 8719788 that way.  smd no longer reads or writes it.
  The drift report names a station that still has one, and
  `smd align --apply` renames it to `component-pins.toml.retired-<UTC
  date>`, after which align's native rebuilds bring the binaries to the
  release's pins.
- **`/etc/sigmond/catalog.toml`** may hold only fields that differ from
  `etc/catalog.toml`.  The drift report lists every field of its
  `[client.*]`, `[deprecated.*]` and `[profile.*]` entries; `smd align
  --apply` runs `smd config catalog-prune`'s code, which drops the copies
  after a dated backup (`catalog.toml.bak-<UTC date>`, never overwritten).
  A field that differs, such as a staging-fork `repo` or an operator's own
  profile, stays a drift item until the operator removes it.  The prune
  carries every other table (`[components] locally_managed`, say) through
  untouched, and keeps the file while anything remains in it.
- **`SIGMOND_TRACK_MAIN=1`** resolves ubersdr_wsprd to `git
  ls-remote <repo> HEAD` instead of their pin.  The rig sets it to build an
  image candidate at newest main.  The bless gate (sigmond-appliance
  `bless-release.sh`, gate 9) refuses that image until sigmond's constants
  name the commits it built, so a candidate becomes a release only once its
  pins live in the base repo.
- **`smd update --latest [--apply]`**, the test-station verb, moves every
  checkout to its default branch tip (`.pin` released), rebuilds ka9q-radio
  at ka9q-python's new compat commit and ubersdr at its tip, and
  restarts services, radiod first.  It records no pins: the next
  `smd align --apply` returns the station to the release.  Plain
  `smd update` stays as it was.

## The `.provenance` sidecar

Every committed binary under `<repo>/bin/` MUST have a matching
`<binary>.provenance` YAML file alongside it. The sidecar lets
`install.sh` answer "is this binary current?" without trial-running it,
and lets future maintainers know which upstream commits to bisect when
something breaks.

### Schema

```yaml
# bin/<binary>.provenance — provenance for a committed native binary
binary: dumphfdl                       # filename in this directory
version: "1.7.0"                       # human-readable version (from --version, or upstream tag)

upstream:                              # one block per upstream repo built into this binary
  - name: dumphfdl
    url:  https://github.com/szpajder/dumphfdl
    ref:  master                       # branch/tag name as built
    sha:  3a4b5c6d7e8f...              # exact commit SHA
  - name: libacars
    url:  https://github.com/szpajder/libacars
    ref:  master
    sha:  1122334455...
  - name: liquid-dsp
    url:  https://github.com/jgaeddert/liquid-dsp
    ref:  master
    sha:  aabbccddeeff...

build:
  host:          bookworm-builder       # short identifier of the build host
  os:            "Debian GNU/Linux 12 (bookworm)"
  kernel:        "6.1.0-47-amd64"
  arch:          x86_64                 # uname -m
  glibc:         "2.36"                 # ldd --version | head -1 | awk '{print $NF}'
  cmake:         "3.25.1"
  gcc:           "12.2.0"
  date:          2026-05-29T14:32:00Z   # ISO-8601 UTC
  builder:       "build-dumphfdl.sh"    # script that produced the binary
  builder_sha:   "abc123def456"         # git SHA of this client repo at build time

runtime:
  needs_apt:                            # runtime apt packages this binary will dlopen
    - libfftw3-single3
    - libsoapysdr0.8
    - libxml2
    - libjansson4
    - libsqlite3-0
  rpath:                                # rpath entries baked into the binary
    - $ORIGIN/../lib
```

### Field rules

- **`upstream`**: list every git repo whose source is compiled into the binary.
  For a single-source build (like `mag-usb`), one entry. For `dumphfdl`,
  three entries.
- **`sha`**: full 40-char commit SHA. Truncated SHAs are ambiguous over time
  as upstream history grows.
- **`build.glibc`**: critical for forward-compat. A binary built on glibc 2.36
  runs on hosts with glibc ≥ 2.36. To maximize portability, **build the
  shipped binary on the oldest Debian release sigmond targets** (currently
  Debian bookworm / glibc 2.36).
- **`build.arch`**: `x86_64` today. When ARM hosts arrive, ship a second
  binary (`bin/<binary>.aarch64`) with its own sidecar; `install.sh` picks
  the right one by `uname -m`.
- **`runtime.needs_apt`**: lets `install.sh` verify shared-library deps
  are present before trusting the prebuilt. Cheaper than running
  `--version` to find out.

### Where the sidecar comes from

The build script writes it. See `hfdl-recorder/scripts/build-dumphfdl.sh`
for the canonical implementation: after a successful build it captures
the upstream SHAs from each cloned source tree, reads glibc / arch /
toolchain versions from the host, and emits `bin/<binary>.provenance`
next to the binary. Operators don't write provenance by hand.

## install.sh fallback contract

Every client whose `install.sh` deals with a native binary must implement
this decision tree. The reference implementation is
`hfdl-recorder/scripts/install.sh:158-168`.

```text
if --no-build flag is set:
    require bin/<binary> to exist; use it; exit if missing.
elif --force-build flag is set:
    run scripts/build-<binary>.sh --force; ignore prebuilt.
elif bin/<binary> exists AND provenance OK for this host:
    use the prebuilt.
else:
    run scripts/build-<binary>.sh.
```

"Provenance OK for this host" means:

1. `bin/<binary>.provenance` exists and parses,
2. `build.arch` matches `uname -m`,
3. host glibc ≥ `build.glibc` (per `ldd --version`),
4. every `runtime.needs_apt` package is installed.

If any check fails, fall through to the build script. The build script
is responsible for installing missing apt deps; `install.sh` should not
duplicate that logic.

## Build-script conventions

`scripts/build-<binary>.sh` MUST:

- Be idempotent. A second run with no source change is a no-op (skip
  via per-source `.installed-rev` stamps; see `build-dumphfdl.sh`).
- Honor `--force` to bypass the stamp.
- Honor `--no-apt` to skip apt-get (for hosts under apt-pinning policy).
- Run as root (uses `apt-get`, writes to `bin/`). Refuse non-root.
- Default upstream URL + ref to known-good values, but honor env-var
  overrides (`<NAME>_URL`, `<NAME>_REF`) for testing newer revs.
- After a successful build, write the `.provenance` sidecar atomically
  (write to `.provenance.tmp`, then `mv`). This protects half-written
  sidecars from a crashed build leaving an incorrect file in git.
- Sanity-check the built binary by invoking `--version` (or equivalent)
  through the rpath. A binary that builds but won't run is a hard error.

`scripts/build-<binary>.sh` SHOULD NOT:

- Install systemd units, service users, or config — that's `install.sh`'s job.
- Modify anything outside `<repo>/bin/`, `<repo>/lib/`, `<repo>/include/`,
  `<repo>/share/`, and the scratch build dir.
- Assume `/opt/git/sigmond/<other-repo>/` exists — clone scratch sources
  into `/var/cache/<client>/build/` and own them there.

## Toolchain choices

Pick the **oldest supported Debian** as the build host for shipped
binaries. Today that's Debian bookworm (glibc 2.36, gcc 12). Building on
trixie or sid produces binaries that won't run on bookworm hosts — and
sigmond has bookworm production deployments.

For cross-arch (aarch64), build natively on an ARM host rather than
cross-compiling. Cross toolchains tend to disagree with cmake's
auto-detection inside upstream projects we don't control.

## Repo size considerations

If shipped binaries across a single client exceed ~50 MB, move them to
git-lfs or a release-asset fetch in `install.sh`. Today no client is
close to that threshold:

- `hfdl-recorder/bin/dumphfdl`: 169 KB (+ 3 other small helpers, ~50 KB each)
- `mag-recorder/bin/mag-usb`: ~80 KB (expected)
- `wspr-recorder/bin/decoders/{wsprd,jt9}`: ~1 MB combined (expected)

The hidden cost is `<repo>/lib/` — `dumphfdl` ships a couple of MB of
`libacars.so` and `libliquid.so` next to the binary. That counts toward
the repo-size budget too. Keep an eye on it when bundling.

## What this convention is NOT

- Not a Python packaging convention — Python wheels and `uv` editable
  installs are unrelated and well-covered elsewhere.
- Not a replacement for system packages when they're sufficient.
  `libfftw3-single3` ships with Debian; we use it via apt, not via bundle.
- Not a release-engineering pipeline. There's no CI that re-builds
  bookworm binaries on every commit; binaries are committed by the
  maintainer when upstream pins move. Provenance is the audit trail.

## See also

- `hfdl-recorder/scripts/build-dumphfdl.sh` — canonical multi-upstream build script.
- `hfdl-recorder/scripts/install.sh` — canonical install fallback logic.
- `mag-recorder/scripts/build-mag-usb.sh` — single-upstream build script.
- `CLIENT-CONTRACT.md` — overall client contract; this doc is the native-binary annex.
