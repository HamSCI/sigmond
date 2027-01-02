#!/usr/bin/env bash
# install.sh — Bootstrap Sigmond (Dr. SigMonD) on any Linux host.
#
# Recommended install:
#
#   sudo mkdir -p /opt/git/sigmond
#   sudo chown $USER /opt/git/sigmond
#   git clone https://github.com/HamSCI/sigmond /opt/git/sigmond/sigmond
#   cd /opt/git/sigmond/sigmond
#   ./install.sh
#
# Sigmond installs at /opt/git/sigmond/sigmond/, peer to its managed
# components (hf-timestd, ka9q-python, etc., all of
# which live at /opt/git/sigmond/<name>/).  This script will refuse to
# run from any other location.
#
# What this script does:
#   1. Validates the canonical install path
#   2. Creates the `sigmond` system user + group (owns /opt/git/sigmond)
#   3. Verifies sudo access
#   4. Installs git and Python 3.11+ if missing
#   5. Creates FHS directories (/etc/sigmond, /var/lib/sigmond, etc.)
#   6. Sets ownership of /opt/git/sigmond to sigmond:sigmond + setgid on
#      directories so future writes inherit the group
#   7. Adds the invoking user to the sigmond group (so they can edit
#      /opt/git/sigmond/* as themselves)
#   8. Writes a default /etc/sigmond/topology.toml (all components off)
#   9. Reads catalog from repo etc/catalog.toml (sparse overlay; any
#      /etc/sigmond/catalog.toml holds host-specific overrides only)
#  10. Builds /opt/git/sigmond/sigmond/venv with sigmond[tui] (Textual + Rich)
#  11. Symlinks bin/smd into /usr/local/bin/smd (on every user's PATH)
#      and the venv's ka9q (ka9q-python) into /usr/local/bin/ka9q
#
# After this script completes, bring the station up with one command:
#   smd bringup dasi2 --callsign <CALL> --grid <GRID> --reporter <ID>
# (docs/install-bare-metal.md walks every step).  Piece by piece instead:
#   smd install / smd install <component> / smd tui
#
# Note: the sigmond group membership applies to sessions started AFTER
# install.sh.  Open a new shell (or `newgrp sigmond`) before editing
# files in /opt/git/sigmond as yourself.

set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CANONICAL_REPO="/opt/git/sigmond/sigmond"
SMD_BIN="$REPO_DIR/bin/smd"
VENV_DIR="/opt/git/sigmond/sigmond/venv"
# /usr/local/bin (not /usr/local/sbin) so smd is on every user's PATH out of
# the box.  smd self-elevates per-operation via sudo (see _run sudo=True in
# bin/smd), so non-root users get read-only verbs for free and a sudo prompt
# only when a verb actually mutates state.
INSTALL_SMD="/usr/local/bin/smd"
LEGACY_INSTALL_SMD="/usr/local/sbin/smd"

# ─── terminal helpers ────────────────────────────────────────────────────────
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'
CYAN='\033[0;36m'; BOLD='\033[1m'; NC='\033[0m'

info() { echo -e "${CYAN}[sigmond]${NC} $*"; }
ok()   { echo -e "${GREEN}[  ok  ]${NC} $*"; }
warn() { echo -e "${YELLOW}[ warn ]${NC} $*"; }
die()  { echo -e "${RED}[error ]${NC} $*" >&2; exit 1; }

# ─── sudo / passwordless-sudo bootstrap ──────────────────────────────────────
# install.sh and the installed `smd` CLI run many commands under sudo.  We
# set up passwordless sudo once so neither prompts mid-install or
# mid-operation, and so the script can run unattended (incl. from Claude
# Code and other non-TTY contexts) on subsequent invocations.
#
# Three cases:
#   1. Running as root              → no sudo needed; SUDO="".
#   2. Passwordless sudo already on → SUDO="sudo"; continue.
#   3. Need to bootstrap it         → check sudo group membership; if the
#      invoking user is in the group, prompt for password once and write a
#      sudoers drop-in.  Otherwise tell them how to gain sudo first and exit.
#
# To revert later: sudo rm /etc/sudoers.d/sigmond-nopasswd

INVOKER="${SUDO_USER:-${USER:-$(id -un)}}"
SUDOERS_DROPIN="/etc/sudoers.d/sigmond-nopasswd"

if [[ $EUID -eq 0 ]]; then
    SUDO=""
    ok "running as root — sudo not required"
    # Invoked via `sudo ./install.sh`: the invoking user still needs the
    # NOPASSWD drop-in for every later `smd` operation.  We are already
    # root, so write it now — no prompt needed.
    if [[ -n "${SUDO_USER:-}" && "$SUDO_USER" != "root" \
          && ! -f "$SUDOERS_DROPIN" ]]; then
        _tmp="$(mktemp /etc/sudoers.d/.sigmond-nopasswd.XXXXXX)" \
            || die "couldn't create temp sudoers file"
        printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$SUDO_USER" > "$_tmp"
        chmod 440 "$_tmp"
        if visudo -c -f "$_tmp" >/dev/null 2>&1; then
            mv "$_tmp" "$SUDOERS_DROPIN"
            ok "passwordless sudo configured for '$SUDO_USER' at $SUDOERS_DROPIN"
        else
            rm -f "$_tmp"
            warn "sudoers validation failed — drop-in not installed"
        fi
    fi
# `-k` makes this probe ignore cached sudo credentials: a bare `sudo -n true`
# also succeeds for ~15 min after any earlier sudo command (e.g. the
# runbook's own `sudo mkdir/chown/git clone` steps), which used to skip the
# drop-in and leave every later `smd` operation prompting for a password.
elif sudo -k -n true 2>/dev/null; then
    SUDO="sudo"
    ok "passwordless sudo already active for '$INVOKER'"
else
    info "Passwordless sudo is not configured for '$INVOKER'."

    # Check sudo-granting group membership: sudo (Debian/Ubuntu),
    # wheel (RHEL/Fedora/Arch), admin (some derivatives).
    if ! grep -Eqx 'sudo|wheel|admin' <<<"$(id -nG "$INVOKER" 2>/dev/null | tr ' ' '\n')"; then
        cat >&2 <<EOF

${RED}[error]${NC} User '$INVOKER' is not in the sudo (or wheel) group.

Sigmond needs sudo to install system packages, create users, write to
/etc and /opt, and manage systemd services.

  ${BOLD}To fix:${NC}
    1. Log in as root (or ask your sysadmin) and run:
         ${CYAN}usermod -aG sudo $INVOKER${NC}
    2. Log out of every session for '$INVOKER' and log back in
       (group membership only applies to new sessions).
    3. Re-run this installer:
         ${CYAN}cd $REPO_DIR && ./install.sh${NC}

EOF
        exit 1
    fi

    # In sudo group: need a TTY to type the password once.
    if [[ ! -e /dev/tty ]]; then
        die "no TTY available — run install.sh from an interactive terminal
       (real SSH session or local console) so sudo can prompt once.
       After this one-time setup, future runs won't need a TTY."
    fi

    info "Will create $SUDOERS_DROPIN granting passwordless sudo to '$INVOKER'."
    info "You'll be prompted for your password once."
    printf "%b[?]%b Continue? [Y/n]: " "$YELLOW" "$NC" >/dev/tty
    read -r _resp </dev/tty || _resp="n"
    if [[ "$_resp" =~ ^[Nn] ]]; then
        die "aborted — re-run install.sh when ready."
    fi

    # Acquire credentials (one prompt), then write/validate/install the drop-in.
    sudo -v || die "sudo authentication failed"
    _tmp="$(sudo mktemp /etc/sudoers.d/.sigmond-nopasswd.XXXXXX)" \
        || die "couldn't create temp sudoers file"
    printf '%s ALL=(ALL) NOPASSWD:ALL\n' "$INVOKER" | sudo tee "$_tmp" >/dev/null
    sudo chmod 440 "$_tmp"
    if ! sudo visudo -c -f "$_tmp" >/dev/null 2>&1; then
        sudo rm -f "$_tmp"
        die "sudoers validation failed — drop-in not installed"
    fi
    sudo mv "$_tmp" "$SUDOERS_DROPIN"

    if ! sudo -k -n true 2>/dev/null; then
        die "drop-in installed but passwordless sudo still inactive —
       check: sudo cat $SUDOERS_DROPIN  &&  sudo -nl"
    fi

    ok "passwordless sudo configured at $SUDOERS_DROPIN"
    SUDO="sudo"
fi
unset _resp _tmp

# ─── Proxmox VM detection (auto-skip when not applicable) ────────────────────
# Running in a KVM guest with no prior install state? Offer to run the
# Proxmox host passthrough bootstrap first. Bare-metal hosts (virt=none)
# and resume runs (state file present, or env var set, or no TTY) skip
# this entirely — existing flow is untouched.
_virt="$(systemd-detect-virt 2>/dev/null || echo none)"
_state_file="/etc/sigmond/install-state.env"
# -e /dev/tty is true even with no controlling terminal (the node always
# exists; opening it then fails with ENXIO — e.g. ssh without -t).  Test
# openability, not existence.
_tty_ok=0
{ : </dev/tty; } 2>/dev/null && _tty_ok=1
# An existing install (coordination.toml, written by `smd config init`) is
# never asked: install.sh also runs on every `smd update`, where this
# fresh-install question was answered "y" by mistake (AI6VN-1, 2026-11-11).
if [[ "$_virt" == "kvm" \
      && -z "${SIGMOND_SKIP_PROXMOX_PROMPT:-}" \
      && ! -f "$_state_file" \
      && ! -f /etc/sigmond/coordination.toml \
      && "$_tty_ok" == 1 \
      && -x "$REPO_DIR/scripts/proxmox/bootstrap.sh" ]]; then
    info "Detected KVM guest. Sigmond can configure the Proxmox host's PCIe USB"
    info "passthrough, CPU isolation, and vfio binding — required for full"
    info "bare-metal SDR performance with RX-888 or similar."
    printf '%b[?]%b Run Proxmox passthrough setup first? [y/N]: ' "$YELLOW" "$NC" >/dev/tty
    read -r _resp </dev/tty || _resp=""
    if [[ "$_resp" =~ ^[Yy] ]]; then
        info "handing off to scripts/proxmox/bootstrap.sh…"
        exec bash "$REPO_DIR/scripts/proxmox/bootstrap.sh"
    fi
    info "skipping Proxmox setup — proceeding with bare-metal install."
fi
unset _virt _state_file _resp _tty_ok

echo -e "${BOLD}"
echo "  ┌─────────────────────────────────────────────┐"
echo "  │  Dr. SigMonD — HamSCI SDR suite manager     │"
echo "  │  'Zo... ven did your signals first propagate?│"
echo "  └─────────────────────────────────────────────┘"
echo -e "${NC}"

# ─── canonical-path enforcement (auto-relocate if needed) ───────────────────
# Sigmond's source-of-truth lives at /opt/git/sigmond/sigmond/, peer to the
# components it manages.  If invoked from anywhere else, relocate the clone
# in place and re-exec from the canonical path — sudo was acquired above so
# this should not re-prompt.
if [[ "$REPO_DIR" != "$CANONICAL_REPO" ]]; then
    info "Repo is at $REPO_DIR"
    info "Canonical location is $CANONICAL_REPO — relocating before install."
    if [[ -d "$CANONICAL_REPO" && -n "$(ls -A "$CANONICAL_REPO" 2>/dev/null)" ]]; then
        die "$CANONICAL_REPO already exists and is non-empty.
       Inspect it and remove (or rename) it, then re-run install.sh:
         sudo ls -la $CANONICAL_REPO"
    fi
    $SUDO mkdir -p "$(dirname "$CANONICAL_REPO")"
    [[ -d "$CANONICAL_REPO" ]] && $SUDO rmdir "$CANONICAL_REPO"
    $SUDO mv "$REPO_DIR" "$CANONICAL_REPO"
    ok "Relocated → $CANONICAL_REPO; re-execing install.sh"
    exec "$CANONICAL_REPO/install.sh" "$@"
fi

# ─── ensure ka9q-python is at the canonical sibling location ────────────────
# pyproject.toml declares  ka9q-python = { path = "../ka9q-python" }, which
# resolves to /opt/git/sigmond/ka9q-python.  If it's not there, relocate from
# common alternate locations or clone from upstream so the venv install can
# resolve the path-based dependency.
KA9Q_CANONICAL="/opt/git/sigmond/ka9q-python"
KA9Q_REPO_URL="https://github.com/HamSCI/ka9q-python"

if [[ ! -f "$KA9Q_CANONICAL/pyproject.toml" ]]; then
    info "ka9q-python not at $KA9Q_CANONICAL — searching common locations"
    _ka9q_src=""
    for _candidate in \
        "/home/$INVOKER/ka9q-python" \
        "/home/$INVOKER/git/ka9q-python" \
        "/opt/git/ka9q-python"; do
        if [[ -f "$_candidate/pyproject.toml" ]]; then
            _ka9q_src="$_candidate"
            break
        fi
    done

    if [[ -n "$_ka9q_src" ]]; then
        info "Found at $_ka9q_src — relocating to $KA9Q_CANONICAL"
        if [[ -d "$KA9Q_CANONICAL" && -n "$(ls -A "$KA9Q_CANONICAL" 2>/dev/null)" ]]; then
            die "$KA9Q_CANONICAL exists and is non-empty — inspect and remove first."
        fi
        [[ -d "$KA9Q_CANONICAL" ]] && $SUDO rmdir "$KA9Q_CANONICAL"
        $SUDO mv "$_ka9q_src" "$KA9Q_CANONICAL"
        ok "ka9q-python relocated to $KA9Q_CANONICAL"
    else
        info "ka9q-python not found locally — cloning from $KA9Q_REPO_URL"
        $SUDO git clone "$KA9Q_REPO_URL" "$KA9Q_CANONICAL" \
            || die "failed to clone ka9q-python"
        ok "ka9q-python cloned to $KA9Q_CANONICAL"
    fi
    unset _ka9q_src _candidate
fi

# ─── ensure sibling Python libraries are at their canonical locations ───────
# callhash (wspr-recorder + psk-recorder) and hs-uploader (mag-recorder) are
# path-based editable siblings declared in those clients' pyproject.toml.
# Sigmond clones them on demand at client-install time, but front-loading the
# pure-python substrate here makes the later client installs robust — a
# missing callhash sibling was a documented greenfield uv-sync failure.
# Best-effort: a failure is non-fatal since the client install pulls it anyway.
for _lib in callhash hs-uploader; do
    _lib_dir="/opt/git/sigmond/$_lib"
    if [[ ! -f "$_lib_dir/pyproject.toml" && ! -d "$_lib_dir/.git" ]]; then
        info "Cloning $_lib substrate → $_lib_dir"
        if $SUDO git clone "https://github.com/HamSCI/$_lib" "$_lib_dir"; then
            ok "$_lib cloned"
        else
            info "$_lib clone skipped (will be pulled at client install time)"
        fi
    fi
done
unset _lib _lib_dir

# ─── sigmond user + group ────────────────────────────────────────────────────
# A single non-human user `sigmond` owns /opt/git/sigmond/*.  Humans (Rob,
# Michael, anyone collaborating) become members of the `sigmond` group and
# edit as themselves, with setgid keeping group ownership consistent.
if ! getent passwd sigmond >/dev/null 2>&1; then
    info "Creating system user/group: sigmond"
    $SUDO useradd --system --user-group --home-dir /opt/git/sigmond \
                  --shell /usr/sbin/nologin sigmond
fi
ok "sigmond user/group ready: $(getent passwd sigmond | cut -d: -f1,3,4,7)"

# Add the invoking user to the sigmond group so they can edit
# /opt/git/sigmond/* as themselves.  $SUDO_USER is set when running via
# sudo; falls back to $USER for direct-as-root invocations.
INVOKER="${SUDO_USER:-${USER:-}}"
if [[ -n "$INVOKER" && "$INVOKER" != "root" ]]; then
    if ! grep -qx sigmond <<<"$(id -nG "$INVOKER" 2>/dev/null | tr ' ' '\n')"; then
        info "Adding $INVOKER to sigmond group"
        $SUDO usermod -aG sigmond "$INVOKER"
        warn "$INVOKER must log out and back in (or 'newgrp sigmond') for group membership to take effect"
    else
        ok "$INVOKER is already in the sigmond group"
    fi
fi

# ─── /opt/git/sigmond/ ownership + setgid ───────────────────────────────────
# Make /opt/git/sigmond/* a group-shared tree:  files are sigmond:sigmond,
# group has read+write, directories have setgid so newly-created files
# inherit the sigmond group automatically.
info "Setting /opt/git/sigmond ownership: sigmond:sigmond + setgid"
$SUDO chown -R sigmond:sigmond /opt/git/sigmond
$SUDO chmod -R g+rwX /opt/git/sigmond
$SUDO find /opt/git/sigmond -type d -exec chmod g+s {} +
ok "/opt/git/sigmond ownership and permissions set"

# ─── git safe.directory for /opt/git/sigmond/* ──────────────────────────────
# When sigmond's UID doesn't match the human's UID (the common case — sigmond
# is a system user, humans are uid 1000+), git refuses to operate with a
# "dubious ownership" error.  System-wide safe.directory entries scoped to
# /opt/git/sigmond/* let any user in the sigmond group use git there without
# per-user config.  We enumerate (rather than use `*`) so the trust scope is
# bounded.
info "Adding system-wide git safe.directory entries for /opt/git/sigmond/*"
for _repo_dir in /opt/git/sigmond/*/; do
    _repo_dir="${_repo_dir%/}"  # strip trailing slash
    if ! grep -Fxq "$_repo_dir" \
            <<<"$($SUDO git config --system --get-all safe.directory 2>/dev/null || true)"; then
        $SUDO git config --system --add safe.directory "$_repo_dir"
    fi
done
ok "git safe.directory entries set"

# ─── package manager detection ────────────────────────────────────────────────
_PKG_MGR=""
if   command -v apt-get &>/dev/null; then _PKG_MGR="apt"
elif command -v dnf     &>/dev/null; then _PKG_MGR="dnf"
elif command -v yum     &>/dev/null; then _PKG_MGR="yum"
elif command -v pacman  &>/dev/null; then _PKG_MGR="pacman"
fi

_pkg_install() {
    case "$_PKG_MGR" in
        apt)    $SUDO apt-get install -y "$@" ;;
        dnf)    $SUDO dnf install -y "$@" ;;
        yum)    $SUDO yum install -y "$@" ;;
        pacman) $SUDO pacman -S --noconfirm "$@" ;;
        *)      die "Cannot install $* — no known package manager found.  Install manually and re-run." ;;
    esac
}

# ─── git ──────────────────────────────────────────────────────────────────────
if ! command -v git &>/dev/null; then
    info "Installing git…"
    _pkg_install git
fi
ok "git: $(git --version)"

# ─── core operator tools (curl, tmux, btop, vim) ─────────────────────────────
# Minimal server images (Ubuntu 24.04 among them) ship without curl and with
# only vim-tiny.  curl is load-bearing for sigmond (RAC key registration,
# ad-hoc fetches in docs and component installs); tmux, btop, and full vim
# are the fleet-standard session manager, process monitor, and editor every
# operator/support session assumes.  Install any that are missing; a distro
# without one of them (e.g. btop on older releases) degrades to a warning,
# not a failed install.
for _tool in curl tmux btop vim; do
    if command -v "$_tool" &>/dev/null; then
        ok "$_tool: present"
        continue
    fi
    info "Installing $_tool…"
    if _pkg_install "$_tool"; then
        ok "$_tool: installed"
    else
        warn "$_tool could not be installed via $_PKG_MGR — install it manually"
    fi
done
unset _tool

# ─── usbutils (lsusb) ────────────────────────────────────────────────────────
# lsusb is load-bearing for SDR discovery: the bringup preflight and the
# `smd sdr` inventory probe the USB bus via lsusb.  Without it a fresh host
# reports "no RX888/SDR on the USB bus" and bringup hard-aborts even with an
# RX-888 attached (a cold FX3 always enumerates in DFU mode until radiod
# loads firmware, so discovery must work before anything is built).
if command -v lsusb &>/dev/null; then
    ok "lsusb: present"
else
    info "Installing usbutils (lsusb)…"
    if _pkg_install usbutils; then
        ok "usbutils: installed"
    else
        warn "usbutils could not be installed via $_PKG_MGR — SDR discovery will report an empty USB bus until lsusb is available"
    fi
fi

# ─── uhubctl (USB per-port power control) ────────────────────────────────────
# The RX-888 recurrently disappears from the USB bus, and nothing short of a
# power cycle of the SDR itself brings it back — not a radiod restart, not a
# rebind, not a host reboot in every case.  Until now that meant a human at the
# site pulling a cable.  uhubctl drives per-port power switching on any hub
# whose descriptor advertises `ppps`, so a station with the SDR behind such a
# hub can cut and restore VBUS to that port alone and recover unattended.
#
# ⚠ It installs to /usr/sbin/uhubctl, which is NOT on a non-root PATH.  Scripts
# must call the absolute path or run as root; `command -v uhubctl` as an
# ordinary user returns nothing even when the package is present.
#
# Absence degrades to a warning rather than a failed install: a station whose
# SDR sits on a root port, or behind a hub without per-port switching, has
# nothing for uhubctl to drive and loses only the unattended recovery.
if command -v uhubctl &>/dev/null || [ -x /usr/sbin/uhubctl ]; then
    ok "uhubctl: present"
else
    info "Installing uhubctl (USB per-port power control)…"
    if _pkg_install uhubctl; then
        ok "uhubctl: installed"
    else
        warn "uhubctl could not be installed via $_PKG_MGR — USB port power cycling unavailable; an SDR that drops off the bus will need a manual power cycle"
    fi
fi

# ─── libfuse3 (for ring_fs) ───────────────────────────────────────────────────
# wspr-recorder and meteor-scatter can serve their decode WAVs straight out of
# their ring buffers through a small read-only FUSE file system ("ring_fs",
# opt-in per unit: WSPR_RING_FS=1 / METEOR_SCATTER_RING_FS=1), instead of
# writing every period to /dev/shm or the disk spool and reading it back.  On
# a 414 MB Pi Zero 2 W that is the difference between 35 and 80 MB free; on an
# SSD spool it saves ~2 GB/day/channel of writes.  The Python binding
# (mfusepy) is pure ctypes and comes with each client's venv; the library
# libfuse3 comes from here.  Each client's systemd/60-ring-fs.conf.example is
# the drop-in that turns it on.
#
# Only the library: the drop-in's root ExecStartPre does the mount() itself and
# the service serves the inherited /dev/fuse fd, so nothing runs fusermount3.
# The fuse3 package would add that setuid-root binary to every station,
# including the ones that never turn ring_fs on.  pacman has no separate
# library package, so there it is fuse3.
#
# Absence degrades to a warning: without libfuse3 the clients log it and write
# real WAVs as before.
# ldconfig is in /sbin, off an ordinary user's PATH (install.sh may run unprivileged).
if { ldconfig -p 2>/dev/null || /sbin/ldconfig -p 2>/dev/null; } | grep 'libfuse3\.so\.' >/dev/null; then
    ok "libfuse3: present"
else
    _fuse_pkg=""
    case "$_PKG_MGR" in
        apt)     # libfuse3-4 on Debian 13 / Ubuntu 24.10+, libfuse3-3 before
                 for _p in libfuse3-4 libfuse3-3; do
                     if apt-cache show "$_p" >/dev/null 2>&1; then _fuse_pkg="$_p"; break; fi
                 done ;;
        dnf|yum) _fuse_pkg="fuse3-libs" ;;
        pacman)  _fuse_pkg="fuse3" ;;
    esac
    if [ -z "$_fuse_pkg" ]; then
        warn "no libfuse3 package found for $_PKG_MGR — ring_fs unavailable; wspr-recorder and meteor-scatter write real WAVs instead"
    else
        info "Installing $_fuse_pkg (libfuse3 for ring_fs)…"
        if _pkg_install "$_fuse_pkg"; then
            ok "libfuse3: installed ($_fuse_pkg)"
        else
            warn "$_fuse_pkg could not be installed via $_PKG_MGR — ring_fs unavailable; wspr-recorder and meteor-scatter write real WAVs instead"
        fi
    fi
    unset _fuse_pkg _p
fi

# ─── health-check prerequisites (sqlite3, lsof, bc) ──────────────────────────
# These are shelled out to by watchdogs and maintenance scripts.  Each one is
# absent from a minimal Debian image and was present on our older hosts only by
# accretion, so a fresh appliance loses the check silently — none of these
# failures announce themselves:
#
#   sqlite3  hf-timestd's pipeline-watchdog measures data freshness with it.
#            Missing, every query fails and the watchdog cannot tell "no rows"
#            from "no sqlite3", reads both as stale, and restarts healthy
#            services every 5 minutes.  Observed on B4 2026-08-07.
#   lsof     guards deletion in cleanup-orphaned-data.sh ("ensure no processes
#            have files open") and the HDF5 in-use check.  Missing, the count
#            comes back 0 while files ARE open, so the guard fails OPEN.
#   bc       shell-side arithmetic in the timestd helper scripts; missing, the
#            substitution yields an empty string rather than an error.
#
# Installing them here is only half the fix: a check whose tool is absent must
# fail loudly rather than fall through to a default.  See
# hf-timestd fix/watchdog-failsafe-sqlite for that half.
for _tool in sqlite3 lsof bc; do
    if command -v "$_tool" &>/dev/null; then
        ok "$_tool: present"
        continue
    fi
    info "Installing $_tool…"
    if _pkg_install "$_tool"; then
        ok "$_tool: installed"
    else
        warn "$_tool could not be installed via $_PKG_MGR — health checks that use it will be degraded; install it manually"
    fi
done
unset _tool

# ─── operator terminal conveniences (tmux mouse, top P column) ───────────────
# Support sessions run inside tmux; mouse mode (scroll, pane select, resize)
# is the fleet convention.  And the fleet debugging habit is `top -H` to watch
# radiod's fft / proc_rx888 threads — seed a toprc that shows the P column
# (Last Used Cpu) right of %CPU, so a thread on the wrong core is visible at
# a glance (the whole CPU-affinity subsystem exists to put them on the right
# ones).  Both are seeded for the INVOKING user *and* the sigmond operator
# account: the installer often runs as root (qm guest exec, firstboot), and
# keying off the invoker alone left the operator without either (AI6VN,
# 2026-08-26).  Append/seed-if-absent only — an operator who changed their
# own config stays in charge of it.
_conv_users="$INVOKER"
id sigmond >/dev/null 2>&1 && [[ "$INVOKER" != sigmond ]] && _conv_users="$_conv_users sigmond"
for _conv_user in $_conv_users; do
    _conv_ent="$(getent passwd "$_conv_user" || true)"
    _conv_home="$(printf '%s' "$_conv_ent" | cut -d: -f6)"
    _conv_shell="$(printf '%s' "$_conv_ent" | cut -d: -f7)"
    [[ -n "$_conv_home" && -d "$_conv_home" ]] || continue

    # `sigmond` names a real operator on an appliance and a SERVICE account
    # everywhere else.  On a build VM it reads
    #     sigmond:x:999:989::/opt/git/sigmond:/usr/sbin/nologin
    # — its home IS the source checkout.  An account with no login shell has
    # no terminal to make convenient, so it was never an operator to seed.
    case "$_conv_shell" in
        */nologin|*/false|"") continue ;;
    esac

    # A home we cannot write is a home we skip, and we say which.  Silence
    # would leave an operator wondering why their scroll wheel does nothing.
    if [[ ! -w "$_conv_home" ]]; then
        warn "terminal conveniences: cannot write $_conv_home — skipping $_conv_user (tmux mouse and top's P column stay unset there)"
        continue
    fi

    _tmux_conf="$_conv_home/.tmux.conf"
    if ! grep -Eq '^[[:space:]]*set(-option)?[[:space:]]+(-g[[:space:]]+)?mouse[[:space:]]' \
            "$_tmux_conf" 2>/dev/null; then
        # Seeding a scroll-wheel setting ranks last among the things this
        # script does, so it must never be the thing that stops it.  This
        # exact append returned EACCES on 2026-09-02 and `set -euo pipefail`
        # took the whole install down with it — thirty minutes upstream of a
        # golden-VM build that could then report only "stage1 timeout".
        if {
            echo '# added by sigmond install.sh — tmux mouse support'
            echo 'set -g mouse on'
           } >> "$_tmux_conf" 2>/dev/null; then
            # When running as root (sudo ./install.sh) a freshly created file
            # must still belong to the operator.
            [[ $EUID -eq 0 ]] && chown "$_conv_user": "$_tmux_conf" || true
            ok "tmux: enabled mouse support in $_tmux_conf"
        else
            warn "tmux: could not write $_tmux_conf — mouse support stays unset for $_conv_user"
        fi
    else
        ok "tmux: mouse setting already present in $_tmux_conf"
    fi

    unset _tmux_conf
done
unset _conv_user _conv_users _conv_home _conv_ent _conv_shell

# ─── top's P (processor) column, for EVERY user ──────────────────────────────
# ⛔ SYSTEM-WIDE, not per-user.  rob, 2026-09-30: "make it a global so that any
# user who invokes top gets that processor column, rather than trying to patch
# it into each of the users' private toprcs."
#
# He is right twice over.  Seeding per user also has to GUESS which accounts a
# human will use, and this guessed wrong: it seeded $INVOKER (root, during
# firstboot) and `sigmond`, while rob logs into the decoder VM as `hamsci` and
# saw stock columns -- on the box where `top -H` is the whole point, because
# every CPU-affinity decision is checked with it.
#
# procps-ng 4.x reads /etc/topdefaultrc as "defaults for users who have not
# saved their own configuration file", in the same format as a personal one
# (top(1) 6c).  A user who presses `W` writes their own and takes over, which
# is the right precedence -- so this never clobbers a tuned layout either.
#
# ⚠ /etc/toprc IS A DIFFERENT FILE AND MUST NOT BE USED FOR THIS.  It is the
# SYSTEM RESTRICTIONS file (top(1) 6d): its presence FORBIDS ordinary users
# from kill, renice and changing the delay interval.  A field layout written
# there would silently strip capabilities from every operator on the station.
#
# etc/toprc in this repo was written by procps-ng 4.x top itself (fields screen
# -> W), the only portable way to produce one: the fieldscur encoding is
# version-specific.
# ⛔ $SUDO, NOT a bare install.  install.sh does NOT run as root in the golden
# VM build -- provision.sh line 15 runs `./install.sh` as the unprivileged
# `build` user -- so a bare `install -D ... /etc/topdefaultrc` fails on
# permission EVERY time, and `2>/dev/null` plus a soft warn buried the reason
# in a log inside a build VM that is deleted when the build finishes.  Result:
# the feature shipped in v3.64 (sigmond 6179fea) and reached no VM at all.  rob
# found it by looking: "there's no processor in the top ... it's certainly not
# installed in the VM", 2026-10-01.  The PM was fine throughout because the
# appliance importer installs it there by a different path, which is exactly
# why this looked like it worked.
#
# ⚠ And report WHY.  The old message could not distinguish "not root" from
# "read-only /etc" from "no such file", so nobody could act on it even if they
# had read it.
#
# ⛔ The assignment lives INSIDE the `if`.  A bare `_toprc_err=$(failing cmd)`
# carries the command's exit status, and under `set -e` that ends install.sh
# right there, silently -- the 2026-09-02 build-VM death this section's guard
# exists to prevent (tests/test_install_conveniences.py caught it in CI).
if [[ -f "$REPO_DIR/etc/toprc" ]]; then
    if _toprc_err=$($SUDO install -D -m 0644 "$REPO_DIR/etc/toprc" /etc/topdefaultrc 2>&1) \
       && [[ -f /etc/topdefaultrc ]]; then
        ok "top: P column right of %CPU for every user (/etc/topdefaultrc)"
    else
        warn "top: could not write /etc/topdefaultrc — top keeps its stock columns: ${_toprc_err:-unknown error}"
    fi
    unset _toprc_err
fi

# ─── avahi-browse (mDNS discovery) ───────────────────────────────────────────
# sigmond's discovery/mdns.py and ka9q-python's discover_radiod_services
# both shell out to avahi-browse to enumerate radiod instances on the LAN
# (service type `_ka9q-ctl._udp`).  When avahi-browse is missing both probes
# silently return zero hits, which then mis-informs `smd install`'s
# pre-flight check (lib/sigmond/preflight.py) into reporting "no radiod
# on LAN" on a host where several are advertising.  Install the utility
# so discovery works out of the box.
if ! command -v avahi-browse &>/dev/null; then
    info "Installing avahi-browse (for mDNS radiod discovery)…"
    case "$_PKG_MGR" in
        apt)      _pkg_install avahi-utils ;;
        dnf|yum)  _pkg_install avahi-tools ;;
        pacman)   _pkg_install avahi ;;
        *)        warn "no known package providing avahi-browse for this package manager — mDNS discovery will be unavailable" ;;
    esac
fi
if command -v avahi-browse &>/dev/null; then
    ok "avahi-browse: $(avahi-browse --version 2>&1 | head -1)"
fi

# ─── Python 3.11+ ─────────────────────────────────────────────────────────────
PYTHON3=""
for _py in python3.13 python3.12 python3.11 python3; do
    if command -v "$_py" &>/dev/null; then
        if "$_py" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then
            PYTHON3="$_py"
            break
        fi
    fi
done

if [[ -z "$PYTHON3" ]]; then
    info "Python 3.11+ not found — installing…"
    case "$_PKG_MGR" in
        apt)
            $SUDO apt-get update -qq
            _pkg_install python3.11 python3.11-venv
            PYTHON3="python3.11"
            ;;
        dnf)
            _pkg_install python3.11
            PYTHON3="python3.11"
            ;;
        *)
            die "Python 3.11+ is required.  Install it and re-run this script."
            ;;
    esac
fi

# Ensure the venv module + ensurepip are present (Debian/Ubuntu split these
# into a per-minor-version sub-package).  `python3 -m venv --help` succeeds
# without ensurepip, so check for ensurepip directly — that's what venv
# creation actually needs.  Sigmond itself uses uv (which doesn't need
# ensurepip), but sibling clients invoke `python3 -m venv` directly and
# fail with a confusing error if the package is missing.
if ! "$PYTHON3" -c 'import ensurepip' &>/dev/null; then
    _pyver=$("$PYTHON3" -c 'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')
    info "Installing python${_pyver}-venv (ensurepip module missing)…"
    case "$_PKG_MGR" in
        apt) _pkg_install "python${_pyver}-venv" ;;
        dnf) _pkg_install python3-venv ;;
        *)   die "python venv module missing — install it for your Python version." ;;
    esac
fi
ok "Python: $($PYTHON3 --version)"

# The bin/ helpers symlinked into /usr/local/sbin (sigmond-link,
# sigmond-sdr-recover, sigmond-time-sync) run under the SYSTEM python3, not
# $PYTHON3 — 3.10 on Ubuntu 22.04, which has no tomllib.  They fall back to
# tomli; install it there.
if command -v python3 &>/dev/null \
        && ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null \
        && ! python3 -c 'import tomli' &>/dev/null; then
    info "system python3 is $(python3 -V 2>&1 | cut -d' ' -f2): installing tomli for the sbin helpers…"
    case "$_PKG_MGR" in
        apt) _pkg_install python3-tomli ;;
        dnf|yum) _pkg_install python3-tomli ;;
        *)   warn "install python3-tomli (or use Python 3.11+): sigmond-link/sdr-recover/time-sync need it" ;;
    esac
fi

# ─── FHS system directories ───────────────────────────────────────────────────
# /var/lib/sigmond holds the SQLite local sink (sink.db) plus the environment
# cache, lifecycle locks, and net-diag JSON.  Producers run as non-root users
# (pskrec, hf-timestd, etc.) but share the `sigmond` group; mode 2775
# root:sigmond + setgid lets every group member write while keeping the dir
# world-readable so operators can `sqlite3 sink.db` read-only without joining
# the group.  Matches lib/sigmond/storage_migrate.py SINK_DIR_MODE/SINK_GROUP
# — without this match, the producer-side writer falls back to silent noop
# and `smd admin storage migrate-to-sqlite` is the only thing that re-applies the
# perms (it shouldn't be load-bearing for a greenfield install).
#
# /var/log/sigmond stays group-only (2770 sigmond:sigmond) — no need to
# expose logs to non-members.
info "Creating system directories…"
$SUDO install -d -m 755                        /etc/sigmond
$SUDO install -d -m 2775 -o root    -g sigmond /var/lib/sigmond
$SUDO install -d -m 2770 -o sigmond -g sigmond /var/log/sigmond

# Pre-create sink.db so the first producer to flush doesn't end up owning
# it.  Without this, default umask (0022) means the first race-winner's
# UID owns the file mode 0644, and other sigmond-group producers hit
# "attempt to write a readonly database" until a human chmods.  Observed
# on bee1 2026-05-12 — see lib/sigmond/storage_migrate.py:500-512.
if [[ ! -f /var/lib/sigmond/sink.db ]]; then
    $SUDO install -m 0664 -o root -g sigmond /dev/null /var/lib/sigmond/sink.db
    ok "sink.db pre-created at /var/lib/sigmond/sink.db"
fi
# Post-consolidation (2026-05-26) the prod venv lives at
# /opt/git/sigmond/sigmond/venv (inside the repo), so the legacy
# /opt/sigmond/ tree is no longer needed.  Greenfield installs
# never create it; existing hosts can `rm -rf /opt/sigmond` after
# moving the venv into the repo.
ok "System directories ready"

# ─── catalog.toml ─────────────────────────────────────────────────────────────
# Catalog now ships as a sparse-overlay layer: the in-repo etc/catalog.toml
# is read directly by sigmond.catalog.load_catalog() and any
# /etc/sigmond/catalog.toml carries only host-specific overrides.  We
# defer prune-to-minimal until after the venv + smd binary are in place
# (see the "catalog prune" block near the end of this script).  No
# unconditional copy happens here — on a fresh install we'd just be
# writing a file we'd immediately prune to nothing, and on an upgrade
# we'd silently clobber operator overrides.

# ─── fallback lifecycle shims ────────────────────────────────────────────────
# Non-contract upstream components (ka9q-radio, ka9q-web, …) don't carry
# their own deploy.toml.  Sigmond's lib/sigmond/lifecycle.py looks for
# fallback shims at /etc/sigmond/clients/<name>.deploy.toml; ship the
# repo's etc/clients/ directory there so `smd start <component>` can
# discover the systemd units.
if [[ -d "$REPO_DIR/etc/clients" ]]; then
    info "Installing fallback lifecycle shims → /etc/sigmond/clients/"
    $SUDO mkdir -p /etc/sigmond/clients
    $SUDO cp "$REPO_DIR/etc/clients/"*.deploy.toml /etc/sigmond/clients/ 2>/dev/null || true
    ok "fallback shims installed: $(ls /etc/sigmond/clients/ 2>/dev/null | tr '\n' ' ')"
fi

# ─── default topology.toml ────────────────────────────────────────────────────
if [[ ! -f /etc/sigmond/topology.toml ]]; then
    info "Writing default topology → /etc/sigmond/topology.toml"
    $SUDO tee /etc/sigmond/topology.toml >/dev/null <<'TOML'
# /etc/sigmond/topology.toml — which components are enabled on this host.
#
# All components start disabled.  Use  smd tui  (Install screen)
# or  smd install <name>  to enable and install them.

[component.ka9q-radio]
enabled = false
managed = true

[component.hf-timestd]
enabled = false

[component.psk-recorder]
enabled = false

[component.wspr-recorder]
enabled = false
TOML
    ok "topology.toml installed (all components off by default)"
else
    ok "topology.toml already present — not overwritten"
fi

# ─── uv (fast package manager) ───────────────────────────────────────────────
UV=""
if command -v uv &>/dev/null; then
    UV="$(command -v uv)"
    ok "uv $(uv --version) found"
else
    info "Installing uv…"
    # Official uv installer: single static binary, no pip required.
    # UV_INSTALL_DIR=/usr/local/bin puts it system-wide; --no-modify-path
    # skips shell-profile edits since we know the directory is already in PATH.
    _uv_installer=$(mktemp /tmp/uv-install-XXXXXX.sh)
    _downloaded=false
    if command -v curl &>/dev/null; then
        curl -LsSf https://astral.sh/uv/install.sh -o "$_uv_installer" 2>/dev/null \
            && _downloaded=true
    elif command -v wget &>/dev/null; then
        wget -qO "$_uv_installer" https://astral.sh/uv/install.sh 2>/dev/null \
            && _downloaded=true
    fi

    if $_downloaded; then
        # sudo sh -c "VAR=val sh script" avoids sudoers env_reset stripping our vars.
        # UV_NO_MODIFY_PATH=1 skips writing to ~/.bashrc; /usr/local/bin is already in PATH.
        $SUDO sh -c "UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh '$_uv_installer'"
    fi
    rm -f "$_uv_installer"

    if command -v uv &>/dev/null; then
        UV="$(command -v uv)"
        ok "uv installed: $(uv --version)"
    else
        warn "uv install failed — falling back to pip (slower first install)"
    fi
fi

# uv-managed Python install dir.  See scripts/install/ensure_uv.sh
# for the full rationale: uv's default ~/.local/share/uv/python/
# resolves to /root/.local/... under sudo, which non-root service
# users can't traverse.  /opt/uv/python is shared + world-readable.
# Sourced helpers (consumer install.sh files) export the same value;
# the wrapper-via-`env` calls below propagate it past sudoers'
# env_reset.
UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-/opt/uv/python}"
$SUDO install -d -m 0755 "$UV_PYTHON_INSTALL_DIR" 2>/dev/null || true

# Helpers that use uv when available, plain pip/venv otherwise.
_venv_create() {
    local target="$1"
    if [[ -n "$UV" ]]; then
        $SUDO env "UV_PYTHON_INSTALL_DIR=$UV_PYTHON_INSTALL_DIR" \
            "$UV" venv --python "$PYTHON3" --clear "$target"
    else
        $SUDO "$PYTHON3" -m venv --clear "$target"
        $SUDO "$target/bin/pip" install --quiet --upgrade pip
    fi
}
_pip_install() {
    local target="$1"; shift
    if [[ -n "$UV" ]]; then
        $SUDO env "UV_PYTHON_INSTALL_DIR=$UV_PYTHON_INSTALL_DIR" \
            "$UV" pip install --quiet --python "$target/bin/python" "$@"
    else
        $SUDO "$target/bin/pip" install --quiet "$@"
    fi
}

# ─── sigmond TUI venv ─────────────────────────────────────────────────────────
info "Building sigmond venv at $VENV_DIR (beside the live one; swapped only after it imports)..."
# sigmond#47: build into $VENV_DIR.new, verify `import sigmond, ka9q`, then
# swap — a failed build (ENOSPC, offline) leaves the live venv untouched
# instead of wiped.  Helper: scripts/venv-atomic.sh.
# shellcheck source=scripts/venv-atomic.sh
source "$REPO_DIR/scripts/venv-atomic.sh"
SUDO="$SUDO" UV="$UV" PYTHON3="$PYTHON3" UV_PYTHON_INSTALL_DIR="$UV_PYTHON_INSTALL_DIR" \
    venv_atomic_install "$VENV_DIR" "sigmond ka9q" -e "$REPO_DIR[tui]" \
    || die "sigmond venv build failed — the previous venv (if any) is still live at $VENV_DIR"
ok "Venv ready at $VENV_DIR"

# ka9q-python was placed at /opt/git/sigmond/ka9q-python near the top of this
# script; uv resolves it via [tool.uv.sources] in pyproject.toml during the
# sigmond[tui] install above, so no separate editable install is needed here.

# ─── sigmond systemd units + helper scripts ─────────────────────────────────
# Ship the unit files that smd's scheduled verbs depend on (storage-trim
# janitors, decode-health collector, gap-hourly block-drop sampler).
# Without these, PSK retention silently fails (sink.db grows unbounded),
# decode trend collection never runs, and the fleet's only honest
# radiod-loss signal stops at whichever single host still has it hand-run.
#
# Per-target trim units are shipped for backwards compatibility; the unified
# sigmond-storage-trim-all.timer covers every retention policy in one pass
# and is the only one enabled here.  Decode-health is installed but not
# enabled — operators turn it on once psk-recorder is producing log lines
# worth scraping.  gap-hourly IS enabled by default (see below) — it's
# gated by ConditionPathExists so it's inert without hf-timestd.
info "Installing sigmond systemd units → /etc/systemd/system/"
for _unit in "$REPO_DIR"/systemd/sigmond-*.service "$REPO_DIR"/systemd/sigmond-*.timer "$REPO_DIR"/systemd/sigmond-*.path; do
    [[ -f "$_unit" ]] || continue
    _dst="/etc/systemd/system/${_unit##*/}"
    # smd links a few of these units into this checkout (loopback-multicast,
    # the timing and radiod watchdogs).  Debian's `install` replaces such a
    # link; Ubuntu 26.04's (uutils) stops with "are the same file", and set -e
    # then fails every align (K9TRV-exp, 2027-01-02).  So drop the link first.
    if [[ -L "$_dst" ]]; then $SUDO rm -f "$_dst"; fi
    $SUDO install -m 0644 "$_unit" "$_dst"
done
unset _unit _dst
ok "sigmond systemd units installed"

# tmpfiles.d entries.  sigmond has exactly one today: the heartbeat spool
# needs group hsupload + setgid (2775) so hs-uploader, running as its own
# user, can unlink acked ticks that `smd admin heartbeat emit` (root) wrote.
# A plain `install -d` here (like the /var/lib/sigmond dir below) would fail
# once and stay wrong if hs-uploader's own install.sh -- which creates the
# hsupload user/group -- hasn't run yet; systemd-tmpfiles re-applies this
# every boot, so the ownership self-heals in whichever order the two
# installs actually happen.
if [[ -f "$REPO_DIR/systemd/sigmond-heartbeat.conf" ]]; then
    info "Installing sigmond-heartbeat.conf → /etc/tmpfiles.d/"
    $SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-heartbeat.conf" /etc/tmpfiles.d/
    $SUDO systemd-tmpfiles --create /etc/tmpfiles.d/sigmond-heartbeat.conf 2>/dev/null \
        || warn "sigmond-heartbeat.conf: could not create /var/lib/sigmond/heartbeat yet (hsupload group not present?) — self-heals next boot or once hs-uploader is installed"
    ok "sigmond-heartbeat.conf installed"
fi

# station-web snapshots (lib/sigmond/snapshot.py).  sigmond-status is the
# group that may read /run/sigmond/snapshot/ and drop refresh requests into
# /run/sigmond/snapshot-request/.  sigmond owns it, so it never depends on a
# client's install having run first; station-web's install adds its own user.
# The group must exist before systemd-tmpfiles applies the conf below.
if ! getent group sigmond-status >/dev/null 2>&1; then
    info "Creating system group sigmond-status (readers of station snapshots)"
    $SUDO groupadd --system sigmond-status
fi
if [[ -f "$REPO_DIR/systemd/sigmond-snapshot.conf" ]]; then
    info "Installing sigmond-snapshot.conf → /etc/tmpfiles.d/"
    $SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-snapshot.conf" /etc/tmpfiles.d/
    $SUDO systemd-tmpfiles --create /etc/tmpfiles.d/sigmond-snapshot.conf \
        || warn "sigmond-snapshot.conf: could not create /run/sigmond/snapshot* — the snapshot timer will fail until it exists (next boot re-applies it)"
    ok "sigmond-snapshot.conf installed"
fi

# Live rows for station-web's client pages (lib/sigmond/watch_feed.py).
if [[ -f "$REPO_DIR/systemd/sigmond-watch-feed.conf" ]]; then
    info "Installing sigmond-watch-feed.conf → /etc/tmpfiles.d/"
    $SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-watch-feed.conf" /etc/tmpfiles.d/
    $SUDO systemd-tmpfiles --create /etc/tmpfiles.d/sigmond-watch-feed.conf \
        || warn "sigmond-watch-feed.conf: could not create /run/sigmond/watch* — the client pages show no live rows until it exists (next boot re-applies it)"
    ok "sigmond-watch-feed.conf installed"
fi

# The storage ledger's lock and status file live in /run/sigmond, which the
# tick refuses unless it stands root:root and unwritable by group or other.
if [[ -f "$REPO_DIR/systemd/sigmond-storage.conf" ]]; then
    info "Installing sigmond-storage.conf → /etc/tmpfiles.d/"
    $SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-storage.conf" /etc/tmpfiles.d/
    $SUDO systemd-tmpfiles --create /etc/tmpfiles.d/sigmond-storage.conf \
        || warn "sigmond-storage.conf: could not create /run/sigmond — the storage tick will fail until it exists (next boot re-applies it)"
    ok "sigmond-storage.conf installed"
fi

# Helper script invoked by sigmond-decode-health-collect.service.  Symlinked
# from the repo (same pattern as bin/smd) so a `git pull` updates the script
# without re-running install.sh.
info "Installing sigmond-decode-health-collect → /usr/local/sbin/"
$SUDO chmod a+x "$REPO_DIR/scripts/sigmond-decode-health-collect.py"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-decode-health-collect.py" \
        /usr/local/sbin/sigmond-decode-health-collect
ok "sigmond-decode-health-collect symlink installed"

# Helper script invoked by sigmond-gap-hourly.service.  Symlinked from the
# repo (same pattern as sigmond-decode-health-collect above) so a `git pull`
# updates the sampler without re-running install.sh.  This promotes B4's
# uncommitted /usr/local/sbin/gap-hourly.sh -- the only durable honest gap
# (radiod block-drop) record in the fleet -- into sigmond proper.
info "Installing sigmond-gap-hourly → /usr/local/sbin/"
$SUDO chmod a+x "$REPO_DIR/scripts/sigmond-gap-hourly"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-gap-hourly" \
        /usr/local/sbin/sigmond-gap-hourly
ok "sigmond-gap-hourly symlink installed"

# Helper script invoked by sigmond-integrity.service (sample integrity, one row
# per radiod per minute; docs/superpowers/specs/2026-12-12-sample-integrity-design.md).
info "Installing sigmond-integrity → /usr/local/sbin/"
$SUDO chmod a+x "$REPO_DIR/scripts/sigmond-integrity"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-integrity" \
        /usr/local/sbin/sigmond-integrity
$SUDO install -d -m 0755 -o sigmond -g sigmond /var/lib/sigmond/integrity
ok "sigmond-integrity symlink installed"

# Helper daemon for sigmond-radiod-thread-pin.service.  systemd's CPUAffinity=
# confines radiod to a SET of CPUs; inside that set the load balancer moves
# threads around, and it does -- W3USR-06's fft thread changed cores twice in
# five minutes with no config change.  This holds the FFT on one core alone so
# a rise on that core's strip chart can only be a stall, never another thread
# landing there.  Symlinked so a `git pull` updates it.
info "Installing sigmond-radiod-thread-pin → /usr/local/sbin/"
$SUDO chmod a+x "$REPO_DIR/scripts/sigmond-radiod-thread-pin"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-radiod-thread-pin" \
        /usr/local/sbin/sigmond-radiod-thread-pin
if [[ ! -f /etc/sigmond/radiod-thread-pin.conf ]]; then
    $SUDO mkdir -p /etc/sigmond
    $SUDO tee /etc/sigmond/radiod-thread-pin.conf >/dev/null <<'PINCONF'
# Deterministic thread placement inside the CPU set systemd granted radiod.
# "auto" = the lowest granted CPU carries the FFT alone, the rest carry
# everything else.  Override only to force a specific split.
FFT_CPUS=auto
REST_CPUS=auto
FFT_COMMS=fft
UNPINNED_COMMS=radiod
INTERVAL=2
WARN_BUSY_PCT=85
PINCONF
fi
ok "sigmond-radiod-thread-pin symlink installed"

# `smd apply` only STAGES isolcpus in a grub.d drop-in; without this the guest
# kernel keeps scheduling on radiod's cores.  Reboots at most once, marker-guarded.
#
# ⛔ IT MUST RUN ON EVERY BOOT, NOT ONLY FROM THE FIRST-RUN WRAPPER.  It used to
# be invoked solely by sigmond-firstrun-bringup, which runs once, ever.  On
# WB6CXC-7 that wrapper ran at 22:30:25 and correctly found nothing staged (the
# bring-up had just failed because the RX-888 was not on the bus yet); the
# operator re-ran `smd bringup` by hand at 23:27:50 — as the tool instructs —
# and THAT run staged the drop-in.  Nothing ever reloaded the kernel after it.
# 16 h later radiod's fft thread was at 94.2% instead of 48.1%, with every unit
# green.  The boot unit makes a hand-recovered station self-heal at its next
# reboot, which is the only thing the one-shot path could never do.
info "Installing sigmond-isolation-reboot → /usr/local/sbin/"
$SUDO chmod a+x "$REPO_DIR/bin/sigmond-isolation-reboot"
$SUDO ln -sf "$REPO_DIR/bin/sigmond-isolation-reboot" \
        /usr/local/sbin/sigmond-isolation-reboot
$SUDO install -m 644 "$REPO_DIR/systemd/sigmond-isolation-reboot.service" \
        /etc/systemd/system/sigmond-isolation-reboot.service
$SUDO systemctl daemon-reload
$SUDO systemctl enable --no-reload sigmond-isolation-reboot.service >/dev/null 2>&1 || true
ok "sigmond-isolation-reboot installed + enabled (runs every boot)"

# ─── SDR recovery: power-cycle a vanished RX-888, restore in order ───────────
# The RX-888 recurrently leaves the USB bus and only a power cycle of the card
# recovers it.  Three separate gaps kept that from being automatic, all three
# observed on AC0G-B4 2026-08-29:
#
#   radiod never came back      Restart=always with StartLimitBurst=5 burns its
#                               budget in under a second while the card is away,
#                               then sits in `failed`.  The drop-in below
#                               removes the rate limit so it retries patiently.
#   consumers never followed    A recorder left running against a restarted
#                               radiod holds a stale RTP anchor and fails
#                               SILENTLY -- wspr-recorder did so for two days.
#                               PartOf= now propagates radiod's restart.
#   the consumer set was typed  Expanding it by hand at recovery time missed
#                               wspr-recorder outright.  It is declared in
#                               topology.toml and a pattern matching nothing is
#                               reported rather than skipped.
info "Installing SDR recovery helpers → /usr/local/sbin/"
$SUDO chmod a+x "$REPO_DIR/bin/sigmond-sdr-recover" "$REPO_DIR/bin/sigmond-radiod-ready" \
    "$REPO_DIR/bin/sigmond-sdr-event"
$SUDO ln -sf "$REPO_DIR/bin/sigmond-sdr-recover"  /usr/local/sbin/sigmond-sdr-recover
# One line per RX888-loss episode, for udev and radiod's drop-in to call.
$SUDO ln -sf "$REPO_DIR/bin/sigmond-sdr-event"    /usr/local/sbin/sigmond-sdr-event
$SUDO ln -sf "$REPO_DIR/bin/sigmond-radiod-ready" /usr/local/sbin/sigmond-radiod-ready
# radiod's 20-sigmond-rx888-wait.conf runs it before each start: wait (at
# most 30 s) for the instance's RX888, so a boot logs no false loss.
$SUDO chmod a+x "$REPO_DIR/bin/sigmond-rx888-wait"
$SUDO ln -sf "$REPO_DIR/bin/sigmond-rx888-wait" /usr/local/sbin/sigmond-rx888-wait
# The one restarter of timestd-core-recorder besides systemd.  Reporters file
# requests in /run/sigmond/recorder-restart; it applies one grace, one
# cooldown and one daily cap, and records every restart in
# /var/lib/sigmond/recorder-restarts.jsonl.  It took over the T6-stuck rule;
# `smd align` retires the old T6-stuck watchdog's units and link
# (unit_moves.RETIRED_OWN).
$SUDO chmod a+x "$REPO_DIR/bin/sigmond-recorder-watchdog"
$SUDO ln -sf "$REPO_DIR/bin/sigmond-recorder-watchdog" /usr/local/sbin/sigmond-recorder-watchdog
for _u in sigmond-recorder-watchdog.service sigmond-recorder-watchdog.timer; do
    $SUDO install -m 0644 "$REPO_DIR/systemd/$_u" "/etc/systemd/system/$_u"
done
$SUDO systemctl daemon-reload
$SUDO systemctl enable --now --no-reload sigmond-recorder-watchdog.timer 2>/dev/null \
    && ok "sigmond-recorder-watchdog.timer enabled" \
    || warn "could not enable sigmond-recorder-watchdog.timer"
ok "sigmond-sdr-recover + sigmond-radiod-ready symlinks installed"

# First-run bring-up: the install used to end with a configured, reachable VM
# and NOTHING RUNNING -- no radiod, no ka9q-web, no recorders -- because
# installing and starting the station was a separate step nobody is told to
# run (rob 2026-09-17: "it is supposed to start up and run everything after an
# installation").  The unit runs on every boot and on the SDR's arrival; the
# script reads its marker and does real work only until bring-up is complete
# (result=ok), so it is a no-op on every host that is already up.
info "Installing first-run bring-up -> /usr/local/bin/"
$SUDO chmod a+x "$REPO_DIR/bin/sigmond-firstrun-bringup"
$SUDO ln -sf "$REPO_DIR/bin/sigmond-firstrun-bringup" /usr/local/bin/sigmond-firstrun-bringup
$SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-firstrun-bringup.service" \
     /etc/systemd/system/sigmond-firstrun-bringup.service
# The SDR's arrival re-runs it, so a bring-up that found no SDR (result=
# awaiting-sdr) completes when the card is plugged in, with nobody on site.
$SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-sdr-arrival.service" \
     /etc/systemd/system/sigmond-sdr-arrival.service
$SUDO install -m 0644 "$REPO_DIR/udev/90-sigmond-sdr-arrival.rules" \
     /etc/udev/rules.d/90-sigmond-sdr-arrival.rules
# The RX888 leaving or rejoining the bus: one line per episode in
# /var/lib/sigmond/sdr-events.jsonl, which smd doctor reads.
$SUDO install -m 0644 "$REPO_DIR/udev/91-sigmond-sdr-event.rules" \
     /etc/udev/rules.d/91-sigmond-sdr-event.rules
# An inline VBUS switch's CP2104: ModemManager must never open it, since an
# open turns a held-off RX888 back on (lib/sigmond/vbus_switch.py).
$SUDO install -m 0644 "$REPO_DIR/udev/92-sigmond-vbus-switch.rules" \
     /etc/udev/rules.d/92-sigmond-vbus-switch.rules
$SUDO udevadm control --reload-rules 2>/dev/null || true
$SUDO systemctl daemon-reload
# enable, NOT --now: on an already-running station this must wait for a boot,
# never start a bring-up under the operator mid-install.  The script itself
# reads the marker and exits at once when nothing is owed.
$SUDO systemctl enable --no-reload sigmond-firstrun-bringup.service 2>/dev/null \
    && ok "sigmond-firstrun-bringup.service enabled (runs until bring-up is complete)" \
    || warn "could not enable sigmond-firstrun-bringup.service"

# ts1: operator console on the TS-1 TimeSync injector (rob 2026-09-05) — on
# every user's PATH, errors out cleanly when no TS-1 is on the bus.
$SUDO chmod a+x "$REPO_DIR/bin/ts1"
$SUDO ln -sf "$REPO_DIR/bin/ts1" /usr/local/bin/ts1
ok "ts1 console helper → /usr/local/bin/ts1"

# mDNS guard + time-sync: ported from wsprdaemon after N8GA (avahi stuck in
# REGISTERING, radiod's .local names gone, stations silent for days) and
# N8UR (timesyncd on a dead DHCP server, clock 7 s slow), both 2026-09-06.
# sigmond-ts1-advertise: the host holding a TS-1's USB advertises it on the LAN
# (_ts1._tcp) so splitter-fed stations can arm T6 (AC0G site, 2026-11-14).
info "Installing mDNS guard, time-sync and link schedule → /usr/local/sbin/"
for _h in sigmond-mdns sigmond-time-sync sigmond-link sigmond-ts1-advertise; do
    $SUDO chmod a+x "$REPO_DIR/bin/$_h"
    $SUDO ln -sf "$REPO_DIR/bin/$_h" "/usr/local/sbin/$_h"
    for _u in "$_h.service" "$_h.timer"; do
        $SUDO install -m 0644 "$REPO_DIR/systemd/$_u" "/etc/systemd/system/$_u"
    done
done
$SUDO systemctl daemon-reload
for _t in sigmond-mdns.timer sigmond-time-sync.timer sigmond-link.timer sigmond-service-events.timer sigmond-ts1-advertise.timer; do
    $SUDO systemctl enable --now --no-reload "$_t" 2>/dev/null && ok "$_t enabled" || warn "could not enable $_t"
done
# Link schedule (South Pole satellite passes, tasks/plan-constrained-link-delivery.md):
# idle unless topology.toml [link_schedule] enabled = true.  The USAP schedule is a
# PDF, so it needs pdftotext; apply writes or removes the gated units' drop-ins.
command -v pdftotext >/dev/null 2>&1 || $SUDO apt-get install -y -q poppler-utils >/dev/null 2>&1 \
    || warn "poppler-utils not installed: sigmond-link cannot read the USAP schedule"
$SUDO /usr/local/sbin/sigmond-link apply || true
$SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-link-rac.service" "$REPO_DIR/systemd/sigmond-link-rac.timer" /etc/systemd/system/
$SUDO systemctl daemon-reload
$SUDO systemctl enable --now --no-reload sigmond-link-rac.timer 2>/dev/null && ok "sigmond-link-rac.timer enabled" \
    || warn "could not enable sigmond-link-rac.timer"
# Enforce chrony now (extra pools, makestep, waitsync) — non-fatal: the helper
# says loudly what is wrong and the timer keeps saying it.
$SUDO /usr/local/sbin/sigmond-time-sync --apply --wait 30 || warn "clock not synchronised yet — see /var/log/sigmond/time-sync.log"

# journald: an explicit size cap, the one the appliance image bakes, for a
# station that updates instead of reflashing (v3.73 row 18).  Restarts
# systemd-journald only when it writes the file.
$SUDO bash "$REPO_DIR/scripts/install/journald-cap.sh" \
    || warn "could not set the journald cap — see the line above"

# sigmond-site-timing: wires hf-timestd's timing chain to the site.  It lived
# in sigmond-appliance and reached a station only at image install; now the
# sbin path links to this checkout, so every pull carries it.  A plain copy
# from an older install is kept once as .pre-sigmond-link.
info "Installing sigmond-site-timing → /usr/local/sbin/"
$SUDO bash "$REPO_DIR/scripts/install/site-timing-link.sh" \
    || warn "could not link /usr/local/sbin/sigmond-site-timing — see the line above"

# radiod drop-in: patient retry instead of a five-restart budget.
if compgen -G "/etc/systemd/system/radiod@*.service" >/dev/null 2>&1 || \
   systemctl list-unit-files "radiod@.service" &>/dev/null; then
    $SUDO install -d -m 0755 /etc/systemd/system/radiod@.service.d
    $SUDO install -m 0644 "$REPO_DIR/systemd/radiod-restart-forever.conf" \
        /etc/systemd/system/radiod@.service.d/10-sigmond-restart.conf
    ok "radiod drop-in installed (patient retry while the SDR is absent)"
    # Thread-parker companion: every radiod instance Wants= its
    # sigmond-radiod-park@%i oneshot, which runs the parker in a normal
    # runtime context after radiod starts.  Replaces the ExecStartPost
    # hook, which silently no-oped on real restarts (B4 2026-08-30).
    $SUDO install -m 0644 "$REPO_DIR/systemd/radiod-park.conf" \
        /etc/systemd/system/radiod@.service.d/40-sigmond-park.conf
    # Consumer-restart companion: on every radiod start, restart the RTP
    # consumers that predate it (they hold the old radiod's anchor).
    $SUDO install -m 0644 "$REPO_DIR/systemd/sigmond-radiod-consumers@.service" \
        /etc/systemd/system/sigmond-radiod-consumers@.service
    $SUDO install -m 0644 "$REPO_DIR/systemd/radiod-consumers.conf" \
        /etc/systemd/system/radiod@.service.d/45-sigmond-consumers.conf
    # Note a radiod exit nobody asked for (a stream stall, a card gone).
    $SUDO install -m 0644 "$REPO_DIR/systemd/radiod-sdr-event.conf" \
        /etc/systemd/system/radiod@.service.d/50-sigmond-sdr-event.conf
    # Wait (at most 30 s) for the instance's RX888 before radiod starts.
    $SUDO install -m 0644 "$REPO_DIR/systemd/radiod-rx888-wait.conf" \
        /etc/systemd/system/radiod@.service.d/20-sigmond-rx888-wait.conf
    # Let radiod mlock itself (no compaction stalls of its USB buffers).
    $SUDO install -m 0644 "$REPO_DIR/systemd/radiod-memlock.conf" \
        /etc/systemd/system/radiod@.service.d/55-sigmond-memlock.conf
    $SUDO systemctl daemon-reload
    ok "radiod drop-in installed (thread-parker + consumer-restart companions wired)"
fi

# Consumer drop-ins, generated from the declared list.  Nothing is guessed: a
# station that has not declared [radiod] consumers gets no drop-ins and a note
# saying so, rather than a silently partial recovery.
_TOPOLOGY=/etc/sigmond/topology.toml
if [[ -f "$_TOPOLOGY" ]]; then
    _RADIOD_UNIT=$("$PYTHON3" - "$_TOPOLOGY" <<'PYEOF' || true
import sys, tomllib
try:
    with open(sys.argv[1], "rb") as fh:
        print(tomllib.load(fh).get("radiod", {}).get("unit", ""))
except Exception:
    print("")
PYEOF
)
    if [[ -n "$_RADIOD_UNIT" ]]; then
        _CONSUMERS=()
        while read -r _consumer; do
            [[ -z "$_consumer" ]] && continue
            _CONSUMERS+=("$_consumer")
            $SUDO install -d -m 0755 "/etc/systemd/system/${_consumer}.d"
            sed "s|@RADIOD_UNIT@|${_RADIOD_UNIT}|g" \
                "$REPO_DIR/systemd/sigmond-radiod-consumer.conf.in" \
                | $SUDO tee "/etc/systemd/system/${_consumer}.d/20-sigmond-radiod.conf" >/dev/null
            ok "consumer drop-in: $_consumer"
        done < <("$PYTHON3" - "$_TOPOLOGY" <<'PYEOF' || true
import fnmatch, subprocess, sys, tomllib
try:
    with open(sys.argv[1], "rb") as fh:
        patterns = tomllib.load(fh).get("radiod", {}).get("consumers", [])
except Exception:
    patterns = []
out = subprocess.run(["systemctl", "list-units", "--all", "--no-legend",
                      "--plain", "--type=service"],
                     capture_output=True, text=True).stdout
units = [l.split()[0] for l in out.splitlines() if l.strip()]


def real(u):
    # `systemctl list-units --all` lists any instance name that RESOLVES
    # against a linked template, not only instances someone configured.
    # On AC0G-B4 that surfaced a phantom meteor-scatter@my-rx888 with no
    # radiod and no config, which a glob then swept into radiod's Wants=
    # -- wiring a guaranteed failure into every radiod restart.  Require
    # that systemd actually knows the unit.
    r = subprocess.run(["systemctl", "is-enabled", u],
                       capture_output=True, text=True)
    return r.stdout.strip() in ("enabled", "enabled-runtime", "static",
                                "indirect")


seen = []
for pat in patterns:
    hits = [u for u in units if fnmatch.fnmatch(u, pat) and real(u)]
    if not hits:
        print(f"DECLARED CONSUMER NOT FOUND: {pat}", file=sys.stderr)
    for h in hits:
        if h not in seen:
            seen.append(h); print(h)
PYEOF
)
        # radiod-side upward pull.  PartOf= on the consumers propagates only
        # radiod's stop and restart -- a plain `systemctl start radiod` leaves
        # every consumer down.  That is not hypothetical: on AC0G-B4
        # 2026-08-30 the radiod watchdog stopped radiod (taking the consumers
        # with it, correctly) and then failed to start it.  Starting radiod by
        # hand brought back radiod alone; the whole recorder set had to be
        # started one unit at a time.  Wants= closes the other half of the
        # loop, so the pair is complete: Wants= pulls the consumers up with
        # radiod, PartOf= takes them down with it.
        if (( ${#_CONSUMERS[@]} )); then
            $SUDO install -d -m 0755 "/etc/systemd/system/${_RADIOD_UNIT}.d"
            {
                echo "# Generated by sigmond install.sh from [radiod].consumers"
                echo "# in ${_TOPOLOGY}.  Starting radiod pulls these up; their"
                echo "# own PartOf= drop-in takes them back down with it."
                echo "[Unit]"
                for _c in "${_CONSUMERS[@]}"; do echo "Wants=${_c}"; done
            } | $SUDO tee "/etc/systemd/system/${_RADIOD_UNIT}.d/20-sigmond-consumers.conf" >/dev/null
            ok "radiod drop-in: Wants= ${#_CONSUMERS[@]} consumer(s)"
        fi
        $SUDO systemctl daemon-reload
    else
        info "[radiod] unit not set in $_TOPOLOGY — consumer drop-ins not generated"
    fi
    # The timer is enabled regardless: the helper discovers the RX-888's hub
    # port itself (and the radiod unit when there is exactly one) and says so
    # when it has nothing to do.  Gating it on a hand-written [radiod] block
    # left every appliance with a dead recovery path (AI6VN 2026-09-05).
    $SUDO systemctl enable --now --no-reload sigmond-sdr-recover.timer 2>/dev/null \
        && ok "sigmond-sdr-recover.timer enabled" \
        || warn "could not enable sigmond-sdr-recover.timer"
fi

# Timing-chain SHM pre-create (docs/timing-chain-architecture.md, step 2): give
# the chrony/gpsd/hf-timestd refclock SHM segments a stable owner+perm before any
# of them start, so a chrony/gpsd/fusion restart can never flip ownership and
# lock a producer out (the cascade that put the GPS reference on internet NTP).
info "Installing sigmond-shm-precreate → /usr/local/sbin/"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-shm-precreate" /usr/local/sbin/sigmond-shm-precreate
ok "sigmond-shm-precreate symlink installed"

# xhci IRQ pinning (CPU-affinity subsystem's missing piece): hard-IRQ
# service obeys neither nice nor unit CPUAffinity, so decoder walls can
# starve the RX888 USB path even with perfect unit fences.  No-op on
# hosts without a CPU-affinity-managed radiod.
info "Installing sigmond-rx888-irq-affinity → /usr/local/sbin/"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-rx888-irq-affinity" /usr/local/sbin/sigmond-rx888-irq-affinity
ok "sigmond-rx888-irq-affinity symlink installed"

# The companion sweep: everything the xhci pin deliberately leaves alone.
# Movable non-xhci IRQs, the default mask new IRQs inherit, and the unbound
# workqueue pool all default to EVERY cpu, radiod's included — herd them
# onto the non-radiod set.  No-op on hosts without a managed radiod.
info "Installing sigmond-guest-irq-affinity → /usr/local/sbin/"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-guest-irq-affinity" /usr/local/sbin/sigmond-guest-irq-affinity
ok "sigmond-guest-irq-affinity symlink installed"

# Park fft / proc_rx888 on fixed siblings inside radiod's pair (runs from the
# smd drop-in's ExecStartPost on every radiod start; no unit of its own).
info "Installing sigmond-radiod-pin-threads → /usr/local/sbin/"
$SUDO ln -sf "$REPO_DIR/scripts/sigmond-radiod-pin-threads" /usr/local/sbin/sigmond-radiod-pin-threads
ok "sigmond-radiod-pin-threads symlink installed"

# qemu-guest-agent self-heal drop-in (VM guests only — the unit exists
# only where the agent package is installed).  qemu-ga buffers a whole
# `qm guest exec` output in memory; a large exec balloons it to GB and
# a client timeout then leaves the agent wedged — alive, channel dead,
# invisible to Restart=always (nothing died).  MemoryMax converts that
# wedge into an OOM-kill + clean restart; OOMPolicy=continue keeps a killed
# child from taking the agent with it.  `smd doctor --fix` rewrites a stale
# copy on stations this script no longer reaches.  See the drop-in's header and
# scripts/proxmox/pm-heartbeat.py::_check_guest_exec (the alarm side).
# Capture first, then grep: under `set -o pipefail` a `systemctl ... | grep -q`
# pipeline fails whenever grep -q exits before systemctl finishes writing
# (SIGPIPE), and the drop-in was then skipped without a word (v3.86 golden
# build, 2026-11-09 17:40Z; the same build had passed four hours earlier).
_qga_units=$(systemctl list-unit-files qemu-guest-agent.service 2>/dev/null || true)
if grep -q qemu-guest-agent <<<"$_qga_units"; then
    info "Installing qemu-guest-agent self-heal drop-in"
    $SUDO install -d -m 0755 /etc/systemd/system/qemu-guest-agent.service.d
    $SUDO install -m 0644 "$REPO_DIR/systemd/qemu-guest-agent-selfheal.conf" \
        /etc/systemd/system/qemu-guest-agent.service.d/50-sigmond-selfheal.conf
    ok "qemu-guest-agent drop-in installed (MemoryMax=128M, OOMPolicy=continue)"
fi

$SUDO systemctl daemon-reload
# Enable just the unified trim timer.  ConditionPathExists=/var/lib/sigmond/sink.db
# in the service unit keeps it inactive until a producer writes — and even
# with sink.db pre-created, `smd admin storage trim --all --yes` is a no-op on an
# empty db.  Safe to enable on greenfield.
# `enable --now` STARTS the timer immediately (not just at next boot).
# Combined with the unit's OnActiveSec=10min, this guarantees a first
# trim fire ~10 min after install — without it, a host installed but
# never rebooted accumulates stale sink.db rows forever (the timer's
# OnBootSec/OnUnitActiveSec have no anchor until reboot or a manual
# service run).  Observed on B4-100 2026-05-30.
$SUDO systemctl enable --now --no-reload sigmond-storage-trim-all.timer
# Enable the gap-hourly block-drop sampler timer.  ConditionPathExists=
# /var/lib/timestd/raw_buffer in the service unit keeps it inert on hosts
# without hf-timestd, so it's safe to always enable (same reasoning as the
# trim timer above re: greenfield-safe).
$SUDO systemctl enable --now --no-reload sigmond-gap-hourly.timer 2>/dev/null || true
# Sample-integrity sampler: it runs on every machine from v3.100, client-only
# ones included (the unit no longer carries ConditionPathExistsGlob).  The
# unit loop above copied the current unit; a machine with neither radiod nor
# clients writes a row that says role "none".
$SUDO systemctl enable --now --no-reload sigmond-integrity.timer 2>/dev/null || true
# Daily drift report (smd align --report).  Enable only: the calendar starts it
# (Persistent=true catches a missed run on the next boot).
$SUDO systemctl enable --no-reload sigmond-drift.timer 2>/dev/null || true
# Location check: the station location follows its GPSDO wherever one exists.
# Enabled everywhere; the service's ConditionPathExists=/run/gpsdo keeps it inert without one.
$SUDO systemctl enable --now --no-reload sigmond-location-check.timer 2>/dev/null || true
# sigmond-heartbeat.timer is INSTALLED above (it matched the sigmond-*.timer
# glob) but deliberately NOT enabled here — this is the one asymmetry with
# every other timer in this block.  Unlike gap-hourly/storage-trim, `smd
# admin heartbeat emit` has no ConditionPathExists to stay inert on an
# unconfigured host: it exits 2 every run until [heartbeat] is set in
# coordination.toml, so enabling it here would tick a failed-unit exit-2
# error every 5 minutes on every fresh install.  Enabling it is a per-host
# Phase-6 step, run once an operator has configured [heartbeat]:
#   sudo systemctl enable --now sigmond-heartbeat.timer sigmond-status-slow.timer
# (the slow timer runs the doctor hourly and caches the blocks the tick reads;
# without it those four blocks read "no hourly check yet")
# Enable the timing SHM pre-create oneshot (idempotent; creates NTP0-3 at boot
# before gpsd/chrony/hf-timestd).  Only meaningful on a host running radiod +
# a local GPS, but harmless otherwise.
$SUDO systemctl enable --no-reload sigmond-shm-precreate.service 2>/dev/null || true
# xhci IRQ pin at boot (no-op without a CPU-affinity-managed radiod).
$SUDO systemctl enable --now --no-reload sigmond-rx888-irq-affinity.service 2>/dev/null || true
# Herd the remaining IRQs + unbound workqueues off radiod's cpus (same condition).
$SUDO systemctl enable --now --no-reload sigmond-guest-irq-affinity.service 2>/dev/null || true
# Timing-chain reconciler (docs/timing-chain-architecture.md, step 3): the single
# owner of GPSDO/gpsd/chrony/hf-timestd recovery, replacing the hf-timestd watchdogs.
# Service is ConditionFileIsExecutable=/usr/sbin/gpsd, so harmless where no local GPS.
$SUDO systemctl enable --now --no-reload sigmond-timing-reconcile.timer 2>/dev/null || true
# station-web snapshots: the static writer (boot, then every 6 h), the
# refresh-request watcher (a page being viewed), and the daily upstream fetch
# that keeps "behind main" honest.  All read-only toward the station, so safe
# on greenfield; on a host without station-web the files simply go unread.
$SUDO systemctl enable --now --no-reload sigmond-snapshot.timer 2>/dev/null || true
$SUDO systemctl enable --now --no-reload sigmond-snapshot-request.path 2>/dev/null || true
$SUDO systemctl enable --now --no-reload sigmond-watch-feed.path 2>/dev/null \
    && ok "sigmond-watch-feed.path enabled (live rows on the client pages)" \
    || warn "could not enable sigmond-watch-feed.path"
$SUDO systemctl enable --now --no-reload sigmond-component-fetch.timer 2>/dev/null || true
# This install may have changed the catalog, the docs or the CLI: write the
# static snapshots now rather than at the next 6 h tick.  --no-block: the
# install does not wait on it.
$SUDO systemctl restart sigmond-snapshot.timer 2>/dev/null || true   # picks up a changed schedule
$SUDO systemctl start --no-block sigmond-snapshot.service 2>/dev/null || true
ok "sigmond-storage-trim-all.timer enabled + started (15-min cadence)"
# The storage capacity ledger (docs/superpowers/specs/2026-11-04-storage-capacity-design.md):
# a 2-minute pass that alarms on filling stores, asks clients to trim, and
# at FINAL may stop a client that fails to answer.  Safe on greenfield: with
# no registered client it only measures and alarms.
$SUDO systemctl enable --now --no-reload sigmond-storage.timer 2>/dev/null \
    && ok "sigmond-storage.timer enabled + started (10-min cadence)" \
    || warn "could not enable sigmond-storage.timer"
# The retention pass: hourly, asks each client to delete data past the
# retention the ledger sets.  sigmond deletes nothing itself.
$SUDO systemctl enable --now --no-reload sigmond-storage-expire.timer 2>/dev/null \
    && ok "sigmond-storage-expire.timer enabled + started (hourly)" \
    || warn "could not enable sigmond-storage-expire.timer"
# The hourly tally `smd path` compares a quiet hour with.  Greenfield-safe:
# without a sink it writes nothing.
$SUDO systemctl enable --now --no-reload sigmond-path-tally.timer 2>/dev/null \
    && ok "sigmond-path-tally.timer enabled + started (hourly)" \
    || warn "could not enable sigmond-path-tally.timer"
# Every enable above passes --no-reload: a plain `enable` reloads systemd each
# time, even for a unit already enabled, and nothing starts while it reloads.
# This one reload tells systemd about all of them.
$SUDO systemctl daemon-reload

# ─── smd symlink ──────────────────────────────────────────────────────────────
info "Installing smd → $INSTALL_SMD"
$SUDO chmod a+x "$SMD_BIN"
$SUDO ln -sf "$SMD_BIN" "$INSTALL_SMD"
ok "smd installed at $INSTALL_SMD"

# ka9q: ka9q-python's control program (`ka9q tui` does what ka9q-radio's
# `control` does), out of sigmond's own venv, on every user's PATH.
# A `ka9q` someone else put there stays theirs; ours, or a dangling link, is
# replaced.  Never fails the install.
KA9Q_BIN="$VENV_DIR/bin/ka9q"
INSTALL_KA9Q="/usr/local/bin/ka9q"
if [[ ! -x "$KA9Q_BIN" ]]; then
    warn "no $KA9Q_BIN: 'ka9q' stays off the PATH"
elif [[ -e "$INSTALL_KA9Q" && "$(readlink "$INSTALL_KA9Q" || true)" != "$KA9Q_BIN" ]]; then
    warn "$INSTALL_KA9Q is not sigmond's; left alone (ours: $KA9Q_BIN)"
elif $SUDO ln -sfn "$KA9Q_BIN" "$INSTALL_KA9Q"; then
    ok "ka9q (control program: ka9q tui) installed at $INSTALL_KA9Q"
else
    warn "could not link $INSTALL_KA9Q"
fi

# Older installs put smd in /usr/local/sbin (root-only PATH on Debian).  Clean
# that up so we don't leave two symlinks pointing at the same target — and so
# `which smd` returns the canonical bin/ location.
if [[ -L "$LEGACY_INSTALL_SMD" ]]; then
    info "Removing legacy symlink $LEGACY_INSTALL_SMD"
    $SUDO rm -f "$LEGACY_INSTALL_SMD"
fi

# ─── smd tab completion, regenerated on every install/update ─────────────────
# The completion is generated from the running smd (`smd admin completion
# bash`), so a copy written once goes stale the moment smd gains a verb (rob,
# 2026-11-11: `smd versions` did not complete).  install.sh runs on every
# `smd update` that pulls sigmond, so writing it here keeps it current.
# /usr/share/bash-completion/completions/smd is lazy-loaded by bash-completion
# on the first <TAB> after `smd`, in every new shell.  A per-user copy from
# `smd admin completion bash --install` would shadow it, so refresh that too.
_install_smd_completion() {
    local dest=/usr/share/bash-completion/completions/smd tmp
    if [[ ! -r /usr/share/bash-completion/bash_completion ]] && [[ -n "${_PKG_MGR:-}" ]]; then
        case "$_PKG_MGR" in
            apt) $SUDO apt-get install -y -q bash-completion >/dev/null 2>&1 || true ;;
        esac
    fi
    tmp=$(mktemp) || return 0
    if "$INSTALL_SMD" admin completion bash > "$tmp" 2>/dev/null && grep -q 'complete -F _smd_complete smd' "$tmp"; then
        $SUDO install -D -m 0644 "$tmp" "$dest"
        ok "smd tab completion written to $dest (new shells; this one: smdrefresh)"
        local home
        home="$(getent passwd "${INVOKER:-}" 2>/dev/null | cut -d: -f6)"
        if [[ -n "$home" && -f "$home/.local/share/bash-completion/completions/smd" ]]; then
            $SUDO install -m 0644 -o "$INVOKER" "$tmp" "$home/.local/share/bash-completion/completions/smd"
        fi
    else
        warn "could not generate smd tab completion (smd admin completion bash failed)"
    fi
    rm -f "$tmp"
}
_install_smd_completion

# ─── operator shell aliases ───────────────────────────────────────────────────
# Ensure the invoking user's ~/.bash_aliases sources sigmond's curated alias
# file (ll / lrt / cds / tm).  Sourcing — not copying — keeps the repo file the
# single source of truth, so `git pull` updates the aliases with no per-host
# re-sync.  Idempotent: guarded by a marker block, so re-running install.sh is a
# no-op once present.
_ensure_operator_aliases() {
    local user="$1"
    [[ -z "$user" || "$user" == "root" ]] && return 0
    local home
    home="$(getent passwd "$user" | cut -d: -f6)"
    [[ -z "$home" || ! -d "$home" ]] && return 0
    local rc="$home/.bash_aliases"
    if [[ -f "$rc" ]] && grep -q '>>> sigmond aliases >>>' "$rc"; then
        ok "operator aliases already wired in $rc"
        return 0
    fi
    info "Wiring sigmond aliases (ll/lrt/cds/tm) into $rc…"
    {
        echo '# >>> sigmond aliases >>>'
        echo '# Curated sigmond shell aliases/functions (ll, lrt, cds, tm).'
        echo "# Source of truth: $CANONICAL_REPO/etc/aliases.sh — edits there propagate on \`git pull\`."
        echo "[ -r $CANONICAL_REPO/etc/aliases.sh ] && . $CANONICAL_REPO/etc/aliases.sh"
        echo '# <<< sigmond aliases <<<'
    } | $SUDO tee -a "$rc" >/dev/null
    $SUDO chown "$user:$(id -gn "$user" 2>/dev/null || echo "$user")" "$rc"
    ok "operator aliases wired (new shells pick them up; source ~/.bashrc for this one)"
}
_ensure_operator_aliases "$INVOKER"

# ─── catalog prune ────────────────────────────────────────────────────────────
# Trim /etc/sigmond/catalog.toml so it carries only entries that diverge
# from the in-repo catalog.  On a fresh install (file doesn't exist) this
# is a no-op.  On an upgrade where the operator file is a stale full copy,
# every duplicate block is dropped and the file may end up being removed
# entirely — sigmond's sparse-overlay reads the repo file directly when
# no operator file is present.  Non-fatal: a failed prune leaves the
# operator file as-is.
if [[ -f /etc/sigmond/catalog.toml ]]; then
    info "Pruning /etc/sigmond/catalog.toml against repo catalog…"
    if $SUDO env SIGMOND_ALLOW_SUDO=1 "$INSTALL_SMD" config catalog-prune; then
        ok "catalog pruned"
    else
        warn "catalog prune failed (non-fatal — operator file left intact)"
    fi
fi

# ─── proactive catalog repo clone ─────────────────────────────────────────────
# Download is universal; install is selective.  Clone every catalog
# entry's repo under /opt/git/sigmond/<name>/ so the operator can
# enable/disable components freely from the TUI later without waiting
# on a network round-trip every time they change their mind.
#
# ⛔ FULL clones, not --depth 1.  Bring-up installs with --no-pull, which
# builds only what sits on disk and never fetches (the appliance image ships
# each checkout at its pin).  A shallow clone holds only the newest commit, so
# any component pinned behind its upstream HEAD cannot be built: sigma, the
# first bare-metal repo install (2026-11-04), never got a radiod, because
# ka9q-radio's compat pin 401992cd sat behind Phil's newer commit.  Every
# client after it then failed against a radiod that did not exist.  Full
# history costs a few hundred MB once.  Non-fatal: any failure here just
# defers the clone to `smd install <name>`.
info "Pre-cloning catalog repos under /opt/git/sigmond/ (fast switch-on later)…"
to_clone=$(/usr/bin/env python3 - <<'PY' 2>/dev/null
import sys
from pathlib import Path
sys.path.insert(0, '/opt/git/sigmond/sigmond/lib')
try:
    from sigmond.catalog import load_catalog
    for n, e in load_catalog().items():
        if e.repo and not Path('/opt/git/sigmond') .joinpath(n).exists():
            print(f"{n}\t{e.repo}\t{e.branch or ''}")
except Exception as exc:
    sys.stderr.write(f"catalog read failed: {exc}\n")
PY
)
if [[ -n "$to_clone" ]]; then
    while IFS=$'\t' read -r name url branch; do
        [[ -z "$name" || -z "$url" ]] && continue
        # The branch the catalog names, else the remote's default.  frc-contesting
        # lives on dashboard-integration; its main has no units, so a clone of
        # main could never be enabled (K9TRV, 2026-12-28).
        at=(); [[ -n "$branch" ]] && at=(--branch "$branch")
        # Use $SUDO: on a greenfield first-run the invoking user's freshly
        # granted `sigmond` group membership is not yet active in this
        # session, so an unprivileged clone into the setgid, sigmond-owned
        # /opt/git/sigmond fails with EACCES.  Clone as root (mirrors the
        # ka9q-python clone above); the $SUDO chown below restores ownership.
        if $SUDO git clone --quiet ${at[@]+"${at[@]}"} "$url" "/opt/git/sigmond/$name" 2>/dev/null; then
            ok "  cloned $name"
        else
            warn "  $name: git clone $url failed (non-fatal)"
        fi
    done <<< "$to_clone"
    # Make sure the sigmond group owns + can write the new trees, same
    # pattern as the initial setgid setup.
    $SUDO chown -R sigmond:sigmond /opt/git/sigmond
    $SUDO find /opt/git/sigmond -maxdepth 1 -type d -exec chmod g+s {} \;
else
    ok "  every catalog repo already cloned"
fi

# ─── git safe.directory for cloned repos ──────────────────────────────────────
# Client builds run `uv sync` as root, which builds sibling path-deps
# (callhash, ka9q-python, hs-uploader, …) whose setuptools-scm version
# detection shells out to git.  Those repos are owned by `sigmond`, so a
# root-run git aborts with "detected dubious ownership" and the build fails.
# Trust every cloned repo system-wide (mirrors installer.py's clone_repo).
info "Marking /opt/git/sigmond repos as git safe.directory (system-wide)…"
for _repo in /opt/git/sigmond/*/; do
    _repo="${_repo%/}"
    [[ -d "$_repo/.git" ]] || continue
    grep -qxF "$_repo" <<<"$($SUDO git config --system --get-all safe.directory 2>/dev/null || true)" \
        || $SUDO git config --system --add safe.directory "$_repo"
done

# _foreign_frpc: prints why and returns 0 when another frpc / RAC already
# serves this box, so sigmond-rac must not be installed over it.  A box that
# runs wsprdaemon (KFS-NW's Beelink) may be reachable ONLY through
# wsprdaemon's own tunnel (wd-rac-client: frpc processes,
# wd-remote-access@<gw>.service, /etc/wd-remote-access); sigmond-rac would
# replace /usr/local/sbin/frpc and could strand it.
# Foreign: an frpc process not run with /etc/sigmond/frpc*; an frpc/RAC unit
# that is active, activating or failed (a tunnel restarting or down is still
# the box's tunnel); a /etc/systemd/system/wd-rac.service whose ExecStart does
# not use /etc/sigmond/frpc, whatever its state; /usr/local/sbin/frpc with
# none of sigmond-rac's files (_sigmond_rac_footprint); frp config under /etc.
# sigmond-rac's own pieces never count: an frpc run with /etc/sigmond/frpc*,
# sigmond-rac*.service, and wd-rac.service when its unit runs
# /etc/sigmond/frpc.toml (sigmond-rac ships its unit under that name).
# SIGMOND_ETC_ROOT prefixes / for tests/test-install-frpc-guard.sh only.
# _sigmond_rac_footprint ETC: true when sigmond-rac has installed here, so an
# /usr/local/sbin/frpc is its own.  An UNCONFIGURED sigmond-rac install has
# frpc, frpc.toml.template, frps-ca.crt, frpc_id_rsa and a wd-rac.service
# running /etc/sigmond/frpc.toml, but no frpc.toml yet; any one of them counts.
_sigmond_rac_footprint() {
    local etc="$1" p
    for p in "$etc"/sigmond/frpc*.toml "$etc/sigmond/frpc.toml.template" \
             "$etc/sigmond/frps-ca.crt" "$etc/sigmond/frpc_id_rsa"; do
        [[ -e "$p" ]] && return 0
    done
    p="$etc/systemd/system/wd-rac.service"
    [[ -e "$p" ]] && grep -qE '^[[:space:]]*ExecStart=.*/etc/sigmond/frpc' "$p" 2>/dev/null
}

_foreign_frpc() {
    local root="${SIGMOND_ETC_ROOT:-}" etc="${SIGMOND_ETC_ROOT:-}/etc" line unit state p
    while IFS= read -r line; do
        [[ -n "$line" && "$line" != *"/etc/sigmond/frpc"* ]] || continue
        echo "an frpc process is running (${line})"; return 0
    done < <(pgrep -a -x frpc 2>/dev/null)
    p="$etc/systemd/system/wd-rac.service"
    if [[ -e "$p" ]] && ! grep -qE '^[[:space:]]*ExecStart=.*/etc/sigmond/frpc' "$p" 2>/dev/null; then
        echo "/etc/systemd/system/wd-rac.service exists and does not run /etc/sigmond/frpc"; return 0
    fi
    if [[ -e "$root/usr/local/sbin/frpc" ]] && ! _sigmond_rac_footprint "$etc"; then
        echo "/usr/local/sbin/frpc exists with none of sigmond-rac's files in /etc/sigmond"; return 0
    fi
    while read -r unit _ state _; do
        case "$unit" in
            sigmond-rac*) continue ;;
            *frpc*|wd-rac*|*rac*|*remote-access*|*remote_access*) ;;
            *) continue ;;
        esac
        if [[ "$unit" == wd-rac.service ]] \
           && grep -q '/etc/sigmond/frpc' <<< "$(systemctl cat wd-rac.service 2>/dev/null)"; then
            continue
        fi
        echo "${unit} is ${state:-active}"; return 0
    done < <(systemctl list-units --type=service --state=active,activating,failed --no-legend --plain 2>/dev/null)
    for p in "$etc/frp" "$etc"/frpc* "$etc/wd-remote-access"; do
        [[ -e "$p" ]] && { echo "${p#"${SIGMOND_ETC_ROOT:-}"} exists"; return 0; }
    done
    return 1
}

# ─── RAC — admin remote-access infra on every sigmond host ────────────────────
# Provisions frpc + wd-rac.service (enabled, but INERT until configured with the
# gw2 assignment from the WsprDaemon admin).  Belongs on every install so a
# NAT'd station is reachable for support even before the station clients come up.
# Never on a box another frpc already serves (_foreign_frpc above), and never
# when SIGMOND_SKIP_RAC=1 (the operator's own override, checked first).
_rac_install="${SIGMOND_RAC_INSTALL:-/opt/git/sigmond/sigmond-rac/install.sh}"
[[ -f "${SIGMOND_ETC_ROOT:-}/etc/sigmond/coordination.env" ]] && source "${SIGMOND_ETC_ROOT:-}/etc/sigmond/coordination.env"
if [[ "${SIGMOND_SKIP_RAC:-}" == 1 ]]; then
    info "RAC skipped: SIGMOND_SKIP_RAC=1 — sigmond-rac is not installed or changed on this run"
elif _rac_why="$(_foreign_frpc)"; then
    info "RAC skipped: ${_rac_why} — this box already has its own frpc/RAC tunnel, and sigmond-rac would replace it"
elif [[ -x "$_rac_install" ]]; then
    info "Installing RAC (remote access channel)…"
    if $SUDO env STATION_CALL="${STATION_CALL:-}" SIGMOND_INSTANCE="${SIGMOND_INSTANCE:-}"             bash "$_rac_install"; then
        ok "  RAC installed (inert until configured with the gw2 assignment)"
    else
        warn "  RAC install failed (non-fatal)"
    fi
else
    info "RAC not cloned (catalog repo unreachable) — skipping; add it later with 'smd install sigmond-rac'"
fi

# ─── native sources off sigmond's pin ─────────────────────────────────────────
# A sigmond commit may move the pin of a source sigmond builds itself
# (onion, wsjtx, ubersdr_wsprd).  `smd update` plans that rebuild, but an
# OLDER smd that pulls this sigmond plans with its own, older pins; it runs
# this install.sh, though, so the newer pin lands here in the same run.  The
# v3.86 update test (2026-11-09) found v3.85 → main leaving ubersdr_wsprd and
# its decoders at 529ec5d.  At the pin, and on a fresh host with no native
# checkout yet, it does nothing.  Non-fatal, so it must not be silent: a
# failed build leaves a marker under /var/lib/sigmond/native-build-failed/,
# one per builder, which `smd doctor` reports until that builder succeeds.
# The verb writes it.  If the verb died before it could, `--mark-failed`
# records an `install` marker through the same writer; never tee into that
# directory from bash, since the recorders' group can write /var/lib/sigmond
# and a planted link would aim root's write anywhere.  The same root run
# creates /var/lib/sigmond/native-build-failed, root:root 0755 whatever the
# umask (fchmod on a verified descriptor).  Not `install -d -o root`: as
# root that would chown and chmod through a link planted beside it.
info "Checking native sources against sigmond's pins…"
if $SUDO env SIGMOND_ALLOW_SUDO=1 "$INSTALL_SMD" admin native-build --apply; then
    ok "native sources at sigmond's pins"
else
    $SUDO env SIGMOND_ALLOW_SUDO=1 "$INSTALL_SMD" admin native-build \
        --mark-failed "smd admin native-build --apply exited non-zero during install.sh" \
        || warn "could not record the failed native build for smd doctor"
    warn "a native rebuild failed (non-fatal) — see the lines above; 'smd doctor' reports it, 'smd update' plans it again"
fi

# ─── done ─────────────────────────────────────────────────────────────────────
echo
echo -e "${BOLD}${GREEN}╔═══════════════════════════════════════════════════════╗${NC}"
echo -e "${BOLD}${GREEN}║   Sigmond is installed!  Next: bring up the station.  ║${NC}"
echo -e "${BOLD}${GREEN}╚═══════════════════════════════════════════════════════╝${NC}"
echo
echo -e "  Open a new shell first (or: newgrp sigmond), then, as yourself (never sudo):"
echo -e "    ${BOLD}smd bringup dasi2 --callsign <CALL> --grid <GRID> --reporter <ID>${NC}"
echo -e "  Add --dry-run to see every step first.  The first run may take up to an"
echo -e "  hour while radiod plans its FFTs, and uploads stay held until you run"
echo -e "  'smd sink upload'."
echo
echo -e "  Step by step: /opt/git/sigmond/sigmond/docs/install-bare-metal.md"
echo -e "  Decode-only host (radiods on other machines): smd bringup client --help"
echo
echo -e "  Piece by piece instead: smd tui (Installation section), or"
echo -e "    smd install [<component>]    smd component list --catalog"
echo
