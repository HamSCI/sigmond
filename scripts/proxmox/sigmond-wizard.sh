#!/bin/bash
# sigmond-wizard — first-boot site-identity wizard for the Sigmond appliance.
# Runs on the Proxmox HOST console (tty1 via sigmond-wizard.service, or
# rerun any time as `sigmond-setup`).  Prompts for the few per-site facts,
# pushes them into the decoder VM via the qemu guest agent, and
# activates the host-side RAC tunnel.
#
# Prompts: reporter ID (required)   e.g. AC0G/B4 — drives ALL upload paths
#          grid square (required)   e.g. EM38ww
#          antenna     (optional)   free text
#          station class — DASI or not, and the DASI unit number.  It picks
#              the gateway ladder for remote access.
#
# Remote access (RAC) carries no question.  Every install registers with the
#          gateway and brings the tunnel up (tasks/plan-remote-access.md).
#          The registrar ($RAC_SERVER, configurable via SIGMOND_RAC_SERVER/
#          _REGISTRAR) assigns a free RAC number, and ONE host-side frpc
#          carries seven channels: VM ssh (35800+n), VM ka9q-web (45800+n),
#          station-web (48800+n), magnetometer (49800+n), host ssh (50800+n),
#          the Proxmox UI (55800+n) and the wspr-recorder carrier browser
#          (41800+n).  The vm-* channels go through local relays, so the host
#          stays reachable even when the VM is down.
#          The operator holds the switch, in the decoder VM: smd remote off,
#          smd remote on, smd remote status.
#
# Subcommands: --reconfigure   rerun the wizard (RAC number is sticky)
#              --rac-off       turn the remote-access tunnel off (config kept)
#              --rac-on        turn it on again
#                              (both run /usr/local/sbin/sigmond-rac-switch,
#                              the one switch; the decoder VM reaches the
#                              same script with `smd remote`)
#              --rac-register  register with the gateway and write the tunnel
#                              configuration; asks nothing, starts nothing.
#                              On a registered host: re-read the VM's
#                              ka9q-web pages and rewrite only those channels
#              --rac-retry     what sigmond-rac-register.timer runs: register a
#                              station that could not at install, then bring
#                              the tunnel up if its operator still wants it up
#              --pair-vm       pair the decoder VM with this host, so that
#                              `smd remote on|off|status` works there; also
#                              re-asserts a pairing that stands.  It records
#                              its outcome in /etc/sigmond-appliance/rac-pairing,
#                              which the console panel reads
#              --rac-upgrade   climb to a more secure gateway tier if one
#                              has since come up (see the RAC ladder below)
#              --role full|radiod-only
#                              answer the station-role question up front
#                              (SIGMOND_ROLE does the same for an unattended
#                              run).  radiod-only: radiod publishes on the LAN
#                              for a decoder host elsewhere; no reporter, PSWS
#                              or upload questions.  Combines with the
#                              others, e.g. --reconfigure --role full
#              --ntp HOST|none name the site's time source on both planes
#                              (a LAN timeserver, or none = capped public
#                              pool), then rerun sigmond-site-timing in the
#                              VM, which makes a vetted LAN stratum-1 server
#                              hf-timestd's T4; no argument shows the setting
set -u

# ── which VM are we configuring? ────────────────────────────────────────────
# ⛔ NEVER fall straight back to a hardcoded id.  firstboot's own units carry
# `Environment=SIGMOND_VMID=<n>`, so the wizard gets the right VM when systemd
# starts it — but an operator running `sigmond-setup --reconfigure` from a root
# shell has no such environment.  The old default of 120 then made the wizard
# wait five minutes for a VM that does not exist, printing nothing, and read as
# a hang (rob, AI6VN-PM 2026-09-29, where the VM is 100).
#
# So DISCOVER it, most authoritative source first, falling back to the v3
# fleet convention only when nothing on the host can answer.
resolve_vmid(){
    [ -n "${SIGMOND_VMID:-}" ] && { printf '%s\n' "$SIGMOND_VMID"; return; }
    local v
    # what firstboot recorded for itself — the same number its units use
    v=$(sed -n 's/^Environment=SIGMOND_VMID=\([0-9][0-9]*\).*/\1/p' \
        "${SIGMOND_IMPORT_UNIT:-/etc/systemd/system/sigmond-import.service}" \
        2>/dev/null | head -1)
    [ -n "$v" ] && { printf '%s\n' "$v"; return; }
    # exactly one VM on this host is unambiguous; more than one is not, so
    # do not guess — fall through and let the wait loop report it.
    v=$(qm list 2>/dev/null | awk 'NR>1 && $1 ~ /^[0-9]+$/ {print $1}')
    if [ "$(printf '%s\n' "$v" | grep -c .)" = 1 ] && [ -n "$v" ]; then
        printf '%s\n' "$v"; return
    fi
    # ⛔ 100, not 120.  The decoder VM is VMID 100 by v3 fleet convention; the
    # wizard's historical default was 120, and build-usb-v3.sh sed-rewrote
    # `SIGMOND_VMID:-120` to `:-100` on its way onto the stick to correct it.
    # Refactoring this into a resolver removed that literal, so the sed
    # silently stopped matching and the build warned "wizard still mentions
    # 120 somewhere".  Carrying the right number here is better than relying
    # on a rewrite that a refactor can quietly disarm.
    printf '100\n'
}
VMID="$(resolve_vmid)"
# ── RAC endpoint ladder ────────────────────────────────────────────────
# Two policies, split on whether this is a DASI station (rob 2026-08-09):
#
#   dasi      Prefer the HamSCI gateway, and rather than finish with no
#             remote access at all, walk all the way down to an unsecured
#             tunnel.  These boxes sit in a physically secure location, and
#             a station nobody can reach is a station nobody can support.
#   standard  Ordinary WsprDaemon-group installs never touch vpn.hamsci.org
#             and are secure-only — no unsecured fallback, ever.
#
# I flagged that silently downgrading to an unsecured transport is a genuine
# weakening; rob scoped it to DASI deliberately rather than dropping it, and
# every tier below announces itself on the console and in $LOG.
#
# Why a ladder at all: vpn.hamsci.org's secure stack has never answered, so
# EVERY greenfield install since 2026-07-30 finished with RAC dead and nobody
# noticed until someone needed remote support (found on B4, 2026-08-06).
#
# What secure/unsecured actually MEANS (mjh 2026-08-09, correcting the
# v3.25/v3.26 guess): it is the frps TUNNEL port —
#   secure    = TLS frps on 35736 + frpc [transport.tls] with the pinned CA
#   unsecured = legacy plain frps on 35735 + TLS off
# The REGISTRAR (account-creation API) is a separate, tier-independent thing:
# plain http on 35737, the only registrar either gateway serves.  v3.25/26
# implemented "secure" as an https registrar on 35737 — nothing serves that,
# so every install quietly fell through to an unsecured rung.
#
# Tier fields:  label|server|registrar|tls|frps_port
#
# DASI stations get a REGISTRAR-LESS rung (rob 2026-08-09): both gateways
# keep their registration pages WireGuard-only by policy (exposing them
# publicly is a hole rob won't open — gw2's :35737 is firewalled to known
# sites), so a greenfield DASI box cannot self-register with the HamSCI
# gateway.  Instead DASI-N maps DETERMINISTICALLY to RAC 220+N (DASI-001 ->
# RAC #221) and to the standard port bands, and "is it free?" is answered
# by ATTEMPTING the tunnel — frps refuses a taken name/port — never by
# probing.  Port bands measured live on gw2 (RAC #151, 2026-08-09):
RAC_BASE_VMSSH=35800; RAC_BASE_VMWEB=45800
RAC_BASE_HSSH=50800;  RAC_BASE_HUI=55800
# The decoder VM serves THREE web UIs, not one.  ka9q-web (8081) had the only
# channel, so station-web and the magnetometer dashboard were unreachable
# over RAC from anywhere -- rob, 2026-09-20, looking at the HamSCI dashboard:
# "there's additional webpages available ... make sure that page reflects all
# the services being offered."
# Bands are chosen clear of gw2's existing reservations: it already uses
# 46800/47800 for a 2nd/3rd RX888's ka9q-web and 40800 for GRAPE charts, so
# reusing those would mislabel these as ka9q-web instances.  Both sit inside
# 35800-59999, which is what makes them shareable rather than mesh-only.
RAC_BASE_VMSTN=48800; RAC_BASE_VMGMAG=49800
# wspr-recorder's carrier browser (8089 on the decoder); 41800-42799 is unused on both gateways.
RAC_BASE_VMCARRIER=41800
# A decoder that runs more than one radiod serves one ka9q-web page per radiod
# (ka9q-web.service on 8081 for the first, ka9q-web@<radiod> for the rest).
# Each extra page gets a channel of its own on the bands gw2 already keeps for
# a site's 2nd and 3rd ka9q-web (the registrar's vm_web2/vm_web3), and every
# web channel names its radiod as per-proxy metadata (`radiod`), which the RAC
# page shows as the link text -- rob, 2026-11-08, looking at KFS-SE-NW: "now
# that that one PM can support multiple radiods, I'd like to have both of them
# listed, a link to both of them ... next to each other".  No band exists for
# a 4th page.
RAC_BASE_VMWEB2=46800; RAC_BASE_VMWEB3=47800
# The login each ssh proxy advertises to the gateway, as per-proxy metadata
# (`user`).  The RAC dashboard on the gateway builds its ssh command from it,
# so nobody types the account name into the dashboard per station (Rob,
# 2026-11-02).  The decoder VM's operator account is hamsci (firstboot makes
# hamsci and sigmond with root's password); the host's is root.
RAC_VM_LOGIN="${SIGMOND_RAC_VM_LOGIN:-hamsci}"
RAC_HOST_LOGIN="${SIGMOND_RAC_HOST_LOGIN:-root}"
# Each lands inside a TOML string, so only a plain account name is taken.
[[ "$RAC_VM_LOGIN" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || RAC_VM_LOGIN=hamsci
[[ "$RAC_HOST_LOGIN" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]] || RAC_HOST_LOGIN=root

rac_vm_login(){
    # The login a vm-ssh proxy advertises.  On a Proxmox host it is the VM's
    # hamsci.  A bare-metal station (RAC_MODE=station) has no hamsci unless its
    # operator made one: VK5ARG (2026-11-15, converted from WsprDaemon) logs in
    # as wsprdaemon, and the dashboard's "ssh hamsci@gw2" failed.  In order:
    # SIGMOND_RAC_VM_LOGIN; the login this gateway's toml ($1) already carries
    # (a hand fix survives a rerun); the account that ran sudo; hamsci if it
    # exists; the first ordinary login account; hamsci.
    local ok='^[a-z_][a-z0-9_-]{0,31}$' prev pw
    if [ -n "${SIGMOND_RAC_VM_LOGIN:-}" ] || [ "${RAC_MODE:-host}" != station ]; then
        echo "${RAC_VM_LOGIN:-${SIGMOND_RAC_VM_LOGIN:-hamsci}}"; return
    fi
    if [ -n "${1:-}" ] && [ -f "$1" ]; then
        prev=$(awk '/-vm-ssh"$/ {s=1} s && /^user = / {gsub(/"/, "", $3); print $3; exit}' "$1" 2>/dev/null)
        [[ "$prev" =~ $ok ]] && { echo "$prev"; return; }
    fi
    pw=$(if [ -n "${SIGMOND_RAC_PASSWD:-}" ]; then cat "$SIGMOND_RAC_PASSWD" 2>/dev/null; else getent passwd 2>/dev/null; fi)
    if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != root ] && [[ "$SUDO_USER" =~ $ok ]] \
       && grep -q "^${SUDO_USER}:" <<<"$pw"; then
        echo "$SUDO_USER"; return
    fi
    grep -q '^hamsci:' <<<"$pw" && { echo hamsci; return; }
    prev=$(awk -F: '$3 >= 1000 && $3 < 60000 && $7 !~ /(nologin|false)$/ {print $1; exit}' <<<"$pw")
    [[ "$prev" =~ $ok ]] && { echo "$prev"; return; }
    echo hamsci
}
# Profile + DASI number stick across --reconfigure via /etc/sigmond-appliance.
RAC_PROFILE="${SIGMOND_RAC_PROFILE:-$(cat /etc/sigmond-appliance/rac-profile 2>/dev/null || echo dasi)}"
DASI_NUM="${SIGMOND_DASI_NUMBER:-$(cat /etc/sigmond-appliance/dasi-number 2>/dev/null)}"
HAMSCI_TOKEN="${SIGMOND_RAC_HAMSCI_TOKEN:-}"
RAC_REG_PORT="${SIGMOND_RAC_REG_PORT:-35737}"
RAC_PORT_SECURE="${SIGMOND_RAC_PORT_SECURE:-35736}"
RAC_PORT_UNSEC="${SIGMOND_RAC_PORT_UNSECURED:-35735}"
_hs="vpn.hamsci.org"
_wd="gw2.wsprdaemon.org"
# TWO HamSCI gateways, both live, both secure.  A station holds a session to
# each at once; there is no failover and no election between them, so an admin
# who cannot reach a station through one uses the other (rob, 2026-10-24).
_hs1="vpn1.hamsci.org"
_hs2="vpn2.hamsci.org"
# ⛔ Both gateways present the SAME self-signed cert, whose CN and only SAN is
# `vpn.hamsci.org`.  So the vpn2 session must send that name as the TLS
# serverName or hostname verification cannot succeed — and ⛔ the answer is
# never to drop trustedCaFile, which leaves frpc verifying nothing at all.
_hs_sni="$_hs"
# ⛔ ONE CA PER GATEWAY.  gw2 presents CN=GW2.WSPRDAEMON.ORG, the HamSCI pair
# CN=vpn.hamsci.org.  Until 2026-10-24 one file held gw2's cert for every
# station, so a HamSCI station could not complete a TLS login at all and fell
# silently to the legacy OPEN port 35735 — where AI6VN was found that day.
RAC_CA_GW2="${SIGMOND_RAC_CA_GW2:-/etc/sigmond/frps-ca-gw2.crt}"
RAC_CA_HAMSCI="${SIGMOND_RAC_CA_HAMSCI:-/etc/sigmond/frps-ca-hamsci.crt}"
# name|host|port|ca|serverName|adminPort  — the set a station publishes on.
#
# ⛔ EACH SESSION NEEDS ITS OWN ADMIN PORT.  frpc's [webServer] is a real
# listener: two sessions sharing 7500 means the second dies at startup with
# "address already in use", and a station that believes it holds two gateways
# holds one.  The switch reads each session's own port to count its channels.
rac_gateway_set(){
    case "$1" in
        *hamsci.org)
            printf 'vpn1|%s|%s|%s|%s|7500\nvpn2|%s|%s|%s|%s|7501\n' \
                "$_hs1" "$RAC_PORT_SECURE" "$RAC_CA_HAMSCI" "$_hs_sni" \
                "$_hs2" "$RAC_PORT_SECURE" "$RAC_CA_HAMSCI" "$_hs_sni" ;;
        # ⛔ 7503, NOT 7500.  A DASI station publishes vpn1 (7500), vpn2
        # (7501) AND gw2, and the claim-probe binds 7502 while the ladder
        # runs.  gw2 carried 7500 from the single-gateway era, so the moment
        # a DASI station fell back to it the frpc died at startup with
        # "listen tcp 127.0.0.1:7500: bind: address already in use" -- on a
        # 30 s restart loop, while the wizard reported "6 of 6 channels
        # accepted" (AI6VN, 2026-10-29).  The rule is eight lines above.
        *)  printf 'gw2|%s|%s|%s||7503\n' "$1" "${RAC_PORT:-$RAC_PORT_SECURE}" "$RAC_CA_GW2" ;;
    esac
}
build_rac_tiers() {
    case "$RAC_PROFILE" in
        standard)
            RAC_TIERS="wsprdaemon (secure)|$_wd|http://$_wd:$RAC_REG_PORT/register|on|$RAC_PORT_SECURE"
            ;;
        *)
            if [ -n "$DASI_NUM" ]; then
                # vpn.hamsci.org runs frps-secure on 35736 with account-less
                # TOFU auth (verified end-to-end 2026-08-09): no registrar,
                # no Linux accounts — the station's pubkey rides the login as
                # metadata and is trusted-on-first-use, keyed by DASI id.
                # DIRECT = deterministic RAC/ports claimed by ATTEMPT.
                # tls=opp: encrypted against the self-signed cert without
                # pinning; graduates to tls=on when the VPN gets a fleet-CA
                # cert (one tier-table field).  No token needed (pubkey is
                # the gate; the server's auth.token is empty).
                # Rung 2 (unsecured VPN) is the interim path that works TODAY:
                # vpn's legacy frps on 35735 is open (empty token, no plugin),
                # reachable through the firewall now, so a DASI box gets a
                # HamSCI tunnel before 35736 is opened.  Same DIRECT
                # deterministic RAC/ports + pubkey metadata; tls=off means the
                # pubkey rides but isn't verified there — the shared-open port
                # is the admission, a working tunnel the point (proven from
                # the AI6VN box 2026-08-09).  --rac-upgrade climbs to the TOFU
                # rung once 35736 opens.
                # SECURE ONLY, on both HamSCI gateways (rob, 2026-10-24).
                # The two UNSECURED rungs that used to sit here are gone: a new
                # install must not land on the legacy open port.  vpn1 keeps
                # 35735 for the stations already on it; vpn2 never had one.
                # tls=on, not opp — the pinned CA is the gateway's own now
                # ($RAC_CA_HAMSCI), so there is nothing left to be lenient
                # about.  Either HamSCI gateway may answer the claim: they
                # merge their TOFU registries both ways, so one registration
                # is on file at both within ~5 minutes.
                RAC_TIERS="HamSCI secure (TOFU) vpn1|$_hs1|DIRECT|on|$RAC_PORT_SECURE
HamSCI secure (TOFU) vpn2|$_hs2|DIRECT|on|$RAC_PORT_SECURE
wsprdaemon (secure)|$_wd|http://$_wd:$RAC_REG_PORT/register|on|$RAC_PORT_SECURE"
            else
                # NO HamSCI rung here, and that is deliberate.  Until
                # 2026-09-15 this branch led with two rungs pointing at
                # http://vpn.hamsci.org:35737/register.  Nothing has ever
                # served that URL: the HamSCI gateway runs frps (35735),
                # frps-secure (35736), the TOFU login plugin and a dashboard
                # — there is no registrar on it at all (verified on the box,
                # 10.3.2.1, 2026-09-15).  So both rungs always failed and the
                # ladder walked silently on to gw2, which auto-assigns from
                # its 500 block.  That is precisely how two Scranton installs
                # became RAC 506 (W3USR_10) and 507 (W3USR_9) on the
                # WSPRDAEMON gateway when they were meant to be on HamSCI.
                #
                # A station reaches HamSCI by the REGISTRAR-LESS DIRECT rungs
                # above, which need a DASI number to derive RAC 220+N.  With
                # no number there is no way to choose a HamSCI RAC, so gw2 is
                # the only honest option — but say so out loud rather than
                # discovering it four failed rungs later.
                RAC_TIERS="wsprdaemon (secure)|$_wd|http://$_wd:$RAC_REG_PORT/register|on|$RAC_PORT_SECURE"
            fi
            ;;
    esac
    # An explicitly pinned endpoint is an instruction, not a preference: it
    # replaces the ladder outright rather than becoming its first rung.
    if [ -n "${SIGMOND_RAC_SERVER:-}" ] || [ -n "${SIGMOND_RAC_REGISTRAR:-}" ]; then
        _ps="${SIGMOND_RAC_SERVER:-$_wd}"
        RAC_TIERS="pinned|$_ps|${SIGMOND_RAC_REGISTRAR:-http://$_ps:$RAC_REG_PORT/register}|${SIGMOND_RAC_TLS:-on}|${SIGMOND_RAC_FRPS_PORT:-$RAC_PORT_SECURE}"
    fi
}
# A DASI station that skipped the number prompt still BELONGS on HamSCI, and
# its name says so.  The number was asked for before the station designator
# was even collected (ask_rac runs before ask_names), so "Enter to skip" was
# an easy and silent way onto the wrong gateway.  Derive it from the name
# instead and rebuild the ladder; ask_names calls this, so a re-edit on the
# review screen re-derives too.  Anchored, like lib/sigmond/station_identity.py,
# so an ordinary callsign site (W3USR_9) never matches.
derive_dasi_num() {
    [ "$RAC_PROFILE" = "dasi" ] || return 0      # operator said not-DASI; respect it
    [ -z "$DASI_NUM" ] || return 0               # explicit number always wins
    local _n
    for _cand in "${DES:-}" "${REPORTER:-}"; do
        [ -n "$_cand" ] || continue
        # Three accepted shapes, each needing a separator or the full
        # three-digit form.  "DASI2" alone is the PROGRAM name, not unit 2,
        # and must never derive — it would claim RAC 222 and collide with the
        # real DASI-002 in the roster.  Erring toward no-derivation is safe:
        # the operator is still asked for the number.
        _n=$(printf '%s' "$_cand" | tr 'a-z' 'A-Z' | sed -nE \
             -e 's/^DASI2[-_ ]([0-9]{1,3})$/\1/p' \
             -e 's/^DASI[-_ ]([0-9]{1,3})$/\1/p' \
             -e 's/^DASI([0-9]{3})$/\1/p')
        # 10# or bash reads a leading zero as octal and 008 is fatal, not 8.
        [ -n "$_n" ] && _n=$((10#$_n))
        if [ -n "$_n" ] && [ "$_n" -ge 1 ] 2>/dev/null && [ "$_n" -le 99 ]; then
            DASI_NUM="$_n"
            say "station name '$_cand' identifies DASI-$(printf '%03d' "$_n") — using the HamSCI gateway (RAC $((220 + _n)))"
            build_rac_tiers
            return 0
        fi
    done
    return 0
}

# A pinned gateway persists.  A registration that runs alone (the switch
# script, the retry timer) carries no environment from the wizard run that
# pinned it, so it reads the pin from this file.  The image rig writes one,
# so that a nested install never registers with a real gateway.
RAC_PIN_FILE=/etc/sigmond-appliance/rac-endpoint.env
rac_load_pin(){
    local k v
    [ -r "$RAC_PIN_FILE" ] || return 0
    while IFS='=' read -r k v; do
        case "$k" in
            SIGMOND_RAC_SERVER|SIGMOND_RAC_REGISTRAR|SIGMOND_RAC_TLS|SIGMOND_RAC_FRPS_PORT)
                # the environment of this run wins over the file
                [ -n "${!k:-}" ] || printf -v "$k" '%s' "$v" ;;
        esac
    done < "$RAC_PIN_FILE"
}
rac_save_pin(){
    local k
    [ -n "${SIGMOND_RAC_SERVER:-}" ] || [ -n "${SIGMOND_RAC_REGISTRAR:-}" ] || return 0
    for k in SIGMOND_RAC_SERVER SIGMOND_RAC_REGISTRAR SIGMOND_RAC_TLS SIGMOND_RAC_FRPS_PORT; do
        if [ -n "${!k:-}" ]; then printf '%s=%s\n' "$k" "${!k}"; fi
    done > "$RAC_PIN_FILE.new" && mv -f "$RAC_PIN_FILE.new" "$RAC_PIN_FILE"
}
rac_load_pin
build_rac_tiers
RAC_SERVER="$(echo "$RAC_TIERS" | head -1 | cut -d'|' -f2)"
RAC_TLS="on"
RAC_TIER_LABEL=""
MARK_DIR=/etc/sigmond-appliance
CONF_MARK="$MARK_DIR/.configured"
LOG=/var/log/sigmond-wizard.log

# ── console colour, same contract as sigmond-issue's panel ────────────────
# The post-reboot panel has had colour since v3.82; the wizard an operator
# stares at for twenty minutes before that panel ever appears was entirely
# monochrome, so the one line that matters -- the password to change -- read
# exactly like the twenty lines that do not (Chris Callie, v3.82 report,
# 2026-10-28).  Same keys and same codes as firstboot's _hl, so the two
# screens agree: addresses cyan, logins green, the default password yellow.
#
# SIGMOND_PANEL_COLOUR=0 turns it off, as it does for the panel.
#
# ⛔ DECIDE THIS ONCE, HERE -- NOT WITH `[ -t 1 ]` INSIDE _hl.  The summary is
# assembled in a command substitution, so inside it stdout is a pipe and a
# per-call tty test is false every time: the colour would be computed away
# before it ever reached the screen, and the whole helper would look like it
# worked while doing nothing.  Test the wizard's OWN console once, at start,
# and let the writers strip colour for the copies that go to disk.
if [ "${SIGMOND_PANEL_COLOUR:-1}" != 0 ] && [ -t 1 ]; then _COLOUR_OK=1; else _COLOUR_OK=0; fi
_hl(){
    local _k="$1"; shift
    local _c=''
    case "$_k" in
        addr)  _c='1;36' ;;
        login) _c='1;32' ;;
        pw)    _c='1;33' ;;
    esac
    if [ -z "$_c" ] || [ "$_COLOUR_OK" = 0 ]; then
        printf '%s' "$*"
    else
        printf '\033[%sm%s\033[0m' "$_c" "$*"
    fi
}
# Strip colour for the copies that get written to disk.
_plain(){ sed 's/\x1b\[[0-9;]*m//g'; }

# ⛔ `https://2001:db8::1:8006` IS NOT A URL.  An IPv6 literal needs square
# brackets in a URL; without them a browser reads the last colon group as the
# port and refuses the address.  The host summary below printed the bare
# address, so on an IPv6-only site -- Jenny Jump, v3.82 -- the one line
# telling the operator how to reach Proxmox was unusable.  firstboot-v3.sh
# carries the same helper for the same reason; keep them identical.
ipurl(){ case "${1:-}" in *:*) printf '[%s]\n' "$1";; *) printf '%s\n' "${1:-}";; esac; }

say(){ echo "[wizard] $*" | tee -a "$LOG"; }

mkdir -p "$MARK_DIR"

# ── registration, as a step that runs alone ────────────────────────────────
# tasks/plan-remote-access.md section 3.  Before v3.71 these lines sat inside
# the interactive flow and read its shell variables, so only a person
# answering the wizard could register a station.  They now read what a wizard
# run recorded under $MARK_DIR, and `sigmond-setup --rac-register` runs them
# with no question and no decoder VM.
#
# Nothing here starts or stops the tunnel.
RAC_FRPC=/usr/local/sbin/frpc
RAC_CA=/etc/sigmond/frps-ca.crt
RAC_TOML=/etc/sigmond/frpc-host.toml
RAC_HOSTKEY=/root/.ssh/id_ed25519
RAC_LOCK=/run/sigmond-rac-register.lock
RAC_RELAY_UNIT=/etc/systemd/system/sigmond-vm-ssh-relay.socket
RAC_FAIL=""

# RAC_MODE: "host" is the Proxmox host (the default, and the only behaviour
# before bare-metal support).  "station" is a bare-metal machine.
# Only a script that sources this file as a library (SIGMOND_WIZARD_AS_LIB=1)
# may choose station; anywhere else a stray RAC_MODE in the environment must
# not flip root-run host code.
if [ "${SIGMOND_WIZARD_AS_LIB:-}" = 1 ]; then
    RAC_MODE="${RAC_MODE:-host}"
else
    RAC_MODE=host
fi

rac_station_site_default(){
    # <CALL>-<HOST>, upper case, for a bare-metal station.  CALL comes from
    # [station] callsign in the site profile.  A hostname that already starts
    # with <CALL>- stands alone.  No callsign: print nothing.  An empty or
    # `localhost` hostname, or one equal to the callsign, prints nothing too:
    # the operator then passes --site.
    local prof="${SIGMOND_SITE_PROFILE:-/etc/sigmond/site-profile.toml}"
    local host="${SIGMOND_RAC_HOSTNAME-$(hostname -s 2>/dev/null)}"
    local call
    call=$(awk '
        /^[[:space:]]*\[/ { sec = ($0 ~ /^[[:space:]]*\[station\][[:space:]]*(#.*)?$/) }
        sec && /^[[:space:]]*callsign[[:space:]]*=/ {
            v = $0; sub(/^[^=]*=[[:space:]]*/, "", v)
            if (match(v, /^"[^"]*"/)) { print substr(v, 2, RLENGTH - 2); exit }
        }' "$prof" 2>/dev/null)
    call=$(printf '%s' "$call" | tr '[:lower:]' '[:upper:]')
    [ -n "$call" ] || return 0
    host=$(printf '%s' "$host" | tr '[:lower:]' '[:upper:]')
    case "$host" in
        ""|LOCALHOST|LOCALHOST.LOCALDOMAIN|"$call") return 0 ;;
        "$call"-*) printf '%s' "$host" ;;
        *)         printf '%s-%s' "$call" "$host" ;;
    esac
}

rac_site_name(){
    # The name the gateway files this station under.  The name the last
    # registration recorded wins, so it stays put.  Host mode then reads
    # $REPORTER and the reporter id the last wizard run left in the configured
    # mark.  Station mode reads SIGMOND_RAC_SITE, then <CALL>-<HOST>.
    local r
    r=$(cat "$MARK_DIR/rac-site" 2>/dev/null)
    if [ -z "$r" ]; then
        if [ "${RAC_MODE:-host}" = station ]; then
            r="${SIGMOND_RAC_SITE:-}"
            [ -n "$r" ] || r=$(rac_station_site_default)
        else
            r="${REPORTER:-}"
            [ -n "$r" ] || r=$(awk 'NR==1{print $1}' "$CONF_MARK" 2>/dev/null)
        fi
    fi
    printf '%s' "$r" | tr '[:lower:]' '[:upper:]' | tr '/' '_' | tr -cd 'A-Z0-9_-'
}

rac_payload_ready(){
    # frpc, the pinned CA and the host unit come from the sigmond-rac payload.
    # Lookup order: $SIGMOND_RAC_PAYLOAD, the appliance image's copy, then a
    # sigmond checkout.  SIGMOND_RAC_PAYLOAD_DIRS (colon-separated) replaces
    # the whole list; the tests use it.
    # !! A station needs the per-gateway CAs as well: a machine that took frpc
    # and the legacy CA from the old `smd admin rac` install holds neither, and
    # its frpc then fails every login on a missing trustedCaFile.
    local _need=0
    [ -x "$RAC_FRPC" ] || _need=1
    if [ "${RAC_MODE:-host}" = station ]; then
        [ -f "$RAC_CA_GW2" ] && [ -f "$RAC_CA_HAMSCI" ] || _need=1
    fi
    if [ "$_need" = 1 ]; then
        local _pd _pdirs
        _pdirs="${SIGMOND_RAC_PAYLOAD_DIRS:-${SIGMOND_RAC_PAYLOAD:+$SIGMOND_RAC_PAYLOAD:}/root/sigmond-appliance/sigmond-rac:/opt/git/sigmond/sigmond-rac}"
        local IFS=:
        for _pd in $_pdirs; do
            [ -n "$_pd" ] && [ -x "$_pd/install-host.sh" ] || continue
            (cd "$_pd" && ./install-host.sh) >>"$LOG" 2>&1
            break
        done
    fi
    [ -x "$RAC_FRPC" ] && [ -f "$RAC_CA" ] || return 1
    [ "${RAC_MODE:-host}" != station ] || { [ -f "$RAC_CA_GW2" ] && [ -f "$RAC_CA_HAMSCI" ]; }
}

# Does THIS host already hold a live tunnel to the named gateway?
#
# ⛔ This is what tells "we are already registered" apart from "somebody else
# took our names".  frps answers BOTH with `proxy [...] already exists`, and
# on a --reconfigure the taker is almost always this station's own frpc from
# the previous run, still connected and still holding every proxy name.
# Reading that as a failure demoted AI6VN from HamSCI TOFU to the wsprdaemon
# gateway on 2026-10-29 -- a SECURITY DOWNGRADE caused by its own healthy
# registration.
rac_own_session_active(){
    [ -n "${1:-}" ] || return 1
    systemctl is-active --quiet "sigmond-rac-host@$1.service" 2>/dev/null
}

rac_ladder(){
    # Walk $RAC_TIERS, best first, and stop at the first tier that registers
    # this station.  Sets REG (empty when none did), RAC_TRIED, and for the
    # tier that answered RAC_SERVER, RAC_REGISTRAR, RAC_TLS, RAC_PORT and
    # RAC_TIER_LABEL.  Reads SITE, DASI_NUM, HAMSCI_TOKEN and $RAC_HOSTKEY.pub.
    local _lbl _cand _cand_reg _tls _fport
    local _racn _pvs _pvw _phs _phu _pst _pgm _pcr _duser _tf _dtls _spec _n _lp _rp
    local _gwca_probe _gwsni_probe _gwshort
    local _tpid _drun _derr _api _i
    REG=""
    RAC_TRIED=""
    while IFS='|' read -r _lbl _cand _cand_reg _tls _fport; do
        [ -n "$_cand" ] || continue
        RAC_TRIED="${RAC_TRIED:+$RAC_TRIED, }$_lbl"
        say "trying $_lbl — $_cand:$_fport (registrar $_cand_reg)"
        case "$_tls" in
            off) say "  NOTE: this tier is UNSECURED (no TLS, legacy frps)." ;;
            opp) say "  NOTE: encrypted (TLS) but the server is unauthenticated" ;;
        esac
        # The tier IS its tunnel port: if no frps listens there, the tier is
        # down no matter what the (shared) registrar would say — probe it
        # first so a dead secure stack can't register and then fail late.
        if ! timeout 5 bash -c "exec 3<>/dev/tcp/$_cand/$_fport" 2>/dev/null; then
            say "  $_lbl did not answer (no frps on $_cand:$_fport)"
            continue
        fi
        if [ "$_cand_reg" = "DIRECT" ]; then
            # Registrar-less DASI rung: deterministic RAC + ports, verified
            # by ATTEMPT — a throwaway frpc claims all 4 proxies and the
            # frps itself refuses a taken name/port.  The live tunnel (if
            # any) is untouched: separate config, separate admin port.
            _racn=$((220 + DASI_NUM))
            _pvs=$((RAC_BASE_VMSSH+_racn)); _pvw=$((RAC_BASE_VMWEB+_racn))
            _phs=$((RAC_BASE_HSSH+_racn)); _phu=$((RAC_BASE_HUI+_racn))
            if [ "${RAC_MODE:-host}" = station ]; then _phs=0; _phu=0; fi
            _pst=$((RAC_BASE_VMSTN+_racn)); _pgm=$((RAC_BASE_VMGMAG+_racn)); _pcr=$((RAC_BASE_VMCARRIER+_racn))
            _duser="DASI-$(printf '%03d' "$DASI_NUM")"
            IFS='|' read -r _ _ _ _gwca_probe _gwsni_probe _ <<<"$(rac_gateway_set "$_cand" | head -1)"
            say "  deterministic mapping: $_duser -> RAC #$_racn (attempting, not probing)"
            _tf=$(mktemp /tmp/frpc-dasi-XXXXXX.toml)
            _dtls=true; [ "$_tls" = "off" ] && _dtls=false
            {
                printf 'serverAddr = "%s"\nserverPort = %s\nuser = "%s"\nloginFailExit = true\n' "$_cand" "$_fport" "$_duser"
                # the pubkey rides EVERY login as metadata — today the server
                # ignores it; a future Login plugin on the VPN turns it into
                # per-unit admission (TOFU) with no Linux accounts (rob).
                printf '[metadatas]\npubkey = "%s"\nsite = "%s"\ndasi = "%s"\n' "$(cat "$RAC_HOSTKEY.pub")" "$SITE" "$_duser"
                # TOFU: the pubkey (above) is the credential; the server's
                # auth.token is empty, so the client sends an empty token too.
                printf '[auth]\nmethod = "token"\ntoken = ""\n'
                printf '[transport.tls]\nenable = %s\n' "$_dtls"
                # ⛔ The claim attempt must verify exactly as the live session
                # will.  A probe that trusts anything proves the gateway is
                # reachable, not that this station can actually log in to it —
                # and the whole point of the attempt is that it IS the test.
                if [ "$_tls" = "on" ] && [ -s "$_gwca_probe" ]; then
                    printf 'trustedCaFile = "%s"\n' "$_gwca_probe"
                    [ -n "$_gwsni_probe" ] && printf 'serverName = "%s"\n' "$_gwsni_probe"
                fi
                printf '[webServer]\naddr = "127.0.0.1"\nport = 7502\n'
                local _specs
                if [ "${RAC_MODE:-host}" = station ]; then
                    _specs="vm-ssh:22:$_pvs vm-web:8081:$_pvw vm-station:8000:$_pst vm-gmag:8082:$_pgm vm-carrier:8089:$_pcr"
                else
                    _specs="vm-ssh:12222:$_pvs vm-web:12223:$_pvw host-ssh:22:$_phs host-ui:8006:$_phu vm-station:12224:$_pst vm-gmag:12225:$_pgm vm-carrier:12226:$_pcr"
                fi
                for _spec in $_specs; do
                    IFS=: read -r _n _lp _rp <<<"$_spec"
                    printf '[[proxies]]\nname = "%s-%s"\ntype = "tcp"\nlocalIP = "127.0.0.1"\nlocalPort = %s\nremotePort = %s\n' "$SITE" "$_n" "$_lp" "$_rp"
                    case "$_n" in
                        vm-ssh)   printf '[proxies.metadatas]\nuser = "%s"\n' "$(rac_vm_login)" ;;
                        host-ssh) printf '[proxies.metadatas]\nuser = "%s"\n' "${RAC_HOST_LOGIN:-root}" ;;
                    esac
                done
            } > "$_tf"
            "$RAC_FRPC" -c "$_tf" >>"$LOG" 2>&1 &
            _tpid=$!
            _drun=0; _derr=""
            for _i in 1 2 3 4 5 6 7 8; do
                sleep 3
                kill -0 "$_tpid" 2>/dev/null || break
                _api=$(curl -s http://127.0.0.1:7502/api/status 2>/dev/null)
                _drun=$(echo "$_api" | grep -o '"status":"running"' | wc -l)
                _derr=$(echo "$_api" | grep -o '"err":"[^"]\{1,\}"' | head -3)
                [ "$_drun" -ge 4 ] && break
            done
            kill "$_tpid" 2>/dev/null; wait "$_tpid" 2>/dev/null; rm -f "$_tf"
            if [ "$_drun" -ge 4 ]; then
                say "  RAC #$_racn is free on $_cand — claiming it"
                REG="RACN=$_racn RUSER=$_duser RTOKEN=$HAMSCI_TOKEN P_VMSSH=$_pvs P_VMWEB=$_pvw P_HSSH=$_phs P_HUI=$_phu SRV=$_cand SPORT=$_fport"
            elif echo "$_derr" | grep -qi "port already"; then
                say "  ** RAC #$_racn ports are TAKEN on $_cand — is another unit already"
                say "  ** using DASI number $DASI_NUM?  Choose a different number via"
                say "  ** sigmond-setup --reconfigure, or let the ladder continue below."
            elif echo "$_derr" | grep -qi "already exists"; then
                # The NAMES are taken.  If our own session for this gateway is
                # up, it is the one holding them: we are registered, on this
                # tier, with these very ports -- which is the outcome the
                # ladder is trying to reach.  Take it, and do not demote.
                _gwshort="${_cand%%.*}"
                if rac_own_session_active "$_gwshort"; then
                    say "  already registered on $_cand as RAC #$_racn — this host's own"
                    say "  tunnel holds the names; keeping that registration"
                    REG="RACN=$_racn RUSER=$_duser RTOKEN=$HAMSCI_TOKEN P_VMSSH=$_pvs P_VMWEB=$_pvw P_HSSH=$_phs P_HUI=$_phu SRV=$_cand SPORT=$_fport"
                else
                    say "  ** the RAC #$_racn names are held on $_cand by a host that is"
                    say "  ** NOT this one — is another station using DASI number $DASI_NUM?"
                    say "  ** Choose a different number via sigmond-setup --reconfigure."
                fi
            else
                say "  HamSCI direct attempt failed (${_derr:-login refused — check the token}); see $LOG"
            fi
        else
            REG=$(python3 - "$SITE" "$(cat "$RAC_HOSTKEY.pub")" "$_cand_reg" "$RAC_CA" "${RAC_MODE:-host}" <<'PYEOF' 2>>"$LOG"
import json, re, ssl, sys, urllib.error, urllib.request
site, pub, registrar, cafile = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
station = len(sys.argv) > 5 and sys.argv[5] == "station"
# The reply carries this station's token.  Over https, accept it only from a
# registrar that proves itself against the CA the image pins.  Both gateways
# serve their registrar over plain http today (see the ladder comment above),
# so an http address still goes out in the clear.
ctx = ssl.create_default_context(cafile=cafile) if registrar.startswith("https://") else None
req = urllib.request.Request(
    registrar,
    data=json.dumps({"site": site, "pubkey": pub}).encode(),
    headers={"Content-Type": "application/json"})
try:
    r = json.load(urllib.request.urlopen(req, timeout=30, context=ctx))
except urllib.error.HTTPError as e:
    try: msg = json.load(e)["error"]
    except Exception: msg = str(e)
    sys.exit("gateway refused registration: %s" % msg)
except Exception as e:
    sys.exit("cannot reach the gateway registrar: %s" % e)
ok = (re.fullmatch(r"[0-9a-f]{16}", str(r.get("user", "")))
      and re.fullmatch(r"[0-9a-zA-Z]{8,64}", str(r.get("token", "")))
      and re.fullmatch(r"[a-z0-9.-]+", str(r.get("server_addr", "")))
      and isinstance(r.get("rac"), int)
      and all(isinstance(r.get("ports", {}).get(k), int)
              for k in (("vm_ssh", "vm_web") if station
                        else ("vm_ssh", "vm_web", "host_ssh", "host_ui"))))
if station:
    # A bare-metal machine has no host channels: take them when the registrar
    # sends them, else 0.  A present but non-integer value is malformed.
    for k in ("host_ssh", "host_ui"):
        v = r.get("ports", {}).get(k, 0)
        ok = ok and isinstance(v, int)
        r.setdefault("ports", {})[k] = v if isinstance(v, int) else 0
if not ok:
    sys.exit("gateway returned a malformed registration")
print("RACN=%d RUSER=%s RTOKEN=%s P_VMSSH=%d P_VMWEB=%d P_HSSH=%d P_HUI=%d SRV=%s SPORT=%d" % (
    r["rac"], r["user"], r["token"], r["ports"]["vm_ssh"], r["ports"]["vm_web"],
    r["ports"]["host_ssh"], r["ports"]["host_ui"],
    r["server_addr"], int(r["server_port"])))
PYEOF
)
        fi
        if [ -n "$REG" ]; then
            RAC_SERVER="$_cand"
            RAC_REGISTRAR="$_cand_reg"
            RAC_TLS="$_tls"
            RAC_PORT="$_fport"
            RAC_TIER_LABEL="$_lbl"
            break
        fi
        say "  $_lbl frps answered on :$_fport but its registrar did not"
    done <<TIEREOF
$RAC_TIERS
TIEREOF
}

rac_station_runs(){
    # Station mode: 0 when this machine runs the unit $1 (or cannot say),
    # 1 when systemd reports it disabled or absent.  A radiod-only machine
    # (AC0G-B1, 2026-11-11: no ka9q-web, station-web or gmag-webui) must not
    # publish tunnels to pages it does not serve; the dashboard showed three
    # dead links for it.  No systemctl, or no answer, keeps the channel.
    command -v systemctl >/dev/null 2>&1 || return 0
    case "$(systemctl is-enabled "$1" 2>/dev/null)" in
        disabled|masked|not-found) return 1 ;;
        *) return 0 ;;
    esac
}

rac_page_runs(){
    # Station mode: 0 when this machine serves a ka9q-web page (or cannot
    # say), 1 when it serves none.  ka9q-web 2.91 has no resident
    # ka9q-web.service: each radiod has a ka9q-web-<id>.socket.  A host still
    # on the legacy unit is accepted too (mixed-version rollout).
    command -v systemctl >/dev/null 2>&1 || return 0
    local _u
    for _u in $(systemctl list-unit-files --no-legend 'ka9q-web-*.socket' 2>/dev/null | awk '{print $1}'); do
        case "$(systemctl is-enabled "$_u" 2>/dev/null)" in
            enabled*) return 0 ;;
        esac
    done
    rac_station_runs ka9q-web.service
}

rac_ka9q_webs(){
    # One line per ka9q-web page the decoder serves, "<radiod> <port>": one
    # per env file `smd install ka9q-web` writes (ka9q-web 2.91 writes one for
    # every radiod), the 8081 page first, then name order.  A legacy host with
    # no env files falls back to ka9q-web.service's command line, or to the
    # "- 8081" placeholder.  `smd admin viewers --rac-lines`
    # answers first when this sigmond has it: it names each page after the
    # reporter its radiod serves (AC0G-B1A, KFS-OMNI), not the multicast
    # name.  sigmond-rac runs under sudo, where smd refuses to run unless
    # SIGMOND_ALLOW_SUDO=1; this read-only listing sets it.  On a Proxmox host the question
    # crosses to the VM through the guest agent (nothing but ASCII, see
    # gexec); on bare metal it is asked of this machine.  Empty when the VM
    # cannot be asked: the tunnel then carries the six channels it always has.
    # SIGMOND_RAC_KA9Q_WEBS is a test knob: its lines stand in for the answer.
    if [ -n "${SIGMOND_RAC_KA9Q_WEBS:-}" ]; then
        printf '%s\n' "$SIGMOND_RAC_KA9Q_WEBS"
        return 0
    fi
    local _q
    _q='l=$(SIGMOND_ALLOW_SUDO=1 ${SIGMOND_RAC_SMD:-smd} admin viewers --rac-lines 2>/dev/null)
if [ -n "$l" ]; then printf "%s\n" "$l"; else
d=${SIGMOND_KA9Q_WEB_ENV_DIR:-/etc/sigmond/ka9q-web}
o=""
for f in "$d"/*.env; do [ -f "$f" ] || continue; p=$(sed -n "s/^KA9Q_WEB_PORT=//p" "$f" | head -1); [ -n "$p" ] && o="$o$(basename "$f" .env | sed "s/-status\.local\$//") $p
"; done
if [ -n "$o" ]; then printf "%s" "$o" | grep " 8081\$"; printf "%s" "$o" | grep -v " 8081\$"
elif systemctl list-unit-files --no-legend ka9q-web.service 2>/dev/null | grep -q .; then
systemctl show -p ExecStart --value ka9q-web.service 2>/dev/null | sed -n "s/.* -m \([^ ]*\)-status\.local.* -p \([0-9][0-9]*\).*/\1 \2/p" | head -1 | grep . || echo "- 8081"
fi
fi
true'
    if [ "${RAC_MODE:-host}" = station ]; then
        ( eval "$_q" ) 2>/dev/null      # a subshell: the caller's variables stay as they are
    else
        [ -n "${VMID:-}" ] && command -v qm >/dev/null 2>&1 || return 0
        guest_out 20 "$_q"
    fi
    return 0
}

rac_webs_in_config(){
    # The ka9q-web pages a written configuration ($1) carries, as the lines
    # rac_ka9q_webs prints: vm-web first (its radiod, else "-"; port 8081, the
    # page its relay reaches), then vm-web2 and vm-web3 with their own ports.
    # Nothing when there is no configuration.
    [ -s "$1" ] || return 0
    awk '
        function flush() {
            if (kind == 1) print name " 8081"
            else if (kind == 2 && port != "") print name " " port
            kind = 0
        }
        /^\[\[proxies\]\]/ { flush(); name = "-"; port = ""; next }
        /^name = "/ {
            n = $0; sub(/^name = "/, "", n); sub(/"$/, "", n)
            if (n ~ /-vm-web$/) kind = 1; else if (n ~ /-vm-web[23]$/) kind = 2
            next
        }
        /^localPort = / { port = $3; next }
        /^radiod = "/ { r = $0; sub(/^radiod = "/, "", r); sub(/"$/, "", r); name = r; next }
        END { flush() }
    ' "$1"
}

rac_web_channels(){
    # The tunnel's share of the decoder's ka9q-web pages, for site $SITE and
    # RAC number $RACN.  It sets RAC_WEB_META (the primary page's radiod, as
    # metadata on vm-web), RAC_WEB_EXTRA (a [[proxies]] block per extra page,
    # each naming its radiod) and RAC_WEB_N (how many extra channels).
    # A 2nd page has no relay; it dials the VM on the host-only /30 directly
    # -- the address the relay itself tries first since v3.44
    # (vm-port-relay.py).  Bare metal dials its own service.  A page on a port
    # already carried is that page again, not another one, and takes no band.
    # When the VM cannot be asked, the pages come from the configuration that
    # stands ($RAC_TOML): a slow guest agent must not drop a channel the
    # station already has.  Returns 1 then, after saying so.
    local _webs _wline _wname _wport _wi=1 _wprimary="" _wseen=" " _wip _wbase _wentry _wrc=0
    RAC_WEB_META=""; RAC_WEB_EXTRA=""; RAC_WEB_N=0
    _webs=$(rac_ka9q_webs)
    if [ -z "$_webs" ]; then
        _wrc=1
        _webs=$(rac_webs_in_config "$RAC_TOML")
        if [ -n "$_webs" ]; then
            say "  WARN: could not ask the VM for its ka9q-web pages; the radiod list is not"
            say "  WARN: refreshed, and the tunnel keeps the pages $RAC_TOML carries"
        else
            say "  WARN: could not ask the VM for its ka9q-web pages; only the first page is"
            say "  WARN: tunnelled.  Once the VM answers: sigmond-setup --rac-register"
        fi
    fi
    _wip=127.0.0.1
    [ "${RAC_MODE:-host}" = station ] || _wip=$(mgmt_vm_ip)
    while IFS= read -r _wline; do
        _wname=${_wline%% *}; _wport=${_wline#* }
        [ -n "$_wname" ] && [ "$_wport" != "$_wline" ] || continue
        case "$_wport" in *[!0-9]*|'') continue ;; esac
        # the name lands inside a TOML string: anything but a plain radiod id is no name
        case "$_wname" in *[!A-Za-z0-9_.-]*) _wname="-" ;; esac
        if [ -z "$_wprimary" ]; then
            _wprimary=$_wport; _wseen=" $_wport "
            [ "$_wname" != "-" ] && RAC_WEB_META="
[proxies.metadatas]
radiod = \"$_wname\""
            continue
        fi
        case "$_wseen" in *" $_wport "*) continue ;; esac
        _wseen="$_wseen$_wport "
        _wi=$((_wi+1))
        case "$_wi" in
            2) _wbase=$RAC_BASE_VMWEB2 ;;
            3) _wbase=$RAC_BASE_VMWEB3 ;;
            *) say "  no gateway band for a 4th ka9q-web page ($_wname on port $_wport); it is not tunnelled"
               continue ;;
        esac
        _wentry=$(printf '[[proxies]]\nname = "%s-vm-web%s"\ntype = "tcp"\nlocalIP = "%s"\nlocalPort = %s\nremotePort = %s' \
                  "$SITE" "$_wi" "$_wip" "$_wport" "$((_wbase+RACN))")
        [ "$_wname" != "-" ] && _wentry="$_wentry
[proxies.metadatas]
radiod = \"$_wname\""
        RAC_WEB_EXTRA="$RAC_WEB_EXTRA

$_wentry"
        RAC_WEB_N=$((RAC_WEB_N+1))
    done <<WEBSEOF
$_webs
WEBSEOF
    return $_wrc
}

rac_refresh_webs(){
    # A registered host's ka9q-web channels, brought up to date: ask the VM
    # for its pages again, and rewrite in each gateway's configuration the
    # radiod name on vm-web and the vm-web2/vm-web3 blocks -- nothing else.
    # The RAC number, the ports, the token and the keys stay as registered,
    # and no gateway is asked anything.  `sigmond-setup --rac-register` runs
    # this once a radiod has been added or removed.  A configuration that
    # changes is written beside the live one and renamed, and its tunnel, if
    # running, takes it up; one that does not change is left alone.
    local _f _gw _unit _files="" _base=6
    [ "${RAC_MODE:-host}" = station ] && _base=4
    RACN=$(head -1 "$MARK_DIR/rac-number" 2>/dev/null)
    case "$RACN" in
        ''|*[!0-9]*) RAC_FAIL="this host records no RAC number; run: sigmond-setup --reconfigure"
                     return 1 ;;
    esac
    SITE=$(sed -n 's/^name = "\(.*\)-vm-web"$/\1/p' "$RAC_TOML" | head -1)
    [ -n "$SITE" ] || { RAC_FAIL="$RAC_TOML carries no vm-web channel"; return 1; }
    if ! rac_web_channels; then
        say "  the ka9q-web channels stay as they are"
        return 0
    fi
    for _f in "$(dirname "$RAC_TOML")"/frpc-host-*.toml; do
        [ -f "$_f" ] && [ ! -L "$_f" ] && _files="$_files $_f"
    done
    # a host from before one config per gateway holds a single real file
    [ -n "$_files" ] || { [ -L "$RAC_TOML" ] || _files=" $RAC_TOML"; }
    for _f in $_files; do
        ( umask 077
          RAC_WEB_META="$RAC_WEB_META" RAC_WEB_EXTRA="$RAC_WEB_EXTRA" awk '
            function out(l) { while (nb > 0) { print ""; nb-- } print l }
            /^$/ { if (!skip) nb++; next }
            /^\[\[proxies\]\]$/ { pend = 1; next }
            pend && /^name = "/ {
                pend = 0
                # the old 2nd/3rd page blocks go, and the blank lines before
                # them stand for the separator that follows
                if ($0 ~ /-vm-web[23]"$/) { skip = 1; next }
                skip = 0; out("[[proxies]]"); inweb = ($0 ~ /-vm-web"$/)
                out($0); next
            }
            pend { pend = 0; skip = 0; inweb = 0; out("[[proxies]]") }
            skip { next }
            inweb && (/^\[proxies\.metadatas\]$/ || /^radiod = /) { next }
            inweb && /^remotePort = / { out($0 ENVIRON["RAC_WEB_META"] ENVIRON["RAC_WEB_EXTRA"]); next }
            { out($0) }
            END { if (pend) out("[[proxies]]"); if (!skip) while (nb > 0) { print ""; nb-- } }
          ' "$_f" > "$_f.new" ) || { rm -f "$_f.new"; RAC_FAIL="could not rewrite $_f"; return 1; }
        if cmp -s "$_f" "$_f.new"; then
            rm -f "$_f.new"
            continue
        fi
        say "rewriting the ka9q-web channels of $_f ($((_base+RAC_WEB_N)) channels)"
        mv -f "$_f.new" "$_f" || { rm -f "$_f.new"; RAC_FAIL="could not write $_f"; return 1; }
        case "$_f" in
            */frpc-host-*.toml) _gw=${_f##*/frpc-host-}; _unit="sigmond-rac-host@${_gw%.toml}.service" ;;
            *) _unit=sigmond-rac-host.service ;;
        esac
        systemctl try-restart "$_unit" >>"$LOG" 2>&1
    done
    return 0
}

rac_write_config(){
    # Turn one registration ($REG, from rac_ladder) into this host's tunnel
    # configuration and its marks.  It leaves RACN, SRV and the four gateway
    # ports set for the caller's summary line.
    local RAC_TLS_BLOCK _written="" _stale _sname _stn_ok
    RACN=""; P_VMSTN=""; P_VMGMAG=""; P_VMCARRIER=""
    eval "$REG"
    [ -n "$RACN" ] || { RAC_FAIL="the registration carried no RAC number"; return 1; }
    # The two newest channels are DERIVED, never supplied.  The deterministic
    # path computes them; the registrar path cannot, because the gateway's
    # JSON only carries the four original ports.  Every band is base+rac by
    # construction, so deriving is the same rule, applied here.
    P_VMSTN=$((RAC_BASE_VMSTN+RACN))
    P_VMGMAG=$((RAC_BASE_VMGMAG+RACN))
    P_VMCARRIER=$((RAC_BASE_VMCARRIER+RACN))
    # The decoder's ka9q-web pages, asked ONCE (the guest agent is slow), then
    # written into every gateway's config (rac_web_channels).
    rac_web_channels
    # transport follows the tier that actually answered: a secure tier pins
    # the fleet CA, opportunistic (opp) encrypts without pinning (server cert
    # is self-signed — vpn.hamsci.org today), and an unsecured one has no TLS.
    # Each gateway's transport is built inside the loop below, from ITS OWN
    # pinned CA and serverName.  An unsecured tier keeps no TLS at all; it
    # survives only for a legacy station already on one.
    rac_tls_block(){
        # $1 = ca path, $2 = serverName (may be empty)
        case "$RAC_TLS" in
            off) printf '[transport.tls]\nenable = false\n' ;;
            opp) printf '[transport.tls]\nenable = true\n' ;;
            *)   printf '[transport.tls]\nenable = true\ntrustedCaFile = "%s"\n' "$1"
                 [ -n "$2" ] && printf 'serverName = "%s"\n' "$2" ;;
        esac
    }
    # ONE CONFIG PER GATEWAY.  The station publishes the same six channels on
    # every gateway in its set and holds a session to each at once.
    local _gw _gwname _gwhost _gwport _gwca _gwsni _gwadmin _toml _first=""
    RAC_UNITS=""
    while IFS='|' read -r _gwname _gwhost _gwport _gwca _gwsni _gwadmin; do
        [ -n "$_gwname" ] || continue
        _toml="$(dirname "$RAC_TOML")/frpc-host-$_gwname.toml"
        [ -n "$_first" ] || _first="$_toml"
        RAC_UNITS="${RAC_UNITS:+$RAC_UNITS }sigmond-rac-host@$_gwname.service"
        if [ "${RAC_MODE:-host}" = station ]; then
            _stn_web=""; _stn_stn=""; _stn_gmag=""; _stn_carrier=""; _stn_n=1
            if rac_page_runs; then
                _stn_web=$(printf '\n[[proxies]]\nname = "%s-vm-web"\ntype = "tcp"\nlocalIP = "127.0.0.1"\nlocalPort = 8081\nremotePort = %s%s%s\n' \
                    "$SITE" "$P_VMWEB" "$RAC_WEB_META" "$RAC_WEB_EXTRA")
                _stn_n=$((_stn_n + 1 + RAC_WEB_N))
            fi
            if rac_station_runs station-web.service; then
                _stn_stn=$(printf '\n[[proxies]]\nname = "%s-vm-station"\ntype = "tcp"\nlocalIP = "127.0.0.1"\nlocalPort = 8000\nremotePort = %s\n' "$SITE" "$P_VMSTN")
                _stn_n=$((_stn_n + 1))
            fi
            if rac_station_runs gmag-webui.service; then
                _stn_gmag=$(printf '\n[[proxies]]\nname = "%s-vm-gmag"\ntype = "tcp"\nlocalIP = "127.0.0.1"\nlocalPort = 8082\nremotePort = %s\n' "$SITE" "$P_VMGMAG")
                _stn_n=$((_stn_n + 1))
            fi
            if rac_station_runs wspr-carrier-browser.service; then
                _stn_carrier=$(printf '\n[[proxies]]\nname = "%s-vm-carrier"\ntype = "tcp"\nlocalIP = "127.0.0.1"\nlocalPort = 8089\nremotePort = %s\n' "$SITE" "$P_VMCARRIER")
                _stn_n=$((_stn_n + 1))
            fi
            say "writing $_toml ($_stn_n channels, gateway $_gwname at $_gwhost:$_gwport)"
        else
            say "writing $_toml ($((7+RAC_WEB_N)) channels, gateway $_gwname at $_gwhost:$_gwport)"
        fi
    # Write beside the live file under a closed umask, then rename: the file
    # holds the station's token, and frpc must never read half of it.
    if [ "${RAC_MODE:-host}" = station ]; then
        # Bare metal: frpc dials the machine's own services directly.  The
        # proxy names keep the vm-* suffixes so the gateway dashboard shows
        # them in the same columns as a Proxmox station.
        # Braces in ${SITE}-vm-* keep the host's six-channel test from counting these.
        _stn_login=$(rac_vm_login "$_toml")
        ( umask 077; cat > "$_toml.new" <<STNTOMLEOF
# Written by sigmond-rac $(date -u +%F) — RAC #$RACN, site $SITE (station mode).
# ONE frpc on this machine carries its channels, straight to its own services.
serverAddr = "$_gwhost"
serverPort = $_gwport
user = "$RUSER"

[metadatas]
pubkey = "$(cat "$RAC_HOSTKEY.pub")"
site = "$SITE"
dasi = "${DASI_NUM:+DASI-$(printf '%03d' "$DASI_NUM")}"

[auth]
method = "token"
token = "$RTOKEN"

$(rac_tls_block "$_gwca" "$_gwsni")

[webServer]
addr = "127.0.0.1"
port = $_gwadmin

[[proxies]]
name = "${SITE}-vm-ssh"
type = "tcp"
localIP = "127.0.0.1"
localPort = 22
remotePort = $P_VMSSH
[proxies.metadatas]
user = "$_stn_login"

${_stn_web}${_stn_stn}${_stn_gmag}${_stn_carrier}
STNTOMLEOF
        ) && mv -f "$_toml.new" "$_toml" && _stn_ok=1 || _stn_ok=0
        if [ "$_stn_ok" != 1 ]; then
            rm -f "$_toml.new"
            RAC_FAIL="could not write $_toml"
            return 1
        fi
    elif ! ( umask 077; cat > "$_toml.new" <<TOMLEOF
# Written by sigmond-setup $(date -u +%F) — RAC #$RACN, site $SITE.
# ONE frpc on the Proxmox host carries every channel; the vm-* channels
# ride the local relays (12222-12226), so this file never needs the VM's
# address.
# serverPort comes from the TIER that answered (35736 TLS / 35735 legacy),
# not from the registrar's reply — the registrar only knows the legacy stack.
serverAddr = "$_gwhost"
serverPort = $_gwport
user = "$RUSER"

# The station's pubkey rides every login as metadata (any tier): servers
# ignore it today; a Login plugin can enforce per-unit admission (TOFU)
# from it later — no per-client accounts needed (rob 2026-08-09).
[metadatas]
pubkey = "$(cat "$RAC_HOSTKEY.pub")"
site = "$SITE"
dasi = "${DASI_NUM:+DASI-$(printf '%03d' "$DASI_NUM")}"

[auth]
method = "token"
token = "$RTOKEN"

$(rac_tls_block "$_gwca" "$_gwsni")

[webServer]
addr = "127.0.0.1"
port = $_gwadmin

[[proxies]]
name = "$SITE-vm-ssh"
type = "tcp"
localIP = "127.0.0.1"
localPort = 12222
remotePort = $P_VMSSH
[proxies.metadatas]
user = "${RAC_VM_LOGIN:-hamsci}"

[[proxies]]
name = "$SITE-vm-web"
type = "tcp"
localIP = "127.0.0.1"
localPort = 12223
remotePort = $P_VMWEB${RAC_WEB_META}${RAC_WEB_EXTRA}

[[proxies]]
name = "$SITE-vm-station"
type = "tcp"
localIP = "127.0.0.1"
localPort = 12224
remotePort = $P_VMSTN

[[proxies]]
name = "$SITE-vm-gmag"
type = "tcp"
localIP = "127.0.0.1"
localPort = 12225
remotePort = $P_VMGMAG

[[proxies]]
name = "$SITE-vm-carrier"
type = "tcp"
localIP = "127.0.0.1"
localPort = 12226
remotePort = $P_VMCARRIER

[[proxies]]
name = "$SITE-host-ssh"
type = "tcp"
localIP = "127.0.0.1"
localPort = 22
remotePort = $P_HSSH
[proxies.metadatas]
user = "${RAC_HOST_LOGIN:-root}"

[[proxies]]
name = "$SITE-host-ui"
type = "tcp"
localIP = "127.0.0.1"
localPort = 8006
remotePort = $P_HUI
TOMLEOF
    ) || ! mv -f "$_toml.new" "$_toml"; then
        rm -f "$_toml.new"
        RAC_FAIL="could not write $_toml"
        return 1
    fi
        _written="${_written:+$_written }$_gwname"
    done <<GWEOF
$(rac_gateway_set "$SRV")
GWEOF
    # ⛔ PRUNE the gateways this tier does NOT use.  rac_units() enumerates
    # units from the config files present, so a config left behind is a unit
    # the switch enables on every run from now on -- and it keeps the admin
    # port it was written with, so fixing the port table cannot reach it.
    # AI6VN, 2026-10-30: a gw2 config from a mis-read fallback the night
    # before was disabled during the repair and resurrected by the next
    # reconfigure, crash-looping on 7500 against vpn1.
    #
    # ⛔ FILES ONLY.  Registration writes configuration and never touches
    # systemd -- tests/test_wizard_rac_register asserts exactly that.  The
    # unit left enabled behind a pruned config is the switch's to disable
    # (rac_prune_orphan_units).
    for _stale in "$(dirname "$RAC_TOML")"/frpc-host-*.toml; do
        [ -e "$_stale" ] || continue
        _sname=${_stale##*/frpc-host-}; _sname=${_sname%.toml}
        case " $_written " in *" $_sname "*) continue ;; esac
        rm -f "$_stale"
    done
    # ⛔ ONE source of truth.  pm-align, identity and the switch all name
    # /etc/sigmond/frpc-host.toml; point it at the first gateway's file rather
    # than leaving a second real copy that can drift out of step with it.
    ln -sfn "$(basename "$_first")" "$RAC_TOML"
    # The marks come last: a station counts as registered once the tunnel
    # configuration stands, and never before.
    printf '%s\n' "$RAC_TIER_LABEL" > "$MARK_DIR/rac-tier"
    printf '%s\n' "$RAC_REGISTRAR" > "$MARK_DIR/rac-registrar"
    printf '%s\n' "$RACN" > "$MARK_DIR/rac-number"
    printf '%s\n' "$SITE" > "$MARK_DIR/rac-site"
}

rac_register_locked(){
    local mode="$1"
    if [ "$mode" = ensure ] && [ -s "$RAC_TOML" ]; then
        return 0
    fi
    if [ "$mode" = refresh ] && [ -s "$RAC_TOML" ]; then
        rac_refresh_webs
        return
    fi
    SITE=$(rac_site_name)
    if [ -z "$SITE" ]; then
        if [ "${RAC_MODE:-host}" = station ]; then
            RAC_FAIL="this machine has no station name yet; run: sudo /opt/git/sigmond/sigmond/scripts/rac/sigmond-rac activate --site NAME"
        else
            RAC_FAIL="this host records no station name yet; run: sigmond-setup --reconfigure"
        fi
        return 1
    fi
    if ! rac_payload_ready; then
        if [ "${RAC_MODE:-host}" = station ]; then
            RAC_FAIL="the sigmond-rac payload (frpc and the CA) is missing; run: sudo /opt/git/sigmond/sigmond/scripts/rac/sigmond-rac activate, which clones it"
        else
            RAC_FAIL="sigmond-rac payload missing (frpc/CA); run install-host.sh, then sigmond-setup --reconfigure"
        fi
        return 1
    fi
    if [ "${RAC_MODE:-host}" != station ] && [ ! -f "$RAC_RELAY_UNIT" ]; then
        RAC_FAIL="the VM relays are not installed on this host; run: pm-align --apply (or sigmond-setup --reconfigure)"
        return 1
    fi
    [ -f "$RAC_HOSTKEY" ] || ssh-keygen -q -t ed25519 -N "" -f "$RAC_HOSTKEY"
    say "registering with the gateway: this sends the station's name ($SITE) and this host's public key"
    rac_ladder
    if [ -z "$REG" ]; then
        RAC_FAIL="no gateway tier answered (tried: $RAC_TRIED)"
        return 1
    fi
    rac_write_config || return 1
    # A tunnel that runs takes up the new configuration.  One that stands
    # stopped stays stopped.
    for _u in ${RAC_UNITS:-sigmond-rac-host.service}; do
        systemctl try-restart "$_u" >>"$LOG" 2>&1
    done
    return 0
}

rac_register(){
    # rac_register ensure|refresh|fresh
    #   ensure  register only a host that holds no tunnel configuration yet
    #   refresh as ensure, and on a host that is registered, bring its
    #           ka9q-web channels up to date with the VM's radiods
    #           (rac_refresh_webs); nothing else in the configuration changes
    #   fresh   register again even so.  A wizard run does, because the
    #           reporter id may have changed.  A failed fresh run leaves the
    #           old configuration as it stands.
    # Returns 0 once $RAC_TOML holds a registration.  Returns 1 otherwise, with
    # the reason in $RAC_FAIL.  One registration at a time: the lock covers a
    # wizard run, the switch script and the retry timer.
    local rc
    RAC_FAIL=""
    exec 8>"$RAC_LOCK"
    if ! flock -w 300 8; then
        exec 8>&-
        RAC_FAIL="another registration is still running"
        return 1
    fi
    # `8>&-` on the call keeps the lock with this shell and out of every
    # program the registration starts (the trial frpc, python3, systemctl):
    # bash holds the lock in a copy no child inherits, so a child left behind
    # holds no lock once this shell has gone.
    rac_register_locked "${1:-ensure}" 8>&-; rc=$?
    exec 8>&-
    return $rc
}

# ── reaching the decoder VM ─────────────────────────────────────────────────
# These three stood further down, among the wizard's questions.  They sit
# here so that `sigmond-setup --pair-vm` can use them: that subcommand runs
# before the wizard waits for anything or asks anything.
# The VM's address on the host-only link (PM .1, VM .2).  Needed because the
# repair below must NOT go through the guest agent — that is the thing that is
# broken.  ssh over the private link is the independent path.
# vmbr1 is a /29 since 2026-11 (room for a radiod-only VM at .3) and a /30 on
# hosts installed before: read vmbr1 first, either size.  A /29 elsewhere is
# never taken -- the CLAT holds 192.0.0.1/29 on every IPv6-only station.
mgmt_vm_ip() {
    [ -n "${SIGMOND_MGMT_VM:-}" ] && { printf '%s\n' "${SIGMOND_MGMT_VM}"; return; }
    local a
    a=$(ip -4 -o addr show dev vmbr1 2>/dev/null \
        | awk '$4 ~ /\/(29|30)$/ {split($4,p,"/"); print p[1]; exit}')
    [ -n "$a" ] || a=$(ip -4 -o addr show 2>/dev/null \
        | awk '$4 ~ /\/30$/ {split($4,p,"/"); print p[1]; exit}')
    if [ -n "$a" ]; then
        awk -v ip="$a" 'BEGIN{n=split(ip,o,"."); printf "%s.%s.%s.%d\n",o[1],o[2],o[3],o[4]+1}'
        return
    fi
    printf '10.99.0.2\n'
}

# ── what crosses to the guest agent ─────────────────────────────────────────
# ⛔ NO BYTE ABOVE 0x7F MAY CROSS TO THE GUEST AGENT.  Proxmox (PVE 9.1.1,
# qemu-server 9.0.30) writes a request that holds non-ASCII characters SHORT:
# as many bytes as the request has characters, so the closing bytes never
# arrive.  About one time in six the agent's parser then waits for them for
# good: it keeps its PID, reads every later request and answers none
# (tasks/plan-guest-agent-requests.md).  An operator's own answer can hold
# such a character -- a name with an accent, a password -- so gexec and
# guest_out send every command base64-encoded: the request holds ASCII
# whatever the command holds.  tests/test_wizard_guest_senders.py fails on
# any byte above 0x7F in a request.
#
# The guest decodes the word and runs it in the login shell it stands in, as
# `bash -lc "<command>"` did.  The command arrives as an ARGUMENT, never on
# the shell's standard input: a command that reads its input would swallow
# whatever followed it there.
qga_b64(){ printf '%s' "$1" | base64 -w0; }
QGA_RUN='eval "$(printf %s "$1" | base64 -d)"'

# qga_reset <vmid> : one 0xFF byte and a sync request down the agent's socket.
# The byte resets the agent's parser; the QGA protocol defines it and Proxmox
# never sends it.  Returns 0 when the agent answered the sync.  The same bytes
# stand in the console panel (sigmond-appliance firstboot-v3.sh), pm-align.py
# and pm-heartbeat.py; tests/test_qga_reset.py holds them equal.
QGA_DIR="${SIGMOND_QGA_DIR:-/var/run/qemu-server}"
QGA_NOTE="${SIGMOND_QGA_NOTE:-/run/sigmond/qga-reset}"
qga_reset(){
    timeout 10 python3 -c 'import socket,sys,time
s=socket.socket(socket.AF_UNIX); s.settimeout(4)
end=time.monotonic()+4; got=b""
try:
    s.connect(sys.argv[2]+"/"+sys.argv[1]+".qga")
    s.sendall(b"\xff"+b"{\"execute\":\"guest-sync-delimited\",\"arguments\":{\"id\":4242}}\n")
    while b"4242" not in got:
        left=end-time.monotonic()
        if left<=0: sys.exit(1)
        s.settimeout(left); d=s.recv(4096)
        if not d: sys.exit(1)
        got+=d
    sys.exit(0)
except Exception:
    sys.exit(1)' "$1" "$QGA_DIR" >/dev/null 2>&1 </dev/null
}
# One line, replaced each time: when the last reset brought the agent back,
# and who sent it.  pm-heartbeat.py reports from it.
qga_note_reset(){
    mkdir -p "$(dirname "$QGA_NOTE")" 2>/dev/null
    printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$1" 2>/dev/null >"$QGA_NOTE"
}

gexec(){ # gexec <timeout-s> <command...>  → runs in guest, echoes exitcode
    # A guest agent that dies mid-wizard used to poison every LATER step:
    # each one returned "QEMU guest agent is not running", each printed its
    # own WARN, and the wizard walked on to declare success.  That is how
    # v3.39/v3.40 shipped a VM with no password and no ssh policy — the two
    # steps that happen to sit right after the one that killed the agent
    # (2026-09-16).  A dead agent is now a transient to wait out, not a
    # silent skip: wait for it to answer again and retry the step ONCE.
    # A command that merely exits non-zero is NOT retried — that is a real
    # answer from a live agent.
    local t="$1"; shift
    local out rc try i b
    b=$(qga_b64 "$*")
    for try in 1 2; do
        out=$(qm guest exec "$VMID" --timeout "$t" -- bash -lc "$QGA_RUN" bash "$b" 2>&1 </dev/null)
        rc=$(echo "$out" | grep -o '"exitcode" *: *[0-9-]*' | grep -o '[0-9-]*$' | head -1)
        echo "$out" >> "$LOG"
        [ "${rc:-1}" = "0" ] && return 0
        case "$out" in
            *"guest agent is not running"*|*"got timeout"*|*"QGA"*)
                [ "$try" = 2 ] && return 1
                say "guest agent stopped answering — waiting for it before retrying"
                # One reset before the wait: an agent that stands deaf hears
                # again at once, and nothing inside the VM restarts.
                if ! timeout 10 qm agent "$VMID" ping >/dev/null 2>&1 </dev/null; then
                    qga_reset "$VMID" && qga_note_reset wizard
                fi
                for i in $(seq 1 24); do
                    timeout 10 qm agent "$VMID" ping >/dev/null 2>&1 </dev/null && break
                    sleep 5
                done
                ;;
            *) return 1 ;;
        esac
    done
    return 1
}

# gexec_unit <timeout-s> <name> <command...> : gexec, but the command runs in
# a transient unit of its own, sigmond-wizard-<name>, outside the guest
# agent's cgroup.  sigmond's drop-in caps the agent at MemoryMax=128M, and the
# cap covers every process a request starts: one smd needs about 55 MB, two
# pass it.  So every smd the wizard runs goes through here.  `systemd-run
# --wait` hands back the command's own exit, and --pipe passes its output
# through to the request.  The command travels base64-encoded a second time,
# so no quote inside it can break the line.  A retry after a dead agent meets
# the unit's name still in use and fails, rather than start a second smd.
QGA_SDRUN="${SIGMOND_QGA_SDRUN:-systemd-run}"
gexec_unit(){
    local t="$1" name="$2"; shift 2
    gexec "$t" "$QGA_SDRUN --quiet --wait --pipe --collect --unit=sigmond-wizard-$name /bin/bash -lc '$QGA_RUN' bash $(qga_b64 "$*")"
}

# Run a command in the guest and hand back its STDOUT.  gexec returns only an
# exit code; preflight_devices already needed the output and open-coded this.
guest_out() {
    local t="$1"; shift
    qm guest exec "$VMID" --timeout "$t" -- bash -lc "$QGA_RUN" bash "$(qga_b64 "$*")" 2>/dev/null </dev/null \
      | python3 -c 'import json,sys
try:  print(json.load(sys.stdin).get("out-data",""))
except Exception: pass' 2>/dev/null || true
}

# ── the one switch, and the host files that go with it ─────────────────────
# tasks/plan-remote-access.md section 1.  /usr/local/sbin/sigmond-rac-switch
# holds the only code on the station that turns the tunnel on or off.  The
# wizard carries it, so that every host with this wizard can install it:
# firstboot stages the wizard on a new station, and pm-align brings it to a
# station already in the field.
RAC_SWITCH=/usr/local/sbin/sigmond-rac-switch
RAC_STATE_FILE=/run/sigmond/rac-state
rac_install_host_files(){
    local _rm_dir
    # The switch reads its mode from this file; no file reads as host.
    # A station must write it (without it the switch would act as a host); a
    # host reads the same with the file absent, so its write may fail.
    _rm_dir="${MARK_DIR:-/etc/sigmond-appliance}"
    mkdir -p "$_rm_dir" 2>/dev/null
    if ! { printf '%s\n' "${RAC_MODE:-host}" > "$_rm_dir/rac-mode"; } 2>/dev/null \
            && [ "${RAC_MODE:-host}" = station ]; then
        return 1
    fi
    # Unlink before writing: a copy that runs at this moment keeps its file.
    # The working copy waits under a second name, a hard link to the same file,
    # until the new one proves whole (rac_switch_settle, below).
    ln -f /usr/local/sbin/sigmond-rac-switch /usr/local/sbin/sigmond-rac-switch.old 2>/dev/null
    rm -f /usr/local/sbin/sigmond-rac-switch
    cat > /usr/local/sbin/sigmond-rac-switch <<'RACSWEOF'
#!/bin/bash
# sigmond-rac-switch - the one switch for this station's remote-access tunnel.
#
#   sigmond-rac-switch on       record the wish; register first if this station
#                               never did; bring the relays and the tunnel up;
#                               wait for the channels; print the state
#   sigmond-rac-switch off      record the wish; stop and disable the tunnel and
#                               the relays.  The registration stays, so a later
#                               `on` needs nothing from the gateway.  It stops
#                               and disables them even when it can write
#                               nothing: neither the wish, nor its lock, nor
#                               its state file
#   sigmond-rac-switch status   print the state and change nothing
#
# It takes exactly one of those three words and nothing after it.  The decoder
# VM reaches this script through one ssh key whose forced command runs it
# under sudo with no argument at all; the word then arrives in
# SSH_ORIGINAL_COMMAND.  Nothing else on the station turns the tunnel on or
# off: `sigmond-setup --rac-on` and `--rac-off` run this script too.
#
# The first line it prints reads exactly one of
#     Remote access: on
#     Remote access: off
#     Remote access: wanted on, not up
# and `smd remote` in the VM reads the state from that line.
#
# Exit codes: 0 done (for status: on, or off)   2 refused, nothing changed
#             3 wanted on, not up               4 off, yet the tunnel still runs
#             1 the switch could not start its work, and changed nothing
#               (for off: the tunnel stands stopped and disabled, and the wish
#               could not be recorded; its answer says so)
#
# Written to the host by sigmond-wizard.sh (rac_install_host_files).
# Design: sigmond tasks/plan-remote-access.md.
set -u
LC_ALL=C; export LC_ALL

# -- the word ----------------------------------------------------------------
if [ "$#" -eq 0 ]; then
    # The pairing's way in: the forced command passes no argument.  In this
    # mode the script takes one thing from its caller, the word, and nothing
    # else: no stdin, and no variable whose name begins SIGMOND_.  That covers
    # the overrides this script reads and the ones a program it starts reads
    # (sigmond-setup, which registers, takes a gateway and a port that way).
    exec </dev/null
    for _v in "${!SIGMOND_@}"; do unset "$_v"; done
    unset _v
    WORD="${SSH_ORIGINAL_COMMAND-}"
elif [ "$#" -eq 1 ]; then
    WORD="$1"
else
    WORD=""
fi
case "$WORD" in
    on|off|status) ;;
    *)  # Never print what was asked: it came from another machine.
        echo "sigmond-rac-switch: refused. It takes exactly one word: on, off or status." >&2
        exit 2 ;;
esac

# Root on this host, and the tests, may point these elsewhere.
MARK_DIR="${SIGMOND_RAC_MARK_DIR:-/etc/sigmond-appliance}"
TOML="${SIGMOND_RAC_TOML:-/etc/sigmond/frpc-host.toml}"
RUN_DIR="${SIGMOND_RAC_RUN_DIR:-/run/sigmond}"
SETUP="${SIGMOND_RAC_SETUP:-/usr/local/sbin/sigmond-setup}"
# The mode: "station" is a bare-metal machine, with no VM and no relays.  An
# absent or unreadable file reads host, the Proxmox behaviour.
MODE=$(head -1 "$MARK_DIR/rac-mode" 2>/dev/null)
[ "$MODE" = station ] || MODE=host
STATION_RAC="${SIGMOND_RAC_STATION_ENTRY:-/usr/local/sbin/sigmond-rac}"
API="${SIGMOND_RAC_API:-http://127.0.0.1:7500/api/status}"
WAIT_S="${SIGMOND_RAC_WAIT_S:-60}"
WAIT_STEP="${SIGMOND_RAC_WAIT_STEP:-5}"
LOCK_WAIT_S="${SIGMOND_RAC_LOCK_WAIT_S:-120}"
UNIT=sigmond-rac-host.service
# !! THE SWITCH ACTS ON THE WHOLE SET.  A station holds one session per
# gateway; an operator who turns remote access off and leaves one gateway live
# has not turned it off, and one that comes back on with only half its
# sessions is not redundant any more -- it just looks it.  rac_units() names
# every session this station actually has: the per-gateway instances when its
# configs exist, and the legacy single unit otherwise.
rac_prune_orphan_units(){
    # !! A unit whose config file has gone still carries its enable symlink,
    # so systemd keeps starting an frpc that has nothing to read.  rac_units
    # lists what SHOULD run; anything enabled beyond that is an orphan left
    # by a gateway this station no longer uses.
    local _want _u _n
    _want=" $(rac_units) "
    systemctl list-unit-files "sigmond-rac-host@*.service" 2>/dev/null \
    | awk '/^sigmond-rac-host@/ && $2 ~ /enabled/ {print $1}' \
    | while read -r _u; do
        [ -n "$_u" ] || continue
        case "$_want" in *" $_u "*) continue ;; esac
        systemctl disable --now "$_u" >/dev/null 2>&1 || true
    done
}

rac_units(){
    local _t _n out=""
    for _t in "$(dirname "$TOML")"/frpc-host-*.toml; do
        [ -e "$_t" ] || continue
        _n=${_t##*/frpc-host-}; _n=${_n%.toml}
        out="${out:+$out }sigmond-rac-host@$_n.service"
    done
    printf '%s' "${out:-$UNIT}"
}
# !! THE LEGACY UNIT GOES WHEN THE PER-GATEWAY ONES ARRIVE.  sigmond-rac's
# install-host.sh enables $UNIT on every run, and the wizard points
# frpc-host.toml at the first gateway's config, which satisfies the unit's
# ConditionPathExists.  Left enabled, it opens a second session to that gateway
# under the same proxy names at every boot, and comes back even with the wish
# off.  Both directions of the switch retire it.
# What `journalctl` is told to read.  The host names the legacy unit; a station
# names the per-gateway units it actually runs.
journal_units(){
    local _u _o=""
    if [ "$MODE" = station ]; then
        for _u in $(rac_units); do _o="${_o:+$_o }-u $_u"; done
        printf '%s' "$_o"
    else
        printf '%s' "-u $UNIT"
    fi
}
retire_legacy_unit(){
    [ "$(rac_units)" = "$UNIT" ] || systemctl disable --now "$UNIT" >/dev/null 2>&1
}
SOCKETS="sigmond-vm-ssh-relay.socket sigmond-vm-web-relay.socket sigmond-vm-station-relay.socket sigmond-vm-gmag-relay.socket sigmond-vm-carrier-relay.socket"
# Words that name where the operator stands.  A station has one machine.
IN_VM="(in the decoder VM)"
ON_HOST="(on the Proxmox host)"
HOST_NOUN="This host"
if [ "$MODE" = station ]; then
    SOCKETS=""
    IN_VM="(on this machine)"
    ON_HOST="(on this machine)"
    HOST_NOUN="This machine"
fi
# Only the relay sockets this host has a unit for.  `systemctl enable a b
# missing.socket` exits 1 and enables NONE of them, so one relay an older
# pm-align never rendered (the carrier one) would leave ssh/web/station/gmag
# dead after an off/on while the switch still said "on".
live_sockets(){
    local _s _out=""
    for _s in $SOCKETS; do
        systemctl cat "$_s" >/dev/null 2>&1 && _out="${_out:+$_out }$_s"
    done
    printf '%s' "$_out"
}
RETRY_TIMER=sigmond-rac-register.timer
PAIR_USER=sigmond-remote

# Who asks: the decoder VM (through the pairing account), or root on this
# host.  A wizard run and the retry timer name themselves.
if [ "${SUDO_USER:-}" = "$PAIR_USER" ]; then
    BY=vm
else
    case "${SIGMOND_RAC_BY:-}" in install|timer) BY="$SIGMOND_RAC_BY" ;; *) BY=host ;; esac
fi

# -- reading what stands -----------------------------------------------------
registered(){ [ -s "$TOML" ]; }
tunnel_running(){
    # `activating` is the unit inside its restart delay: the service keeps
    # trying, so "does not run" would come and go between two tries.
    # Reachable while ANY session is up: that is what an admin trying to get
    # in experiences.  !! This DELIBERATELY reads "on" when one of the two
    # gateways is down, so the operator is not told remote access has failed
    # when it has not.  Which sessions are up is not reported here yet -- see
    # tasks/plan-rac-dual-gateway.md, phase 5.
    local _u
    for _u in $(rac_units); do
        case "$(systemctl is-active "$_u" 2>/dev/null)" in active|activating) return 0 ;; esac
    done
    return 1
}
declared(){ local n; n=$(grep -c '^name *=' "$TOML" 2>/dev/null); echo "${n:-0}"; }
rac_admin_ports(){
    # Each session's frpc admin port, read from its own config.  !! They MUST
    # differ: two sessions sharing one [webServer] port means the second frpc
    # dies with "address already in use" and the station holds one tunnel
    # while every surface says two.
    local _t _p out=""
    for _t in "$(dirname "$TOML")"/frpc-host-*.toml; do
        [ -e "$_t" ] || continue
        _p=$(awk -F'= *' '/^\[webServer\]/{w=1;next} w&&/^port/{print $2;exit}' "$_t" 2>/dev/null)
        [ -n "$_p" ] && out="${out:+$out }$_p"
    done
    printf '%s' "${out:-${API##*127.0.0.1:}}" | sed 's|/api/status||'
}
channels_up(){
    # grep -o | wc -l, not grep -c: the API answers with one line of JSON.
    #
    # !! The HIGHEST count across the sessions, not the sum and not the
    # lowest.  The sum would call a station healthy with one dead gateway and
    # one doubly-counted live one.  The lowest would make `--rac-on` fail
    # whenever a single gateway is unreachable -- redundancy causing the
    # outage it exists to prevent.  The highest answers the question the
    # caller is really asking: can anyone get in.
    #
    # !! WITH A GATEWAY NAME it answers a DIFFERENT question: how many
    # channels THAT session holds.  The highest-across-sessions form above is
    # right for "can anyone get in" and wrong beside a named gateway -- it
    # told AI6VN "the gateway accepted 6 of 6 channels (RAC 151 on
    # gw2.wsprdaemon.org)" while gw2's frpc had never started and the six
    # counted were vpn1's (2026-10-29).  A count printed next to a gateway's
    # name must be that gateway's.
    local _p n best=0 _only="${1:-}" _cfg=""
    [ -n "$_only" ] && _cfg="$(dirname "$TOML")/frpc-host-$_only.toml"
    # !! ONLY a station that keeps PER-GATEWAY sessions can be asked about
    # one.  A single-session station has frpc-host.toml and nothing else, and
    # there "this gateway" and "the station" are the same question -- so fall
    # through to the fleet-wide answer below rather than report zero for a
    # tunnel that is up.  Reporting zero there would have taken every
    # un-migrated station's status to "down" (caught by test_rac_switch,
    # 2026-10-29; the first cut of this returned 0 whenever the per-gateway
    # config was absent).
    if [ -n "$_cfg" ] && [ -e "$_cfg" ]; then
        [ "$(systemctl is-active "sigmond-rac-host@$_only.service" 2>/dev/null)" = active ] \
            || { echo 0; return; }
        _p=$(awk -F'= *' '/^\[webServer\]/{w=1;next} w&&/^port/{print $2;exit}' \
             "$_cfg" 2>/dev/null)
        [ -n "$_p" ] || { echo 0; return; }
        curl -s --max-time 3 "http://127.0.0.1:$_p/api/status" 2>/dev/null \
            | grep -o '"status":"running"' | wc -l | tr -d ' '
        return
    fi
    for _p in $(rac_admin_ports); do
        n=$(curl -s --max-time 3 "http://127.0.0.1:$_p/api/status" 2>/dev/null \
            | grep -o '"status":"running"' | wc -l | tr -d ' ')
        [ "${n:-0}" -gt "$best" ] && best=$n
    done
    echo "$best"
}
wish_on_file(){
    local w
    w=$(head -1 "$MARK_DIR/rac-desired" 2>/dev/null)
    case "$w" in on|off) echo "$w" ;; esac
}
wish(){
    local w
    w=$(wish_on_file)
    if [ -n "$w" ]; then echo "$w"; return; fi
    # No wish on file: a station installed before v3.71.  Read the wish from
    # what stands.  Registered and enabled means on; anything else means off,
    # so a station whose owner declined at install stays as it stands.
    local _u
    if registered; then
        for _u in $(rac_units); do
            systemctl is-enabled --quiet "$_u" 2>/dev/null && { echo on; return; }
        done
    fi
    echo off
}
set_wish(){
    # Record who and when only when the wish changes.
    local new="$1"
    [ "$(wish_on_file)" = "$new" ] && return 0
    mkdir -p "$MARK_DIR" || return 1
    printf '%s\n' "$new" > "$MARK_DIR/rac-desired.new" \
        && mv -f "$MARK_DIR/rac-desired.new" "$MARK_DIR/rac-desired" \
        || { rm -f "$MARK_DIR/rac-desired.new" 2>/dev/null; return 1; }
    printf '%s %s %s\n' "$new" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$BY" > "$MARK_DIR/rac-changed"
    logger -t sigmond-rac-switch "remote access wish set to $new by $BY" 2>/dev/null
    return 0
}
read_state(){
    W=$(wish)
    if [ -n "$(wish_on_file)" ]; then WSRC=file; else WSRC=units; fi
    if registered; then REGD=yes; else REGD=no; fi
    DECL=$(declared)
    # !! GW FIRST.  print_state prints the count beside this name, so the
    # count has to be this gateway's -- see channels_up.  Reading the name
    # after the number is what let another session's health be reported as
    # this one's (AI6VN, 2026-10-29).
    RACN=$(head -1 "$MARK_DIR/rac-number" 2>/dev/null)
    TIER=$(head -1 "$MARK_DIR/rac-tier" 2>/dev/null)
    GW=$(awk -F'"' '/^serverAddr/{print $2; exit}' "$TOML" 2>/dev/null)
    UP=0; RUNS=stopped
    if tunnel_running; then RUNS=running; UP=$(channels_up "${GW%%.*}"); fi
    if [ "$W" = off ]; then STATE=off
    elif [ "$RUNS" = running ] && [ "$UP" -ge 1 ]; then STATE=on
    else STATE=down
    fi
    CHANGED_AT=""; CHANGED_BY=""
    if [ -r "$MARK_DIR/rac-changed" ]; then
        read -r _ CHANGED_AT CHANGED_BY < "$MARK_DIR/rac-changed"
    fi
}
write_state(){
    # One line per fact, key=value, for the console panel and the host
    # heartbeat.  They read this file; they never run it.  `status` takes no
    # lock, and the panel, the heartbeat and an operator can each run one at
    # the same moment, so every run writes a file of its own name and renames
    # it into place.  Returns 1 when the file could not be written.
    local tmp="$RUN_DIR/rac-state.new.$$"
    mkdir -p "$RUN_DIR" 2>/dev/null
    if {
        printf 'state=%s\n' "$STATE"
        printf 'wish=%s\n' "$W"
        printf 'wish_source=%s\n' "$WSRC"
        printf 'registered=%s\n' "$REGD"
        printf 'tunnel=%s\n' "$RUNS"
        printf 'channels_up=%s\n' "$UP"
        printf 'channels_declared=%s\n' "$DECL"
        printf 'rac=%s\n' "$RACN"
        printf 'gateway=%s\n' "$GW"
        printf 'tier=%s\n' "$TIER"
        printf 'changed_at=%s\n' "$CHANGED_AT"
        printf 'changed_by=%s\n' "$CHANGED_BY"
        printf 'checked_at=%s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
    } 2>/dev/null > "$tmp" \
        && chmod 644 "$tmp" 2>/dev/null \
        && mv -f "$tmp" "$RUN_DIR/rac-state" 2>/dev/null; then
        return 0
    fi
    rm -f "$tmp" 2>/dev/null
    return 1
}
who_when(){
    [ -n "$CHANGED_AT" ] || return 0
    local who
    case "$CHANGED_BY" in
        vm)      who="from the decoder VM" ;;
        install) who="by the installer" ;;
        timer)   who="by the host's retry timer" ;;
        *)       who="on the Proxmox host" ;;
    esac
    if [ "$MODE" = station ]; then
        case "$CHANGED_BY" in
            timer) who="by this machine's retry timer" ;;
            install) who="by the installer" ;;
            *) who="on this machine" ;;
        esac
    fi
    echo "  Set to $W at $CHANGED_AT (UTC) $who."
}
print_state(){
    local where="RAC ${RACN:-?} on ${GW:-the gateway}${TIER:+, $TIER}"
    case "$STATE" in
        on)
            echo "Remote access: on"
            echo "  The gateway accepted $UP of $DECL channels ($where)."
            who_when
            echo "  Turn it off:  smd remote off   $IN_VM" ;;
        off)
            echo "Remote access: off"
            if [ "$REGD" = yes ]; then
                echo "  The operator holds it off. The registration stays ($where),"
                echo "  so turning it on needs nothing from the gateway."
            elif [ "$WSRC" = units ]; then
                echo "  This station never registered for remote access."
            else
                echo "  The operator holds it off. The station has not registered yet."
            fi
            [ "$RUNS" = running ] && echo "  NOTE: the tunnel service runs all the same. Someone started it outside this switch; 'off' again stops it."
            who_when
            echo "  Turn it on:   smd remote on    $IN_VM" ;;
        *)
            JARGS=$(journal_units)
            echo "Remote access: wanted on, not up"
            if [ "$REGD" = no ]; then
                echo "  The station has not registered yet: no gateway has answered."
                echo "  $HOST_NOUN tries again every 10 minutes and brings the tunnel up when one does."
            elif [ "$RUNS" = running ]; then
                echo "  The tunnel service runs, and the gateway has accepted none of its $DECL channels ($where)."
                echo "  It keeps trying every 30 seconds. Look at:  journalctl $JARGS -n 50   $ON_HOST"
            else
                echo "  The tunnel service does not run ($where)."
                echo "  Look at:  journalctl $JARGS -n 50   $ON_HOST"
            fi
            who_when
            echo "  Turn it off:  smd remote off   $IN_VM" ;;
    esac
}
wait_for_channels(){
    # Every channel the configuration declares, never a fixed count.
    local want waited=0
    want=$(declared)
    [ "$want" -gt 0 ] || want=1
    while :; do
        [ "$(channels_up)" -ge "$want" ] && return 0
        [ "$waited" -ge "$WAIT_S" ] && return 1
        sleep "$WAIT_STEP"
        waited=$((waited + WAIT_STEP))
    done
}
repaint_panel(){
    # A station has no console panel unless sigmond-issue.service exists.
    if [ "$MODE" = station ] \
            && ! systemctl list-unit-files sigmond-issue.service 2>/dev/null | grep -q '^sigmond-issue.service'; then
        return 0
    fi
    systemctl start --no-block sigmond-issue.service >/dev/null 2>&1; return 0
}

# -- status ------------------------------------------------------------------
if [ "$WORD" = status ]; then
    read_state
    write_state
    print_state
    [ "$STATE" = down ] && exit 3
    exit 0
fi

# -- on, off -----------------------------------------------------------------
# The caller may sit at the far end of the very tunnel this script stops, and
# its terminal then goes away mid-run.  Finish regardless.
trap '' HUP PIPE
mkdir -p "$RUN_DIR" 2>/dev/null
LOCKED=yes
if ! { exec 9>"$RUN_DIR/rac-switch.lock"; } 2>/dev/null; then
    # No lock file can be opened: a full disk, or one mounted read-only.  `on`
    # stops here.  `off` goes on without the lock, because an owner must be
    # able to close the station whatever the disk does.  (A lock that another
    # change HOLDS is a different thing: `off` waits for that one, below.)
    LOCKED=no
    if [ "$WORD" != off ]; then
        echo "sigmond-rac-switch: cannot write under $RUN_DIR; nothing changed." >&2
        exit 1
    fi
fi
if [ "$LOCKED" = yes ] && ! flock -w "$LOCK_WAIT_S" 9; then
    echo "sigmond-rac-switch: another change is still running; nothing changed." >&2
    exit 1
fi

switch_off(){
    # Stop and disable first, whatever else fails.  Then say what stands, and
    # what could not be put on file.
    local recorded=yes wrote=yes did _live
    trap '' INT TERM
    set_wish off 2>/dev/null || recorded=no
    # The relays first and the tunnel last: stopping the tunnel may end the
    # caller's own session.
    # shellcheck disable=SC2086
    _live=$(live_sockets)
    [ -z "$_live" ] || systemctl disable --now $_live >/dev/null 2>&1
    for _u in $(rac_units); do systemctl disable --now "$_u" >/dev/null 2>&1; done
    retire_legacy_unit
    # With no `off` on file, nothing tells a later run of the retry timer that
    # the operator said off.  So the timer goes too.
    [ "$recorded" = yes ] || systemctl disable --now "$RETRY_TIMER" >/dev/null 2>&1
    repaint_panel
    read_state
    write_state || wrote=no
    case "$STATE" in
        on|off|down) print_state 2>/dev/null ;;
        *)  # No state to print.  Say the one thing this run did.
            if [ "$RUNS" = running ]; then
                echo "sigmond-rac-switch: off asked systemd to stop and disable the tunnel, and the tunnel service still runs."
            else
                echo "sigmond-rac-switch: the tunnel and its relays are stopped and disabled."
            fi ;;
    esac
    # These lines go to stdout, below the state: `smd remote` in the VM prints
    # the switch's stdout, and its operator must read them.
    if [ "$recorded" = no ]; then
        # Say only what holds.  On a root filesystem mounted read-only, systemd
        # stops a unit and cannot remove the link that enables it.
        if [ "$RUNS" = running ]; then
            did="off asked systemd to stop and disable the tunnel, its relays and the retry timer, and the tunnel service STILL RUNS."
        elif systemctl is-enabled --quiet "$(rac_units | awk '{print $1}')" 2>/dev/null; then
            did="off stopped the tunnel and its relays, and the tunnel service STAYS ENABLED: systemd could not disable it, so it starts again at the next boot."
        else
            did="off stopped and disabled the tunnel, its relays and the retry timer."
        fi
        echo "sigmond-rac-switch: $did"
        echo "sigmond-rac-switch: it could not record the wish 'off' under $MARK_DIR (is the disk full, or read-only?)."
        echo "sigmond-rac-switch: this host therefore still reads the wish as it stood before. Make room on the disk, then turn remote access off once more."
    fi
    [ "$wrote" = yes ] || echo "sigmond-rac-switch: could not write under $RUN_DIR, so this run left no state file; the console panel and the host heartbeat read that file."
    [ "$RUNS" = running ] && return 4
    [ "$recorded" = yes ] || return 1
    return 0
}

switch_on(){
    local _live
    # A timer run and a wizard run read the wish before they ask for `on`: the
    # timer a moment before, a wizard that registers afresh some minutes
    # before.  An operator who said off in between has the last word.  With
    # `off` on file, a request from either of the two changes nothing and
    # answers as `status` does.  An operator's own `on` acts.
    if [ "$(wish_on_file)" = off ]; then
        case "$BY" in
            timer|install)
                read_state
                write_state
                print_state
                [ "$STATE" = down ] && return 3
                return 0 ;;
        esac
    fi
    set_wish on || { echo "sigmond-rac-switch: could not record the wish; nothing changed." >&2; return 1; }
    if ! registered; then
        echo "This station has not registered for remote access yet. Registering now."
        if [ "$MODE" = station ]; then
            "$STATION_RAC" register
        else
            "$SETUP" --rac-register
        fi
    fi
    if registered; then
        systemctl disable --now "$RETRY_TIMER" >/dev/null 2>&1
        # shellcheck disable=SC2086
        _live=$(live_sockets)
        [ -z "$_live" ] || systemctl enable --now $_live >/dev/null 2>&1
        retire_legacy_unit
        # !! Before enabling what should run, disable what should not: a
        # gateway dropped from this station's tier leaves its unit enabled,
        # and an frpc with no config burns a process every restart interval.
        rac_prune_orphan_units
        for _u in $(rac_units); do systemctl enable --now "$_u" >/dev/null 2>&1; done
        echo "Waiting up to ${WAIT_S}s for the gateway to accept the channels."
        wait_for_channels
    else
        # No gateway answered.  The wish stands, and the timer keeps trying.
        systemctl enable --now "$RETRY_TIMER" >/dev/null 2>&1
    fi
    repaint_panel
    read_state
    write_state
    print_state
    [ "$STATE" = down ] && return 3
    return 0
}

# The lock stays with this shell and reaches no program it starts: `9>&-` on
# the call closes descriptor 9 for everything the function runs, while bash
# keeps the lock itself in a copy that no child inherits.  A child left behind
# (a registration cut short, a systemctl that hangs) then holds no lock after
# this shell has gone.
if [ "$WORD" = off ]; then
    switch_off 9>&-
    exit $?
fi
switch_on 9>&-
RC=$?
[ "$RC" = 0 ] || exit "$RC"
exit 0
RACSWEOF
    rac_switch_settle $? || return 1
    chmod 755 /usr/local/sbin/sigmond-rac-switch || return 1
    bash -n /usr/local/sbin/sigmond-rac-switch || return 1
    # The retry timer.  The switch arms it when a station wants remote access
    # and no gateway answers, and the run that registers disarms it.
    # LogLevelMax and SyslogLevel keep systemd's own "Starting", "Started" and
    # "Deactivated" lines out of the journal: at one try in ten minutes they
    # would bury the one line the script writes when its reason changes.
    cat > /etc/systemd/system/sigmond-rac-register.service <<'RACREGSVCEOF'
[Unit]
Description=Sigmond remote access: register with the gateway, then bring the tunnel up if wanted
[Service]
Type=oneshot
TimeoutStartSec=900
LogLevelMax=notice
SyslogLevel=notice
ExecStart=/usr/local/sbin/sigmond-setup --rac-retry
RACREGSVCEOF
    [ $? -eq 0 ] || return 1
    if [ "${RAC_MODE:-host}" = station ]; then
        sed -i 's|^ExecStart=.*|ExecStart=/usr/local/sbin/sigmond-rac retry|' \
            /etc/systemd/system/sigmond-rac-register.service || return 1
    fi
    cat > /etc/systemd/system/sigmond-rac-register.timer <<'RACREGTMREOF'
[Unit]
Description=Sigmond remote access: retry the gateway registration until it succeeds
[Timer]
OnActiveSec=10min
OnUnitInactiveSec=10min
RandomizedDelaySec=60
[Install]
WantedBy=timers.target
RACREGTMREOF
    [ $? -eq 0 ] || return 1
    # The pairing's re-assertion: after every boot, four times a day, and
    # whenever this host's sshd key changes (an identity restore does that).
    if [ "${RAC_MODE:-host}" != station ]; then
    cat > /etc/systemd/system/sigmond-rac-pair.service <<'RACPAIRSVCEOF'
[Unit]
Description=Sigmond remote access: re-assert the pairing between this host and its decoder VM
After=pve-guests.service
[Service]
Type=oneshot
TimeoutStartSec=600
ExecStart=/usr/local/sbin/sigmond-setup --pair-vm
RACPAIRSVCEOF
    [ $? -eq 0 ] || return 1
    cat > /etc/systemd/system/sigmond-rac-pair.timer <<'RACPAIRTMREOF'
[Unit]
Description=Sigmond remote access: re-assert the VM pairing after boot and four times a day
[Timer]
OnBootSec=4min
OnUnitInactiveSec=6h
[Install]
WantedBy=timers.target
RACPAIRTMREOF
    [ $? -eq 0 ] || return 1
    cat > /etc/systemd/system/sigmond-rac-pair.path <<'RACPAIRPATHEOF'
[Unit]
Description=Sigmond remote access: re-assert the VM pairing when this host's sshd key changes
[Path]
PathChanged=/etc/ssh/ssh_host_ed25519_key.pub
Unit=sigmond-rac-pair.service
[Install]
WantedBy=paths.target
RACPAIRPATHEOF
    [ $? -eq 0 ] || return 1
    fi
    # A reload that fails costs nothing: `systemctl enable` reloads by itself.
    # The switch stands, so say so and return 0.  Plain echo: `say` belongs to
    # the wizard, and rac_retry replaces it.
    systemctl daemon-reload || echo "sigmond-wizard: systemctl daemon-reload failed; the units are written, and enabling the timer reloads systemd by itself." >&2
    return 0
}

# rac_install_host_files hands this the status of its write.  The new switch
# stands when that status reads 0, the file takes mode 755, it parses, and its
# last line reads `exit 0`: a copy cut short parses too, and only the last line
# shows the cut.  Otherwise the working copy comes back, or, on a first
# install, the broken file goes.  Either way this returns 1.
rac_switch_settle(){
    if [ "$1" = 0 ] && chmod 755 "$RAC_SWITCH" \
            && [ "$(tail -n 1 "$RAC_SWITCH")" = "exit 0" ] && bash -n "$RAC_SWITCH"; then
        rm -f "$RAC_SWITCH.old"
        return 0
    fi
    if [ -e "$RAC_SWITCH.old" ]; then mv -f "$RAC_SWITCH.old" "$RAC_SWITCH"; else rm -f "$RAC_SWITCH"; fi
    return 1
}

RAC_RETRY_NOTE=/run/sigmond/rac-retry.reason
rac_retry(){
    # What sigmond-rac-register.timer runs.  Register a station that could
    # not at install.  Then bring the tunnel up, but only if its operator
    # still wants it up.  A try that fails ends quietly: the timer tries
    # again, and the journal gets one line per reason, never one per try.
    local last want
    say(){ :; }
    LOG=/dev/null
    # No wish on file: nothing on this station has asked for remote access (a
    # station from before v3.71 whose owner declined reads so).  Nothing
    # registers it, by this timer or by hand.  The timer has nothing left to
    # try, so it goes too: one line now, and none every ten minutes.
    want=$(head -1 "$MARK_DIR/rac-desired" 2>/dev/null)
    case "$want" in
        on|off) ;;
        *)
            systemctl disable --now sigmond-rac-register.timer >/dev/null 2>&1
            if [ "${RAC_MODE:-host}" = station ]; then
                echo "remote access: this station has recorded no wish for remote access, so nothing registers it. To turn it on, on this machine: smd remote on"
            else
                echo "remote access: this station has recorded no wish for remote access, so nothing registers it. To turn it on, in the decoder VM: smd remote on"
            fi
            return 0 ;;
    esac
    if ! rac_register ensure; then
        last=$(cat "$RAC_RETRY_NOTE" 2>/dev/null)
        if [ "$RAC_FAIL" != "$last" ]; then
            mkdir -p "$(dirname "$RAC_RETRY_NOTE")" 2>/dev/null
            printf '%s\n' "$RAC_FAIL" > "$RAC_RETRY_NOTE" 2>/dev/null
            if [ "${RAC_MODE:-host}" = station ]; then
                echo "remote access: not registered yet: $RAC_FAIL. This machine tries again every 10 minutes (sigmond-rac retry); this line returns only when the reason changes."
            else
                echo "remote access: not registered yet: $RAC_FAIL. This host tries again every 10 minutes; this line returns only when the reason changes."
            fi
        fi
        return 0
    fi
    rm -f "$RAC_RETRY_NOTE"
    echo "remote access: registered as RAC #$(cat "$MARK_DIR/rac-number" 2>/dev/null)"
    if [ "$(head -1 "$MARK_DIR/rac-desired" 2>/dev/null)" = on ]; then
        # The switch disarms the timer once it holds a registration.  Until it
        # has run, the timer stays armed: a switch that fails (its lock is
        # busy) leaves the next try something to do.
        SIGMOND_RAC_BY=timer "$RAC_SWITCH" on
        return 0
    fi
    # The operator holds the tunnel off and the station holds a registration:
    # nothing is left to retry.
    systemctl disable --now sigmond-rac-register.timer >/dev/null 2>&1
    echo "remote access: the operator holds it off, so the tunnel stays down"
    return 0
}

# ── the pairing: the decoder VM asks, this host alone acts ─────────────────
# tasks/plan-remote-access.md section 2.  The operator knows the VM, and this
# host has no keyboard once the install ends.  So the VM holds one ssh key,
# and that key buys one thing: sigmond-rac-switch, with one of its three
# words.  No shell, no forwarding, no other command.
#
# The VM can never create this pairing: the host's half lives in files that
# only root on this host writes.  And the host re-asserts both halves, at
# every boot and whenever its own sshd key changes.  On AC0G-B4 an identity
# restore replaced a host key eight minutes after the wizard had authorized
# the old one, and the fleet's login stayed broken for a week.
RAC_PAIR_USER=sigmond-remote
RAC_PAIR_HOME=/var/lib/sigmond-remote
RAC_PAIR_SUDOERS=/etc/sudoers.d/sigmond-remote
RAC_PAIR_HOSTPUB=/etc/ssh/ssh_host_ed25519_key.pub
RAC_PAIR_LOCK=/run/sigmond/rac-pair.lock
RAC_PAIR_FAIL=""
RAC_PAIR_WARN=""

rac_pair_key_ok(){
    # One ed25519 public key, as "type base64", and not a byte more.  What
    # comes back through the guest agent is data from another machine.  The
    # match covers the whole string, so a second line cannot ride along: in
    # an authorized_keys file a second line would stand as a key of its own,
    # with no restriction on it.
    local LC_ALL=C
    [[ "$1" =~ ^ssh-ed25519\ [A-Za-z0-9+/]{60,100}={0,2}$ ]]
}

rac_have_sudo(){ command -v sudo >/dev/null 2>&1 && command -v visudo >/dev/null 2>&1; }

rac_pair_sudoers(){
    cat <<SUDOEOF
# Written by sigmond-setup --pair-vm (sigmond tasks/plan-remote-access.md).
# The decoder VM holds one ssh key.  That key reaches this account, and this
# account may run one script as root, with no argument.  The script reads the
# requested word (on, off or status) from SSH_ORIGINAL_COMMAND.
# No requiretty line: Debian's sudo never requires a tty unless told to, and
# sudo-rs (Ubuntu 26.04 and later) refuses the whole file over that setting.
Defaults:$RAC_PAIR_USER env_reset
Defaults:$RAC_PAIR_USER env_keep = "SSH_ORIGINAL_COMMAND"
$RAC_PAIR_USER ALL=(root) NOPASSWD: $RAC_SWITCH ""
SUDOEOF
}

rac_pair_authorized_line(){
    # rac_pair_authorized_line <VM address> <VM public key>
    rac_pair_key_ok "$2" || return 1
    printf 'restrict,from="%s",command="sudo -n %s" %s sigmond-rac-switch\n' "$1" "$RAC_SWITCH" "$2"
}

rac_pair_guest_script(){
    # rac_pair_guest_script <host address> <host sshd public key>
    # The script the guest runs.  It travels base64-encoded, and it holds
    # ASCII only: Proxmox sends a guest-agent request with a non-ASCII
    # character short, and the agent can then go deaf.
    #
    # The guest's bash reads this script from a pipe (echo ... | base64 -d |
    # bash), so any command inside that reads stdin takes the rest of the
    # script with it.  Bash reads a whole function before it runs any of it,
    # and main runs with stdin from /dev/null.  `set -e` and `umask 077` stand
    # first inside main: both bind the whole shell either way.
    cat <<GUESTEOF
main(){
    set -e
    umask 077
    D=/etc/sigmond
    M=/etc/update-motd.d
    K=\$D/rac-switch.key
    install -d -m 755 "\$D"
    if [ ! -s "\$K" ] || [ ! -s "\$K.pub" ]; then
        rm -f "\$K" "\$K.pub"
        ssh-keygen -q -t ed25519 -N '' -C sigmond-rac-switch -f "\$K"
    fi
    chown root:root "\$K" "\$K.pub"
    chmod 600 "\$K"
    chmod 644 "\$K.pub"
    printf '%s %s\n' '$1' '$2' > "\$D/rac-switch.known_hosts.new"
    chown root:root "\$D/rac-switch.known_hosts.new"
    chmod 644 "\$D/rac-switch.known_hosts.new"
    mv -f "\$D/rac-switch.known_hosts.new" "\$D/rac-switch.known_hosts"
    if [ -d "\$M" ]; then
        printf '%s\n' '#!/bin/sh' \\
            '# One line on the state of remote access.  Written from the Proxmox host' \\
            '# by sigmond-setup --pair-vm.  Prints nothing where smd lacks the verb.' \\
            'command -v smd >/dev/null 2>&1 && smd remote motd 2>/dev/null' \\
            'exit 0' > "\$M/72-sigmond-remote"
        chmod 755 "\$M/72-sigmond-remote"
    fi
}
main </dev/null
GUESTEOF
}

rac_pair_verify_script(){
    # rac_pair_verify_script <host address>
    # One request from the VM, through sshd and sudo, to the switch.  It also
    # leaves the answer where the VM's login banner reads it.
    # Same shape as the guest script, for the same reason: this one runs ssh,
    # and a real ssh client reads stdin to the end unless it gets -n.  Both
    # protections stand, the function and the -n.
    # The state comes from the first line that begins "Remote access: ", so a
    # warning that ssh prints ahead of the switch's answer costs nothing.  The
    # whole output stays for the failure print.
    cat <<VERIFYEOF
main(){
    D=/etc/sigmond
    C=/var/lib/sigmond/remote-access.json
    out=\$(ssh -n -T -F /dev/null -i "\$D/rac-switch.key" -o BatchMode=yes -o IdentitiesOnly=yes \\
              -o StrictHostKeyChecking=yes -o UserKnownHostsFile="\$D/rac-switch.known_hosts" \\
              -o GlobalKnownHostsFile=/dev/null -o ConnectTimeout=8 -o LogLevel=ERROR \\
              $RAC_PAIR_USER@$1 status 2>&1)
    rc=\$?
    case "\$rc" in 0|3) ;; *) printf '%s\n' "\$out" | tail -3; exit 1 ;; esac
    answer=\$(printf '%s\n' "\$out" | sed -n '/^Remote access: /{p;q;}')
    case "\$answer" in
        "Remote access: on") s=on ;;
        "Remote access: off") s=off ;;
        "Remote access: wanted on, not up") s=down ;;
        *) printf '%s\n' "\$out" | head -3; exit 1 ;;
    esac
    mkdir -p "\$(dirname "\$C")"
    # Off, and the tunnel service runs all the same: the switch says so in its
    # NOTE line, and the login banner must carry it.
    if [ "\$s" = off ] && printf '%s\n' "\$out" | grep -q '^  NOTE: the tunnel service runs all the same\.'; then
        printf '{"state": "%s", "checked_at": "%s", "tunnel_runs": true}\n' "\$s" "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "\$C"
    else
        printf '{"state": "%s", "checked_at": "%s"}\n' "\$s" "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" > "\$C"
    fi
    chmod 644 "\$C"
    exit 0
}
main </dev/null
VERIFYEOF
}

rac_pair_vm(){
    # Pair the decoder VM with this host, or re-assert a pairing that stands.
    # Safe at any time: it writes both halves again from what holds now.
    #   this host's half   the account, its sudoers lines, the VM's public key
    #   the VM's half      its key pair (made in the VM; the private half
    #                      never leaves it), and this host's sshd key as the
    #                      only host that key talks to
    # Returns 0 once a request from the VM has reached the switch script.
    # Returns 2 when another pairing runs at this moment, and does nothing:
    # the timer carries OnBootSec, so arming it long after boot starts the
    # service at once, beside the wizard's own pairing.
    # Otherwise it returns 1 with the reason in RAC_PAIR_FAIL.  RAC_PAIR_WARN
    # holds a warning when the re-assertion units could not start, or when the
    # outcome could not be put on file.
    # Every run that did the work records its outcome (rac_pair_record).  The
    # run that found another one at work records nothing: that one does.
    local rc word=not-paired
    RAC_PAIR_FAIL=""
    RAC_PAIR_WARN=""
    mkdir -p "$(dirname "$RAC_PAIR_LOCK")" 2>/dev/null
    if ! { exec 7>"$RAC_PAIR_LOCK"; } 2>/dev/null; then
        RAC_PAIR_FAIL="cannot open the pairing lock ($RAC_PAIR_LOCK)"
        rc=1
    elif ! flock -n 7; then
        exec 7>&-
        RAC_PAIR_FAIL="another pairing is running"
        return 2
    else
        # `7>&-` on the call keeps the lock with this shell and out of every
        # program the pairing starts (qm, apt-get, systemctl): bash holds the
        # lock in a copy no child inherits.  A child left behind then holds no
        # lock after this shell has gone, and the next pairing can run.
        rac_pair_locked 7>&-; rc=$?
    fi
    [ "$rc" = 0 ] && word=paired
    if ! rac_pair_record "$word" "$RAC_PAIR_FAIL"; then
        RAC_PAIR_WARN="${RAC_PAIR_WARN:+$RAC_PAIR_WARN; }could not record the pairing's outcome in $MARK_DIR/rac-pairing; the console panel reads that file to choose the instruction it prints"
    fi
    exec 7>&-
    return $rc
}

rac_pair_record(){
    # rac_pair_record paired | not-paired <reason>
    # One line in $MARK_DIR/rac-pairing, the outcome of the last pairing:
    #     paired <UTC>          or          not-paired <UTC> <reason>
    # The console panel reads the first word: it names the decoder VM's
    # command (smd remote ...) only where a pairing stands, and the host's own
    # switch everywhere else.  pm-align --status prints the line.  The reason
    # stays on one line of printable ASCII, 200 characters at most.
    local f="$MARK_DIR/rac-pairing" line why
    line="$1 $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    if [ "$1" != paired ]; then
        why=$(printf '%s' "${2:-}" | LC_ALL=C tr '\n\r\t' '   ' | LC_ALL=C tr -cd '\040-\176' | cut -c1-200)
        line="$line $why"
    fi
    if { mkdir -p "$MARK_DIR" && printf '%s\n' "$line" > "$f.new" && chmod 644 "$f.new" \
         && mv -f "$f.new" "$f"; } 2>/dev/null; then
        return 0
    fi
    rm -f "$f.new" 2>/dev/null
    return 1
}

rac_pair_locked(){
    local pm vm hostkey vmkey line tmp i
    # The units first.  A pairing that fails here must try again by itself:
    # a host with no keyboard cannot wait for an operator.  A station whose
    # guest agent stood deaf at install pairs at the next boot, or in six
    # hours, without anyone.
    if ! rac_install_host_files; then
        RAC_PAIR_FAIL="could not install the remote-access files on this host (the switch or its units)"
        return 1
    fi
    # The private link is vmbr1's /29 (a /30 on hosts installed before
    # 2026-11): this host holds its first address and the decoder VM the next
    # one.  Read that bridge first.  A host can carry another /30 (a WireGuard
    # link, a point-to-point uplink) and `ip` may list it first; "the first /30
    # on this host" would then name a machine that is not the VM.  So the VM's
    # address follows from the bridge's here, unless SIGMOND_MGMT_VM names it.
    # Only a host whose vmbr1 carries neither falls back to the first /30 it
    # has, and to mgmt_vm_ip.  Never a /29 off vmbr1: the CLAT's is one.
    pm=$(ip -4 -o addr show dev vmbr1 2>/dev/null | awk '$4 ~ /\/(29|30)$/ {split($4,p,"/"); print p[1]; exit}')
    if [ -n "$pm" ] && [ -z "${SIGMOND_MGMT_VM:-}" ]; then
        vm=$(awk -v ip="$pm" 'BEGIN{n=split(ip,o,"."); printf "%s.%s.%s.%d\n",o[1],o[2],o[3],o[4]+1}')
    else
        vm=$(mgmt_vm_ip)
        [ -n "$pm" ] || pm=$(ip -4 -o addr show 2>/dev/null | awk '$4 ~ /\/30$/ {split($4,p,"/"); print p[1]; exit}')
    fi
    if [ -z "$pm" ]; then
        RAC_PAIR_FAIL="this host has no private link to its decoder VM (no /30 address)"
        return 1
    fi
    hostkey=$(awk '{print $1" "$2; exit}' "$RAC_PAIR_HOSTPUB" 2>/dev/null)
    if ! rac_pair_key_ok "$hostkey"; then
        RAC_PAIR_FAIL="cannot read this host's sshd key ($RAC_PAIR_HOSTPUB)"
        return 1
    fi
    # Armed before every step that can fail by chance (the guest agent, sudo, the
    # account, the guest script, the proof), and after the two checks above, which
    # fail by structure: a host with no /30 link or no sshd key can never pair, and
    # would run a unit that fails at every boot and every six hours.
    if ! systemctl enable --now sigmond-rac-pair.timer sigmond-rac-pair.path >/dev/null 2>&1; then
        RAC_PAIR_WARN="the pairing's re-assertion units did not start (systemctl enable --now failed)"
    fi
    # Each ping under a timeout: on a channel gone stale `qm agent ping` can
    # hang, and this run would then sit on the pairing's lock.
    for i in 1 2 3 4 5 6 7 8 9 10 11 12; do
        timeout 10 qm agent "$VMID" ping >/dev/null 2>&1 </dev/null && break
        # One reset after the first silent ping: an agent that stands deaf
        # hears again at once, and this run need not fail over it.
        if [ "$i" = 1 ] && qga_reset "$VMID"; then
            qga_note_reset pairing
            continue
        fi
        if [ "$i" = 12 ]; then
            RAC_PAIR_FAIL="the guest agent in VM $VMID does not answer"
            return 1
        fi
        sleep 5
    done
    # Stock Proxmox carries no sudo.  A v3.71 install brings it on the stick;
    # a station installed earlier fetches it here, once.
    if ! rac_have_sudo; then
        say "this host has no sudo; installing it (the pairing account needs its one sudoers line)"
        timeout 120 apt-get -qq update >>"$LOG" 2>&1
        DEBIAN_FRONTEND=noninteractive timeout 300 apt-get -y -qq install sudo >>"$LOG" 2>&1
        if ! rac_have_sudo; then
            RAC_PAIR_FAIL="this host has no sudo and could not install it; run: apt-get install sudo, then: sigmond-setup --pair-vm"
            return 1
        fi
    fi

    # This host's half, part one: an account that can do one thing.
    if ! id "$RAC_PAIR_USER" >/dev/null 2>&1 \
       && ! useradd --system --home-dir "$RAC_PAIR_HOME" --shell /bin/sh "$RAC_PAIR_USER"; then
        RAC_PAIR_FAIL="could not create the account $RAC_PAIR_USER"
        return 1
    fi
    # No password that could ever match, and a shell sshd can run the forced
    # command with.  Root owns the home and its .ssh: an account that owns the
    # file with its key could change its own key.
    if ! { usermod -p '*' -s /bin/sh "$RAC_PAIR_USER" >/dev/null 2>&1 \
           && install -d -m 755 "$RAC_PAIR_HOME" "$RAC_PAIR_HOME/.ssh" \
           && chown root:root "$RAC_PAIR_HOME" "$RAC_PAIR_HOME/.ssh"; }; then
        RAC_PAIR_FAIL="could not prepare $RAC_PAIR_HOME for the account (root must own it)"
        return 1
    fi
    # sudo skips a file whose name holds a dot, so the candidate cannot take
    # effect before visudo has passed it.
    tmp="$RAC_PAIR_SUDOERS.new"
    if ! { rac_pair_sudoers > "$tmp" && chmod 440 "$tmp" \
           && visudo -c -q -f "$tmp" >/dev/null 2>&1 && mv -f "$tmp" "$RAC_PAIR_SUDOERS"; }; then
        rm -f "$tmp"
        RAC_PAIR_FAIL="could not install the sudoers lines ($RAC_PAIR_SUDOERS)"
        return 1
    fi

    # The VM's half.
    if ! gexec 60 "echo $(rac_pair_guest_script "$pm" "$hostkey" | base64 -w0) | base64 -d | bash"; then
        RAC_PAIR_FAIL="could not write the pairing into VM $VMID (see $LOG)"
        return 1
    fi
    # The line that starts with the key type: a guest profile script may print
    # a line of its own ahead of the key.
    vmkey=$(guest_out 20 "cat /etc/sigmond/rac-switch.key.pub" | awk '$1=="ssh-ed25519"{print $1" "$2; exit}')
    if ! line=$(rac_pair_authorized_line "$vm" "$vmkey"); then
        RAC_PAIR_FAIL="VM $VMID returned no usable public key"
        return 1
    fi

    # This host's half, part two: that one key, in a file the account cannot
    # write.
    tmp="$RAC_PAIR_HOME/.ssh/authorized_keys.new"
    if ! { printf '%s\n' "$line" > "$tmp" && chown root:root "$tmp" && chmod 644 "$tmp" \
           && mv -f "$tmp" "$RAC_PAIR_HOME/.ssh/authorized_keys"; }; then
        rm -f "$tmp"
        RAC_PAIR_FAIL="could not write $RAC_PAIR_HOME/.ssh/authorized_keys"
        return 1
    fi

    # Prove it.
    if ! gexec 60 "echo $(rac_pair_verify_script "$pm" | base64 -w0) | base64 -d | bash"; then
        RAC_PAIR_FAIL="both halves stand on disk, but a request from the VM did not reach the switch (see $LOG)"
        return 1
    fi
    return 0
}

# ── time source ────────────────────────────────────────────────────────────
# Measured on AI6VN during the v3.83 bring-up (2026-10-29), on the odroid
# NAT64 gateway: the station reached ~30 distinct public NTP servers, from
# three pools at once -- pool.ntp.org, 2.debian.pool.ntp.org (the distro
# default, never touched by anything of ours), plus Google, Cloudflare and
# five NIST hosts.  Nothing in sigmond or the appliance had ever written an
# NTP line; that set is simply what Debian ships.
#
# Thirty destinations is thirty firewall exceptions at a site that grants them
# one at a time, and at South Pole the link may not carry public NTP at all.
# So: a local server when there is one, and otherwise a POOL CAPPED to four
# sources -- chrony's own `maxsources`, which is exactly this knob.
#
# ⚠ This is the PRE-FUSION clock only.  On a station with hf-timestd, chrony
# is disciplined from the fusion registration and these sources stop
# mattering (docs/design/MEASUREMENT_MODEL.md).  They still matter on the PM,
# which has no fusion, and in the VM before hf-timestd is up.
NTP_LOCAL=""
NTP_PUBLIC_POOL="pool.ntp.org"
NTP_MAXSOURCES=4

# DHCP option 42, as dhclient and systemd-networkd each record it.  Detection
# only -- the operator always sees it and can override.
ntp_from_dhcp() {
    local s=""
    s=$(sed -n 's/.*option ntp-servers \([^;]*\);.*/\1/p' \
        /var/lib/dhcp/dhclient*.leases 2>/dev/null | tail -1 | tr -d ' ')
    [ -n "$s" ] || s=$(sed -n 's/^NTP=//p' /run/systemd/netif/leases/* 2>/dev/null \
        | tail -1 | tr -d ' ')
    printf '%s' "$s" | cut -d, -f1
}

# ntp_scan_lan -> "ip stratum refid" per stratum-1 NTP server on the uplink's
# IPv4 subnet, the default gateway first.  DHCP option 42 is rarely set, so when
# DHCP is silent the wizard asks the LAN directly: one NTP client packet to
# every host, then 2 s for answers.  Measured on a /24, 2026-11-10: 2.06 s.
# Subnets wider than /22 are swept as the /22 around this host so the cost
# stays bounded (1022 probes).
# Only stratum 1 counts: a LAN GPS+PPS server can become T4, while a router
# serving stratum 2 or 3 adds nothing the public pool lacks -- and taking it
# would make one unvetted box the only time source on both planes.  An
# unsynchronised server (leap 3) is dropped too, and so is a reply from an
# address not probed or one whose origin timestamp does not echo the
# request's random transmit timestamp.  Prints nothing on an
# IPv6-only uplink.
ntp_scan_lan() {
    command -v python3 >/dev/null 2>&1 || return 0
    python3 - <<'NTPSCANEOF' 2>/dev/null
import ipaddress, os, socket, subprocess, time
r = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True).stdout.split()
if "dev" not in r: raise SystemExit
iface = r[r.index("dev") + 1]
gw = r[r.index("via") + 1] if "via" in r else None
a = subprocess.run(["ip", "-4", "-o", "addr", "show", iface], capture_output=True, text=True).stdout.split()
if "inet" not in a: raise SystemExit
me = ipaddress.ip_interface(a[a.index("inet") + 1])
net = me.network if me.network.prefixlen >= 22 else ipaddress.ip_network(f"{me.ip}/22", strict=False)
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.setblocking(False)
# version 4, mode 3 (client); a random transmit timestamp (bytes 40-47) that
# a real reply echoes as its origin timestamp (bytes 24-31)
xmt = os.urandom(8)
pkt = b"\x23" + b"\0" * 39 + xmt
probed = {}                         # address -> wall time the request left
t0 = time.monotonic()
for h in net.hosts():
    if h == me.ip: continue
    for _ in range(3):
        try: s.sendto(pkt, (str(h), 123)); probed[str(h)] = time.time(); break
        except BlockingIOError: time.sleep(0.002)
        except OSError: break
found = {}
while time.monotonic() - t0 < 2.0:
    try: data, (ip, _) = s.recvfrom(512)
    except BlockingIOError: time.sleep(0.02); continue
    except OSError: continue
    if ip not in probed or len(data) < 48 or data[0] & 7 != 4 or data[0] >> 6 == 3 or data[1] != 1: continue
    if data[24:32] != xmt: continue    # not an answer to our request
    t4 = time.time()
    refid = "".join(c for c in data[12:16].decode("ascii", "replace").strip("\0") if c.isalnum()) or "?"
    # offset = ((T2 - T1) + (T3 - T4)) / 2, the server's receive and transmit
    # times (bytes 32-39, 40-47) against this host's send and receive times
    def ntp_ts(b):
        sec, frac = int.from_bytes(b[:4], "big"), int.from_bytes(b[4:], "big")
        return sec - 2208988800 + frac / 2**32 if sec else None
    t2, t3 = ntp_ts(data[32:40]), ntp_ts(data[40:48])
    off = "?"
    if t2 is not None and t3 is not None:
        o = ((t2 - probed[ip]) + (t3 - t4)) / 2
        if abs(o) < 86400: off = "%+.1fms" % (o * 1000)
    found[ip] = (data[1], refid, off)
print(f"# {net}")
for ip in sorted(found, key=lambda x: (x != gw, found[x][0], ipaddress.ip_address(x))):
    print(ip, found[ip][0], found[ip][1], found[ip][2], "gateway" if ip == gw else "")
NTPSCANEOF
}

ask_ntp() {
    local detected="" scan="" net="" _ip _st _ref _off _gw _where
    detected=$(ntp_from_dhcp)
    echo ""
    echo "  Time source, before this station's own timing comes up."
    echo "  A site with its own NTP server should use it and nothing else:"
    echo "  every public server is one more firewall exception, and on a"
    echo "  constrained link (South Pole) public NTP may not be reachable."
    if [ -n "$detected" ]; then
        echo "  DHCP on this network offers: $detected"
    else
        echo "  DHCP on this network does not name an NTP server (most don't)."
        echo "  Looking for a stratum-1 (GPS) time server on the local network (~2 s)..."
        scan=$(ntp_scan_lan)
        net=$(printf '%s\n' "$scan" | sed -n 's/^# //p')
        scan=$(printf '%s\n' "$scan" | grep -v '^#' | grep .)
        if [ -n "$scan" ]; then
            echo "  Found stratum-1 NTP on ${net:-this network}:"
            while read -r _ip _st _ref _off _gw; do
                _where=""; [ "$_gw" = gateway ] && _where=" — your router (default gateway)"
                echo "    $_ip  stratum $_st, synced to $_ref, offset $_off$_where"
            done <<EOF
$(printf '%s\n' "$scan" | head -5)
EOF
            detected=$(printf '%s\n' "$scan" | awk 'NR==1{print $1}')
            echo "  Using $detected unless you name another."
        else
            echo "  No stratum-1 time server answered on ${net:-this network}."
            echo "  If your site has a GPS time server the scan cannot reach, or"
            echo "  a policy names one NTP server, enter its address.  Enter"
            echo "  alone uses $NTP_PUBLIC_POOL."
        fi
    fi
    if [ -n "$detected" ]; then
        rd -r -p "Local NTP server (host or IP; Enter = $detected, 'none' = public pool) [$detected]: " NTP_LOCAL
    else
        rd -r -p "Local NTP server (host or IP; Enter = public pool): " NTP_LOCAL
    fi
    NTP_LOCAL="${NTP_LOCAL:-$detected}"
    case "$NTP_LOCAL" in none|None|NONE) NTP_LOCAL="" ;; esac
    NTP_LOCAL=$(printf '%s' "$NTP_LOCAL" | tr -cd 'A-Za-z0-9.:_-')
    if [ -n "$NTP_LOCAL" ]; then
        echo "  → $NTP_LOCAL only. No public NTP."
    else
        echo "  → $NTP_PUBLIC_POOL, capped at $NTP_MAXSOURCES sources (not the ~30 a"
        echo "    stock install reaches)."
    fi
    ask_lan_extras "$scan"
}

# ask_lan_extras <scan>: the LAN stratum-1 servers and GNSS stream the decoder
# VM's site-timing used to wire on its own.  Since 2026-11-15 it wires only
# what the operator trusts (/etc/sigmond/lan-trust.toml in the VM) and logs
# the rest as offers with the command that accepts them.  The operator is
# here now, so the wizard shows each candidate and asks once for each.
# ⛔ Default NO: a LAN reply is unauthenticated, so Enter adopts nothing
# (security review, 2026-11-15).  Only a typed yes is recorded, in the VM,
# once site-timing is installed (lan_trust_record).  The server the operator
# chose or typed above (NTP_LOCAL, also `sigmond-setup --ntp`) needs no
# question: the operator named it.
# ⛔ Only on a tty: a prompt on piped stdin eats the next answer (the
# 2026-08-11 nested-test hunt).  Unattended, nothing is adopted, and
# site-timing logs the offers in the VM's journal.
NTP_LAN_TRUST=""
GNSS_TRUST=""
ask_lan_extras() {
    local scan="${1:-}" _line _ip _st _ref _off _gw _a _g _gp
    local -a _cands=()
    [ -t 0 ] || return 0
    [ -n "$scan" ] || scan=$(ntp_scan_lan | grep -v '^#' | grep .)
    # Collected first, asked after: a question inside `while read ... <<EOF`
    # would read its answer from the scan, not the operator.
    mapfile -t _cands <<<"$scan"
    for _line in "${_cands[@]}"; do
        read -r _ip _st _ref _off _gw <<<"$_line"
        [ -n "$_ip" ] && [ "$_ip" != "$NTP_LOCAL" ] || continue
        echo "  Also answering: stratum-$_st NTP at $_ip, synced to $_ref, offset ${_off:-?} from this host."
        rd -r -p "  Add $_ip as a further time source? It is not authenticated. [y/N]: " _a
        case "${_a:-n}" in [Yy]*) NTP_LAN_TRUST="$NTP_LAN_TRUST $_ip" ;; esac
    done
    NTP_LAN_TRUST="${NTP_LAN_TRUST# }"
    echo "  Looking for a GNSS receiver streaming UBX or RTCM3 on port 9000 (~5 s)..."
    _g=$(gnss_scan_lan | head -1)
    if [ -n "$_g" ]; then
        read -r _ip _gp <<<"$_g"
        echo "  Found a GNSS stream at $_ip:9000 ($_gp); it would feed the ionosphere (VTEC) product."
        rd -r -p "  Use the stream at $_ip:9000 ($_gp)? It is not authenticated. [y/N]: " _a
        case "${_a:-n}" in [Yy]*) GNSS_TRUST="$_ip" ;; esac
    fi
}

# gnss_scan_lan -> "ip UBX|RTCM3" per host on the uplink's IPv4 subnet (the
# /22 around this host when wider) that streams u-blox UBX or two back-to-back
# RTCM3 frames on TCP 9000 -- the same test site-timing applies.
gnss_scan_lan() {
    command -v python3 >/dev/null 2>&1 || return 0
    python3 - <<'GNSSSCANEOF' 2>/dev/null
import concurrent.futures, ipaddress, socket, subprocess
r = subprocess.run(["ip", "-4", "route", "show", "default"], capture_output=True, text=True).stdout.split()
if "dev" not in r: raise SystemExit
iface = r[r.index("dev") + 1]
a = subprocess.run(["ip", "-4", "-o", "addr", "show", iface], capture_output=True, text=True).stdout.split()
if "inet" not in a: raise SystemExit
me = ipaddress.ip_interface(a[a.index("inet") + 1])
net = me.network if me.network.prefixlen >= 22 else ipaddress.ip_network(f"{me.ip}/22", strict=False)
def probe(ip):
    try:
        s = socket.create_connection((str(ip), 9000), timeout=1); s.settimeout(2)
        d = b""
        try:
            while len(d) < 2048:
                b = s.recv(2048)
                if not b: break
                d += b
        except socket.timeout: pass
        s.close()
    except OSError:
        return None
    if b"\xb5\x62" in d: return f"{ip} UBX"
    for i in range(len(d) - 3):
        if d[i] == 0xD3 and d[i + 1] & 0xFC == 0:
            n = ((d[i + 1] & 0x03) << 8) | d[i + 2]
            j = i + 3 + n + 3
            if j + 1 < len(d) and d[j] == 0xD3 and d[j + 1] & 0xFC == 0:
                return f"{ip} RTCM3"
    return None
with concurrent.futures.ThreadPoolExecutor(128) as ex:
    for res in ex.map(probe, [h for h in net.hosts() if h != me.ip]):
        if res: print(res)
GNSSSCANEOF
}

# lan_trust_record: write the operator's yes from ask_lan_extras into the VM's
# trust record.  Record only (--no-run): bring-up runs site-timing later,
# once hf-timestd's config exists.  A VM whose site-timing predates the trust
# record wires whatever answers on its own, so nothing needs recording there.
lan_trust_record() {
    local ip
    [ -n "$NTP_LAN_TRUST$GNSS_TRUST" ] || return 0
    gexec 15 "grep -q -- --trust-ntp /usr/local/sbin/sigmond-site-timing" || return 0
    for ip in $NTP_LAN_TRUST; do
        gexec 30 "/usr/local/sbin/sigmond-site-timing --trust-ntp $ip --no-run" \
            && say "LAN NTP server $ip trusted in the VM" \
            || say "WARN: could not record LAN NTP server $ip in the VM -- sudo sigmond-site-timing --trust-ntp $ip"
    done
    if [ -n "$GNSS_TRUST" ]; then
        gexec 30 "/usr/local/sbin/sigmond-site-timing --trust-gnss $GNSS_TRUST --no-run" \
            && say "GNSS stream $GNSS_TRUST trusted in the VM" \
            || say "WARN: could not record GNSS stream $GNSS_TRUST in the VM -- sudo sigmond-site-timing --trust-gnss $GNSS_TRUST"
    fi
}

# The drop-in both planes get.  One place, so the PM and the VM cannot drift.
ntp_dropin_body() {
    echo "# Written by the Sigmond first-boot wizard -- do not edit by hand."
    echo "# Change it with: sigmond-setup --ntp <host-or-IP|none>"
    if [ -n "$NTP_LOCAL" ]; then
        echo "server $NTP_LOCAL iburst"
    else
        echo "pool $NTP_PUBLIC_POOL iburst maxsources $NTP_MAXSOURCES"
    fi
}

# Shell for "silence the distro's own pool/server lines, then drop ours in".
# Emitted as a script so the identical text can run here and inside the VM.
ntp_apply_script() {
    cat <<'NTPAPPLYEOF'
set -u
CONF=/etc/chrony/chrony.conf
DIR=/etc/chrony/conf.d
DROPIN=$DIR/10-sigmond-ntp.conf
MARK='# sigmond: superseded by conf.d/10-sigmond-ntp.conf'
BACKUPS=/root/chrony-backups
[ -f "$CONF" ] || { echo "no $CONF"; exit 0; }
mkdir -p "$DIR" "$BACKUPS"
# ⛔ The backup goes OUTSIDE the config directory.  chrony reads every *.conf
# in conf.d, so a .bak left there would be LOADED -- the same mistake that
# broke dnsmasq on this appliance on 2026-10-28.
if ! grep -q "^$MARK" "$CONF"; then
    cp -a "$CONF" "$BACKUPS/chrony.conf.$(date -u +%Y%m%dT%H%M%SZ)"
fi
# Comment out the distro's own time sources, once, reversibly.
# ⛔ delimiter is @, not | -- the alternation below contains a pipe.
sed -i -E "s@^([[:space:]]*(pool|server)[[:space:]]+.*)\$@$MARK\n#\1@" "$CONF"
# Idempotent: a second run must not re-comment what it already commented.
awk -v m="$MARK" '
  $0==m { if (seen[NR-1]) next; }
  { print }
' "$CONF" > "$CONF.new" && mv "$CONF.new" "$CONF"
# chrony must actually read conf.d; older configs have no confdir line.
grep -qE "^[[:space:]]*confdir[[:space:]]+$DIR" "$CONF" || echo "confdir $DIR" >> "$CONF"
NTPAPPLYEOF
}

# ntp_normalize <answer> -> the server to use ("" = none); 1 when unusable.
# An answer carrying anything but a host name's or an address's characters is
# refused, not stripped: "10.0.0.1; rm -rf /" names no server anyone typed.
ntp_normalize() {
    [ -n "${1:-}" ] || return 1
    case "$1" in none|None|NONE) return 0 ;; esac
    [ "$(printf '%s' "$1" | tr -cd 'A-Za-z0-9.:_-')" = "$1" ] || return 1
    printf '%s' "$1"
}

# Both planes, from one generated script, so the PM and the VM cannot drift.
# The PM is where most of the public NTP traffic came from (it has no fusion
# and runs stock Debian chrony), so a VM-only change would leave every one of
# those destinations in place.
ntp_apply_both_planes() {
    local f rc=0
    f=$(mktemp) || return 1
    {
        ntp_apply_script
        echo "mkdir -p /etc/chrony/conf.d"
        echo "cat > /etc/chrony/conf.d/10-sigmond-ntp.conf <<'SIGNTPEOF'"
        ntp_dropin_body
        echo "SIGNTPEOF"
        echo "systemctl try-restart chrony chronyd 2>/dev/null; true"
    } > "$f"
    sh "$f" >>"$LOG" 2>&1 \
        && say "host time source set" \
        || { say "WARN: could not set the host time source (see $LOG)"; rc=1; }
    gexec 60 "$(cat "$f")" \
        && say "VM time source set" \
        || { say "WARN: could not set the VM time source -- rerun in the VM"; rc=1; }
    rm -f "$f"
    return $rc
}

# ── station role: full, or radiod-only ──────────────────────────────────────
# A radiod-only station runs radiod and nothing else: it publishes the SDR's
# streams on the LAN, and a decoder host elsewhere decodes them.  The wizard
# records the role (site-profile `profile = "radiod-only"`, the VM's
# /etc/sigmond/station-role, and $MARK_DIR/station-role on this host) and
# skips every question only a decoder needs.
#
# --role X (or --role=X) answers the question, as SIGMOND_ROLE does for an
# unattended run; the flag wins.  With neither, the question is asked, and its
# default is the role this host recorded last, so --reconfigure keeps it (the
# rac-profile pattern); a host with no record asks the VM
# (station_role_vm_default, once the guest agent answers).
#
# station_role_init only takes --role out of the arguments (the rest are left
# in WIZ_ARGS) and runs for every subcommand.  station_role_check validates,
# and runs on the configure flow alone: a stray SIGMOND_ROLE must never stop
# --rac-retry or --rac-register.  It returns 2 on an unknown role.
station_role_init() {
    STATION_ROLE_GIVEN=""; STATION_ROLE_FROM=""
    WIZ_ARGS=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --role)   STATION_ROLE_GIVEN="${2:-}"; STATION_ROLE_FROM="--role"; shift; [ $# -gt 0 ] && shift ;;
            --role=*) STATION_ROLE_GIVEN="${1#--role=}"; STATION_ROLE_FROM="--role"; shift ;;
            *)        WIZ_ARGS+=("$1"); shift ;;
        esac
    done
    if [ -z "$STATION_ROLE_FROM" ] && [ -n "${SIGMOND_ROLE:-}" ]; then
        STATION_ROLE_GIVEN="$SIGMOND_ROLE"; STATION_ROLE_FROM="SIGMOND_ROLE"
    fi
    return 0
}
station_role_check() {
    STATION_ROLE_HOST_RECORD=0
    if [ -n "$STATION_ROLE_FROM" ]; then
        case "$STATION_ROLE_GIVEN" in
            full|radiod-only) STATION_ROLE="$STATION_ROLE_GIVEN"; STATION_ROLE_ASK=0; return 0 ;;
        esac
        say "refused: $STATION_ROLE_FROM '$STATION_ROLE_GIVEN' is not a station role (full or radiod-only)"
        return 2
    fi
    STATION_ROLE_ASK=1
    [ -e "$MARK_DIR/station-role" ] && STATION_ROLE_HOST_RECORD=1
    STATION_ROLE=$(cat "$MARK_DIR/station-role" 2>/dev/null)
    [ "$STATION_ROLE" = radiod-only ] || STATION_ROLE=full
    return 0
}
# A host with no record of its own (a station set up before the role existed,
# or made radiod-only by hand in the VM) takes the VM's own
# /etc/sigmond/station-role as the default.  Anything but radiod-only is full.
station_role_vm_default() {
    [ "$STATION_ROLE_ASK" = 1 ] && [ "$STATION_ROLE_HOST_RECORD" = 0 ] || return 0
    local _vm
    _vm=$(guest_out 15 "cat /etc/sigmond/station-role 2>/dev/null" | tr -d '[:space:]')
    [ "$_vm" = radiod-only ] && STATION_ROLE=radiod-only
    return 0
}
# ⛔ RADIOD-ONLY IS REFUSED ON THE APPLIANCE, FOR NOW.  The appliance's
# decoder VM reaches the LAN only through the host-only link (vmbr1), so a
# radiod in it cannot publish to a decoder on another machine.  Whichever way
# the role was chosen (the question, --role, SIGMOND_ROLE), the wizard says so
# and exits non-zero before it writes anything.  The role plumbing below (no
# reporter or PSWS question, the radiod-only site profile, the VM gate, the
# role records) stays, unreachable past this refusal, for when the VM can
# publish.
radiod_only_appliance_refusal() {
    [ "${STATION_ROLE:-full}" = radiod-only ] || return 0
    say "refused: \"radiod only\" is not available on the appliance yet."
    say "  The appliance's decoder VM has only the host-only link to the host, so"
    say "  its radiod cannot publish to a decoder on another machine."
    say "  To build a radiod-only station, install Sigmond on plain Debian (bare"
    say "  metal) and run: smd bringup radiod-only"
    say "  See docs/operator/radiod-only.md, \"Bare metal\".  Nothing was written."
    return 1
}
station_role_init "$@"
set -- ${WIZ_ARGS[@]+"${WIZ_ARGS[@]}"}

# ── RAC on/off switches (no wizard rerun needed) ────────────────────────────
# Library mode: a caller that sources this file for its functions stops here.
[ "${SIGMOND_WIZARD_AS_LIB:-0}" = 1 ] && return 0
case "${1:-}" in
    --rac-register)
        # Registration alone.  No question, no decoder VM, and no start:
        # this branch exits before the wizard waits for anything.
        # On a registered host it also brings the ka9q-web channels up to
        # date with the VM's radiods, keeping the RAC number and ports.
        if rac_register refresh; then
            say "registered: RAC #$(cat "$MARK_DIR/rac-number" 2>/dev/null) via $(cat "$MARK_DIR/rac-tier" 2>/dev/null)"
            exit 0
        fi
        say "not registered: $RAC_FAIL"
        exit 1;;
    --rac-retry)
        rac_retry
        exit 0;;
    --ntp)
        # Name the site's time source after install (2026-10-31).  A station
        # installed before v3.84 never saw the question, and a full wizard
        # rerun on a station in service is out of the question.  Same
        # drop-in on both planes as the wizard writes; then
        # sigmond-site-timing in the VM, which declares a LAN stratum-1
        # server to hf-timestd as T4 once chrony itself vouches for it.
        if [ -z "${2:-}" ]; then
            echo "usage: sigmond-setup --ntp <host-or-IP|none>"
            echo "now:   $(grep -hE '^(server|pool)[[:space:]]' /etc/chrony/conf.d/10-sigmond-ntp.conf 2>/dev/null || echo 'not set by sigmond (distro default)')"
            _d=$(ntp_from_dhcp); echo "DHCP offers: ${_d:-nothing}"
            exit 0
        fi
        if ! NTP_LOCAL=$(ntp_normalize "$2"); then
            say "refused: '$2' is not a host name or address (or: none)"
            exit 2
        fi
        say "setting the time source (${NTP_LOCAL:-$NTP_PUBLIC_POOL, max $NTP_MAXSOURCES})..."
        ntp_apply_both_planes || exit 1
        if gexec 300 "[ -x /usr/local/sbin/sigmond-site-timing ] && /usr/local/sbin/sigmond-site-timing; true"; then
            say "site timing rerun in the VM"
        else
            say "WARN: site timing rerun failed -- check journal -t sigmond-site-timing in the VM"
        fi
        [ -n "$NTP_LOCAL" ] && say "a LAN stratum-1 server becomes T4 once chrony selects it; chrony needs minutes, and the next smd align retries"
        exit 0;;
    --pair-vm)
        # Pair the decoder VM with this host, or re-assert the pairing.  A
        # station installed before v3.71 runs this once, by hand or through
        # pm-align.  sigmond-rac-pair runs it after every boot and whenever
        # this host's sshd key changes.
        rac_pair_vm; _prc=$?
        [ -n "$RAC_PAIR_WARN" ] && say "WARN: $RAC_PAIR_WARN"
        if [ "$_prc" = 0 ]; then
            say "paired: the decoder VM can run smd remote on, smd remote off and smd remote status"
            exit 0
        fi
        if [ "$_prc" = 2 ]; then
            # The pairing that holds the lock does the work.
            say "another pairing is running; nothing done"
            exit 0
        fi
        say "NOT paired: $RAC_PAIR_FAIL"
        exit 1;;
    --rac-off|--rac-on)
        # One switch.  These two spellings from before v3.71 run the script
        # that `smd remote` reaches from the decoder VM.  The host files are
        # written afresh first.  Where that fails (a full disk) and a switch
        # stands at its path, that switch runs all the same: an owner must be
        # able to close the station, as `--rac-off` could before v3.71.
        if ! rac_install_host_files; then
            if [ ! -x "$RAC_SWITCH" ]; then
                say "could not install the remote-access files on this host (the switch or its units)"
                exit 1
            fi
            say "WARN: could not refresh the remote-access files on this host (the switch or its units); running the switch that stands"
        fi
        exec "$RAC_SWITCH" "${1#--rac-}";;
    --rac-upgrade)
        # rob 2026-08-09: a station that had to settle for a lower tier should
        # be able to climb once a better gateway comes up, without a rebuild.
        # This probes the ladder top-down and only acts if something strictly
        # better than the current tier answers.
        CUR=$(cat "$MARK_DIR/rac-tier" 2>/dev/null || echo "(none)")
        echo "current RAC tier: $CUR"
        echo "probing the ladder, best first:"
        BEST=""; BEST_LBL=""
        while IFS='|' read -r _l _c _r _t _p; do
            [ -n "$_c" ] || continue
            # a tier is up iff its frps TUNNEL port answers (35736 TLS /
            # 35735 legacy); the registrar is shared and proves nothing
            if timeout 5 bash -c "exec 3<>/dev/tcp/$_c/$_p" 2>/dev/null; then
                echo "  $_l — ANSWERS ($_c:$_p)"
                [ -z "$BEST" ] && { BEST="$_r"; BEST_LBL="$_l"; }
            else
                echo "  $_l — no answer ($_c:$_p)"
            fi
        done <<TIEREOF
$RAC_TIERS
TIEREOF
        if [ -z "$BEST" ]; then
            echo "no gateway tier is reachable right now — nothing to do."
            exit 1
        fi
        if [ "$BEST_LBL" = "$CUR" ]; then
            echo "already on the best tier that answers ($CUR) — nothing to do."
            exit 0
        fi
        echo ""
        echo "a better tier is available: $BEST_LBL  (currently $CUR)"
        echo "re-registering re-runs the setup questions; the RAC number is sticky,"
        echo "so the station keeps its assigned channels."
        rd -r -p "upgrade now? [y/N] " _u
        case "${_u:-N}" in
            [Yy]*) exec "$0" --reconfigure ;;
            *) echo "left on $CUR; run this again any time." ; exit 0 ;;
        esac
        ;;
esac

if [ -e "$CONF_MARK" ] && [ "${1:-}" != "--reconfigure" ]; then
    say "already configured ($(cat "$CONF_MARK")). Run 'sigmond-setup --reconfigure' to redo."
    exit 0
fi
station_role_check || exit 2
# A role given up front (--role, SIGMOND_ROLE) is refused here, before the VM
# is waited for; one chosen at the question is refused right after it.
[ "$STATION_ROLE_ASK" = 1 ] || radiod_only_appliance_refusal || exit 1

# Ctrl-C is the observed trigger for the stale-channel fault below, so leave
# the operator knowing both that nothing was applied and that the next run may
# have to clear the channel (it now does that itself).
trap 'echo; say "interrupted — nothing was applied. Rerun: sigmond-setup --reconfigure"; exit 130' INT

# ── wait for decoder VM + guest agent ───────────────────────────────────────
say "waiting for decoder VM $VMID and its guest agent..."
# </dev/null on every qm call: qm inherits our stdin and can slurp piped
# answers — one stolen line desynced every later prompt (nested test,
# 2026-08-11: nine grid rejections = exactly one line short).
# Say something while waiting.  This loop can run five minutes, and printing
# nothing for five minutes is indistinguishable from a hang — which is exactly
# how it was reported (rob, 2026-09-29).  A wait that names what it is waiting
# for, and counts, is a wait; a silent one is a bug report.
if ! qm status "$VMID" >/dev/null 2>&1 </dev/null; then
    say "  VM $VMID does not exist on this host. Known VMs:"
    qm list 2>/dev/null </dev/null | sed 's/^/    /'
    say "  If the decoder VM has a different id, rerun as:"
    say "      SIGMOND_VMID=<id> sigmond-setup --reconfigure"
    exit 1
fi
# >>> agent_wait (tests/test_wizard_guest_senders.py loads exactly this block)
_vmip=$(mgmt_vm_ip)
_healed=0
for i in $(seq 1 60); do
    timeout 10 qm agent "$VMID" ping >/dev/null 2>&1 </dev/null && break
    [ "$i" = 1 ] && qm start "$VMID" >/dev/null 2>&1 </dev/null
    # ONE RESET FIRST.  At the second silent ping the VM has had its start, so
    # the agent may stand deaf: it reads every request and answers none
    # (tasks/plan-guest-agent-requests.md).  One 0xFF byte resets its parser.
    # Nothing inside the VM restarts, and the private link plays no part.
    if [ "$i" = 2 ] && qga_reset "$VMID"; then
        qga_note_reset wizard
        say "  the guest agent answered after one parser reset"
        continue
    fi
    # ⚡ SELF-HEAL A STALE CHANNEL, the second resort.  Observed repeatedly on AI6VN 2026-09-29:
    # the agent is `active` inside the guest with NRestarts=0, having served
    # requests moments earlier, while the host insists "QEMU guest agent is
    # not running".  It is the host<->guest channel that has desynced, not the
    # agent, and restarting the agent inside the VM clears it every time.
    # Empirically the trigger is interrupting the wizard (Ctrl-C) — rob hit it
    # three times in a row that way.
    #
    # Waiting five minutes and then telling the operator to go and do this by
    # hand is not a fix when we can reach the VM ourselves over the host-only
    # link, which does not involve the agent at all.  Try ONCE, after 30s, so
    # a VM that is merely still booting is given a fair chance first.
    if [ "$i" = 6 ] && [ "$_healed" = 0 ]; then
        _healed=1
        say "  no answer after 30s — the channel may be stale rather than the"
        say "  VM down. Restarting qemu-guest-agent inside the VM via $_vmip"
        if ssh -n -o BatchMode=yes -o StrictHostKeyChecking=no \
               -o UserKnownHostsFile=/dev/null -o ConnectTimeout=6 \
               "sigmond@${_vmip}" 'sudo -n systemctl restart qemu-guest-agent' \
               >/dev/null 2>&1; then
            say "  restarted — waiting for it to answer"
        else
            say "  could not reach the VM over ssh; continuing to wait"
        fi
    fi
    [ $((i % 3)) = 0 ] && say "  still waiting for the guest agent ($((i * 5))s of 300s)..."
    sleep 5
done
if ! timeout 10 qm agent "$VMID" ping >/dev/null 2>&1 </dev/null; then
    say "ERROR: guest agent in VM $VMID not answering after 300s."
    say "  The VM can be up and reachable over ssh while the agent channel is"
    say "  stale — the service inside the guest shows active, but the host still"
    say "  says 'QEMU guest agent is not running' (seen on AI6VN 2026-09-29)."
    say "  Try, inside the VM:   sudo systemctl restart qemu-guest-agent"
    say "  Then rerun: sigmond-setup --reconfigure"
    say "  If the VM was never imported, plug in the Sigmond USB to trigger it."
    exit 1
fi
# <<< agent_wait

# rd — read that ABORTS on EOF instead of letting a validation loop spin
# forever when piped stdin runs dry (nested-test hang, 2026-08-11).  On a
# live tty read only fails on EOF (Ctrl-D), where aborting is also right.
rd(){ read "$@" || { echo; say "stdin closed (EOF) — aborting wizard; nothing applied. Rerun: sigmond-setup"; exit 1; }; }

station_role_vm_default


# uploads_toml — the [uploads] block a FRESH install writes: the site sink
# switch starts `off` (stored as the legacy discard) until the operator checks
# the station and runs `smd sink upload` (tasks/plan-sink-control.md §10.3
# item 2).  A configured host prints nothing; `smd config profile-install`
# then keeps whatever block the station already carries.
uploads_toml(){
    [ -e "$CONF_MARK" ] && return 0
    printf '\n[uploads]\nenabled = false\nmode    = "discard"\nreason  = "new station: the site sink switch stays off until someone runs smd sink upload"\n'
}

# ── prompts ─────────────────────────────────────────────────────────────────
# Each question is a function so the final review screen can re-run any
# single one: the operator sees everything they typed and picks a number
# to fix a mistake BEFORE anything is applied (rob mistyped his reporter
# ID on the first Kamrui install, 2026-07-27 — the old flow's only exits
# were apply-it-wrong or abort-and-reinstall).
echo ""
echo "──────────────────────────────────────────────────────"
echo "  Sigmond station setup — a few questions and you're on the air"
echo "  (you'll get a review screen to fix any answer before it's applied)"
echo "──────────────────────────────────────────────────────"

# ── external-device pre-flight ─────────────────────────────────────────────
# Runs BEFORE the questions, and must ask WHICHEVER SIDE currently owns the
# USB controllers.  On a first install that is the Proxmox host: passthrough
# is configured by firstboot after this wizard and needs a reboot.  After
# that reboot the controllers belong to vfio-pci and the host has no USB at
# all, so `sigmond-setup --reconfigure` asking host lsusb reported every
# device as NOT DETECTED even with everything plugged in and working.
#
# A device can also be present on the host and still never reach the VM, if
# it sits on a USB controller that was not passed through — routinely the
# case for a front USB-C port, which is often a separate xHCI from the rear
# ports.  "Not detected" and "on the wrong controller" need different
# actions, so the two are distinguished below rather than both reported as
# absent.
#
# This NEVER blocks.  A station with nothing plugged in must still reach the
# end of the wizard, because the single most valuable outcome of a failed
# install is a working RAC tunnel: it lets a remote admin connect and finish
# the job.  So we report what is missing, plainly, and carry on.
HAVE_GPSDO=0; HAVE_RX888=0; HAVE_TS1=0; HAVE_MAG=0; GPSDO_MODEL=""
RX888_ID=""; GPSDO_ID=""; MAG_ID=""; PREFLIGHT_SRC=host; PREFLIGHT_WRONG_CTRL=0

# PCI address of the USB controller a given VID:PID sits behind, or "" if the
# device is not on this machine's bus.  /sys/bus/usb/devices is flat and
# hub-transparent — a device at 4-1.4 behind a hub at 4-1 is its own entry —
# so hub depth is irrelevant here; the controller is the last PCI address in
# the resolved sysfs path.
_usb_ctrl() {
    local id="$1" d v pr
    for d in /sys/bus/usb/devices/*; do
        [ -r "$d/idVendor" ] || continue
        v=$(cat "$d/idVendor" 2>/dev/null); pr=$(cat "$d/idProduct" 2>/dev/null)
        if [ "$v:$pr" = "$id" ]; then
            readlink -f "$d" 2>/dev/null \
              | grep -oE '0000:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]' | tail -1
            return 0
        fi
    done
    return 0
}

# Is that controller in the set firstboot will hand to the VM?  Unknown
# (no layout yet) is reported as unknown, never as a pass.
_ctrl_passed() {
    local addr="${1#0000:}" ids
    [ -n "$addr" ] || return 2
    ids=$(sed -n 's/^USB_VID_DID=//p' /etc/sigmond-appliance/layout.env 2>/dev/null | tr -d "'\"")
    [ -n "$ids" ] || return 2
    lspci -nn -s "$addr" 2>/dev/null | grep -qE "\[(${ids//,/|})\]"
}

# One line per device: found, and if found, whether the VM will actually see
# it.  This is the sentence that distinguishes "nothing plugged in" from
# "plugged into a port whose controller stays on the host".
_dev_line() {
    local ok="$1" label="$2" id="$3" note="$4" ctrl
    if [ "$ok" != 1 ]; then
        printf '  ✗ %-22s — NOT DETECTED (%s)\n' "$label" "$note"
        return
    fi
    if [ "$PREFLIGHT_SRC" != "host" ]; then
        printf '  ✓ %s\n' "$label"          # asked the VM: seeing it IS the proof
        return
    fi
    ctrl=$(_usb_ctrl "$id")
    if [ -z "$ctrl" ]; then
        printf '  ✓ %s\n' "$label"
        return
    fi
    _ctrl_passed "$ctrl"; local rc=$?
    if [ "$rc" = 0 ]; then
        printf '  ✓ %-22s (USB controller %s → passed to the VM)\n' "$label" "${ctrl#0000:}"
    elif [ "$rc" = 2 ]; then
        printf '  ✓ %-22s (USB controller %s)\n' "$label" "${ctrl#0000:}"
    else
        printf '  ! %-22s on USB controller %s, which is NOT passed to the VM\n' "$label" "${ctrl#0000:}"
        printf '      the VM will not see it. Move it to a port on a passed-through\n'
        printf '      controller (usually the REAR USB ports), then: sigmond-setup --reconfigure\n'
        PREFLIGHT_WRONG_CTRL=1
    fi
}

preflight_devices() {
    local usb
    PREFLIGHT_SRC=host
    PREFLIGHT_WRONG_CTRL=0
    # Controllers already handed over?  Then the host has no USB and the VM
    # is the only place worth asking.
    if grep -qE '^hostpci[0-9]+:' "/etc/pve/qemu-server/${VMID}.conf" 2>/dev/null; then
        PREFLIGHT_SRC=vm
        usb=$(qm guest exec "$VMID" --timeout 20 -- /usr/bin/lsusb 2>/dev/null </dev/null \
              | python3 -c 'import json,sys
try:  print(json.load(sys.stdin).get("out-data",""))
except Exception: pass' 2>/dev/null || true)
    else
        usb=$(lsusb 2>/dev/null || true)
    fi
    # Keep the id that actually matched, not just yes/no: the controller
    # lookup below needs it to answer "and can the VM see it?".
    # RX888 — the PID set the bring-up branch below matches on too.
    RX888_ID=$(echo "$usb" | grep -oiE '04b4:00(f[013]|bc)|f4b3:0100' | head -1 | tr 'A-Z' 'a-z')
    [ -n "$RX888_ID" ] && HAVE_RX888=1
    # Leo Bodnar GPSDOs, per gpsdo-monitor/models/registry.py:
    #   LBE-1420 0x2443 · LBE-1421 0x2444 · LBE-1423 0x226f · LBE-Mini 0x2211
    if   echo "$usb" | grep -qiE '1dd2:2211'; then HAVE_GPSDO=1; GPSDO_MODEL="LBE-Mini"; GPSDO_ID="1dd2:2211"
    elif echo "$usb" | grep -qiE '1dd2:2444'; then HAVE_GPSDO=1; GPSDO_MODEL="LBE-1421"; GPSDO_ID="1dd2:2444"
    elif echo "$usb" | grep -qiE '1dd2:2443'; then HAVE_GPSDO=1; GPSDO_MODEL="LBE-1420"; GPSDO_ID="1dd2:2443"
    elif echo "$usb" | grep -qiE '1dd2:226f'; then HAVE_GPSDO=1; GPSDO_MODEL="LBE-1423"; GPSDO_ID="1dd2:226f"
    fi
    # TS-1 TimeSync: the USB interface enumerates as an Adafruit SAMD21
    # module, so the VID/PID alone is not proof — confirmed by asking the
    # CLI, which answers with a "TimeSync vN.N, Board ID #..." banner.
    echo "$usb" | grep -qiE '239a:801e' && HAVE_TS1=1
    # RM3100 magnetometer via the Pololu isolated USB-I2C adapter.
    MAG_ID=$(echo "$usb" | grep -oiE '1ffb:250[23]' | head -1 | tr 'A-Z' 'a-z')
    [ -n "$MAG_ID" ] && HAVE_MAG=1

    echo ""
    if [ "$PREFLIGHT_SRC" = vm ]; then
        echo "  ── Attached equipment (as seen by the decoder VM) ───"
    else
        echo "  ── Attached equipment (as seen by the Proxmox host) ─"
    fi
    _dev_line "$HAVE_RX888" "RX888 SDR"           "$RX888_ID"  "no HF reception until fitted"
    _dev_line "$HAVE_GPSDO" "GPSDO ($GPSDO_MODEL)" "$GPSDO_ID" "timing falls back to NTP"
    # ⚡ PRESENT IS NOT THE SAME AS LOCKED, and this list is where an operator
    # looks for device state -- a bare "✓ GPSDO (LBE-Mini)" reads as "all
    # good" for a unit that is flashing red with no satellites.  rob, looking
    # for it here and not finding it (2026-09-29): "where in the dialog will
    # it print out the gpsdo has no sats? I don't see that in the attached
    # equipment list."  The grid step says it, but that is several questions
    # later and only in passing.  Say it where it is looked for.
    [ "$HAVE_GPSDO" = 1 ] && gpsdo_preflight_note
    _dev_line "$HAVE_TS1"   "TS-1 TimeSync"       "239a:801e"  "no ns-class timing"
    _dev_line "$HAVE_MAG"   "RM3100 magnetometer" "$MAG_ID"    "no magnetometer data"
    if [ "${PREFLIGHT_WRONG_CTRL:-0}" = 1 ]; then
        echo ""
        echo "  One or more devices are on a USB controller that is NOT handed to"
        echo "  the decoder VM.  They work on this host but the station cannot use"
        echo "  them.  A hub does not cause this — a hub is transparent — but the"
        echo "  PORT the hub is plugged into decides which controller it is on."
    fi

    if [ "$HAVE_RX888" = 0 ] || [ "$HAVE_GPSDO" = 0 ] || [ "$HAVE_TS1" = 0 ] || [ "$HAVE_MAG" = 0 ]; then
        echo ""
        echo "  Missing equipment does not stop this install.  The station comes"
        echo "  up with whatever you have fitted and stays dormant for the rest."
        echo "  Attach the missing equipment whenever it arrives, then:"
        echo ""
        echo "      smd status    names what the station can now adopt"
        echo "      smd adopt     asks first, then starts it"
        echo ""
        echo "  Nothing starts on its own.  Setup continues."
    fi
    echo "──────────────────────────────────────────────────────"
}

# ── GPSDO → Maidenhead ─────────────────────────────────────────────────────
# gpsdo-monitor computes this properly (nmea.py maidenhead(), and its own
# comment says the position exists for "the station's grid square at install
# time") — but it lives in the decoder VM, which cannot see the GPSDO until
# passthrough happens after this wizard.  So read NMEA straight off the
# device here.  This value is only the PROMPT DEFAULT; the authoritative
# position is re-asserted from the GPSDO after bring-up by
# sigmond-location-check ("location authority first (GPSDO definitive)").

# ── is the GPSDO actually locked? ───────────────────────────────────────────
# ⚡ The wizard is the ONLY place this surfaces during an install, and it was
# not being said: the pre-flight listed the GPSDO as present and the grid step
# explained it could not be read, but nothing reported whether it had a fix
# (rob, 2026-09-29, whose LBE-Mini was present and flashing red).
#
# The LBE-Mini speaks UBX over HID, which this shell cannot parse — but
# gpsdo-monitor can, and it runs in the decoder VM where the GPSDO is passed
# through.  So ask it.  This also means an LBE-Mini CAN supply a grid after
# all, by way of the monitor, which the NMEA path could never do.
#
# Sets GPSDO_FIX / GPSDO_SATS / GPSDO_GRID_UBX; returns 1 if nothing answered.
gpsdo_lock_report() {
    GPSDO_FIX=""; GPSDO_SATS=""; GPSDO_GRID_UBX=""
    # If the GPSDO was seen on the HOST, passthrough has not happened yet and
    # the VM cannot see the device at all — asking it would report a spurious
    # "no GPSDO" rather than the truth.
    [ "${PREFLIGHT_SRC:-host}" = "vm" ] || return 1
    local json
    json=$(guest_out 35 'for b in /usr/local/bin/gpsdo-monitor \
                             /opt/gpsdo-monitor/venv/bin/gpsdo-monitor; do
                           [ -x "$b" ] && exec "$b" status 2>/dev/null
                         done')
    [ -n "$json" ] || return 1
    local parsed
    parsed=$(printf '%s' "$json" | python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(1)
if isinstance(d, list):
    d = d[0] if d else {}
h = (d or {}).get("health") or {}
fix = h.get("gps_fix")
sats = h.get("sats_used")
grid = h.get("grid")
# gpsdo-monitor carries a "grid" field and leaves it null (AI6VN, 2026-10-29),
# while reporting the ubx-nav-pvt position it derives from.  Compute it here
# rather than ask the operator for what the hardware is already holding.
# Same arithmetic as the embedded HID helper -- tests hold the two together.
if not grid:
    lat, lon = h.get("latitude"), h.get("longitude")
    locked = h.get("gps_locked") or (fix not in (None, "", "none", "no_fix"))
    ok = (locked
          and type(lat) in (int, float) and type(lon) in (int, float)
          and -90.0 <= lat <= 90.0 and -180.0 <= lon < 180.0
          and (lat, lon) != (0.0, 0.0))
    if ok:
        L, A = lon + 180.0, lat + 90.0
        f1, f2 = int(L / 20), int(A / 10)
        s1, s2 = int((L - f1 * 20) / 2), int(A - f2 * 10)
        u1 = int((L - f1 * 20 - s1 * 2) * 12)
        u2 = int((A - f2 * 10 - s2) * 24)
        grid = "%c%c%d%d%c%c" % (65 + f1, 65 + f2, s1, s2, 97 + u1, 97 + u2)
if h.get("gps_locked") and not fix:
    fix = "lock"
print("%s|%s|%s" % (fix or "", "" if sats is None else sats, grid or ""))
' 2>/dev/null) || return 1
    [ -n "$parsed" ] || return 1
    GPSDO_FIX="${parsed%%|*}"
    GPSDO_SATS=$(echo "$parsed" | cut -d'|' -f2)
    GPSDO_GRID_UBX=$(echo "$parsed" | cut -d'|' -f3)
    return 0
}

# The equipment list's lock annotation.  Kept a function, not inlined in
# preflight_devices, so it can be tested without standing up the whole
# pre-flight (which needs a live VM, USB controller lookups and a guest agent).
gpsdo_preflight_note() {
    gpsdo_lock_report || return 0        # unknown: say nothing here, the grid
                                         # step explains it properly
    case "$GPSDO_FIX" in
        ""|"no_fix"|"none")
            printf '      ⚠ but NO GPS LOCK — %s satellites in use. Needs an antenna with\n' "${GPSDO_SATS:-0}"
            printf '        sky view; until it locks its output is undisciplined.\n' ;;
        *)
            printf '      GPS lock %s, %s satellites\n' "$GPSDO_FIX" "${GPSDO_SATS:-?}" ;;
    esac
}

# One line describing lock state, for whichever branch needs it.
gpsdo_say_lock() {
    case "$GPSDO_FIX" in
        ""|"no_fix"|"none")
            echo "  ⚠ NO GPS LOCK: the GPSDO is powered and running but is not"
            echo "    tracking satellites (${GPSDO_SATS:-0} in use). It needs an antenna with a"
            echo "    view of the sky; a flashing red LED means exactly this."
            echo "    Its output keeps running undisciplined until it locks, so"
            echo "    the station will capture against a free-running clock." ;;
        *)
            echo "  GPS lock: $GPSDO_FIX (${GPSDO_SATS:-?} satellites)" ;;
    esac
}

# ── LBE-Mini: read the position over USB HID, here, on the host ────────────
# The Mini is HID-only (UBX on interrupt-IN, no serial node), so gpsdo_grid's
# NMEA path can never read it.  The wizard used to ask gpsdo-monitor in the
# decoder VM instead -- which on a greenfield first boot is not running yet,
# because it is installed by the very bring-up the operator is still
# answering questions for.  So on the commonest DASI GPSDO the "a live GPSDO
# fix IS the answer" skip never fired, and the operator typed a grid the
# hardware already knew (rob, AI6VN v3.83 bring-up 2026-10-29).
#
# Embedded rather than shipped as a fourth file because pm-align refreshes a
# FIXED set of host scripts (sigmond-issue, sigmond-setup, sigmond-rac-switch);
# a separate file would never reach a host that updates with pm-align.
#
# Sets GPSDO_HID_GRID / GPSDO_HID_FIX / GPSDO_HID_SATS.  Returns 1 and sets
# nothing if there is no Mini, no fix, or no answer in the window.
GPSDO_HID_GRID=""; GPSDO_HID_FIX=""; GPSDO_HID_SATS=""
gpsdo_mini_grid() {
    GPSDO_HID_GRID=""; GPSDO_HID_FIX=""; GPSDO_HID_SATS=""
    [ "${GPSDO_ID:-}" = "1dd2:2211" ] || return 1
    # ⛔ ONLY where the USB controllers still belong to the host.  Once
    # firstboot hands them to vfio-pci the Proxmox host has NO USB at all --
    # `lsusb` is empty and /dev/hidraw* does not exist -- so the scan below
    # can only fail, and its failure reads to the operator as a GPSDO fault
    # (AI6VN, 2026-10-29: "no position from HID" with a 3D fix on 12 sats).
    # Past passthrough gpsdo-monitor in the VM owns the device and already
    # holds the position; gpsdo_lock_report asks it.  Do not duplicate that
    # read here -- two readers on one hidraw node, for the same bytes.
    [ "${PREFLIGHT_SRC:-host}" = "host" ] || return 1
    command -v python3 >/dev/null 2>&1 || return 1
    local helper out
    helper=$(mktemp /tmp/sigmond-mini-grid.XXXXXX.py) || return 1
    cat >"$helper" <<'MINIGRIDEOF'
#!/usr/bin/env python3
"""Read a Leo Bodnar LBE-Mini's GPS position directly over USB HID.

WHY THIS EXISTS.  The Mini (1dd2:2211) is HID-only: UBX on interrupt-IN, no
serial node, so the wizard's NMEA path cannot read it at all.  The wizard
therefore asked gpsdo-monitor in the decoder VM instead -- which during a
greenfield first boot is not running yet, because it is installed later in
the very bring-up the operator is still answering questions for.  So on the
commonest DASI GPSDO the "a live GPSDO fix IS the answer" skip never fired
and the operator was asked to type a grid the hardware already knew.

This talks to /dev/hidrawN with ioctls and stdlib only: no hidapi, no venv,
nothing installed.  That is the whole point -- it has to work on a bare
Proxmox host at first boot.

Protocol ported from gpsdo-monitor (models/lbe_mini.py, ubx.py), which in
turn follows bvernoux/lbe-142x.  Keep the two in step.

Prints one JSON object and exits 0 on success, or exits 1 with a JSON
"error".  Never raises into the caller's face: a wizard must not abort
because a GPSDO was unplugged.
"""
import array, fcntl, json, os, struct, sys, time

VID, PID = 0x1DD2, 0x2211
REPORT_SIZE = 60                 # feature report payload
INTERRUPT_REPORT_SIZE = 64       # interrupt-IN frame
OPC_MINI_UBX_WRAP = 0x08
OPC_MINI_NAV_STREAM = 0x0A
UBX_SYNC = b"\xb5\x62"


def _iowr(nr, size):
    return (3 << 30) | (size << 16) | (0x48 << 8) | nr   # _IOWR('H', nr, size)


def hidraw_node():
    """The /dev/hidrawN whose parent USB device is our VID:PID."""
    want = "HID_ID=0003:%08X:%08X" % (VID, PID)
    base = "/sys/class/hidraw"
    for name in sorted(os.listdir(base)):
        try:
            with open(os.path.join(base, name, "device", "uevent")) as fh:
                if want in fh.read().upper():
                    return "/dev/" + name
        except OSError:
            continue
    return None


def feature_set(fd, opcode, args=b""):
    """One 60-byte feature report, prefixed with report id 0 (the Mini uses
    no HID report ID on the wire, but hidraw still wants the byte)."""
    buf = bytearray(1 + REPORT_SIZE)
    buf[1] = opcode
    end = min(1 + REPORT_SIZE, 2 + len(args))
    buf[2:end] = args[: end - 2]
    fcntl.ioctl(fd, _iowr(0x06, len(buf)), array.array("B", buf), True)


def enable_stream(fd):
    """Turn on NAV-PVT on the interrupt-IN endpoint.  Mirrors upstream
    mini_enable_gps_stream; the three CFG-MSG frames are byte-for-byte
    gpsdo-monitor's."""
    feature_set(fd, OPC_MINI_NAV_STREAM)
    for cfg in (bytes([0x06, 0x01, 0x08, 0x00, 0x01, 0x35, 0x14]),   # NAV-SAT
                bytes([0x06, 0x01, 0x08, 0x00, 0x01, 0x22, 0x14]),   # NAV-CLOCK
                bytes([0x06, 0x01, 0x08, 0x00, 0x01, 0x07, 0x0A])):  # NAV-PVT
        feature_set(fd, OPC_MINI_UBX_WRAP, cfg)


def decode_frame(raw):
    """-> (carries_ubx, payload).  Keepalive frames carry 0xFF/0x00 filler
    and MUST NOT be folded into the reassembly buffer, or any message that
    spans two frames is corrupted."""
    if len(raw) < 2:
        return False, b""
    return bool(raw[1] & 0x80), bytes(raw[2:])


def fletcher8(data):
    a = b = 0
    for byte in data:
        a = (a + byte) & 0xFF
        b = (b + a) & 0xFF
    return a, b


def iter_messages(buf):
    """Yield (class_id, msg_id, payload) and return the unconsumed tail."""
    out, i = [], 0
    while True:
        j = buf.find(UBX_SYNC, i)
        if j < 0 or len(buf) - j < 8:
            break
        length = int.from_bytes(buf[j + 4:j + 6], "little")
        if length > 512:                      # implausible: resync past it
            i = j + 2
            continue
        end = j + 6 + length + 2
        if end > len(buf):
            break
        body = buf[j + 2:j + 6 + length]
        ck_a, ck_b = fletcher8(body)
        if (ck_a, ck_b) == (buf[end - 2], buf[end - 1]):
            out.append((buf[j + 2], buf[j + 3], bytes(buf[j + 6:j + 6 + length])))
        i = end
    return out, buf[i:]


def parse_nav_pvt(payload):
    """NAV-PVT (0x01,0x07): fixType 20, numSV 23, lon 24-27, lat 28-31."""
    if len(payload) < 32:
        return None
    return {
        "fix_type": payload[20],
        "sats": payload[23],
        "lon": int.from_bytes(payload[24:28], "little", signed=True) / 1e7,
        "lat": int.from_bytes(payload[28:32], "little", signed=True) / 1e7,
    }


def maidenhead(lat, lon):
    """6-character locator.  Same arithmetic as the wizard's NMEA path."""
    L, A = lon + 180.0, lat + 90.0
    f1, f2 = int(L / 20), int(A / 10)
    s1, s2 = int((L - f1 * 20) / 2), int(A - f2 * 10)
    u1 = int((L - f1 * 20 - s1 * 2) * 12)
    u2 = int((A - f2 * 10 - s2) * 24)
    return "%c%c%d%d%c%c" % (65 + f1, 65 + f2, s1, s2, 97 + u1, 97 + u2)


def main():
    deadline = time.time() + (float(sys.argv[1]) if len(sys.argv) > 1 else 8.0)
    node = hidraw_node()
    if not node:
        print(json.dumps({"error": "no LBE-Mini hidraw node"}))
        return 1
    try:
        fd = os.open(node, os.O_RDWR | os.O_NONBLOCK)
    except OSError as exc:
        print(json.dumps({"error": "cannot open %s: %s" % (node, exc)}))
        return 1
    try:
        try:
            enable_stream(fd)
        except OSError as exc:
            print(json.dumps({"error": "stream enable failed: %s" % exc}))
            return 1
        buf, best = b"", None
        while time.time() < deadline:
            try:
                raw = os.read(fd, INTERRUPT_REPORT_SIZE)
            except BlockingIOError:
                time.sleep(0.02)
                continue
            except OSError as exc:
                print(json.dumps({"error": "read failed: %s" % exc}))
                return 1
            carries, payload = decode_frame(raw)
            if not carries:
                continue
            buf += payload
            msgs, buf = iter_messages(buf)
            for cls, mid, pl in msgs:
                if (cls, mid) != (0x01, 0x07):
                    continue
                pvt = parse_nav_pvt(pl)
                if not pvt:
                    continue
                best = pvt
                # fixType 2 = 2D, 3 = 3D.  Anything less is not a position.
                if pvt["fix_type"] >= 2 and not (pvt["lat"] == 0 and pvt["lon"] == 0):
                    print(json.dumps({
                        "grid": maidenhead(pvt["lat"], pvt["lon"]),
                        "fix": "3d" if pvt["fix_type"] >= 3 else "2d",
                        "sats": pvt["sats"],
                    }))
                    return 0
        if best is not None:
            print(json.dumps({"error": "no fix", "sats": best["sats"],
                              "fix_type": best["fix_type"]}))
        else:
            print(json.dumps({"error": "no NAV-PVT in window"}))
        return 1
    finally:
        os.close(fd)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:                 # never abort the wizard
        print(json.dumps({"error": "unexpected: %s" % exc}))
        sys.exit(1)
MINIGRIDEOF
    out=$(python3 "$helper" "${1:-8}" 2>/dev/null)
    rm -f "$helper"
    [ -n "$out" ] || return 1
    GPSDO_HID_GRID=$(printf '%s' "$out" | sed -n 's/.*"grid"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
    GPSDO_HID_FIX=$(printf  '%s' "$out" | sed -n 's/.*"fix"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
    GPSDO_HID_SATS=$(printf '%s' "$out" | sed -n 's/.*"sats"[[:space:]]*:[[:space:]]*\([0-9]*\).*/\1/p')
    [ -n "$GPSDO_HID_GRID" ] || return 1
    return 0
}

gpsdo_grid() {
    [ "$HAVE_GPSDO" = 1 ] || return 1
    # Find the GPSDO's OWN serial node.  Never walk /dev/ttyACM* blindly:
    # on a DASI2 box ttyACM0 is usually the TS-1 TimeSync CLI, and opening
    # a CDC port asserts DTR -- that is how the TS-1's console was wedged
    # during testing on 2026-08-08.  gpsdo-monitor solves this the same way
    # (nmea.py: "Return /dev/ttyACM* nodes whose owning USB device matches").
    local port=""
    for cand in /dev/serial/by-id/*Leo_Bodnar*; do
        [ -e "$cand" ] || continue
        port=$(readlink -f "$cand"); break
    done
    # LBE-Mini (0x2211) is HID-only -- UBX on interrupt-IN, no serial node
    # at all (verified on a v3.22 install: bInterfaceClass 3, 1 endpoint).
    # Nothing to parse here; the VM sets the grid later from the real
    # gpsdo-monitor, which speaks UBX properly.
    [ -n "$port" ] || return 1
    # -hupcl and clocal suppress the DTR toggle on open.
    stty -F "$port" 9600 raw -echo clocal -hupcl 2>/dev/null || true
    local sentence
    sentence=$(timeout 6 grep -m1 -E '^\$G[PNLA]RMC,' < "$port" 2>/dev/null || true)
    [ -n "$sentence" ] || return 1
    # Field layout per gpsdo-monitor/nmea.py:
    #   $xxRMC,utc,status,lat,N/S,lon,E/W,sog,cog,date,magvar,...
    echo "$sentence" | awk -F, '
        $3 != "A" { exit 1 }
        {
          lat = int($4/100) + ($4 - int($4/100)*100)/60; if ($5 == "S") lat = -lat
          lon = int($6/100) + ($6 - int($6/100)*100)/60; if ($7 == "W") lon = -lon
          if (lat == 0 && lon == 0) exit 1
          L = lon + 180; A = lat + 90
          f1 = int(L/20); f2 = int(A/10)
          s1 = int((L - f1*20)/2); s2 = int(A - f2*10)
          u1 = int((L - f1*20 - s1*2) * 12); u2 = int((A - f2*10 - s2) * 24)
          printf "%c%c%d%d%c%c\n", 65+f1, 65+f2, s1, s2, 97+u1, 97+u2
        }'
}

ask_reporter() {
    REPORTER=""
    # Name the destination, not just the field.  This value is what appears on
    # wsprnet.org as the reporter, and it has to be one wsprnet will accept --
    # which is the constraint the operator is actually working under, and not
    # something they can infer from "Reporter ID" (rob, 2026-09-29).
    echo ""
    echo "  Your wsprnet.org reporter ID. This is the name your spots are"
    echo "  filed under on wsprnet.org, so it must be one wsprnet accepts."
    while [ -z "$REPORTER" ]; do
        rd -r -p "wsprnet.org reporter ID — callsign, optionally /suffix or -suffix (e.g. AC0G/B4 or AC0G-B4 — required): " REPORTER
        REPORTER=$(echo "$REPORTER" | tr '[:lower:]' '[:upper:]' | tr -d ' ')
        if [ -z "$REPORTER" ]; then echo "  ✗ required — please enter your callsign"; continue; fi
        # The suffix separator may be '/' or '-' (rob, 2026-11-10: AI6VN-2 is
        # as valid a reporter as AI6VN/2).  sigmond's own parser already takes
        # both: '/' is stored as '=', a '-' is kept as typed.
        echo "$REPORTER" | grep -qE '^[A-Z0-9]{3,}([/-][A-Z0-9]+)?$' || { echo "  ✗ that doesn't look like a callsign (CALL, CALL/SUFFIX or CALL-SUFFIX)"; REPORTER=""; continue; }
        # A WARNING, never a rejection.  Neither sigmond nor either uploader
        # enforces a length, and wsprnet's exact cap is not documented here --
        # so refusing a long id on a guessed limit could lock out a legitimate
        # compound callsign.  Flag it and let the operator decide.
        if [ "${#REPORTER}" -gt 10 ]; then
            echo "  ⚠ $REPORTER is ${#REPORTER} characters. wsprnet.org limits the reporter"
            echo "    field and may refuse it — check it is accepted there before"
            echo "    relying on uploads. (Nothing here enforces a length.)"
        fi
    done
    # The bare call, before either separator: AC0G/B4 and AC0G-B4 both give AC0G.
    CALLSIGN="${REPORTER%%[/-]*}"
}

ask_grid() {
    # Offer the GPSDO's own position as the default so the operator confirms
    # rather than types.  Falls back to a bare prompt when there is no GPSDO,
    # no fix yet, or the device is not on a port we can read.
    local GRID_DEFAULT=""
    if [ "$HAVE_GPSDO" = 1 ]; then
        # ⛔ "not readable here" conflated two very different things, and on the
        # commonest DASI GPSDO it was actively misleading.  The LBE-Mini
        # (1dd2:2211) is HID-only -- UBX on interrupt-IN, NO serial node at all
        # -- so this wizard can never read a grid from it, with a perfect sky
        # view or none.  Printing "not readable" invites the operator to go
        # hunting for a fault that does not exist (rob, 2026-09-29, whose
        # LBE-Mini was attached, powered and flashing red for want of antenna
        # signal).  Say which of the two situations this actually is.
        if [ "${GPSDO_ID:-}" = "1dd2:2211" ]; then
            echo "GPSDO present (LBE-Mini). It reports over USB HID (UBX), not"
            echo "  NMEA."
            # Name the side we are about to ask.  Before passthrough that is
            # this host, over HID; after it, the decoder VM, which owns the
            # device.  Announcing an HID read we will not attempt described a
            # failure that never happened (AI6VN, 2026-10-29).
            if [ "${PREFLIGHT_SRC:-host}" = "host" ]; then
                printf "  Reading its position over HID... "
            else
                printf "  Asking gpsdo-monitor in the decoder VM, which owns it... "
            fi
            if gpsdo_mini_grid 8; then
                echo "$GPSDO_HID_GRID  ($GPSDO_HID_FIX fix, $GPSDO_HID_SATS satellites)"
                GRID_DEFAULT="$GPSDO_HID_GRID"
            elif gpsdo_lock_report; then
                if [ -n "$GPSDO_GRID_UBX" ]; then
                    echo "$GPSDO_GRID_UBX  ($GPSDO_FIX fix, ${GPSDO_SATS:-?} satellites)"
                    GRID_DEFAULT="$GPSDO_GRID_UBX"
                else
                    echo "answered, but is holding no position."
                    gpsdo_say_lock
                fi
            else
                echo "no answer."
                # UNKNOWN is not the same as NO LOCK, and must never be printed
                # as one.  Two quite different things produce it, and the
                # operator can act on both.
                echo "  ⚠ LOCK STATE UNKNOWN — this is not the same as 'no lock'."
                echo "    Either gpsdo-monitor is not running in the VM yet (it is"
                echo "    installed during bring-up), or the guest agent channel"
                echo "    has gone stale — seen on AI6VN twice on 2026-09-29, with"
                echo "    the agent 'active' inside the guest while the host said"
                echo "    'QEMU guest agent is not running'. Clear that with, in"
                echo "    the VM:  sudo systemctl restart qemu-guest-agent"
                echo "    Then, in the VM:  gpsdo-monitor status"
            fi
        else
            printf "Reading position from the GPSDO (%s)... " "$GPSDO_MODEL"
            GRID_DEFAULT=$(gpsdo_grid || true)
            if [ -n "$GRID_DEFAULT" ]; then
                echo "$GRID_DEFAULT"
            else
                echo "no position yet"
                # NMEA gave us nothing.  Say WHY, using the monitor's own view
                # rather than guessing between "no fix" and "cannot read".
                if gpsdo_lock_report; then
                    gpsdo_say_lock
                    GRID_DEFAULT="$GPSDO_GRID_UBX"
                    [ -n "$GRID_DEFAULT" ] && echo "  position from the GPSDO: $GRID_DEFAULT"
                else
                    echo "  The GPSDO is attached but is not holding a GPS fix. It"
                    echo "  needs an antenna with a view of the sky; a flashing red"
                    echo "  LED on a Leo Bodnar unit means exactly that — powered,"
                    echo "  no satellite lock."
                fi
            fi
        fi
        if [ -z "$GRID_DEFAULT" ]; then
            # Not a problem either way: sigmond-location-check runs before
            # bring-up and treats a live GPSDO position as DEFINITIVE,
            # rewriting site-profile grid/lat/lon and propagating to
            # hf-timestd, the metrology envs and mag-recorder via
            # sigmond-site-timing.  Whatever is entered now is provisional.
            echo "  Your GPSDO will set the grid automatically once it locks —"
            echo "  the value below is only used until then."
            echo "  To see what it is reporting, in the decoder VM:"
            echo "    gpsdo-monitor status"
        fi
    fi
    # A live GPSDO fix IS the answer — don't ask (mjh 2026-08-11).  The
    # review screen can still override (it re-runs us with "ask"), and
    # sigmond-location-check re-asserts the GPSDO position as definitive
    # after bring-up anyway.
    if [ -n "$GRID_DEFAULT" ] && [ "${1:-}" != "ask" ]; then
        GRID="$GRID_DEFAULT"
        echo "Grid square: $GRID  (from the GPSDO fix; re-edit at the review screen to override)"
        return
    fi
    GRID=""
    while [ -z "$GRID" ]; do
        if [ -n "$GRID_DEFAULT" ]; then
            rd -r -p "Grid square (Maidenhead) [$GRID_DEFAULT]: " GRID
            GRID="${GRID:-$GRID_DEFAULT}"
        else
            rd -r -p "Grid square — 4/6-char Maidenhead (e.g. EM38ww — required): " GRID
        fi
        GRID=$(echo "$GRID" | tr -d ' ')
        if [ -z "$GRID" ] && [ -z "$GRID_DEFAULT" ]; then
            echo "  ✗ required — please enter your grid square"; continue
        fi
        echo "$GRID" | grep -qE '^[A-Ra-r]{2}[0-9]{2}([A-Xa-x]{2})?$' || { echo "  ✗ 4 or 6 character Maidenhead locator, please"; GRID=""; }
    done
}

ask_antenna() {
    rd -r -p "Antenna description (optional, Enter to skip): " ANTENNA
    # The profile pastes this inside a TOML "…" string: a quote, a backslash or
    # a raw control byte (an arrow key) there aborts first boot.
    ANTENNA=$(printf '%s' "$ANTENNA" | tr -d '"\\[:cntrl:]')
}

# ── uplink gate ─────────────────────────────────────────────────────────────
# ⛔ AN INSTALL WITH NO INTERNET CANNOT SUCCEED, AND IT FAILS LATE.
# Bring-up clones from github.com (install.sh and bin/smd name it ten times)
# and fetches uv from astral.sh.  With no egress the wizard still "finishes":
# every question is answered, the VM is created, and the failure surfaces
# minutes later inside bring-up as a clone error nobody is standing by to see.
# rob, 2026-10-11: a working uplink is "a condition for proceeding through the
# wizard ... if that isn't possible the installation should abort".
#
# ⛔ THREE STAGES, EACH NAMING ITS OWN FAILURE.  "No internet" is useless to an
# operator at a console.  A link with no address, a lease whose resolver never
# answers, and a captive portal are three different repairs, and the whole
# point of stopping here is to tell them which one they have.
#
# ⛔ NEVER FORCE AN ADDRESS FAMILY.  curl resolves through getaddrinfo and uses
# whichever family works, so an IPv6-only NAT64 site passes on its own terms.
# Forcing -4 would reject a perfectly good station: this fleet runs IPv6-only
# stations behind NAT64/CLAT, and they are not a hypothetical.
UPLINK_HOST="${SIGMOND_NET_PROBE_HOST:-github.com}"

# Echoes "ok", or "<stage>: <reason>", and returns non-zero on failure.
# No prompting and no side effects, so the retry loop and the tests can both
# call it as often as they like.
uplink_probe() {
    local out
    if [ -z "$(ip -o addr show scope global 2>/dev/null | grep -v ' lo ' | head -1)" ]; then
        echo "link: no interface has a global address"; return 1
    fi
    # ⚡ AN ADDRESS IS NOT A ROUTE.  vmbr1 is the host-only /29 to the decoder
    # VM and always carries a global address, so an address check alone passes
    # on a station with no uplink at all.  The default route is what separates
    # "has an address" from "can leave the building".
    if [ -z "$(ip -4 route show default 2>/dev/null)$(ip -6 route show default 2>/dev/null)" ]; then
        echo "link: an address, but no default route"; return 1
    fi
    if ! timeout 5 getent ahosts "$UPLINK_HOST" >/dev/null 2>&1; then
        echo "DNS: cannot resolve $UPLINK_HOST (the link is up; the resolver is not answering)"; return 1
    fi
    if [ -n "${SIGMOND_NET_PROBE_CMD:-}" ]; then
        out=$(eval "$SIGMOND_NET_PROBE_CMD" 2>&1) || { echo "egress: ${out:-probe command failed}"; return 1; }
        echo ok; return 0
    fi
    # ⚡ EXIT CODE, NOT STATUS CODE.  Any HTTP answer proves the path is open;
    # github may reply 200 or 301 and both mean egress works.  curl's stderr
    # rides along in the message so the operator sees TLS vs timeout vs refused
    # rather than a bare "failed".
    out=$(curl -sS --max-time 8 -o /dev/null --head "https://$UPLINK_HOST" 2>&1) \
        || { echo "egress: cannot reach https://$UPLINK_HOST — ${out:-timed out}"; return 1; }
    echo ok
}

require_uplink() {
    local st
    while :; do
        st=$(uplink_probe)
        if [ "$st" = ok ]; then
            say "uplink OK — $UPLINK_HOST is reachable"
            return 0
        fi

        echo ""
        echo "  ── No working Internet connection ───────────────────"
        echo "  $st"
        echo ""
        echo "  The install must reach $UPLINK_HOST (and astral.sh) to fetch the"
        echo "  station software.  Without that, bring-up fails minutes from now,"
        echo "  after the VM has already been created."
        echo ""

        # ⛔ NEVER PROMPT ON PIPED STDIN.  bash suppresses `read -p` prompts on a
        # non-tty, so a prompt here would silently eat the answer meant for the
        # NEXT question and desync every prompt after it — the 2026-08-11
        # nested-test hunt.  An unattended run gets one probe and an abort.
        if [ ! -t 0 ]; then
            say "no uplink, and no operator to fix it (unattended) — aborting; nothing was applied"
            exit 1
        fi

        echo "  Plug in an Ethernet cable, or set up Wi-Fi, then re-check."
        rd -r -p "  [r] re-check · [w] set up Wi-Fi · [q] abort install: " _uq
        case "${_uq:-r}" in
            [Ww]*) ask_wifi ;;
            [Qq]*) say "aborted: no Internet connection — nothing was applied. Rerun: sigmond-setup"; exit 1 ;;
            *)     ;;   # r (or anything else): probe again
        esac
    done
}

# ── Wi-Fi ───────────────────────────────────────────────────────────────────
# ⚡ On a DASI station Wi-Fi is PREFERRED over wired, and the reason is
# physical, not convenience (rob, 2026-09-28): "the wired interface introduces
# potential for radio interference into the SDR."  1000BASE-T runs at a 125 MHz
# symbol rate; its harmonics and the PHY's switching noise land in HF, and
# unshielded twisted pair entering the shack carries that in as common-mode
# current on what is electrically an antenna.  2.4/5 GHz is nowhere near the
# receiver's passband.  Removing the Ethernet cable removes a conducted noise
# path into the instrument, and the station is a measuring instrument first.
#
# Every DASI box has a radio, so this is offered at EVERY install, not only
# when there is no cable.  It stays declinable: a station already on Ethernet
# is working, and we do not disturb a working install without being asked.
# Both injectable so the step can be exercised without a radio and without
# writing to /usr/local/sbin (same convention as sigmond-wifi's SIGMOND_WIFI_DEV).
WIFI_TOOL="${SIGMOND_WIFI_TOOL:-/usr/local/sbin/sigmond-wifi}"
WIFI_SYSFS="${SIGMOND_WIFI_SYSFS:-/sys/class/net}"

wifi_radio_dev(){
    [ -n "${SIGMOND_WIFI_DEV:-}" ] && { printf '%s\n' "$SIGMOND_WIFI_DEV"; return; }
    local d
    for d in "$WIFI_SYSFS"/*/wireless; do
        [ -e "$d" ] || continue
        basename "$(dirname "$d")"; return
    done
}

ask_wifi() {
    WIFI_SUMMARY=""
    local dev; dev=$(wifi_radio_dev)
    if [ -z "$dev" ]; then
        WIFI_SUMMARY="no Wi-Fi radio on this host"
        return
    fi
    if [ ! -x "$WIFI_TOOL" ]; then
        # The tool rides on the stick and firstboot installs it; if it is
        # absent the offline-debs payload did not apply, which is worth saying
        # out loud rather than silently offering nothing.
        WIFI_SUMMARY="radio $dev found, but sigmond-wifi is missing (offline-debs did not apply)"
        return
    fi
    # ⛔ NEVER prompt when stdin is not a tty.  A piped answer file has a fixed
    # number of lines in a fixed order; a new prompt would eat the answer meant
    # for the NEXT question and desync every prompt after it — invisibly, since
    # bash suppresses `read -p` prompts on non-tty stdin.  That is exactly the
    # 2026-08-11 nested-test failure recorded at the "Press Enter to begin"
    # guard below.  An unattended install keeps whatever link brought it up.
    if [ ! -t 0 ]; then
        WIFI_SUMMARY="radio $dev found — skipped (unattended run)"
        return
    fi

    echo ""
    echo "  ── Wi-Fi ───────────────────────────────────────────"
    echo "  Wi-Fi radio found: $dev"
    echo "  On a DASI station Wi-Fi is usually the BETTER link. An Ethernet"
    echo "  cable entering the shack is a conducted noise path into the HF"
    echo "  receiver; 2.4/5 GHz is nowhere near its passband. Going cable-free"
    echo "  lowers your noise floor."
    if [ -n "$(ip -o addr show scope global 2>/dev/null | grep -v " $dev " | head -1)" ]; then
        echo "  (This host already has a working link, so this is optional —"
        echo "   joining Wi-Fi will not disturb it.)"
    else
        echo "  ⚠ No other network is up. Wi-Fi may be the only way to reach"
        echo "    this station after install."
    fi
    rd -r -p "Set up Wi-Fi now? [y/N] " _wq
    case "${_wq:-N}" in
        [Yy]*) ;;
        *) WIFI_SUMMARY="declined (radio $dev available; run 'sigmond-wifi scan' any time)"; return ;;
    esac

    local _scan _n _pick _ssid _pass _line _out _rc
    while :; do
        echo ""
        # ⛔ Match a NETWORK ROW, not merely a line containing "dBm".  The tool's
        # own closing advice says "below -70 dBm the link is marginal", so a
        # bare `grep ' dBm '` numbered that sentence as a selectable network:
        #
        #   13)  Portola 5A   5GHz   -79 dBm  WPA3   ⚠ weak ...
        #   14)  ⚠ below -70 dBm the link is marginal. On a DASI station that is
        #
        # Picking 14 would have handed a fragment of prose to `join` as an SSID
        # (rob, 2026-09-29).  A real row always carries a band token, so require
        # one: band, then the signal, then the literal dBm.
        _scan=$("$WIFI_TOOL" scan 2>/dev/null \
                | grep -E '(2\.4GHz|5GHz)[[:space:]]+-?[0-9]+ dBm')
        if [ -z "$_scan" ]; then
            echo "  No networks found. The AP may be hidden, or out of range."
        else
            _n=0
            echo "$_scan" | while IFS= read -r _line; do
                _n=$((_n+1)); printf '  %2d)%s\n' "$_n" "$_line"
            done
            # ⚠ the loop above runs in a subshell, so recount here for the prompt
            _n=$(printf '%s\n' "$_scan" | wc -l)
            echo ""
            echo "  ⚠ below -70 dBm the link is marginal. On a DASI station that"
            echo "    is still often the right trade — weigh it against the noise"
            echo "    a cable puts into the receiver."
        fi
        echo ""
        rd -r -p "Pick a number, type an SSID (hidden networks), r = rescan, Enter = skip: " _pick
        case "$_pick" in
            "")  WIFI_SUMMARY="skipped at the network list (radio $dev available)"; return ;;
            [Rr]) continue ;;
            ''|*[!0-9]*) _ssid="$_pick" ;;                       # not a number → an SSID
            *)   _ssid=$(printf '%s\n' "$_scan" | sed -n "${_pick}p" \
                         | sed 's/^ *//; s/  .*//')
                 if [ -z "$_ssid" ]; then echo "  ✗ no entry $_pick"; continue; fi ;;
        esac
        [ -n "$_ssid" ] || { echo "  ✗ please enter an SSID"; continue; }

        # An inner loop, so a mistyped passphrase costs a retype and not a
        # rescan and a re-pick.  rob, 2026-09-29, after a rejected passphrase:
        # "it should go back and prompt and repeat, or quit ... the user should
        # have repeated opportunities to select the SSID and enter a password."
        while :; do
            # -s: the passphrase must not be echoed to a console that, during
            # an install, is routinely being watched by whoever is in the room.
            echo ""
            rd -rs -p "Passphrase for \"$_ssid\" (Enter if open): " _pass
            echo ""
            # Say how long this takes.  Association, DHCP/SLAAC and -- on an
            # IPv6-only AP -- standing up the resolver and CLAT add up to tens
            # of seconds of silence, which rob read as a possible hang
            # (2026-09-29): "I wasn't sure whether it was hanging or not."
            echo "  joining $_ssid ... (this can take 10-30 s: association,"
            echo "  then an address, then a resolver if it is an IPv6-only AP)"
            # ⛔ CAPTURE THE STATUS — never test the pipeline.  `cmd | sed`
            # reports SED's exit status, which is 0 no matter what the join
            # did, so EVERY failed join was recorded as a success and the
            # wizard walked straight on.  rob hit this on the first real use:
            # "it says failed ... and then it went on. That's not what I
            # wanted."  The join itself was reporting the failure correctly;
            # the wizard was throwing the answer away.
            _out=$(printf '%s' "$_pass" | "$WIFI_TOOL" join "$_ssid" 2>&1)
            _rc=$?
            _pass=""
            printf '%s\n' "$_out" | sed 's/^/    /'
            if [ "$_rc" = 0 ]; then
                WIFI_SUMMARY="joined \"$_ssid\" on $dev"
                return
            fi
            echo "  ✗ could not join \"$_ssid\"."
            case "$_out" in
                *WRONG_KEY*|*4-Way*|*4-way*|*handshake*|*auth*)
                    echo "    The access point rejected that passphrase." ;;
            esac
            while :; do
                rd -r -p "  [p] re-enter passphrase · [s] select another network · [q] skip Wi-Fi: " _wq
                case "${_wq:-p}" in
                    [Pp]*) break ;;        # same SSID, ask for the passphrase again
                    [Ss]*) continue 3 ;;   # back out to the scan + picker
                    [Qq]*) WIFI_SUMMARY="not joined — \"$_ssid\" refused the passphrase (radio $dev available)"
                           return ;;
                    *) echo "  ✗ please answer p, s, or q" ;;
                esac
            done
        done
    done
}

ask_rac() {
    echo ""
    # Station class decides the gateway ladder (rob 2026-08-09): DASI = the
    # HamSCI-managed install shape, prefers vpn.hamsci.org and may walk down
    # to an unsecured tunnel; everything else is an ordinary WsprDaemon-group
    # station, gw2 secure ONLY.  Default follows the image profile so later
    # image builds can flip it (SIGMOND_RAC_PROFILE=standard -> default No).
    if [ "$RAC_PROFILE" = "standard" ]; then _dp="y/N"; else _dp="Y/n"; fi
    rd -r -p "Is this a DASI (HamSCI) station? [$_dp] " _dq
    _ddef="Y"; [ "$RAC_PROFILE" = "standard" ] && _ddef="N"
    case "${_dq:-$_ddef}" in
        [Nn]*) RAC_PROFILE="standard" ;;
        *)     RAC_PROFILE="dasi" ;;
    esac
    if [ "$RAC_PROFILE" = "dasi" ]; then
        while :; do
            rd -r -p "DASI unit number (1-99, e.g. 3 for DASI-003${DASI_NUM:+; current $DASI_NUM}; Enter to skip): " _dn
            _dn="${_dn:-$DASI_NUM}"
            [ -z "$_dn" ] && break
            echo "$_dn" | grep -qE '^[1-9][0-9]?$' && { DASI_NUM="$_dn"; break; }
            echo "  ✗ DASI numbers are 1-99 (DASI-001 … DASI-099)"
        done
        if [ -n "$DASI_NUM" ]; then
            _rn=$((220 + DASI_NUM))
            echo "  DASI-$(printf '%03d' "$DASI_NUM") maps deterministically to RAC #$_rn:"
            echo "    VM ssh :$((RAC_BASE_VMSSH+_rn)) · ka9q-web :$((RAC_BASE_VMWEB+_rn)) · host ssh :$((RAC_BASE_HSSH+_rn)) · host UI :$((RAC_BASE_HUI+_rn))"
            echo "  Secure HamSCI access (vpn.hamsci.org:35736, TLS + trust-on-first-use)"
            echo "  needs no token or account — this station's key is filed on first connect."
        else
            echo "  No DASI number yet. If the station designator names a DASI unit"
            echo "  (DASI-007, DASI2-07) the number is taken from it at the naming step."
            echo "  Otherwise this station registers with gw2.wsprdaemon.org, which"
            echo "  auto-assigns a RAC in its 500 block — NOT a HamSCI number."
        fi
    fi
    build_rac_tiers
    echo ""
    echo "Remote access comes up by itself; this wizard asks nothing about it."
    echo "It gives your fleet admin the only effective way to support this"
    echo "station: a tunnel the station dials out, with nothing opened on your"
    echo "router."
    echo "  Registering sends two things to the gateway: this station's name"
    echo "  and this host's public key."
    echo "  You hold the switch. In the decoder VM, at any time:"
    echo "      smd remote off      turn it off (it stays off across reboots)"
    echo "      smd remote on       turn it on again"
    echo "      smd remote status   show the state"
    echo ""
    if [ "$RAC_PROFILE" = "standard" ]; then
        echo "  Gateway: $RAC_SERVER, secure only."
    else
        echo "  Gateways are tried in order, most secure first:"
        echo "$RAC_TIERS" | while IFS='|' read -r _l _c _r _t _p; do
            [ -n "$_c" ] && echo "    · $_l  ($_c:$_p)"
        done
        echo "  The tier that answers is reported at the end of the install."
    fi
    # When equipment is missing, the tunnel is the most valuable thing the
    # install can still achieve: it lets someone remote help finish the build.
    if [ "$HAVE_RX888" = 0 ] || [ "$HAVE_GPSDO" = 0 ] || [ "$HAVE_TS1" = 0 ] || [ "$HAVE_MAG" = 0 ]; then
        echo ""
        echo "  ** Some equipment was not detected (see above).  Remote access lets"
        echo "     the fleet admin connect and help finish the install once the"
        echo "     missing parts are fitted. **"
    fi
}

ask_psws() {
    echo ""
    echo "HamSCI PSWS (space-weather / GRAPE uploads) — optional. If this station"
    echo "has a PSWS account (https://pswsnetwork.eng.ua.edu/), enter its IDs now."
    echo "The upload KEY is registered later from any SSH session — the VM's login"
    echo "banner walks you through it (no copy-paste needed on this console)."
    PSWS_ID=""
    while :; do
        rd -r -p "PSWS station ID (e.g. S000123, Enter to skip): " PSWS_ID
        PSWS_ID=$(echo "$PSWS_ID" | tr '[:lower:]' '[:upper:]' | tr -d ' ')
        [ -z "$PSWS_ID" ] && break
        echo "$PSWS_ID" | grep -qE '^S[0-9]{6}$' && break
        echo "  ✗ PSWS station IDs look like S000123 (S + 6 digits)"
    done
    # ONE station id per site.  The wizard used to ask for a second one just
    # for the magnetometer; no station ever answered it differently, and two
    # station identities per site made every "which station is this?" question
    # ambiguous.  Instruments differ by instrument id, not by station.
    PSWS_GRAPE=""; PSWS_MAG=""
    if [ -n "$PSWS_ID" ]; then
        rd -r -p "  GRAPE instrument ID from the portal (e.g. 172, Enter if none): " PSWS_GRAPE
        PSWS_GRAPE=$(echo "$PSWS_GRAPE" | tr -d ' ')
        rd -r -p "  magnetometer instrument number from the portal (e.g. 84, Enter if none): " PSWS_MAG
        PSWS_MAG=$(echo "$PSWS_MAG" | tr -d ' ')
    fi
}

# ── fleet heartbeat: REMOVED ───────────────────────────────────────────────
# ⛔ A station no longer opens a direct connection to wd30, and this wizard no
# longer asks about one (rob, 2026-10-29).
#
# What it used to do: ask "Send status heartbeats?", default ON, and write
# [heartbeat] host=wd30.wsprdaemon.org port=38222 into site-profile.toml, so
# every new station held an outbound ssh to one operator's box on a
# router-forwarded port.
#
# Why it is gone: station status moves onto the UPLOAD path in Phase 3 —
# carried in the client's own tar and delivered through the reflector, the
# same channel the spots already use (sigmond tasks/plan-status-via-uploader.md
# and tasks/plan-operator-commands-via-uploader.md).  That path is
# outbound-only, already authenticated by the station's gateway account,
# already replicated to wd10/wd20/wd30, and needs no second destination.
# Keeping the prompt would hand every greenfield station a direct dependency
# on a host that is, in the wizard's own earlier words, "a temporary home for
# the fleetboard".
#
# ⚠ This removes the prompt and the configuration, NOT the sender.
# lib/sigmond/heartbeat.py and the units stay, so a station already configured
# keeps working until Phase 3 lands.  Nothing NEW is pointed at wd30.

ask_names() {
    # Station naming convention (rob 2026-07-29): the decoder VM carries the
    # station designator, the Proxmox host carries designator-PM. Default
    # derives from the reporter ID (AC0G/B4 → AC0G-B4), but multi-station
    # sites or generic deployments can override (DASI2-01 / DASI2-01-PM).
    local DES_DEFAULT
    DES_DEFAULT=$(echo "$REPORTER" | tr '/' '-')
    echo ""
    echo "Station names: the decoder VM takes the station designator and the"
    echo "Proxmox host takes designator-PM (e.g. AC0G-B4 + AC0G-B4-PM, or"
    echo "DASI2-01 + DASI2-01-PM for numbered deployments)."
    rd -r -p "Station designator [$DES_DEFAULT]: " DES
    DES=$(echo "${DES:-$DES_DEFAULT}" | tr -cd 'A-Za-z0-9-')
    [ -z "$DES" ] && DES="$DES_DEFAULT"
    VMNAME="$DES"
    PMNAME="$DES-PM"
    derive_dasi_num
}

# ── station role questions ─────────────────────────────────────────────
ask_role() {
    if [ "$STATION_ROLE_ASK" = 0 ]; then
        echo ""
        echo "  Station role: $STATION_ROLE (given by --role or SIGMOND_ROLE)"
        return 0
    fi
    local _def=1 _r
    [ "$STATION_ROLE" = radiod-only ] && _def=2
    echo ""
    echo "  What does this station run?"
    echo "    1) full: radiod AND the decoders (WSPR, FT8, GRAPE timing,"
    echo "       magnetometer), which upload what they decode"
    echo "    2) radiod only: radiod publishes the SDR's streams on the LAN for a"
    echo "       decoder host elsewhere; nothing is decoded or uploaded here"
    echo "       (not available on the appliance yet: see docs/operator/radiod-only.md)"
    while :; do
        rd -r -p "Station role, 1 or 2 [$_def]: " _r
        case "${_r:-$_def}" in
            1|[Ff]ull) STATION_ROLE=full; break ;;
            2|radiod-only|radiod|"radiod only") STATION_ROLE=radiod-only; break ;;
            *) echo "  ✗ 1 (full) or 2 (radiod only)" ;;
        esac
    done
}

ask_station_call() {
    # A radiod-only station uploads nothing, so it has no reporter id to ask
    # for.  It still has a callsign: the site profile, the remote-access name
    # and the station designator below are all built from it.
    REPORTER=""
    echo ""
    echo "  The station's callsign. It identifies this station; the station"
    echo "  designator asked for later is built from it."
    while [ -z "$REPORTER" ]; do
        rd -r -p "Station callsign, optionally /suffix (e.g. AC0G/B4 — required): " REPORTER
        REPORTER=$(echo "$REPORTER" | tr '[:lower:]' '[:upper:]' | tr -d ' ')
        if [ -z "$REPORTER" ]; then echo "  ✗ required — please enter your callsign"; continue; fi
        echo "$REPORTER" | grep -qE '^[A-Z0-9]{3,}(/[A-Z0-9]+)?$' || { echo "  ✗ that doesn't look like a callsign"; REPORTER=""; continue; }
    done
    CALLSIGN="${REPORTER%%/*}"
}

station_is_radiod_only() {
    [ "${STATION_ROLE:-full}" = radiod-only ]
}

ask_station_id() {
    if station_is_radiod_only; then ask_station_call; else ask_reporter; fi
}

ask_psws_for_role() {
    # PSWS ids are for the decoders' uploads; a radiod-only station has none.
    if station_is_radiod_only; then
        PSWS_ID=""; PSWS_GRAPE=""; PSWS_MAG=""
    else
        ask_psws
    fi
}

# ⛔ A STATION WITH DECODERS ENABLED IS NOT MADE RADIOD-ONLY HERE.  The
# radiod-only profile drops [reporters], so once `smd config render` ran, the
# decoders still running would fall back to the bare callsign as their
# reporter id and silently move the station's wsprnet / PSKReporter credit
# (CLAUDE.md, "NO IDENTITY IS SENT").  So before anything is written, read
# what the VM has enabled and refuse while anything a radiod-only host does
# not run is on (the same set as sigmond.station_role.ALLOWED_ON_RADIOD_ONLY).
# The probe prints TOPOLOGY-OK first: a silent agent or a topology.toml that
# does not parse refuses too, rather than passing as "nothing enabled".  An
# absent file is a fresh VM, where nothing is enabled.
radiod_only_probe_cmd() {
    cat <<'PROBEEOF'
python3 - <<'PYEOF'
import tomllib
try:
    d = tomllib.load(open("/etc/sigmond/topology.toml", "rb"))
except FileNotFoundError:
    d = {}
print("TOPOLOGY-OK")
for n, c in (d.get("component") or {}).items():
    if isinstance(c, dict) and c.get("enabled") is True:
        print({"radiod": "ka9q-radio"}.get(n, n))
PYEOF
PROBEEOF
}
radiod_only_vm_gate() {
    station_is_radiod_only || return 0
    local _out _n _barred=""
    _out=$(guest_out 30 "$(radiod_only_probe_cmd)")
    if ! printf '%s\n' "$_out" | grep -qx TOPOLOGY-OK; then
        say "ERROR: could not read what the decoder VM has enabled (/etc/sigmond/topology.toml),"
        say "       so it cannot be made radiod-only safely.  Nothing was written."
        say "       Check the VM (sigmond-vm smd status), then rerun: sigmond-setup --reconfigure"
        return 1
    fi
    for _n in $(printf '%s\n' "$_out" | grep -vx TOPOLOGY-OK); do
        case "$_n" in
            ka9q-radio|igmp-querier|ka9q-web) ;;
            *) _barred="$_barred $_n" ;;
        esac
    done
    [ -z "$_barred" ] && return 0
    say "ERROR: a radiod-only station runs only ka9q-radio, igmp-querier and ka9q-web,"
    say "       and the decoder VM has enabled:$_barred"
    say "       Disable them in the VM (log in with sigmond-vm), then rerun"
    say "       sigmond-setup --reconfigure:"
    say "         smd disable$_barred"
    say "       Nothing was written."
    return 1
}

# ── take the console cleanly ────────────────────────────────────────────
# sigmond-wizard.service has Conflicts=getty@tty1, but systemd stops getty
# ASYNCHRONOUSLY: getty routinely gets "login:" onto the screen just before
# it dies.  v3.25 printed blank lines first, but blank lines can't win a
# race — "login:" can land AFTER they've flushed, putting the banner back
# on the login line (mjh, v3.25 test 2026-08-09).  So wait for getty@tty1
# to actually be gone (bounded) before emitting the first byte; the leading
# blank line then lands below whatever getty last wrote.
for _i in $(seq 1 50); do
    _gst=$(systemctl show -p ActiveState --value getty@tty1.service 2>/dev/null)
    case "$_gst" in active|activating|deactivating) sleep 0.2 ;; *) break ;; esac
done
sleep 1
printf '\n\n'
echo "════════════════════════════════════════════════════════════════"
echo "  Sigmond appliance — first-boot station setup"
echo "════════════════════════════════════════════════════════════════"
echo ""
echo "  This asks a short series of questions about the station, then"
echo "  configures the Proxmox host and the decoder VM.  Nothing is"
echo "  applied until you confirm at the review screen."
echo ""
echo "  Prompt conventions:  [bracketed] values are defaults — press Enter"
echo "  to accept them.  'e.g.' values are examples only — those answers"
echo "  are required (or say 'Enter to skip' when optional)."
echo ""
# Console-only pacing gate: on a tty it lets the operator take in the
# banner before questions start.  On piped stdin it must NOT run — it
# silently ate the first answer, desyncing every prompt after it (the
# 2026-08-11 nested-test hunt; the theft is invisible because bash
# suppresses read -p prompts on non-tty stdin).
if [ -t 0 ]; then rd -r -p "  Press Enter to begin: " _; fi
echo ""

preflight_devices
ask_role
radiod_only_appliance_refusal || exit 1
radiod_only_vm_gate || exit 1
ask_station_id
ask_grid
ask_antenna
# Before ask_rac on purpose: remote access is only meaningful over a link that
# works, and on a cable-free DASI box this is the step that creates one.
ask_wifi
# After ask_wifi on purpose: on a cable-free DASI box that step is what creates
# the link, so judging connectivity before it would abort installs that were
# about to be fine.
require_uplink
ask_rac
ask_psws_for_role
ask_ntp
ask_names

# ── review: everything on one screen, any entry editable ───────────────────
while :; do
    echo ""
    echo "  ── Review — nothing is applied yet ──────────────────"
    if station_is_radiod_only; then
        echo "     Role:      radiod only (to change it, answer n and rerun)"
        echo "  1) Callsign:  $REPORTER"
    else
        echo "  1) Reporter:  $REPORTER"
    fi
    echo "  2) Grid:      $GRID"
    echo "  3) Antenna:   ${ANTENNA:-(none)}"
    _rgw="$(echo "$RAC_TIERS" | head -1 | cut -d'|' -f2)"
    if [ -n "$DASI_NUM" ] && [ "$RAC_PROFILE" != "standard" ]; then
        _rwhich="DASI-$(printf '%03d' "$DASI_NUM") → RAC $((220 + DASI_NUM))"
    else
        _rwhich="number auto-assigned by the gateway"
    fi
    echo "  4) Remote:    via ${_rgw} ($_rwhich)"
    echo "                (comes up by itself; switch it in the decoder VM: smd remote off / on)"
    if station_is_radiod_only; then
        echo "  5) PSWS:      (not used on a radiod-only station)"
    elif [ -n "$PSWS_ID" ]; then
        echo "  5) PSWS:      station $PSWS_ID${PSWS_GRAPE:+  grape=$PSWS_GRAPE}${PSWS_MAG:+  mag=$PSWS_MAG}  (key registered after install)"
    else
        echo "  5) PSWS:      (skipped)"
    fi
    echo "  6) Names:     VM $VMNAME · Proxmox host $PMNAME"
    echo "  7) Wi-Fi:     ${WIFI_SUMMARY:-(not offered)}"
    if [ -n "${NTP_LOCAL:-}" ]; then
        echo "  8) Time:      local NTP $NTP_LOCAL (no public servers)"
    else
        echo "  8) Time:      $NTP_PUBLIC_POOL, max $NTP_MAXSOURCES sources"
    fi
    # Every other answer is inert until Apply; a Wi-Fi join is a live link the
    # moment it succeeds.  Say so rather than let the header above imply
    # otherwise — an operator who aborts here still has the association.
    case "$WIFI_SUMMARY" in
        joined*) echo "                (already live — a link, not a setting applied later)";;
    esac
    echo "  ─────────────────────────────────────────────────────"
    rd -r -p "Apply? [Y = apply / 1-8 = re-edit that entry / n = abort] " OK
    case "${OK:-Y}" in
        1) ask_station_id;;
        2) ask_grid ask;;
        3) ask_antenna;;
        4) ask_rac;;
        5) ask_psws_for_role;;
        6) ask_names;;
        7) ask_wifi;;
        8) ask_ntp;;
        [Nn]*) say "aborted by operator — nothing was applied. Rerun any time: sigmond-setup"; exit 1;;
        [Yy]*|"") break;;
        *) echo "  ✗ Y, n, or an entry number 1-8";;
    esac
done

# ⛔ RE-CHECK THE UPLINK AT APPLY.  Review entry 8 re-runs ask_wifi, and joining
# a different AP can take down the very link the earlier gate passed on — so
# the last thing checked before anything is applied must be the link itself.
# Cheap (one DNS lookup and one HEAD) and it reuses the same retry loop.
require_uplink

# ── station names: VM = designator, Proxmox host = designator-PM ────────────
# Applied FIRST: everything after this uses qm, and a Proxmox single-node
# rename moves the node's config dir — do it before touching the VM, verify
# qm still works, and revert if it doesn't. pmxcfs keys node data by
# hostname: restart pve-cluster, then adopt the VM configs into the new
# node dir.
OLDHOST=$(hostname)
if [ "$PMNAME" != "$OLDHOST" ]; then
    say "renaming Proxmox host: $OLDHOST → $PMNAME"
    hostnamectl set-hostname "$PMNAME" 2>/dev/null || hostname "$PMNAME"
    sed -i "s/\b$OLDHOST\b/$PMNAME/g" /etc/hosts 2>/dev/null
    [ -f /etc/postfix/main.cf ] && sed -i "s/\b$OLDHOST\b/$PMNAME/g" /etc/postfix/main.cf 2>/dev/null
    systemctl restart pve-cluster 2>/dev/null
    # wait for pmxcfs to mount, then create the new node dir OURSELVES:
    # pmxcfs materializes nodes/<name> lazily — sometimes minutes after the
    # restart (observed 2026-07-29: a 54s wait wasn't enough, which made the
    # guard revert two good renames). mkdir inside the fuse fs is legal and
    # deterministic.
    for i in $(seq 1 15); do [ -d /etc/pve/nodes ] && break; sleep 2; done
    mkdir -p "/etc/pve/nodes/$PMNAME/qemu-server" 2>/dev/null
    [ -d "/etc/pve/nodes/$OLDHOST/qemu-server" ] && \
        mv "/etc/pve/nodes/$OLDHOST/qemu-server/"*.conf "/etc/pve/nodes/$PMNAME/qemu-server/" 2>/dev/null
    systemctl restart pveproxy pvedaemon 2>/dev/null
    # pmxcfs can take a while to settle after the restart — a single-shot
    # qm check 3s in reverted a PERFECTLY GOOD rename (nested run
    # 2026-07-29); give it up to 45s before declaring the rename broken
    QOK=0
    for i in $(seq 1 15); do
        qm status "$VMID" >/dev/null 2>&1 && { QOK=1; break; }
        sleep 3
    done
    if [ "$QOK" = 1 ]; then
        # confs adopted + qm healthy: retire the old node dir (a leftover
        # empty node lingers in the GUI forever otherwise)
        rm -rf "/etc/pve/nodes/$OLDHOST" 2>/dev/null
    else
        say "WARN: node rename broke qm — reverting to $OLDHOST"
        hostnamectl set-hostname "$OLDHOST" 2>/dev/null || hostname "$OLDHOST"
        sed -i "s/\b$PMNAME\b/$OLDHOST/g" /etc/hosts 2>/dev/null
        systemctl restart pve-cluster 2>/dev/null; sleep 5
        [ -d "/etc/pve/nodes/$PMNAME/qemu-server" ] && \
            mv "/etc/pve/nodes/$PMNAME/qemu-server/"*.conf "/etc/pve/nodes/$OLDHOST/qemu-server/" 2>/dev/null
        rm -rf "/etc/pve/nodes/$PMNAME" 2>/dev/null
        systemctl restart pveproxy pvedaemon 2>/dev/null; sleep 3
        PMNAME="$OLDHOST"
    fi
fi
qm set "$VMID" --name "$VMNAME" >/dev/null 2>&1 && say "decoder VM named $VMNAME"

# ── push identity into the decoder VM ───────────────────────────────────────
say "writing site-profile.toml into VM $VMID"
# PSWS: ids now, key later — `smd config render` in the VM generates the
# station key, arms the login banner that shows the pubkey to register at
# the portal, and `smd psws verify` (run over ssh, where copy-paste works)
# proves the handshake.
PSWS_TOML=""
if [ -n "$PSWS_ID" ]; then
    PSWS_TOML="
[psws]
enabled    = true
station_id = \"$PSWS_ID\"

[psws.instruments]"
    [ -n "$PSWS_GRAPE" ] && PSWS_TOML="$PSWS_TOML
\"hf-timestd\"   = \"$PSWS_GRAPE\""
    [ -n "$PSWS_MAG" ] && PSWS_TOML="$PSWS_TOML
\"mag-recorder\" = \"$PSWS_MAG\""
    PSWS_TOML="$PSWS_TOML
"
fi
# A radiod-only station names its profile, which bin/sigmond-firstrun-bringup
# brings up, and carries nothing only a decoder reads: no reporter id, no PSWS
# ids.  The [uploads] block stays, so a station later switched to full starts
# with its sink switch off like any fresh one.  A full station's file is
# unchanged byte for byte (tests/test_wizard_role.py).
ROLE_TOML=""
REPORTERS_TOML="[reporters]
reporter_id = \"$REPORTER\""
if [ "$STATION_ROLE" = radiod-only ]; then
    ROLE_TOML="
profile     = \"radiod-only\""
    REPORTERS_TOML=""
    PSWS_TOML=""
fi
UPLOADS_TOML=$(uploads_toml)
PROFILE=$(cat <<PEOF
# Written by the Sigmond appliance first-boot wizard $(date -u +%Y-%m-%dT%H:%MZ)
[station]
callsign    = "$CALLSIGN"
grid_square = "$GRID"
description = "$ANTENNA"$ROLE_TOML
$PSWS_TOML
$REPORTERS_TOML
$UPLOADS_TOML

[host]
hostname = "$VMNAME"
PEOF
)
B64=$(echo "$PROFILE" | base64 -w0)
gexec 30 "echo $B64 | base64 -d > /etc/sigmond/site-profile.toml.new" \
    || { say "ERROR: could not write site-profile.toml in guest"; exit 1; }
# profile-install keeps a site sink switch the station already set; a plain
# overwrite would reset it on every --reconfigure (§10.3 item 2).  Ask first
# whether this VM's smd knows the verb, so that a refusal of the new file
# (invalid TOML, say, from a double quote in an answer) never falls through
# to installing it whole.
# An older smd has no profile-install.  Installing the profile whole is safe
# only when the guest affirmatively answers that the live profile has no
# [uploads] header (a missing live file passes too: nothing to lose).  gexec
# returns 0 only when the agent answered with exit 0, so a block, a dead agent
# and a transient failure all refuse, and the live profile stays as it is.
if gexec_unit 30 profile-probe "smd config profile-install --help >/dev/null 2>&1"; then
    gexec_unit 30 profile-install "smd config profile-install /etc/sigmond/site-profile.toml.new" \
        || { say "ERROR: smd config profile-install refused the new site-profile.toml — most often a double quote or backslash in an answer; see $LOG"; exit 1; }
elif gexec 30 "! grep -qsE '^[[:space:]]*\\[uploads\\]' /etc/sigmond/site-profile.toml"; then
    say "WARN: this VM's sigmond predates 'smd config profile-install', so the wizard"
    say "      installs the profile whole, as earlier wizards did.  The live profile sets"
    say "      no [uploads] block, so none is lost.  Check 'smd upload status'; change it"
    say "      with 'smd upload on', 'smd upload hold' or 'smd upload discard'."
    gexec 30 "mv -f /etc/sigmond/site-profile.toml.new /etc/sigmond/site-profile.toml" \
        || { say "ERROR: could not install site-profile.toml in guest"; exit 1; }
else
    gexec 30 "rm -f /etc/sigmond/site-profile.toml.new" || true
    say "ERROR: this VM's sigmond predates 'smd config profile-install', and its site-profile.toml"
    say "       sets the site sink switch ([uploads]).  Installing the new profile whole would reset it."
    say "       Ask your fleet admin to update this VM's sigmond, then run the wizard again."
    say "       The live site profile is unchanged."
    exit 1
fi

# The role where smd reads it in the VM (sigmond.station_role).  Written for
# both roles: a --reconfigure from radiod-only back to full must lift the
# refusal that keeps decoders off a radiod-only host.  ASCII, through gexec.
gexec 15 "mkdir -p /etc/sigmond && echo $STATION_ROLE > /etc/sigmond/station-role" \
    || say "WARN: could not record the station role ($STATION_ROLE) in the VM"

# The VM's host name before personalize renames it.  A pre-loaded image named
# its radiod after that host (radiod@W3USR-004 on what became N0AX-S,
# 2026-12); the relocation block below renames the radiod to follow.
OLD_VM_HOST=$(guest_out 15 "hostname -s 2>/dev/null" | tr -cd 'A-Za-z0-9._-')
say "personalizing VM (new machine-id, SSH host keys, hostname)..."
gexec_unit 600 personalize "smd admin personalize --reset-identity --yes" \
    || { say "ERROR: personalize failed — see $LOG"; exit 1; }
# ⛔ Pin the VM's NEW host key on this host, read over the guest-agent channel
# (authoritative; no network scan to trust).  Nothing pinned it before, so
# every PM -> VM ssh (fleet-ssh's nested hop, pm-align, site-restore) failed
# BatchMode with "Host key verification failed" -- AC0G-ND, v3.67,
# 2026-10-05, fixed there by hand.  Both names the PM uses: the /30 address
# and the vm-ssh relay.  Replaces any stale pin from an earlier install.
VMKEY=$(qm guest exec "$VMID" --timeout 15 -- cat /etc/ssh/ssh_host_ed25519_key.pub 2>/dev/null </dev/null \
        | grep -o '"out-data" *: *"[^"]*"' | sed 's/.*: *"//;s/\\n"$//;s/"$//' | awk '{print $1" "$2}')
if [[ "$VMKEY" == ssh-ed25519\ * ]]; then
    install -d -m 700 /root/.ssh; touch /root/.ssh/known_hosts; chmod 600 /root/.ssh/known_hosts
    for h in 10.99.0.2 '[127.0.0.1]:12222'; do
        ssh-keygen -R "$h" -f /root/.ssh/known_hosts >/dev/null 2>&1
        echo "$h $VMKEY" >> /root/.ssh/known_hosts
    done
    say "pinned the decoder VM's host key on this host"
else
    say "WARN: could not read the VM's host key — PM -> VM ssh will refuse until pinned"
fi
# Not on a radiod-only station: it has no client configs or uploads for the
# profile to reach (smd bringup radiod-only skips render the same way).
if ! station_is_radiod_only; then
say "rendering site config in VM..."
gexec_unit 600 render "smd config render" \
    || say "WARN: smd config render reported issues (continuing; rerun inside VM)"
fi

# ⛔ Both heartbeat timers are DISARMED, in the VM and on this host, and this
# wizard no longer offers to arm either (rob, 2026-10-29).  Status moves onto
# the upload path in Phase 3 and rides the client's own tar through the
# reflector; until then a fresh station simply does not report, which is the
# intended state and not a fault.
#
# Disarm rather than merely skip: a RERUN of this wizard on a station that was
# configured by an older build must actively take the timer down, or the old
# answer survives a wizard that no longer has a question for it.
gexec 30 "systemctl disable --now sigmond-heartbeat.timer 2>/dev/null; true"
gexec 30 "systemctl disable --now sigmond-status-slow.timer 2>/dev/null; true"

# ── time source: apply to BOTH planes (ntp_apply_both_planes) ─────────────
say "setting the time source (${NTP_LOCAL:-$NTP_PUBLIC_POOL, max $NTP_MAXSOURCES})..."
ntp_apply_both_planes || true

# The PM shipped its own heartbeat emitter to the same destination.  It is no
# longer set up here, and an existing one is taken down, for the same reason as
# the VM timer above: no station opens a direct connection to wd30.
systemctl disable --now pm-heartbeat.timer 2>/dev/null; true

# mag-recorder's PSWS station: render pushes the SITE PSWS station id, but the
# magnetometer often lives under its OWN portal station (field gap, AC0G-B4
# 2026-07-30).  Its callsign, grid and position are not set here any more:
# `smd config reconcile` fills them, with every other client's, from the
# station identity (see the relocation block below).
if [ -n "${PSWS_MAG:-}" ]; then
    MAGST="$PSWS_ID"
    gexec 30 "C=/etc/mag-recorder/mag-recorder-config.toml; [ -f \$C ] && { sed -i -e \"s|^psws_station_id  = .*|psws_station_id  = \\\"$MAGST\\\"|\" \$C; systemctl try-restart mag-recorder 2>/dev/null; }; true" \
        || say "WARN: could not set the mag-recorder PSWS station"
fi

# ── FFT wisdom seed + location authority ───────────────────────────────────
# TWO structural gaps found on B4 + rob's Kamrui (2026-07-27/28, root-caused
# in smd @9b015f2): (a) NOTHING in the wizard/clone flow ever mints a radiod
# instance — `config render` only renders config for existing instances, and
# minting lives solely in `smd config init radiod`, reached via `smd bringup`;
# (b) nothing reacts to an RX888 that appears (or gets replugged out of an
# FX3 wedge) after setup. Net effect: every appliance deploy ended with
# radiod never started.
#
# The sentinel closed both by polling, and closed (b) by STARTING the stack
# unasked — see the retirement note below. Each gap now has its own answer.
# The wizard closes (a) itself: it calls `smd bringup` where it can see the
# RX888, and the operator standing at the console supplies the consent. An
# operator closes (b) with `smd adopt`, whenever the hardware turns up. So
# the appliance keeps a periodic job here only for the one thing that
# genuinely repeats — re-asserting the GPSDO position.
# Also: `smd apply` refuses to START radiod until /etc/fftw/wisdomf exists,
# and the in-VM planner grinds >1 h on first boot — seed wisdom from the
# build fleet first (fftw silently ignores entries foreign to the CPU).
# appliance version visible inside the VM too (rob 2026-07-30) — same
# path as on the host; placed after personalize so identity reset can't
# touch it
# Guard (spec 4.1, 7.1): stamp only a VM with no version.  The host's copy is
# install-time; a newer VM must not claim the host's old release.
gexec 15 "[ -s /etc/sigmond-appliance/version ] || { mkdir -p /etc/sigmond-appliance; echo '$(cat /etc/sigmond-appliance/version 2>/dev/null || echo unknown)' > /etc/sigmond-appliance/version; }" \
    || say "WARN: could not stamp appliance version into the VM"
# Component pin manifest: the importer installs the host copy, but `smd doctor`
# and the heartbeat run IN THE VM and read the same path there -- without this
# copy every imaged decoder VM reports "manifest: unassessed" and the drift
# check the manifest exists for never runs (AI6VN v3.37, 2026-09-05).
if [ -s /etc/sigmond-appliance/manifest.txt ]; then
    # Guard (spec 4.1, 7.1): copy only into a VM with no manifest of its own.
    gexec 30 "[ -s /etc/sigmond-appliance/manifest.txt ] || { echo $(base64 -w0 /etc/sigmond-appliance/manifest.txt) | base64 -d > /etc/sigmond-appliance/manifest.txt; }" \
        || say "WARN: could not copy the component manifest into the VM — drift check unavailable there"
fi

if [ -f /root/sigmond-appliance/wisdomf-seed ]; then
    say "seeding FFT wisdom into the VM (radiod start is gated on it)"
    gexec 30 "[ -s /etc/fftw/wisdomf ] || { mkdir -p /etc/fftw; echo $(base64 -w0 /root/sigmond-appliance/wisdomf-seed) | base64 -d > /etc/fftw/wisdomf; }" \
        || say "WARN: could not seed FFT wisdom — first radiod start waits on the planner"
fi
# sigmond-site-timing: everything the timing chain needs from the local
# site, discovered and wired automatically after bringup (rob 2026-07-29:
# NO manual-only fixes — whatever the live station needed by hand must be
# in the greenfield flow). Safe to rerun any time.
# Since 2026-11-15 the script lives in sigmond: the VM's own checkout holds
# it, and /usr/local/sbin/sigmond-site-timing links there (sigmond's
# install.sh made the link when the golden VM was built; this repeats it).
# A VM whose sigmond predates the move gets the copy an older stick staged,
# written beside the target and moved over it, never through a link.
say "installing the site-timing auto-wiring helper in the VM"
ST_LINK=/opt/git/sigmond/sigmond/scripts/install/site-timing-link.sh
if gexec 60 "[ -f $ST_LINK ] && bash $ST_LINK"; then
    :
elif [ -f /root/sigmond-appliance/sigmond-site-timing ]; then
    gexec 60 "echo $(base64 -w0 /root/sigmond-appliance/sigmond-site-timing) | base64 -d > /usr/local/sbin/.sigmond-site-timing.new && chmod 755 /usr/local/sbin/.sigmond-site-timing.new && mv -f /usr/local/sbin/.sigmond-site-timing.new /usr/local/sbin/sigmond-site-timing" \
        || say "WARN: could not install sigmond-site-timing"
else
    say "WARN: sigmond-site-timing not in the VM's sigmond and not staged — timing chain will need manual wiring"
fi
lan_trust_record
# ⛔ Tell the VM which network the SITE is on.  site-timing discovers a LAN
# stratum-1 (T4) and a GNSS VTEC stream (:9000) by scanning the VM's own
# kernel route -- but since v3.50 the VM sits on the host-only 10.99.0.0/30
# (a /29 since 2026-11) behind this host, so it scanned a handful of
# addresses holding nothing but us.
# AC0G-ND (v3.67, 2026-10-05) came up with NEITHER its LAN stratum-1 nor its
# VTEC box although both answered on 192.168.8.0/24.  Only this host sees
# the site LAN; write it where site-timing (and every rerun of it) can read it.
# The uplink is whatever device carries the IPv4 default route -- vmbr0 on a
# wired station, the wlan on a Wi-Fi-only one (sigmond-wifi never bridges it).
# Skip linkdown routes and the installer's 192.168.100.x fallback, which a
# wired PM can still hold beside its real lease, and our own host-only /30.
SITE_LAN=""
_updev=$(ip -4 route show default 2>/dev/null \
         | awk '!/linkdown/ && !/via 192\.168\.100\./{for(i=1;i<NF;i++) if($i=="dev"){print $(i+1); exit}}')
for _d in $_updev vmbr0; do
    SITE_LAN=$(ip -4 route show dev "$_d" proto kernel scope link 2>/dev/null \
               | awk '!/linkdown/ && $1 !~ /^192\.168\.100\./ && $1 !~ /^10\.99\.0\./ {print $1; exit}')
    [ -n "$SITE_LAN" ] && break
done
if [ -n "$SITE_LAN" ]; then
    gexec 15 "mkdir -p /etc/sigmond && echo '$SITE_LAN' > /etc/sigmond/site-lan" \
        && say "site LAN for discovery: $SITE_LAN" \
        || say "WARN: could not record the site LAN in the VM — T4/VTEC discovery will not find LAN servers"
else
    # a re-run at a new site must not leave the old site's subnet behind
    gexec 15 "rm -f /etc/sigmond/site-lan" || true
    say "WARN: no usable IPv4 site LAN — T4/VTEC discovery will not find LAN servers"
fi
# location authority: GPSDO position is definitive over operator entry
# (rob 2026-08-04) — ticked by the sentinel; staged from the stick
if [ -f /root/sigmond-appliance/sigmond-location-check ]; then
    gexec 60 "echo $(base64 -w0 /root/sigmond-appliance/sigmond-location-check) | base64 -d > /usr/local/sbin/sigmond-location-check && chmod 755 /usr/local/sbin/sigmond-location-check" \
        || say "WARN: could not install sigmond-location-check"
fi
say "installing the location-authority timer in the VM"
# ⛔ RETIRED 2026-09-02 — this used to be `sigmond-sdr-sentinel`, which ALSO ran
# `smd bringup dasi2 --non-interactive` whenever it saw an RX888 and no radiod
# conf.  That made hardware appearing an INSTRUCTION: a station brought its whole
# stack up, unattended and unasked, within two minutes of a device being plugged
# in.  `smd adopt` is now the only verb that starts anything, and it asks first.
#
# What survives here is the one job that genuinely is periodic — re-asserting the
# GPSDO position as the location authority.  sigmond-location-check calls
# sigmond-site-timing itself when the position moves, so a relocated station still
# re-wires its timing chain.  Hardware that appears is reported by `smd status`
# as adoptable and waits to be adopted.
LOCTICK_B64=$(base64 -w0 <<'LOCEOF'
#!/bin/bash
# sigmond-location-tick — periodic location authority (GPSDO definitive).
# Starts NOTHING.  Hardware that appears shows up in `smd status` as adoptable
# and waits for `smd adopt`.
exec 9>/run/sigmond-location-tick.lock; flock -n 9 || exit 0
[ -x /usr/local/sbin/sigmond-location-check ] || exit 0
exec /usr/local/sbin/sigmond-location-check
LOCEOF
)
LOCINST=$(cat <<INSTEOF
# sigmond ships its own location-check units (systemd/, b0503a3) and install.sh
# installs them; drift compares the installed files with those.  Writing this
# wizard's older pair over them left every fresh v3.95 image with a drift fault
# (AI6VN, AI6VN-2, 2026-11-25).  Use sigmond's units when the checkout has them.
LOC_UNITS=/opt/git/sigmond/sigmond/systemd
if [ -f \$LOC_UNITS/sigmond-location-check.service ] && [ -f \$LOC_UNITS/sigmond-location-check.timer ]; then
install -m 644 \$LOC_UNITS/sigmond-location-check.service \$LOC_UNITS/sigmond-location-check.timer /etc/systemd/system/
else
echo $LOCTICK_B64 | base64 -d > /usr/local/sbin/sigmond-location-tick
chmod 755 /usr/local/sbin/sigmond-location-tick
cat > /etc/systemd/system/sigmond-location-check.service <<'UEOF'
[Unit]
Description=Sigmond location authority: re-assert the GPSDO position
[Service]
Type=oneshot
TimeoutStartSec=300
ExecStart=/usr/local/sbin/sigmond-location-tick
UEOF
cat > /etc/systemd/system/sigmond-location-check.timer <<'TEOF'
[Unit]
Description=Periodic location authority (the GPSDO position is definitive)
[Timer]
OnBootSec=75
OnUnitActiveSec=120
[Install]
WantedBy=timers.target
TEOF
fi
systemctl daemon-reload
# Retire the predecessor wherever this wizard runs against an existing station.
systemctl disable --now sigmond-sdr-sentinel.timer 2>/dev/null || true
rm -f /etc/systemd/system/sigmond-sdr-sentinel.timer \\
      /etc/systemd/system/sigmond-sdr-sentinel.service \\
      /usr/local/sbin/sigmond-sdr-sentinel
systemctl daemon-reload
systemctl enable --now sigmond-location-check.timer
INSTEOF
)
gexec 60 "echo $(echo "$LOCINST" | base64 -w0) | base64 -d > /tmp/sig-locchk-install.sh && bash /tmp/sig-locchk-install.sh && rm -f /tmp/sig-locchk-install.sh" \
    || say "WARN: could not install the location-authority timer"

# ── relocation / reconfigure propagation (rob 2026-08-04) ──────────────────
# When bringup has already run (radiod conf exists — i.e. this is a
# reconfigure, e.g. a station staged at one site being re-gridded at its
# deployment site), rerun the site wiring so identity flows into
# hf-timestd/[station], the metrology channel envs, and mag-recorder, and
# bounce the recorders so uploads carry the new grid immediately.
#
# The client identity step in the middle runs on EVERY install, radiod or not:
# a station set up before its RX888 arrives has no radiod conf, and it is the
# only step that fills mag-recorder's callsign and grid (v3.98 candidate 2).
IDENTITY_OK=1
HAVE_RADIOD=""
if gexec 15 "ls /etc/radio/radiod@*.conf >/dev/null 2>&1"; then
    HAVE_RADIOD=1
    say "existing station detected — re-applying site wiring (relocation-safe)"
    # A radiod named for the VM's old host name takes the new one
    # (smd admin radiod rename, which also rewrites the client configs that
    # name it), and then every client's copy of the station identity --
    # callsign, reporter id, grid, position, radiod name -- follows
    # site-profile.toml (N0AX-S, 2026-12-14: six client configs kept the
    # Scranton identity).  Both before site-timing, which reads hf-timestd's
    # [station] to regenerate the metrology channels.  An older smd in the VM
    # lacks the verbs; then this skips them.
    # A failed rename can leave radiod and its clients stopped, and a
    # reconcile after it could point the clients back at the old name; so
    # the identity steps stop there, say so, and the rest of the wizard goes on.
    if [ -n "$OLD_VM_HOST" ] && gexec_unit 30 radiod-follow-probe "smd admin radiod follow-host --help >/dev/null 2>&1"; then
        if ! gexec_unit 600 radiod-follow-host "smd admin radiod follow-host --from $OLD_VM_HOST --yes"; then
            IDENTITY_OK=0
            say "ERROR: renaming radiod@$OLD_VM_HOST after the new host name FAILED; radiod and its"
            say "       clients may be STOPPED.  The rename printed what it left (see $LOG)."
            say "       The client identity step is SKIPPED.  In the VM: smd status; finish the"
            say "       rename as it says; then: smd config reconcile --retired-radiod $OLD_VM_HOST"
        fi
    fi
fi
if [ "$IDENTITY_OK" = 1 ] && gexec_unit 30 reconcile-probe "smd config reconcile --help >/dev/null 2>&1"; then
    gexec_unit 300 reconcile "smd config reconcile --apply" \
        || say "WARN: some client configs still disagree with the station identity — see $LOG; check in the VM: smd config reconcile"
elif [ "$IDENTITY_OK" = 1 ]; then
    say "WARN: this VM's smd predates 'smd config reconcile'; client configs keep the identity they were set up with until it is updated"
fi
if [ -n "$HAVE_RADIOD" ]; then
    gexec 300 "[ -x /usr/local/sbin/sigmond-site-timing ] && /usr/local/sbin/sigmond-site-timing; true" \
        || say "WARN: site wiring rerun failed — check journal -t sigmond-site-timing in the VM"
    gexec 60 "systemctl try-restart 'wspr-recorder@*' 'psk-recorder@*' 'meteor-scatter@*' 2>/dev/null; true"
fi

# ── site-keys restore (optional, rob 2026-07-29) ────────────────────────────
# A returning station's registered keys ride the stick: after burning, the
# stick's small FAT (EFI) volume accepts `site-keys.tar.gz`, created on the
# old station with:
#   tar czf site-keys.tar.gz -C / etc/hs-uploader/keys home/timestd/.ssh
# The importer staged it; restore AFTER config render (which generates a
# fresh key when absent) so the registered key wins, then fix ownership.
KEYS_RESTORED=""
if [ -f /root/sigmond-appliance/site-keys.tar.gz ]; then
    say "restoring site keys from the install stick"
    if gexec 60 "echo $(base64 -w0 /root/sigmond-appliance/site-keys.tar.gz) | base64 -d | tar xzf - -C / etc/hs-uploader/keys home/timestd/.ssh 2>/dev/null; chown -R hsupload:sigmond /etc/hs-uploader/keys 2>/dev/null || chown -R root:sigmond /etc/hs-uploader/keys 2>/dev/null; chmod 600 /etc/hs-uploader/keys/id_ed25519* 2>/dev/null; chmod 644 /etc/hs-uploader/keys/*.pub 2>/dev/null; chown -R timestd:timestd /home/timestd/.ssh 2>/dev/null; chmod 700 /home/timestd/.ssh 2>/dev/null; ls /etc/hs-uploader/keys/id_ed25519_host"; then
        KEYS_RESTORED=1
        say "site keys restored (hs-uploader + timestd)"
    else
        say "WARN: site-keys restore failed — see $LOG"
    fi
fi

RADIOD_STATE="unknown"
BRINGUP_PROFILE=dasi2
station_is_radiod_only && BRINGUP_PROFILE=radiod-only
# On a FIRST install the VM owns no USB controllers yet — firstboot binds them
# after this wizard and reboots — so asking the guest for an RX888 is a test
# that cannot pass, and every first install fell into the FX3-latch branch
# below and told the operator the SDR was "NOT VISIBLE TO THE DECODER VM".
# That message is true and useful AFTER passthrough; before it, it is just
# the install order.  Check whether the handover has happened at all first.
VM_HAS_USB=0
grep -qE '^hostpci[0-9]+:' "/etc/pve/qemu-server/${VMID}.conf" 2>/dev/null && VM_HAS_USB=1
if [ "$VM_HAS_USB" = 0 ] && [ "$HAVE_RX888" = 1 ]; then
    say "RX888 present on the host; its USB controller is handed to the VM at the reboot that follows"
    RADIOD_STATE="SDR bring-up runs after the reboot that completes passthrough"
elif [ "$VM_HAS_USB" = 0 ]; then
    RADIOD_STATE="no RX888 seen; nothing to bring up"
elif gexec 15 "lsusb | grep -qiE '04b4:00(f[013]|bc)|f4b3:0100'"; then
    say "RX888 detected — starting SDR bring-up now (takes a few minutes)..."
    # The operator is running this wizard with the radio already plugged in, so
    # bringing it up is what they asked for.  This is the ONE place bring-up
    # still happens without a separate `smd adopt` — the consent is the wizard
    # itself.  Hardware attached AFTER the install is reported by `smd status`
    # and waits to be adopted.
    #
    # ⛔ START THE FIRST-RUN UNIT.  Do not launch a second bring-up here.
    # This used to be `systemd-run --unit=sigmond-wizard-bringup smd bringup`,
    # a transient unit with its own name — so on a fresh install the wizard's
    # bring-up and sigmond-firstrun-bringup.service could run AT THE SAME TIME,
    # with nothing to stop them.  Two `smd bringup` runs contend for the
    # lifecycle lock (/var/lib/sigmond/lifecycle.lock, contract v0.5 §5.5), and
    # the loser does not wait — it fails the step.  On AI6VN (v3.50, 2026-09-21)
    # that cost TEN consecutive `smd install` steps, every one of them reporting
    # "lifecycle lock held by a background smd operation", and the station came
    # up without ka9q-web.  It read as nine broken components; it was one race.
    #
    # Driving the same unit both ways makes systemd the mutual exclusion:
    # `systemctl start` on a unit that is already running JOINS the existing
    # job instead of starting a second copy.  One implementation, one unit, one
    # log (/var/log/sigmond/firstrun-bringup.log rather than a transient
    # journal nobody thinks to read), and one marker.
    #
    # The marker is cleared first because it is what makes the boot-time run
    # fire only once.  The wizard IS fresh consent — an operator re-running it
    # with hardware attached means "bring this up" even if a previous bring-up
    # already completed — so re-arm the unit rather than silently no-op.  If
    # the unit happens to be running right now this is harmless: the marker is
    # written when it finishes.
    #
    # The fallback covers a wizard newer than its decoder template: a VM built
    # before the first-run unit existed has nothing to start, and without this
    # the station would come up with NOTHING running and no error — the exact
    # silent-dead-install class this whole path exists to prevent.  There is no
    # race in that case, because the unit that would have raced does not exist.
    if gexec 15 "systemctl cat sigmond-firstrun-bringup.service >/dev/null 2>&1"; then
        gexec 30 "rm -f /var/lib/sigmond/.firstrun-bringup-done; \
            systemctl start --no-block sigmond-firstrun-bringup.service" || true
    else
        say "  (older template: no first-run unit — running bring-up directly)"
        gexec 30 "systemd-run --unit=sigmond-wizard-bringup --collect \
            smd bringup $BRINGUP_PROFILE --non-interactive" || true
    fi
    RADIOD_STATE="bringup launched — still settling; check later with: sigmond-vm smd admin validate"
    # ⛔ Say something WHILE waiting.  This printed one line and then nothing
    # for five minutes, which is indistinguishable from a hang -- rob, at the
    # console on 2026-09-21: "the wizard is hung at detected starting SDR".
    # It was not hung; it was doing exactly this loop.  A bounded wait that
    # looks like a crash is a bug in the reporting, not the waiting.
    say "  waiting up to 5 min for radiod to come up (bring-up continues in the"
    say "  background either way; the wizard will move on when the time is up)"
    for i in $(seq 1 30); do
        if gexec 15 "systemctl list-units --state=active 'radiod@*' --no-legend 2>/dev/null | grep -q radiod@"; then
            RADIOD_STATE="radiod ACTIVE ✓ (decoding starts within ~2 min cycles)"
            station_is_radiod_only && RADIOD_STATE="radiod ACTIVE ✓ (publishing on the LAN)"
            say "  radiod is active after $(( i * 10 ))s"
            break
        fi
        [ $(( i % 6 )) -eq 0 ] && say "  ... still waiting ($(( i / 6 )) of 5 min) — this is normal on a cold box"
        sleep 10
    done
    case "$RADIOD_STATE" in
        radiod\ ACTIVE*) : ;;
        *) say "  radiod did not report active within 5 min — continuing; bring-up"
           say "  is still running in the background. Follow it with:"
           say "    sigmond-vm tail -f /var/log/sigmond/firstrun-bringup.log" ;;
    esac
elif [ "$HAVE_RX888" = 1 ]; then
    # The pre-flight saw an RX888 on this machine, but the VM cannot.  This is
    # the first-install USB handoff, and it is expected exactly once:
    #
    #   1. the host boots and enumerates the RX888 in its FX3 boot ROM
    #      (04b4:00f3, USB 2.0) -- the host has no rx888_boot, so it sits
    #      there claimed but unloaded;
    #   2. firstboot binds the USB controllers to the VM and reboots;
    #   3. the FX3 is handed across mid-state and never re-enumerates in the
    #      guest -- no `add` uevent, so 70-rx888-boot.rules never fires
    #      rx888_boot.service, so no firmware, so no RX888.
    #
    # On EVERY later boot the controllers are already assigned at boot and the
    # host never touches the device, so the guest enumerates it cleanly.  That
    # is why this is an install-only problem (rob, 2026-08-09).
    #
    # A warm reboot does NOT clear it: the FX3 stays latched as long as VBUS is
    # maintained.  Only removing power -- or physically replugging the RX888 --
    # resets it.  Say so plainly, because "reboot" is what an operator will try
    # first and it will not work.
    say ""
    say "  ── RX888 not visible to the decoder VM ──────────────"
    say "  An RX888 was detected on this machine, but the VM cannot see it."
    say "  This is EXPECTED on a first install: the SDR was handed across to"
    say "  the VM mid-state and needs its power removed to reset."
    say ""
    say "  ==> The installer POWERS THIS MACHINE OFF at the end of setup;"
    say "      that power-off is exactly the reset the SDR needs (a reboot"
    say "      would NOT be — the FX3 stays latched while USB power is held)."
    say ""
    say "  After you power back on the VM enumerates the SDR cleanly, and"
    say "  this will not recur on later boots.  Then run 'smd adopt' to start"
    say "  radiod: the station starts no hardware it was not asked to start."
    say "  If the SDR STILL fails to appear then, unplug and replug the"
    say "  RX888's USB cable (some boards keep USB power even in soft-off)."
    say "──────────────────────────────────────────────────────"
    RADIOD_STATE="RX888 present on the host but NOT yet visible to the VM —
            expected on a first install; the POWER-OFF at the end of setup
            resets it.  After the next power-on, run 'smd adopt' to start
            radiod"
    # The wizard's transcript does not survive the power-off that follows, so
    # the operator never sees the paragraph above (rob 2026-08-09: "after the
    # reboot I did not see any mention of the need to re-plug or power cycle").
    # Leave a marker: the console access panel repeats the instruction on every
    # boot, and clears it by itself once the SDR turns up.
    : > "$MARK_DIR/.rx888-needs-powercycle"
else
    RADIOD_STATE="NO RX888 on the VM's USB bus — plug it in (or re-seat its USB
            cable if it was already in: a wedged FX3 needs a physical replug),
            then run 'smd adopt' to start radiod.  Nothing starts on its own"
fi
say "SDR/radiod: $RADIOD_STATE"

# ── host RAC (optional) ─────────────────────────────────────────────────────
# ── operator access to the decoder VM ──────────────────────────────
# The operator account is the 'sigmond' user — remote root ssh login is
# DISABLED (root stays usable on the console / qm terminal for recovery).
# sigmond gets the SAME password as this host's root (hash copy — one
# password for the whole appliance), this host's SSH key, and sudo.
say "setting up VM accounts (ONE password — every account tracks this host's root)"
gexec 30 "id sigmond >/dev/null 2>&1 || useradd -m -s /bin/bash sigmond; usermod -s /bin/bash sigmond; getent group sudo >/dev/null && usermod -aG sudo sigmond || true" \
    || say "WARN: could not ensure sigmond operator user in VM"
# ...and sudo WITHOUT a password prompt, like the hamsci account beside it
# (rob 2026-09-15: "there's no reason for it to require").  Membership of the
# sudo group alone still prompts, and the operator account exists to run smd,
# systemctl and journalctl all day; on a key-only account reached over ssh
# the prompt buys nothing.  Written with visudo -c so a malformed file can
# never lock the account out of sudo entirely.
gexec 20 "printf '%s\\n' 'sigmond ALL=(ALL) NOPASSWD:ALL' > /etc/sudoers.d/.sigmond.new && chmod 440 /etc/sudoers.d/.sigmond.new && visudo -c -q -f /etc/sudoers.d/.sigmond.new && mv /etc/sudoers.d/.sigmond.new /etc/sudoers.d/sigmond || rm -f /etc/sudoers.d/.sigmond.new" \
    || say "WARN: could not grant sigmond passwordless sudo in VM"
# ...and the shell conveniences install.sh seeds for operator accounts.
# install.sh only seeds sigmond "if it already exists", and at image-build
# time it does NOT: this wizard creates the account, long after the image
# was built.  So a freshly installed station had tmux mouse support for
# hamsci and not for sigmond, which is the account the panel tells operators
# to use (rob 2026-09-15: "it wasn't there after installation").
# Seed-if-absent, so an operator who set their own config keeps it.
# ASCII ONLY, and resolve the account's REAL home.  This line as first
# written carried an em dash — the only non-ASCII byte in any gexec — and
# wrote to a hardcoded /home/sigmond that need not exist (the template
# already has a sigmond service account, so the useradd -m above is
# skipped).  Live effect, v3.39 and v3.40: the guest-exec HUNG, timed out,
# and took the qemu guest agent down with it, after which EVERY later step
# failed "QEMU guest agent is not running" — silently skipping the password
# hash copy and the ssh policy, so the VM shipped with no password login at
# all (found by the nested test 2026-09-16, twice, deterministic).
gexec 20 "H=\$(getent passwd sigmond | cut -d: -f6); [ -n \"\$H\" ] || H=/home/sigmond; mkdir -p \"\$H\" && { test -e \"\$H/.tmux.conf\" || { printf '%s\\n' '# added by sigmond-setup - tmux mouse support' 'set -g mouse on' > \"\$H/.tmux.conf\" && chown sigmond:sigmond \"\$H/.tmux.conf\"; }; }" \
    || say "WARN: could not seed sigmond's .tmux.conf in VM"
# operator accounts must read fleet state: smd status parses
# group-readable client configs (hamsci hit Errno 13 on
# timestd-config.toml, 2026-07-30) — grant the service groups.
# gpsdo: operator CLI probes (gpsdo-monitor status / smd gpsdo) open
# /dev/hidraw* directly (hamsci lacked it on b4, 2026-08-13 — bench
# probes needed sudo)
gexec 30 "for u in hamsci sigmond; do for g in sigmond timestd pskrec wsprrec chirprec radio gpsdo; do getent group \$g >/dev/null && usermod -aG \$g \$u; done; done; true" \
    || say "WARN: could not add operator accounts to service groups"
HASH=$(getent shadow root | cut -d: -f2)
if [ -n "$HASH" ] && [ "$HASH" != "*" ] && [ "$HASH" != "!" ]; then
    # Transport the hash as base64: yescrypt hashes are full of $ runs
    # ($y$j9T$...) which the double-quoted gexec string used to expand to
    # nothing — every fresh v3.30 install shipped VM accounts with a
    # mangled hash and no working password (found on B4, 2026-08-11).
    HB64=$(printf '%s' "$HASH" | base64 -w0)
    gexec 30 "H=\$(echo $HB64 | base64 -d); for u in sigmond root hamsci; do usermod -p \"\$H\" \$u; done" \
        || say "WARN: could not set VM account passwords"
fi
[ -f /root/.ssh/id_ed25519 ] || ssh-keygen -q -t ed25519 -N "" -f /root/.ssh/id_ed25519
PUB=$(cat /root/.ssh/id_ed25519.pub)
# Install the key in sigmond's REAL home — the template's service account
# may not live in /home/sigmond (hardcoding that put the key where sshd
# never looks: observed 'Permission denied (publickey)' 2026-07-03).
# Ownership/modes matter too: sshd StrictModes rejects root-owned homes.
gexec 30 "H=\$(getent passwd sigmond | cut -d: -f6); case \"\$H\" in ''|/|/nonexistent) usermod -d /home/sigmond sigmond; H=/home/sigmond;; esac; G=\$(id -gn sigmond); mkdir -p \"\$H\"; chown sigmond:\"\$G\" \"\$H\"; install -d -m 700 -o sigmond -g \"\$G\" \"\$H/.ssh\"; grep -qF '$PUB' \"\$H/.ssh/authorized_keys\" 2>/dev/null || echo '$PUB' >> \"\$H/.ssh/authorized_keys\"; chown sigmond:\"\$G\" \"\$H/.ssh/authorized_keys\"; chmod 600 \"\$H/.ssh/authorized_keys\"" \
    || say "WARN: could not install host ssh key for sigmond"
# ssh policy: password login ON, remote root OFF. Cloud-init images ship
# PasswordAuthentication no in 50-cloud-init.conf; OpenSSH takes the FIRST
# value it sees and reads sshd_config.d alphabetically — 10- beats 50-.
# AuthorizedKeysFile: sigmond's home IS the source tree (/opt/git/sigmond,
# group-writable+setgid), which StrictModes rightly distrusts — so keys
# also live in root-owned /etc/ssh/authorized_keys.d/%u (observed
# 2026-07-03: key refused from ~/.ssh, password fine).
# StrictModes no: operators add THEIR keys with plain ssh-copy-id, which
# only knows ~/.ssh/authorized_keys — under the group-writable home,
# StrictModes silently ignored those keys (observed: ssr/ssh-copy-id
# looped forever re-adding a key sshd refused to trust). The 'offending'
# group is sigmond's own private group, so this is safe here.
gexec 30 "install -d -m 755 /etc/ssh/authorized_keys.d && printf '%s\n' '$PUB' > /etc/ssh/authorized_keys.d/sigmond && chmod 644 /etc/ssh/authorized_keys.d/sigmond && install -d /etc/ssh/sshd_config.d && printf 'PasswordAuthentication yes\nPermitRootLogin no\nStrictModes no\nAuthorizedKeysFile .ssh/authorized_keys /etc/ssh/authorized_keys.d/%%u /etc/ssh/operator_keys.d/%%u\n' > /etc/ssh/sshd_config.d/10-sigmond-operator.conf && rm -f /etc/ssh/sshd_config.d/50-sigmond-no-root.conf && { systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || systemctl restart ssh 2>/dev/null || systemctl restart sshd; }" \
    || say "WARN: could not set VM ssh policy (password on / remote root off)"
gexec 30 "systemctl enable --now serial-getty@ttyS0.service" || true
# operator comfort (rob 2026-07-30): tmux mouse mode for every login user
# (btop + tmux binaries are baked into the template since v3.16)
gexec 30 "for h in /root /home/hamsci /home/sigmond /etc/skel; do [ -d \$h ] && { echo 'set -g mouse on' > \$h/.tmux.conf; o=\$(stat -c %U \$h 2>/dev/null); [ \"\$o\" != root ] && chown \$o: \$h/.tmux.conf; }; done; true" \
    || say "WARN: could not install .tmux.conf in the VM"
# operator shell helpers: rob's tm() tmux picker + ll/lrt aliases,
# system-wide via /etc/profile.d (bash-guarded; staged from the stick)
if [ -f /root/sigmond-appliance/sigmond-operator.sh ]; then
    gexec 30 "echo $(base64 -w0 /root/sigmond-appliance/sigmond-operator.sh) | base64 -d > /etc/profile.d/sigmond-operator.sh && chmod 644 /etc/profile.d/sigmond-operator.sh; grep -q sigmond-operator /etc/bash.bashrc 2>/dev/null || echo '[ -f /etc/profile.d/sigmond-operator.sh ] && . /etc/profile.d/sigmond-operator.sh' >> /etc/bash.bashrc" \
        || say "WARN: could not install operator shell helpers in the VM"
fi
# Catch-all DHCP: the template's build-time NIC name never matches the
# deployed VM's (observed: no IP on real hardware) — match en* instead.
say "ensuring decoder VM networking (DHCP on any ethernet NIC)"
gexec 90 "mkdir -p /etc/systemd/network && { echo '[Match]'; echo 'Name=en*'; echo; echo '[Network]'; echo 'DHCP=yes'; } > /etc/systemd/network/99-dhcp-en.network && systemctl enable --now systemd-networkd && networkctl reload && for l in /sys/class/net/en*; do ip link set \$(basename \$l) up 2>/dev/null; done; sleep 8" \
    || say "WARN: could not configure VM networking"
# DHCP can take a while after networkctl reload — poll up to ~90 s for a
# lease instead of a single grab (one-shot came up empty on real hardware).
say "waiting for the decoder VM to get an IP address (DHCP)..."
VMIP=""
for i in $(seq 1 18); do
    VMIP=$(qm guest exec "$VMID" --timeout 15 -- bash -lc "ip -4 -br addr show scope global" 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' | head -1)
    [ -n "$VMIP" ] && break
    sleep 5
done
[ -z "$VMIP" ] && say "WARN: VM has no IPv4 address yet — check cabling/DHCP, then: qm guest exec $VMID -- ip -4 -br addr"

# ── sigmond-vm: shell into the VM without knowing its (DHCP) address ────────
# The operator shouldn't have to hunt for an IP that DHCP can change —
# this helper asks the guest agent for the CURRENT address every time.
say "installing the sigmond-vm helper (ssh to the VM, IP auto-discovered)"
cat > /usr/local/bin/sigmond-vm <<'VMEOF'
#!/bin/bash
# sigmond-vm — shell into the Sigmond decoder VM as 'sigmond'; the VM's
# current IP is discovered live via the qemu guest agent (DHCP-proof).
# Installed by sigmond-setup.
#   sigmond-vm             interactive shell
#   sigmond-vm <cmd...>    run a command in the VM
#   sigmond-vm --ip        just print the VM's current IPv4
# Same discovery the wizard uses: a hardcoded 120 sends this at a VM that does
# not exist on a host whose decoder VM is 100.
VMID="${SIGMOND_VMID:-}"
if [ -z "$VMID" ]; then
    VMID=$(sed -n 's/^Environment=SIGMOND_VMID=\([0-9][0-9]*\).*/\1/p' \
           /etc/systemd/system/sigmond-import.service 2>/dev/null | head -1)
fi
if [ -z "$VMID" ]; then
    _v=$(qm list 2>/dev/null | awk 'NR>1 && $1 ~ /^[0-9]+$/ {print $1}')
    [ "$(printf '%s\n' "$_v" | grep -c .)" = 1 ] && VMID="$_v"
fi
VMID="${VMID:-100}"
if ! qm status "$VMID" >/dev/null 2>&1; then
    echo "sigmond-vm: VM $VMID does not exist. Known VMs:" >&2
    qm list 2>/dev/null >&2
    echo "sigmond-vm: if it has another id: SIGMOND_VMID=<id> sigmond-vm" >&2
    exit 1
fi
if ! qm status "$VMID" | grep -q running; then
    echo "sigmond-vm: VM $VMID is not running — try: qm start $VMID" >&2; exit 1
fi
IP=""
for i in 1 2 3; do
    IP=$(qm agent "$VMID" network-get-interfaces 2>/dev/null \
         | grep -oE '"ip-address" *: *"[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+"' \
         | grep -oE '[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+' | grep -v '^127\.' | head -1)
    [ -n "$IP" ] && break
    sleep 2
done
if [ -z "$IP" ]; then
    # Agent-free fallback (AI6VN 2026-09-09): the bridge's ARP table knows
    # the VM's address even when qemu-guest-agent is wedged.
    _mac=$(qm config "$VMID" 2>/dev/null | grep -oE "(virtio|e1000|vmxnet3|rtl8139)=[0-9A-Fa-f:]{17}" | head -1 | cut -d= -f2 | tr A-Z a-z)
    [ -n "$_mac" ] && IP=$(ip -4 neigh show 2>/dev/null | awk -v m="$_mac" 'tolower($5)==m && $1 !~ /^169\.254\./ {print $1; exit}')
    [ -n "$IP" ] && echo "sigmond-vm: guest agent not answering — using ARP address $IP" >&2
fi
if [ -z "$IP" ]; then
    echo "sigmond-vm: the guest agent reports no IPv4 yet and ARP has no entry — check the VM's network" >&2; exit 1
fi
if [ "${1:-}" = "--ip" ]; then echo "$IP"; exit 0; fi
# SIGMOND_VM_BATCH=1 (sigmond-check sets it): never stop at a password
# prompt.  A refused key then fails at once with ssh's status 255, where a
# prompt under `timeout` would hold the console for the whole minute.
BATCH=()
[ "${SIGMOND_VM_BATCH:-}" = 1 ] && BATCH=(-o BatchMode=yes -o ConnectTimeout=5)
# dedicated known_hosts: sigmond-setup clears it when it regenerates the
# VM's host keys, so operators never see a MITM warning for their own VM
exec ssh "${BATCH[@]}" -o StrictHostKeyChecking=accept-new \
         -o UserKnownHostsFile=/etc/sigmond-appliance/vm-known_hosts \
         sigmond@"$IP" "$@"
VMEOF
chmod +x /usr/local/bin/sigmond-vm
# -- sigmond-check: does this station work?  (v3.72 #14) ----------------------
# The installer types it at this console.  It asks the VM (`smd check`), adds
# the page lines through this host's addresses, and prints one verdict.
# pm-align carries this heredoc too (WIZARD_HEREDOCS_SINCE_V372).
say "installing the sigmond-check helper (is the station working?)"
cat > /usr/local/bin/sigmond-check <<'CHKEOF'
#!/bin/bash
# sigmond-check - does this station work?  Type it at the host's console.
# Installed by sigmond-setup; pm-align brings it to stations set up before
# v3.72.  sigmond tasks/spec-smd-check-v372.md.
#
# It asks the decoder VM for its lines (`smd check --no-verdict`), adds one
# line per web page as a person on this network reaches it, and ends with one
# verdict: PASS (exit 0), WAIT (exit 2) or FAIL (exit 1).  It changes nothing.
#
# IPv4: the host relays ports 8081, 8000 and 8082 to the VM with DNAT rules.
# From v3.72 (#23) they sit in nat chain SIGMOND-VM4, which PREROUTING enters
# from the uplink only (sigmond-vm4relay); older hosts have them in PREROUTING
# itself.  Traffic the host sends to itself never passes PREROUTING, so a GET
# on the host's own IPv4 address proves nothing.  The line passes when the
# rule exists where PREROUTING reaches it, net.ipv4.ip_forward reads 1, and
# the VM's address answers 200.
# IPv6: sigmond-vm6proxy relays in userspace, so a GET on the host's own
# global IPv6 address takes the same path a browser takes.
#
# Everything it prints stays ASCII: the console font (Lat15) shows nothing
# else (Michael, 2026-10-14).
set -u
case "${1:-}" in
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
esac
BRIDGE="${SIGMOND_CHECK_BRIDGE:-vmbr0}"
VM_TIMEOUT="${SIGMOND_CHECK_VM_TIMEOUT:-60}"
OKM='ok'; FAILM='FAIL'
LINES=()

add(){   # mark label text -- the same columns as smd check
    local lab="$2"
    if [ "${#lab}" -lt 15 ]; then lab=$(printf '%-15s' "$lab"); else lab="$lab  "; fi
    LINES+=("$(printf ' %-4s  %s%s' "$1" "$lab" "$3")")
}
ascii(){ printf '%s' "$1" | LC_ALL=C tr -c ' -~' '?'; }   # text from elsewhere: past ASCII becomes '?'

# -- the VM's lines ----------------------------------------------------------
MAG_PAGE=0
# Batch mode and no stdin: a key the VM refuses fails at once (status 255)
# instead of waiting at a password prompt nobody can answer.
VM_OUT=$(SIGMOND_VM_BATCH=1 timeout "$VM_TIMEOUT" sigmond-vm smd check --no-verdict </dev/null 2>&1); VM_RC=$?
if printf '%s\n' "$VM_OUT" | grep -qE '^ (ok  |wait|FAIL|--  )  '; then
    KEEP=0
    while IFS= read -r l; do
        case "$l" in
            " ok    "*|" wait  "*|" FAIL  "*|" --    "*)
                KEEP=1
                case "${l:7}" in
                    "receiver page"*|"station pages"*) KEEP=0 ;;   # the host checks these below
                    "magnetometer page"*) MAG_PAGE=1; KEEP=0 ;;
                esac ;;
            "                      "*) ;;    # a fix, under the line before it
            *) KEEP=0 ;;
        esac
        [ "$KEEP" = 1 ] || continue
        # A command the VM names must reach the VM from this console.
        l=${l//Fix: /Fix: sigmond-vm }
        l=${l//run: /run: sigmond-vm }
        LINES+=("$(ascii "$l")")
        # "Address NACK" from the magnetometer: the USB-I2C adapter works and
        # the sensor behind it does not answer.  Say where to look.
        case "$l" in
            *"Address NACK"*) LINES+=("                      The adapter works but the sensor does not answer: check the sensor cable and its isolated power.") ;;
        esac
    done <<<"$VM_OUT"
    # Output that stopped partway must not pass: 124 timeout, 255 ssh, 126/127 not runnable.
    case "$VM_RC" in
        124) add "$FAILM" "decoder VM" "did not finish (timed out after $VM_TIMEOUT s)" ;;
        255) add "$FAILM" "decoder VM" "did not finish (ssh to the VM failed)" ;;
        126|127) add "$FAILM" "decoder VM" "did not finish (sigmond-vm could not run, status $VM_RC)" ;;
    esac
else
    WHY=$(printf '%s\n' "$VM_OUT" | grep -v '^[[:space:]]*$' | tail -1)
    case "$VM_RC" in 124|255|126|127) WHY_OWN=1 ;; *) WHY_OWN=0 ;; esac
    if [ -n "$WHY" ] && [ "$WHY_OWN" = 0 ] && [ "${WHY#sigmond-vm:}" = "$WHY" ]; then
        add "$FAILM" "decoder VM" "answered, but has no smd check (update the VM)"
    else
        add "$FAILM" "decoder VM" "does not answer: $(ascii "${WHY:-nothing within $VM_TIMEOUT s}")"
    fi
fi

# -- the page lines, through this host's addresses ---------------------------
V4=$(ip -4 -o addr show dev "$BRIDGE" scope global 2>/dev/null | awk '{split($4, a, "/"); print a[1]; exit}')
# IPv6: a non-temporary non-ULA address first, then any non-temporary one (a
# ULA is reachable from the LAN), then a temporary one.
V6=$(ip -6 -o addr show dev "$BRIDGE" scope global 2>/dev/null \
     | grep -v -e deprecated -e tentative | awk '
        { split($4, a, "/"); tmp = ($0 ~ /temporary/); ula = (tolower(a[1]) ~ /^f[cd]/)
          r = tmp ? 3 : (ula ? 2 : 1)
          if (best == 0 || r < best) { best = r; addr = a[1] } }
        END { if (best) print addr }')
NAT=$(iptables -t nat -S 2>/dev/null); NAT_RC=$?
FWD=$(sysctl -n net.ipv4.ip_forward 2>/dev/null)

code_of(){ curl -g -s -o /dev/null -m 3 -w '%{http_code}' "$1" 2>/dev/null; }
said(){ case "$1" in ''|000) echo "no answer" ;; *) echo "status $1" ;; esac; }
dnat_to(){   # port -> the ip:port its DNAT rule sends it to
    # A rule counts in PREROUTING itself, or in SIGMOND-VM4 when PREROUTING
    # jumps there.
    printf '%s\n' "$NAT" | awk -v p="$1" '
        $1 == "-A" && $2 == "PREROUTING" && / -j SIGMOND-VM4$/ { entered = 1 }
        $1 == "-A" && ($2 == "PREROUTING" || $2 == "SIGMOND-VM4") &&
        $0 ~ ("--dport " p "( |$)") && / -j DNAT / {
            for (i = 1; i <= NF; i++) if ($i == "--to-destination") { to[$2] = $(i + 1) } }
        END { if ("PREROUTING" in to) print to["PREROUTING"]
              else if (entered && ("SIGMOND-VM4" in to)) print to["SIGMOND-VM4"] }'
}

page(){   # label port
    local label="$1" port="$2" mark="$OKM" text="" part to code
    if [ -n "$V4" ]; then
        part="IPv4 http://$V4:$port"
        to=$(dnat_to "$port")
        if [ "$NAT_RC" = 127 ]; then
            part="$part does not answer: iptables not found"; mark="$FAILM"
        elif [ "$NAT_RC" -ne 0 ]; then
            part="$part does not answer: cannot read the relay rules (run sigmond-check as root)"; mark="$FAILM"
        elif [ -z "$to" ]; then
            part="$part does not answer: no relay rule for port $port"; mark="$FAILM"
        elif [ "$FWD" != 1 ]; then
            part="$part does not answer: IPv4 forwarding is off"; mark="$FAILM"
        else
            code=$(code_of "http://$to/")
            [ "$code" = 200 ] || { part="$part does not answer: the VM at $to gave $(said "$code")"; mark="$FAILM"; }
        fi
        text="$part"
    fi
    if [ -n "$V6" ]; then
        part="IPv6 http://[$V6]:$port"
        code=$(code_of "http://[$V6]:$port/")
        if [ "$code" != 200 ]; then
            if systemctl is-active --quiet "sigmond-vm6proxy@$port.socket" 2>/dev/null; then
                part="$part does not answer: $(said "$code")"
            else
                part="$part does not answer: the IPv6 relay is not installed"
            fi
            mark="$FAILM"
        fi
        text="${text:+$text   }$part"
    elif [ -n "$V4" ]; then
        text="$text   no IPv6 here"
    fi
    if [ -z "$V4$V6" ]; then mark="$FAILM"; text="this host has no address on $BRIDGE"; fi
    add "$mark" "$label" "$text"
}
page "receiver page" 8081
page "station pages" 8000
[ "$MAG_PAGE" = 1 ] && page "magnetometer page" 8082

# -- one verdict from both sets ----------------------------------------------
NFAIL=0; NWAIT=0
for l in "${LINES[@]}"; do
    printf '%s\n' "$l"
    case "$l" in " FAIL  "*) NFAIL=$((NFAIL + 1)) ;; " wait  "*) NWAIT=$((NWAIT + 1)) ;; esac
done
PARTS=""
[ "$NFAIL" -gt 0 ] && PARTS="$NFAIL failing"
[ "$NWAIT" -gt 0 ] && PARTS="${PARTS:+$PARTS, }$NWAIT waiting"
if [ "$NFAIL" -gt 0 ]; then V=FAIL; RC=1; elif [ "$NWAIT" -gt 0 ]; then V=WAIT; RC=2; else V=PASS; RC=0; fi
if [ -n "$PARTS" ]; then echo "$V  ($PARTS)"; else echo "$V"; fi
exit "$RC"
CHKEOF
chmod +x /usr/local/bin/sigmond-check
# -- the console menu: what an operator at this machine can do  (v3.82 row 3) --
# After a root login at the console, a whiptail menu offers the common jobs.
# The console here mostly arrives over SSH: the PM has no keyboard, so the
# VM's console bridge logs in from 10.99.0.2 to 10.99.0.1.  That counts as
# the console, and so does a real /dev/ttyN login.  LAN and RAC SSH keep the
# plain shell.  pm-align carries both heredocs (WIZARD_HEREDOCS_SINCE_V382).
say "installing the console menu (root logins at this machine's console)"
mkdir -p /usr/local/sbin /etc/profile.d
cat > /usr/local/sbin/sigmond-console-menu <<'CMENUEOF'
#!/bin/bash
# sigmond-console-menu - the station's jobs, as a menu, at the console.
#
#   sigmond-console-menu           show the menu
#   sigmond-console-menu --login   show it only when this login is at the
#                                  console (the profile hook passes this)
#
# The console: a login on /dev/ttyN, or the split-console bridge, which logs
# in over SSH from the VM (10.99.0.2) to this host (10.99.0.1).  Any other
# SSH login keeps the plain shell.  Shell or Esc leaves the menu.
# Keep this file ASCII: the bridge paints raw bytes onto a TERM=linux VT.
# Test knobs: SIGMOND_MENU_TTY, SIGMOND_MENU_CONF, SIGMOND_MENU_RAC_TIMEOUT.

CONF="${SIGMOND_MENU_CONF:-/etc/sigmond-appliance/.configured}"

# console or other
console_kind() {
    local t="${SIGMOND_MENU_TTY:-$(tty 2>/dev/null)}"
    case "$t" in /dev/tty[0-9]*) echo console; return 0 ;; esac
    # SSH_CONNECTION: client-addr client-port server-addr server-port
    set -- ${SSH_CONNECTION:-}
    if [ "${1:-}" = 10.99.0.2 ] && [ "${3:-}" = 10.99.0.1 ]; then
        echo console; return 0
    fi
    echo other
}

# The remote-access actions that apply now: off, on, or "on off" when the
# switch cannot say (missing, hung, or a line this menu does not know).
rac_actions() {
    local line
    line=$(timeout "${SIGMOND_MENU_RAC_TIMEOUT:-10}" sigmond-rac-switch status 2>/dev/null | head -n 1)
    case "$line" in
        "Remote access: on"|"Remote access: wanted on, not up") echo off ;;
        "Remote access: off") echo on ;;
        *) echo "on off" ;;
    esac
}

station_name() {
    local n=""
    [ -r "$CONF" ] && n=$(awk 'NR==1{print $1}' "$CONF" 2>/dev/null)
    [ -n "$n" ] || n=$(hostname -s 2>/dev/null)
    printf '%s\n' "${n:-unknown}"
}

# Four lines, each with its verdict in words.
net_test() {
    local gw dev
    read -r gw dev < <(ip -4 route show default 2>/dev/null | awk '$1 == "default" {
        for (i = 2; i < NF; i++) { if ($i == "via") g = $(i + 1); if ($i == "dev") d = $(i + 1) }
        if (g != "") { print g, d; exit } }')
    if [ -z "$gw" ]; then
        echo "IPv4 gateway: none (no IPv4 default route)"
    elif ping -4 -c 2 -W 2 "$gw" >/dev/null 2>&1; then
        echo "IPv4 gateway $gw: answers"
    else
        echo "IPv4 gateway $gw: does NOT answer"
    fi
    gw=""; dev=""
    read -r gw dev < <(ip -6 route show default 2>/dev/null | awk '$1 == "default" {
        for (i = 2; i < NF; i++) { if ($i == "via") g = $(i + 1); if ($i == "dev") d = $(i + 1) }
        if (g != "") { print g, d; exit } }')
    if [ -z "$gw" ]; then
        echo "IPv6 gateway: none (no IPv6 default route)"
    else
        local target="$gw${dev:+%$dev}"
        if ping -6 -c 2 -W 2 "$target" >/dev/null 2>&1; then
            echo "IPv6 gateway $target: answers"
        else
            echo "IPv6 gateway $target: does NOT answer"
        fi
    fi
    local fam addr
    for fam in 4 6; do
        addr=$(timeout 15 getent "ahostsv$fam" github.com 2>/dev/null | awk 'NR == 1 {print $1}')
        echo "DNS (IPv$fam answer) github.com: ${addr:-FAILED}"
    done
}

# Run one item; a failure is reported and the menu comes back.
run_item() {
    local rc
    echo
    "$@"; rc=$?
    [ "$rc" -eq 0 ] || echo "($* ended with exit status $rc)"
    return "$rc"
}

pause() {
    echo
    printf 'Press Enter to return to the menu'
    read -r _ || echo
}

# Let someone log in to the decoder VM with a key (sigmond-add-key).  Keys
# open the station, never this host.  Returns 1 when the operator backs out,
# so the menu skips its pause.  The number to remove is asked below the list,
# on a plain prompt, so the list stays on the screen.
keys_menu() {
    local choice name n
    choice=$(whiptail --title "Let someone log in with a key" --notags --cancel-button Back \
                 --menu "A key opens the station (the decoder VM), never this host.  Esc goes back." \
                 16 72 4 \
                 github "Keys from a GitHub user name" \
                 usb "Keys from a USB stick (.pub files)" \
                 list "List the keys that can log in" \
                 remove "Remove a key" 3>&1 1>&2 2>&3) || return 1
    case "$choice" in
        github)
            name=$(whiptail --title "Keys from GitHub" --inputbox \
                       "GitHub user name of the person who will log in:" 10 72 3>&1 1>&2 2>&3) || return 1
            [ -n "$name" ] || return 1
            run_item sigmond-add-key github "$name" ;;
        usb) run_item sigmond-add-key usb ;;
        list) run_item sigmond-add-key --list ;;
        remove)
            run_item sigmond-add-key --list || return 0
            echo
            printf 'Number of the key to remove (Enter keeps them all): '
            read -r n || n=""
            case "$n" in ''|*[!0-9]*) return 0 ;; esac
            run_item sigmond-add-key --remove "$n" ;;
        *) return 1 ;;
    esac
    return 0
}

# Until Shell or Esc.  Always returns 0, so the login carries on.
menu_loop() {
    local title acts choice rc items
    title="Sigmond station $(station_name)"
    while true; do
        acts=$(rac_actions)
        items=(check "Check the station" settings "Change station settings")
        case "$acts" in
            off) items+=(remote "Remote access off") ;;
            on) items+=(remote "Remote access on") ;;
            *) items+=(remote-on "Remote access on (state unknown)"
                       remote-off "Remote access off (state unknown)") ;;
        esac
        items+=(keys "Let someone log in with a key"
                net "Test gateway and DNS (IPv4 and IPv6)" shell "Shell")
        choice=$(whiptail --title "$title" --notags --cancel-button Shell \
                     --menu "Choose with the arrow keys and Enter.  Esc leaves for a shell." \
                     20 72 8 "${items[@]}" 3>&1 1>&2 2>&3)
        rc=$?
        [ "$rc" -eq 0 ] || return 0
        case "$choice" in
            check) run_item sigmond-check ;;
            settings) run_item sigmond-setup --reconfigure ;;
            remote) run_item sigmond-setup "--rac-$acts" ;;
            remote-on) run_item sigmond-setup --rac-on ;;
            remote-off) run_item sigmond-setup --rac-off ;;
            keys) keys_menu || continue ;;
            net) echo; net_test ;;
            *) return 0 ;;
        esac
        pause
    done
}

[ "${SIGMOND_MENU_LIB:-}" = 1 ] && return 0

main() {
    if [ "${1:-}" = --login ] && [ "$(console_kind)" != console ]; then
        return 0
    fi
    if ! command -v whiptail >/dev/null 2>&1; then
        echo "sigmond-console-menu: whiptail not installed; plain shell"
        return 0
    fi
    # Ctrl-C stops the item that runs, not the menu.
    trap : INT
    menu_loop
}
main "$@"
exit 0
CMENUEOF
chmod 755 /usr/local/sbin/sigmond-console-menu
cat > /etc/profile.d/sigmond-console-menu.sh <<'CHOOKEOF'
# Written by sigmond-setup; pm-align keeps it current.
# Offers the station menu after a root login.  The menu itself returns at
# once unless the login came in at the console.  SIGMOND_MENU_SHOWN keeps
# it from coming back in a nested login shell (bash -l, tmux).
# SIGMOND_MENU_BIN is a test knob.
if [ -n "${BASH_VERSION:-}" ] && [ -z "${SIGMOND_MENU_SHOWN:-}" ] && shopt -q login_shell; then
    export SIGMOND_MENU_SHOWN=1
    if [ "$(id -u)" = 0 ] && [ -t 0 ] && [ -x "${SIGMOND_MENU_BIN:-/usr/local/sbin/sigmond-console-menu}" ]; then
        "${SIGMOND_MENU_BIN:-/usr/local/sbin/sigmond-console-menu}" --login
    fi
fi
CHOOKEOF
chmod 644 /etc/profile.d/sigmond-console-menu.sh
# -- sigmond-add-key: a key login to the decoder VM, granted from this host --
# Replaces ssh-copy-id, which needs password login, so that password ssh can
# go off (hamsci-ops docs/security/2026-12-23-hardening-stage1-plan.md).  Keys
# reach the VM's sigmond and hamsci accounts only, never this host's root.
# Design: docs/superpowers/specs/2026-12-23-console-add-key-design.md.
# pm-align carries it (WIZARD_HEREDOCS_SIGN_IN).
cat > /usr/local/sbin/sigmond-add-key <<'ADDKEYEOF'
#!/usr/bin/python3
"""sigmond-add-key - let someone log in to the decoder VM with an ssh key.

  sigmond-add-key github <user>    keys from https://github.com/<user>.keys
  sigmond-add-key usb              *.pub files on a USB stick (read-only)
  sigmond-add-key file <path>      one .pub file
  sigmond-add-key paste            key lines on standard input
  sigmond-add-key --list           the keys that can log in, numbered
  sigmond-add-key --remove <n>     remove key n (as --list numbers it)
    --yes                          do not ask before changing anything

Keys go to the VM's sigmond and hamsci accounts, in root-owned files under
/etc/ssh/operator_keys.d, never to this host's root.  Each stored line says
where the key came from and when.  Keep this file ASCII."""
import os
import re
import stat
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone

KEY_TYPES = frozenset({
    "ssh-ed25519",
    "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com",
    "ssh-rsa",
})
MIN_RSA_BITS = 3072
ACCOUNTS = ("sigmond", "hamsci")
_B64 = re.compile(r"^[A-Za-z0-9+/]+={0,3}$")


@dataclass
class Key:
    type: str
    blob: str
    comment: str
    added: str

    def line(self) -> str:
        parts = [self.type, self.blob]
        if self.comment:
            parts.append(self.comment)
        if self.added:
            parts.append("added=" + self.added)
        return " ".join(parts)


def stamp(source: str, now: datetime) -> str:
    return f"{source},{now.astimezone(timezone.utc):%Y-%m-%dT%H:%MZ}"


def _ascii(text: str) -> str:
    return text.encode("ascii", "ignore").decode("ascii")


def _comment(tokens) -> str:
    # an "added=" token belongs to our record, never to an offered comment
    return _ascii(" ".join(t for t in tokens if not t.startswith("added="))).strip()


def ssh_keygen(key: Key, run=subprocess.run):
    """(bits, 'SHA256:...') as ssh-keygen reads the key, or None."""
    try:
        r = run(["ssh-keygen", "-l", "-f", "-"], input=f"{key.type} {key.blob}\n",
                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    f = r.stdout.split()
    if r.returncode != 0 or len(f) < 2 or not f[0].isdigit():
        return None
    return int(f[0]), f[1]


def parse_offered(text: str, source: str, now: datetime, keygen):
    """(keys, messages): the acceptable keys in `text`, and one message for
    each line refused."""
    keys, msgs = [], []
    added = stamp(source, now)
    in_ssh2 = False
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.replace("\ufeff", "").strip()
        if line.startswith("---- BEGIN SSH2 PUBLIC KEY"):
            in_ssh2 = True
            msgs.append(f"line {n}: refused, this is PuTTY's SSH2 format; export the OpenSSH one-line key "
                        "(PuTTYgen: 'Public key for pasting into OpenSSH authorized_keys file')")
            continue
        if in_ssh2:
            in_ssh2 = not line.startswith("---- END SSH2 PUBLIC KEY")
            continue
        if not line or line.startswith("#"):
            continue
        tokens = line.split()
        if tokens[0] not in KEY_TYPES:
            if any(t in KEY_TYPES for t in tokens[1:]):
                msgs.append(f"line {n}: refused, it carries options before the key")
            else:
                msgs.append(f"line {n}: refused, not a key type this station accepts")
            continue
        if len(tokens) < 2 or not _B64.match(tokens[1]):
            msgs.append(f"line {n}: refused, the key data is malformed")
            continue
        key = Key(tokens[0], tokens[1], _comment(tokens[2:]), added)
        read = keygen(key)
        if read is None:
            msgs.append(f"line {n}: refused, ssh-keygen cannot read the key")
            continue
        bits, _fp = read
        if key.type == "ssh-rsa" and bits < MIN_RSA_BITS:
            msgs.append(f"line {n}: refused, an RSA key needs at least {MIN_RSA_BITS} bits (this one has {bits})")
            continue
        keys.append(key)
    return keys, msgs


def parse_stored(text: str):
    keys = []
    for raw in text.splitlines():
        tokens = raw.split()
        if len(tokens) < 2:
            continue
        added = ""
        if len(tokens) > 2 and tokens[-1].startswith("added="):
            added = tokens[-1][len("added="):]
            tokens = tokens[:-1]
        keys.append(Key(tokens[0], tokens[1], " ".join(tokens[2:]), added))
    return keys


def render(keys) -> str:
    return "".join(k.line() + "\n" for k in keys)


def merge(stored, offered):
    """(new stored list, the keys actually added); a stored blob is kept."""
    have = {k.blob for k in stored}
    out, added = list(stored), []
    for k in offered:
        if k.blob not in have:
            have.add(k.blob)
            out.append(k)
            added.append(k)
    return out, added


def remove(stored, n: int):
    """(the rest, the key removed); n counts from 1."""
    if not 1 <= n <= len(stored):
        raise ValueError(f"no key {n}: the list holds {len(stored)}")
    return stored[:n - 1] + stored[n:], stored[n - 1]


# -- where keys come from ------------------------------------------------------

GITHUB_USER_RE = re.compile(r"^[A-Za-z0-9-]{1,39}$")
FETCH_TIMEOUT = 15
MAX_KEYS_BYTES = 65536
MAX_STORED_BYTES = 32768    # one account's file; base64 twice stays well under MAX_ARG_STRLEN


class SourceError(Exception):
    """What the operator reads when keys cannot be had."""


def from_github(user: str, urlopen=None) -> str:
    import urllib.error
    import urllib.request
    urlopen = urlopen or urllib.request.urlopen
    if not GITHUB_USER_RE.match(user or ""):
        raise SourceError(f"not a GitHub user name: {_ascii(user or '')!r}")
    url = f"https://github.com/{user}.keys"
    try:
        body = urlopen(url, timeout=FETCH_TIMEOUT).read(MAX_KEYS_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise SourceError(f"no GitHub user named {user}") from None
        raise SourceError(f"GitHub answered {e.code} for {url}") from None
    except (urllib.error.URLError, OSError) as e:
        raise SourceError(f"could not reach GitHub ({e}); check the network test in the menu") from None
    if len(body) > MAX_KEYS_BYTES:
        raise SourceError(f"GitHub's answer for {user} is too large to be a key list")
    text = body.decode("utf-8", "replace")
    if not text.strip():
        raise SourceError(f"GitHub user {user} has no public keys; add one at github.com/settings/keys")
    return text


def from_file(path: str) -> str:
    try:
        with open(path, "rb") as f:
            body = f.read(MAX_KEYS_BYTES + 1)
    except OSError as e:
        raise SourceError(f"cannot read {path}: {e.strerror}") from None
    if len(body) > MAX_KEYS_BYTES:
        raise SourceError(f"{path} is too large to be a key file")
    if body[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in body:
        raise SourceError(f"{path} was saved as UTF-16 (Notepad's 'Unicode'); save it as UTF-8 or ANSI")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        raise SourceError(f"{path} is not a text key file") from None


def _removable_partitions(run):
    """Unmounted partitions on removable or USB disks.  Many USB SSDs report
    RM=0, so HOTPLUG and TRAN=usb count too, inherited from the disk.  A
    partition already mounted is never touched: a host that boots from a USB
    disk must not have its own system mounted again."""
    import json
    r = run(["lsblk", "-J", "-o", "NAME,PATH,RM,HOTPLUG,TRAN,TYPE,FSTYPE,MOUNTPOINT"],
            capture_output=True, text=True, timeout=10)
    if r.returncode != 0:
        raise SourceError("lsblk could not list the disks")
    yes = (True, "1", 1)
    found = []

    def walk(devs, outer):
        for d in devs or ():
            mine = outer or d.get("rm") in yes or d.get("hotplug") in yes or d.get("tran") == "usb"
            if (mine and d.get("fstype") and d.get("type") in ("part", "disk")
                    and not d.get("mountpoint") and not d.get("children")):
                found.append(d["path"])
            walk(d.get("children"), mine)
    walk(json.loads(r.stdout).get("blockdevices"), False)
    return found


def from_usb(run=subprocess.run, mkdtemp=None, notes=None):
    """(file name, text) for each *.pub at the top of each removable
    partition, mounted read-only and always unmounted again.  A file that
    cannot be used, or a stick that will not unmount, adds a line to `notes`."""
    import tempfile
    mkdtemp = mkdtemp or tempfile.mkdtemp
    notes = notes if notes is not None else []
    parts = _removable_partitions(run)
    if not parts:
        raise SourceError("no USB stick found; plug it in, wait a few seconds, and try again")
    got = []
    for dev in parts:
        mp = mkdtemp(prefix="sigmond-add-key.")
        r = run(["mount", "-o", "ro,nosuid,nodev,noexec", dev, mp], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            os.rmdir(mp)
            continue
        try:
            for name in sorted(os.listdir(mp)):
                path = os.path.join(mp, name)
                # lstat: a link on the stick must not read a file of this host
                if not (name.endswith(".pub") and stat.S_ISREG(os.lstat(path).st_mode)):
                    continue
                try:
                    got.append((name, from_file(path)))
                except SourceError as e:
                    notes.append(f"usb:{name}: skipped, {str(e).replace(path, 'this file')}")
        except OSError as e:
            raise SourceError(f"could not read the USB stick ({e.strerror})") from None
        finally:
            u = run(["umount", mp], capture_output=True, text=True, timeout=30)
            if u.returncode != 0:
                notes.append(f"could not unmount {dev}; it is still mounted at {mp}.  "
                             f"Run 'umount {mp}' before you pull the stick.")
            else:
                try:
                    os.rmdir(mp)
                except OSError:
                    pass
    if not got:
        raise SourceError("no usable .pub file on the USB stick; put the key file at its top level")
    return got


# -- the VM side ------------------------------------------------------------------
# One fixed ASCII bash script, run in the VM as root by the guest agent.  It
# arrives base64-encoded, as an argument (the wizard's gexec form), so the
# request holds ASCII whatever it carries.  SIGMOND_KEYS_ROOT is for tests.
VM_SCRIPT = r'''PATH="$PATH:/usr/sbin:/sbin"
R="${SIGMOND_KEYS_ROOT:-}"
D="$R/etc/ssh/operator_keys.d"
C="$R/etc/ssh/sshd_config.d/10-sigmond-operator.conf"
account() { case "$1" in sigmond|hamsci) return 0 ;; esac
            echo "not an account this tool serves: $1"; exit 3; }
case "$1" in
get)
    account "$2"; cat "$D/$2" 2>/dev/null; exit 0 ;;
put)
    account "$2"
    install -d -m 755 "$D" 2>/dev/null || { echo "cannot make $D"; exit 1; }
    f="$D/$2"
    { printf %s "$3" | base64 -d > "$f.tmp"; } 2>/dev/null \
        || { rm -f "$f.tmp" 2>/dev/null; echo "cannot write $f.tmp"; exit 1; }
    chmod 644 "$f.tmp" || { echo "cannot set the mode of $f.tmp"; exit 1; }
    if [ "$(id -u)" = 0 ]; then chown 0:0 "$f.tmp" || { echo "cannot give $f.tmp to root"; exit 1; }; fi
    mv -f "$f.tmp" "$f" || { echo "cannot put $f in place"; exit 1; } ;;
ensure-sshd)
    [ -f "$C" ] || { echo "no sigmond ssh settings in the VM: run sigmond-setup --reconfigure"; exit 2; }
    # sshd -t and -T need this directory, which a socket-activated sshd may not have made
    [ -n "$R" ] || install -d -m 755 /run/sshd 2>/dev/null
    # what sshd will use, not what one file says: an earlier drop-in can override ours
    effective() { sshd -T -C user=sigmond,host=localhost,addr=127.0.0.1 2>/dev/null \
                  | grep -Eqi '^authorizedkeysfile.*[[:space:]]/etc/ssh/operator_keys\.d/%u([[:space:]]|$)'; }
    OVERRIDE="another ssh setting in the VM overrides AuthorizedKeysFile, so these keys would not log in"
    if grep -Eq '^AuthorizedKeysFile.*[[:space:]]/etc/ssh/operator_keys\.d/%u([[:space:]]|$)' "$C"; then
        effective && exit 0
        echo "$OVERRIDE"; exit 1
    fi
    cp -p "$C" "$C.bak" || { echo "cannot back up $C"; exit 1; }
    undo() { mv -f "$C.bak" "$C"; echo "$1; the VM's ssh settings are as they were"; exit 1; }
    if grep -q '^AuthorizedKeysFile' "$C"; then
        sed -i '/^AuthorizedKeysFile/ s|$| /etc/ssh/operator_keys.d/%u|' "$C" || undo "could not edit $C"
    else
        printf '%s\n' 'AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/authorized_keys.d/%u /etc/ssh/operator_keys.d/%u' >> "$C" \
            || undo "could not edit $C"
    fi
    err=$(sshd -t 2>&1) || undo "sshd -t refused the change: $err"
    effective || undo "$OVERRIDE"
    rm -f "$C.bak"
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null \
        || { echo "the VM's ssh settings changed, but ssh did not reload; restart the VM before these keys work"; exit 5; } ;;
*)
    echo "unknown operation: $1"; exit 3 ;;
esac
'''
VM_RUN = 'eval "$(printf %s "$1" | base64 -d)"'


class VMError(Exception):
    """The VM did not answer, so nothing there is known to have changed."""


def resolve_vmid(env=os.environ, unit="/etc/systemd/system/sigmond-import.service", run=subprocess.run) -> str:
    """The wizard's order: SIGMOND_VMID, the import unit, the only VM, 100."""
    v = (env.get("SIGMOND_VMID") or "").strip()
    if v.isdigit():
        return v
    try:
        with open(unit) as f:
            m = re.search(r"^Environment=SIGMOND_VMID=(\d+)", f.read(), re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    try:
        r = run(["qm", "list"], capture_output=True, text=True, timeout=30)
        ids = [ln.split()[0] for ln in r.stdout.splitlines()[1:] if ln.split() and ln.split()[0].isdigit()]
    except (OSError, subprocess.SubprocessError):
        ids = []
    return ids[0] if len(ids) == 1 else "100"


def vm_call(vmid: str, op: str, *args: str, run=subprocess.run):
    """(exit code, standard output) of one VM_SCRIPT operation, run through
    the guest agent (qm guest exec).  VMError when the agent gives no answer."""
    import base64
    import json
    import shlex
    cmd = "set -- " + shlex.join([op, *args]) + "\n" + VM_SCRIPT
    b64 = base64.b64encode(cmd.encode("ascii")).decode("ascii")
    argv = ["qm", "guest", "exec", str(vmid), "--timeout", "30", "--", "bash", "-c", VM_RUN, "bash", b64]
    try:
        r = run(argv, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise VMError(f"could not ask the VM's guest agent ({e})") from None
    try:
        ans = json.loads(r.stdout)
    except ValueError:
        ans = None
    if not isinstance(ans, dict) or "exitcode" not in ans:
        why = (r.stderr or r.stdout or "").strip().splitlines()
        raise VMError("the VM's guest agent did not answer" + (f": {why[-1]}" if why else ""))
    return int(ans["exitcode"]), ans.get("out-data", "")


# -- the command --------------------------------------------------------------------

USAGE = __doc__.split("\n\n")[1]
LOG_PATH = "/var/log/sigmond/add-key.log"


def _tty_ask(prompt: str) -> str:
    """The answer from the terminal; paste has used standard input up."""
    try:
        with open("/dev/tty", "r+") as tty:
            tty.write(prompt)
            tty.flush()
            return tty.readline()
    except OSError:
        return None


def _who(env) -> str:
    if env.get("SUDO_USER"):
        return env["SUDO_USER"]
    conn = (env.get("SSH_CONNECTION") or "").split()
    return conn[0] if conn else "console"


def main(argv, *, stdin=sys.stdin, out=sys.stdout, run=subprocess.run, urlopen=None, now=None,
         euid=os.geteuid, log_path=LOG_PATH, env=os.environ, ask=None) -> int:
    """Every account must end up holding the same keys.  So list and remove
    work on the union of the accounts, an add fills each account with what it
    lacks, and any failure names the accounts already changed: a second run
    then finishes the job."""
    def say(text=""):
        print(text, file=out)

    args = [a for a in argv if a != "--yes"]
    yes = len(args) != len(argv)
    mode = args[0] if args else ""
    want = {"github": 2, "file": 2, "usb": 1, "paste": 1, "--list": 1, "--remove": 2}
    if mode not in want or len(args) != want[mode] or (mode == "--remove" and not args[1].isdigit()):
        say(USAGE)
        return 2
    if euid() != 0:
        say("sigmond-add-key: run as root (at the console, or with sudo)")
        return 1
    now = now or datetime.now(timezone.utc)
    keygen = lambda k: ssh_keygen(k, run=run)
    if ask is None:
        ask = _tty_ask if mode == "paste" else (lambda p: (out.write(p), out.flush(), stdin.readline())[2])

    def confirm(question):
        if yes:
            return True
        answer = ask(question + " [y/N] ")
        if answer is None:
            say("No terminal to ask on; nothing changed.  Add --yes to run without asking.")
            return False
        return answer.strip().lower() in ("y", "yes")

    def log(action, key, account):
        bits_fp = keygen(key) or (0, "SHA256:?")
        source = key.added.split(",")[0] if key.added else "unrecorded"
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            with open(log_path, "a") as f:
                f.write(f"{now:%Y-%m-%dT%H:%MZ} {action} {source} {bits_fp[1]} {key.type} "
                        f"account={account} by={_who(env)}\n")
        except OSError as e:
            say(f"(could not write {log_path}: {e.strerror})")

    def show(n, key, holders=ACCOUNTS):
        bits, fp = keygen(key) or (0, "SHA256:?")
        src = key.added.split(",")[0] if key.added else "unrecorded"
        when = key.added.split(",")[1] if "," in key.added else ""
        only = "" if len(holders) == len(ACCOUNTS) else f"  [{' and '.join(holders)} only]"
        prefix = f"{n:3}  " if n else "     "
        say(f"{prefix}{key.type} {bits} {fp}  {key.comment or '(no comment)'}  from {src} {when}".rstrip() + only)

    done = []           # accounts already changed by this run
    verb = "changed"
    try:
        vmid = resolve_vmid(env=env, run=run)
        say(f"Station: decoder VM {vmid}")

        def stored(account):
            rc, text = vm_call(vmid, "get", account, run=run)
            if rc != 0:
                raise VMError(f"could not read {account}'s keys in the VM ({text.strip()})")
            return parse_stored(text)

        def put(account, keys):
            import base64
            if len(render(keys)) > MAX_STORED_BYTES:
                return False, (f"the key list would pass {MAX_STORED_BYTES // 1024} KiB, more than one "
                               "request carries; remove some keys first")
            rc, text = vm_call(vmid, "put", account, base64.b64encode(render(keys).encode()).decode(), run=run)
            return rc == 0, text.strip()

        def union(have):
            """[(key, [accounts holding it])], in the first account's order."""
            seen, rows = {}, []
            for account in ACCOUNTS:
                for k in have[account]:
                    if k.blob not in seen:
                        seen[k.blob] = []
                        rows.append((k, seen[k.blob]))
                    seen[k.blob].append(account)
            return rows

        def stopped(account, why):
            say(f"The change reached {', '.join(done) or 'no account'} but NOT {account}"
                f"{': ' + why if why else ''}.  Run it again to finish.")
            return 1

        if mode == "--list":
            have = {a: stored(a) for a in ACCOUNTS}
            rows = union(have)
            if not rows:
                say("No keys added with sigmond-add-key; only the station's built-in keys can log in.")
            for n, (k, holders) in enumerate(rows, 1):
                show(n, k, holders)
            return 0

        if mode == "--remove":
            have = {a: stored(a) for a in ACCOUNTS}
            rows = union(have)
            n = int(args[1])
            if not 1 <= n <= len(rows):
                say(f"no key {n}: the list holds {len(rows)}")
                return 1
            gone, holders = rows[n - 1]
            show(0, gone, holders)
            if not confirm(f"Remove this key from {' and '.join(ACCOUNTS)} on the station?"):
                say("Nothing changed.")
                return 3
            verb = "removal"
            for account in ACCOUNTS:
                rest = [k for k in have[account] if k.blob != gone.blob]
                if len(rest) == len(have[account]):
                    continue
                ok, why = put(account, rest)
                if not ok:
                    return stopped(account, why)
                done.append(account)
                log("remove", gone, account)
            say("Removed.  That key no longer logs in.")
            return 0

        # an add: fetch, check, show, ask, write
        try:
            if mode == "github":
                offered = [(f"github:{args[1]}", from_github(args[1], urlopen=urlopen))]
            elif mode == "file":
                offered = [(f"file:{os.path.basename(args[1])}", from_file(args[1]))]
            elif mode == "usb":
                notes = []
                try:
                    offered = [(f"usb:{name}", text) for name, text in from_usb(run=run, notes=notes)]
                finally:
                    for n in notes:
                        say(n)
            else:
                offered = [("pasted", stdin.read(MAX_KEYS_BYTES + 1)[:MAX_KEYS_BYTES])]
        except SourceError as e:
            say(str(e))
            return 1
        keys = []
        for source, text in offered:
            got, msgs = parse_offered(text, source, now, keygen)
            for m in msgs:
                say(f"{source}: {m}")
            keys += got
        if not keys:
            say("No key to add.")
            return 1
        have = {a: stored(a) for a in ACCOUNTS}
        # what some account lacks; one copy of each key
        _, new = merge([], [k for k in keys if any(k.blob not in {h.blob for h in have[a]} for a in ACCOUNTS)])
        if not new:
            say("Every key offered can already log in.  Nothing changed.")
            return 4
        say("Keys to add:")
        for k in new:
            show(0, k)
        if not confirm(f"Add these keys for {' and '.join(ACCOUNTS)} on the station?"):
            say("Nothing changed.")
            return 3
        rc, text = vm_call(vmid, "ensure-sshd", run=run)
        reload_note = text.strip() if rc == 5 else ""
        if rc not in (0, 5):
            say(text.strip() or "the VM's ssh settings could not take the key path")
            return 1
        for account in ACCOUNTS:
            merged, added = merge(have[account], new)
            if not added:
                continue
            ok, why = put(account, merged)
            if not ok:
                return stopped(account, why)
            done.append(account)
            for k in added:
                log("add", k, account)
        say(f"Added {len(new)} key(s) for {' and '.join(ACCOUNTS)}.")
        if reload_note:
            say(reload_note)
            return 1
        say("They log in with:  ssh -p 2222 sigmond@<this station's address>")
        return 0
    except VMError as e:
        if done:
            rest = [a for a in ACCOUNTS if a not in done]
            say(f"{e}.  The {verb} reached {', '.join(done)} but NOT {', '.join(rest)}.  "
                "Run it again once the VM answers.")
        else:
            say(f"{e}.  Nothing was changed in the VM; run it again once the VM answers.")
        return 1

if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
ADDKEYEOF
chmod 755 /usr/local/sbin/sigmond-add-key
# -- the station password: typed back before the panel hides it --------------
# sigmond-proxmox firstboot writes the same text at install; this copy reaches
# stations set up before it (pm-align, WIZARD_HEREDOCS_SIGN_IN), which a
# remote sigmond-password-reset needs.  tests/test_password_tools.py holds the
# two copies equal.
cat > /usr/local/sbin/sigmond-password-recorded <<'SPREOF'
#!/bin/bash
# sigmond-password-recorded - stop showing the station password on the panel,
# once the person at the console proves they wrote it down by typing it back.
#
#   sigmond-password-recorded            ask for the password (three tries)
#   sigmond-password-recorded --vaulted  HamSCI has it in the vault; no typing
#
# The password itself does not change.  The same text stands in sigmond's
# wizard (which pm-align carries) and in sigmond-proxmox firstboot; a sigmond
# test holds the two equal.  Test knobs: SIGMOND_STATION_PW_FILE, SIGMOND_PW_TTY.
F="${SIGMOND_STATION_PW_FILE:-/root/sigmond-station-password}"
TTY="${SIGMOND_PW_TTY:-/dev/tty}"
ADVICE="Keep it in a password manager, or in a sealed envelope with your site's IT office.
Never tape it to the station.  Whoever has it controls the station.
If HamSCI set up your station, it holds a recovery copy; if not, yours is the only one."
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 2; }
if [ ! -s "$F" ]; then
    echo "Nothing to record: the panel shows no station password."
    exit 0
fi
done_() {
    rm -f "$F"
    systemctl start --no-block sigmond-issue.service 2>/dev/null || true
    echo "Recorded.  The console panel no longer shows the station password."
    echo "$ADVICE"
    exit 0
}
[ "${1:-}" = --vaulted ] && done_
if ! { exec 3<"$TTY"; } 2>/dev/null; then
    echo "No terminal to type on.  At the console, run it again; HamSCI, after vaulting, adds --vaulted."
    exit 2
fi
want=$(head -n 1 "$F")
trap 'stty echo <&3 2>/dev/null' EXIT
trap 'exit 130' INT TERM
for try in 1 2 3; do
    printf 'Type the station password from your written copy: ' >&2
    stty -echo <&3 2>/dev/null
    IFS= read -r got <&3 || got=""
    stty echo <&3 2>/dev/null
    echo >&2
    [ "$got" = "$want" ] && done_
    [ "$try" -lt 3 ] && echo "That does not match.  Check your copy and try again." >&2
done
echo "Three tries did not match.  The panel keeps showing the password; copy it again, then rerun this."
exit 1
SPREOF
chmod 755 /usr/local/sbin/sigmond-password-recorded
# -- sigmond-password-reset: a new station password, shown only at the station --
# For a forgotten password.  HamSCI runs it over a key login (hamsci-ops
# station-pw reset feeds --stdin and keeps the vault); the new password then
# shows on this station's console panel, never to whoever asked.
cat > /usr/local/sbin/sigmond-password-reset <<'PWRESETEOF'
#!/usr/bin/python3
"""sigmond-password-reset - give this station a new password.

  sigmond-password-reset            make a new station password
  sigmond-password-reset --stdin    take it from standard input (station-pw reset)
  sigmond-password-reset --sync-vm  copy the host's current password to the VM

Sets this host's root password, copies it to the decoder VM's sigmond, hamsci
and root accounts, and shows it on the console panel until someone at the
station types it back (sigmond-password-recorded).  It prints no password.
Exit: 0 done; 1 nothing changed; 2 usage or a refused password; 6 the host
changed but the VM did not (run --sync-vm once the VM is up).  Keep this file
ASCII."""
import base64
import json
import os
import re
import secrets
import shlex
import subprocess
import sys

ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
VM_ACCOUNTS = ("sigmond", "hamsci", "root")
PW_FILE = "/root/sigmond-station-password"
VM_RUN = 'eval "$(printf %s "$1" | base64 -d)"'


def make_password() -> str:
    s = "".join(secrets.choice(ALPHABET) for _ in range(20))
    return "-".join(s[i:i + 4] for i in range(0, 20, 4))


def check_password(pw: str):
    """Why `pw` is refused, or None."""
    if not 14 <= len(pw) <= 128:
        return "a station password needs 14 to 128 characters"
    if not all(33 <= ord(c) <= 126 for c in pw):
        return "a station password takes printable ASCII only, with no spaces"
    if ":" in pw:
        return "a station password cannot hold ':'"
    return None


def resolve_vmid(env, run, unit="/etc/systemd/system/sigmond-import.service") -> str:
    """The wizard's order: SIGMOND_VMID, the import unit, the only VM, 100."""
    v = (env.get("SIGMOND_VMID") or "").strip()
    if v.isdigit():
        return v
    try:
        with open(unit) as f:
            m = re.search(r"^Environment=SIGMOND_VMID=(\d+)", f.read(), re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    try:
        r = run(["qm", "list"], capture_output=True, text=True, timeout=30)
        ids = [ln.split()[0] for ln in r.stdout.splitlines()[1:] if ln.split() and ln.split()[0].isdigit()]
    except (OSError, subprocess.SubprocessError):
        ids = []
    return ids[0] if len(ids) == 1 else "100"


def copy_to_vm(run, env):
    """Root's hash into the VM accounts, base64 as an argument.  (ok, why).
    The request goes through qm guest exec, the wizard's gexec form."""
    try:
        r = run(["getent", "shadow", "root"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False, "cannot read root's password hash on this host"
    fields = r.stdout.split(":")
    if r.returncode != 0 or len(fields) < 2 or not fields[1].startswith("$"):
        return False, "cannot read root's password hash on this host"
    hb64 = base64.b64encode(fields[1].encode("ascii")).decode("ascii")
    cmd = (f"H=$(printf %s {shlex.quote(hb64)} | base64 -d)\n"
           f"for u in {' '.join(VM_ACCOUNTS)}; do\n"
           f"  getent passwd \"$u\" >/dev/null || continue\n"
           f"  usermod -p \"$H\" \"$u\" || exit 1\n"
           f"done\n")
    vmid = resolve_vmid(env, run)
    argv = ["qm", "guest", "exec", vmid, "--timeout", "30", "--", "bash", "-c", VM_RUN, "bash",
            base64.b64encode(cmd.encode("ascii")).decode("ascii")]
    r = None
    try:
        r = run(argv, capture_output=True, text=True, timeout=60)
        ans = json.loads(r.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        ans = None
    if not isinstance(ans, dict) or "exitcode" not in ans:
        why = ((r.stderr or "").strip().splitlines() or [""])[-1] if r is not None else ""
        return False, f"the VM {vmid} guest agent did not answer{': ' + why if why else ''}"
    if ans["exitcode"] != 0:
        return False, f"the VM {vmid} refused the change"
    return True, ""


def main(argv, *, stdin=sys.stdin, out=sys.stdout, run=subprocess.run, euid=os.geteuid,
         env=os.environ, pw_file=PW_FILE) -> int:
    def say(text):
        print(text, file=out)

    if len(argv) > 1 or (argv and argv[0] not in ("--stdin", "--sync-vm")):
        say(__doc__.split("\n\n")[1])
        return 2
    if euid() != 0:
        say("sigmond-password-reset: run as root")
        return 2
    mode = argv[0] if argv else ""
    if mode == "--sync-vm":
        ok, why = copy_to_vm(run, env)
        say("The VM accounts now take the host's password." if ok else f"{why}.  Nothing changed in the VM.")
        return 0 if ok else 6
    if mode == "--stdin":
        pw = stdin.readline().rstrip("\r\n")
        why = check_password(pw)
        if why:
            say(f"{why}.  Nothing changed.")
            return 2
    else:
        pw = make_password()
    r = run(["chpasswd"], input=f"root:{pw}\n", capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        say("chpasswd refused the new password.  Nothing changed.")
        return 1
    # From here on root has the new password: no failure may report "nothing changed" (exit 1).
    old = os.umask(0o077)
    try:
        with open(pw_file, "w") as f:
            f.write(pw + "\n")
        os.chmod(pw_file, 0o600)
        shown = ""
    except OSError as e:
        shown = f"cannot write {pw_file} ({e.strerror}), so the console cannot show it"
    finally:
        os.umask(old)
    ok, why = copy_to_vm(run, env)
    try:
        run(["systemctl", "start", "--no-block", "sigmond-issue.service"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass
    if shown:
        say(f"The host took the new password, but {shown}.")
        say("Whoever set it holds the only copy; run sigmond-password-reset again once the disk has room.")
        return 6
    say("The station password changed.  It shows on the station's console screen until someone")
    say("there types it back (sigmond-password-recorded).")
    if not ok:
        say(f"The host took it, but {why}; the VM accounts keep the old password.  "
            "Run sigmond-password-reset --sync-vm once the VM is up.")
        return 6
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
PWRESETEOF
chmod 755 /usr/local/sbin/sigmond-password-reset

# ── PROVE the operator login works (don't just claim it) ───────────────────
# Key login, host→VM, via the same helper path the operator will use.
# Fresh known_hosts each run: personalize regenerates the VM's host keys,
# so a cached entry from a previous run always clashes — clear + re-seed.
rm -f "$MARK_DIR/vm-known_hosts"
SSH_STATE="not verified — VM had no IP during setup"
if [ -n "$VMIP" ]; then
    if ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new \
           -o UserKnownHostsFile="$MARK_DIR/vm-known_hosts" sigmond@"$VMIP" true 2>>"$LOG"; then
        SSH_STATE="verified from this host ✓"
    else
        SSH_STATE="FAILED — key login from this host was refused; see $LOG"
        say "WARN: ssh sigmond@$VMIP verification FAILED"
        qm guest exec "$VMID" --timeout 15 -- bash -lc \
            "sshd -T 2>/dev/null | grep -Ei '^(passwordauthentication|permitrootlogin|pubkeyauthentication)'; getent passwd sigmond; ls -la \$(getent passwd sigmond | cut -d: -f6)/.ssh/ 2>&1" >>"$LOG" 2>&1
    fi
fi

RAC_STATE=""
# The relays that carry the VM's channels.  A function, so that the lines
# below keep their bytes: pm-align reads these very templates out of the
# release's wizard to refresh a station's relay units.
rac_install_relays(){
            # DHCP-proof relays: frpc needs a fixed local target, but the
            # VM's address can change — so the vm-* channels point at local
            # sockets whose per-connection handler asks the guest agent for
            # the VM's CURRENT IP (same trick as sigmond-vm).
            say "installing the VM port relays (ssh, ka9q-web, station-web, gmag, carrier)"
            install -d /usr/local/lib/sigmond
            cat > /usr/local/lib/sigmond/vm-port-relay.py <<'RLEOF'
#!/usr/bin/env python3
# vm-port-relay.py <vm-port> — inetd-style relay for ONE accepted connection
# (systemd socket with Accept=yes): stdin/stdout is the client socket.
#
# ⛔ THE GUEST AGENT IS NOT ON THE HOT PATH.  It used to be: this script asked
# `qm agent <vmid> network-get-interfaces` on EVERY accepted connection, "so
# the relay keeps working when DHCP moves the VM".  Since v3.44 DHCP cannot
# move the VM -- it sits on the host-only vmbr1 (a /29 since 2026-11, a /30
# before) at a fixed address, and the PM holds that link's first address.
#
# Meanwhile the cost of asking is not zero, it is the agent's TIMEOUT.  On
# AI6VN (v3.53, 2026-09-24) the guest agent was running inside the VM with its
# virtio port present, but the PM's qemu process had no chardev for it, so
# every `qm agent` call spent ~3.8 s before failing.  Per connection.  Every
# page load, asset and ssh session paid it:
#
#     PM -> VM direct  (10.99.0.2:8081)   0.0006 s
#     PM -> this relay (127.0.0.1:12223)  4.5590 s
#
# The services were perfect and the station looked broken.  rob: "AI6VN is
# not present -web and the ssh is slow but functions."
#
# So: try the management peer FIRST -- one cheap TCP connect to an address we
# already know -- and only consult the agent if that fails.  The agent stays
# as a fallback for pre-v3.44 topologies where the VM really can move.
import os, re, select, socket, struct, subprocess, sys

port = int(sys.argv[1])
vmid = os.environ.get("SIGMOND_VMID", "120")
ips = []

def _mgmt_peer():
    """The decoder VM's address on the host-only link it lives on.

    Derived, not hardcoded.  vmbr1 is a /29 since 2026-11 (host .1, decoder
    VM .2, a radiod-only VM .3) and a /30 on hosts installed before.  Read
    vmbr1 first: on a /29 whose first address is ours the VM is the next one;
    on a /30 it is the other usable address.  Only if vmbr1 gives nothing, any
    /30 on this host, flipped the same way.  Returns None when none fits,
    which is exactly the pre-v3.44 case that still needs the agent.

    A /29 counts ONLY on vmbr1: the CLAT holds 192.0.0.1/29 (RFC 7335) on
    every IPv6-only station, and its "peer" is nobody.  AI6VN-PM 2026-11-01:
    with vmbr1 moved to a /29 the old /30-only match returned None and every
    RAC web connection fell back to `qm agent` / `qm config`, holding the
    host's CPUs 10-11 at 100 %.
    """
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                             capture_output=True, text=True, timeout=5).stdout
        found = re.findall(r'^\d+:\s+(\S+)\s+inet (\d+\.\d+\.\d+\.\d+)/(\d+)\b', out, re.M)
        for dev, ip, plen in [f for f in found if f[0] == "vmbr1"] + \
                             [f for f in found if f[0] != "vmbr1" and f[2] == "30"]:
            a = struct.unpack("!I", socket.inet_aton(ip))[0]
            if plen == "29" and (a & 7) == 1:
                # /29: .0 network, we are .1, the decoder VM is .2.
                return socket.inet_ntoa(struct.pack("!I", (a & 0xFFFFFFF8) | 2))
            if plen == "30" and (a & 3) in (1, 2):
                # /30: .0 network, .1 and .2 usable, .3 broadcast.  We are
                # one of the two usable ones; the VM is the other.
                peer = (a & 0xFFFFFFFC) | (3 - (a & 3))
                return socket.inet_ntoa(struct.pack("!I", peer))
    except Exception:
        pass
    return None

_peer = _mgmt_peer()
if _peer:
    try:
        _probe = socket.create_connection((_peer, port), timeout=2)
        _probe.close()
        ips = [_peer]
    except Exception:
        ips = []      # fixed address did not answer — fall through to the agent

if not ips:
    try:
        out = subprocess.run(["qm", "agent", vmid, "network-get-interfaces"],
                             capture_output=True, text=True, timeout=10).stdout
        ips = [ip for ip in re.findall(r'"ip-address"\s*:\s*"(\d+\.\d+\.\d+\.\d+)"', out)
               if not ip.startswith("127.")]
    except Exception:
        pass
if not ips:
    # Agent-free fallback (AI6VN 2026-09-09): a wedged qemu-guest-agent must
    # not take the RAC channels down with it.  The host's bridge learned the
    # VM's address from ARP; look up the VM's NIC MAC in the neighbour table.
    try:
        cfg = subprocess.run(["qm", "config", vmid], capture_output=True, text=True, timeout=10).stdout
        mac = re.search(r'(?:virtio|e1000|vmxnet3|rtl8139)=([0-9A-Fa-f:]{17})', cfg)
        neigh = subprocess.run(["ip", "-4", "neigh", "show"], capture_output=True, text=True, timeout=10).stdout
        if mac:
            m = mac.group(1).lower()
            ips = [l.split()[0] for l in neigh.splitlines()
                   if "lladdr" in l and l.split()[l.split().index("lladdr") + 1].lower() == m
                   and not l.startswith("169.254.")]
    except Exception:
        pass
if not ips:
    sys.exit(75)      # EX_TEMPFAIL: the VM has not come up yet (the unit accepts 75)
# Prefer an address on a network THIS HOST is directly attached to.  Taking
# ips[0] blindly assumes every address the guest reports is reachable from
# here, and that is exactly the assumption that fails when the site puts the
# PM and its own VM in different VLANs: the VM answers with a campus lease
# the PM cannot open a socket to, every vm-* channel dies, and the dashboard
# link looks broken while the tunnel is perfectly healthy (DASI-019 Scranton,
# 2026-09-19 -- ICMP hairpinned out and back at 8.9 ms while TCP 22 was
# refused).  A host-only management NIC fixes the reachability; this makes
# the relay actually pick it.
def _local_nets():
    out = subprocess.run(["ip", "-4", "-o", "addr", "show"],
                         capture_output=True, text=True, timeout=10).stdout
    nets = []
    for m in re.finditer(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", out):
        addr, plen = m.group(1), int(m.group(2))
        if addr.startswith("127."):
            continue
        a = struct.unpack("!I", socket.inet_aton(addr))[0]
        mask = (0xFFFFFFFF << (32 - plen)) & 0xFFFFFFFF
        nets.append((a & mask, mask))
    return nets
try:
    nets = _local_nets()
    def _is_local(ip):
        v = struct.unpack("!I", socket.inet_aton(ip))[0]
        return any((v & m) == n for n, m in nets)
    ips.sort(key=lambda ip: 0 if _is_local(ip) else 1)
except Exception:
    pass
vm = None
for cand in ips:                       # try every address, not just the first
    try:
        vm = socket.create_connection((cand, port), timeout=10)
        break
    except OSError:
        continue
if vm is None:
    sys.exit(75)      # EX_TEMPFAIL: no VM address accepted a connection
vm.settimeout(None)
client_open, vm_open = True, True
try:
    while client_open or vm_open:
        watch = ([0] if client_open else []) + ([vm] if vm_open else [])
        r, _, _ = select.select(watch, [], [], 900)
        if not r:
            break  # idle 15 min
        if 0 in r:
            d = os.read(0, 65536)
            if d and not vm_open:
                break  # the VM already closed; nothing can answer this
            if d:
                vm.sendall(d)
            else:
                client_open = False
                try: vm.shutdown(socket.SHUT_WR)
                except OSError: pass
                if not vm_open: break
        if vm in r:
            try: d = vm.recv(65536)
            except OSError: d = b""
            if d:
                os.write(1, d)
            else:
                # Pass the VM's close on to the client, as the branch above
                # does the other way.  Without it a browser keeps the dead
                # keep-alive connection, and its next request hangs (B4,
                # 2026-10-28: station-web closes idle connections after 5 s).
                vm_open = False
                try: socket.socket(fileno=os.dup(1)).shutdown(socket.SHUT_WR)
                except OSError: pass
                if not client_open: break
except (BrokenPipeError, ConnectionResetError):
    pass
finally:
    vm.close()
RLEOF
            chmod 755 /usr/local/lib/sigmond/vm-port-relay.py
            for spec in "ssh:12222:22" "web:12223:8081" "station:12224:8000" "gmag:12225:8082" "carrier:12226:8089"; do
                IFS=: read -r RNAME RLPORT RVPORT <<<"$spec"
                cat > "/etc/systemd/system/sigmond-vm-$RNAME-relay.socket" <<SOCKEOF
[Unit]
Description=Relay 127.0.0.1:$RLPORT → decoder VM :$RVPORT (IP via guest agent)
[Socket]
ListenStream=127.0.0.1:$RLPORT
Accept=yes
[Install]
WantedBy=sockets.target
SOCKEOF
                cat > "/etc/systemd/system/sigmond-vm-$RNAME-relay@.service" <<SVCEOF
[Unit]
Description=decoder-VM $RNAME relay (%i)
CollectMode=inactive-or-failed
[Service]
Type=simple
Environment=SIGMOND_VMID=$VMID
StandardInput=socket
StandardOutput=socket
StandardError=journal
SuccessExitStatus=75
ExecStart=/usr/local/lib/sigmond/vm-port-relay.py $RVPORT
SVCEOF
            done
            systemctl daemon-reload
}
rac_record_inputs(){
    # What a registration that runs alone must know.  Written before the
    # switch runs, because the switch registers in a process of its own.
    printf '%s\n' "$RAC_PROFILE" > "$MARK_DIR/rac-profile"
    [ -n "$DASI_NUM" ] && printf '%s\n' "$DASI_NUM" > "$MARK_DIR/dasi-number"
    rac_site_name > "$MARK_DIR/rac-site"
    rac_save_pin
}
rac_activate(){
    # Remote access at the end of a wizard run (tasks/plan-remote-access.md).
    # A first install turns it on, for every station class, and asks nothing.
    # A later run leaves the switch where its operator put it.  Sets
    # RAC_STATE for the summary.  It never fails the wizard: a station with
    # no gateway in reach still finishes its install, and the host keeps
    # trying.
    local want out rc line asked=no
    # The wish comes first, before anything that can fail.  A wish on file
    # decides.  With none on file, a first install wants it on, and the wizard
    # records that itself, in the format the switch writes: a run that dies
    # below must not leave a station that the next run reads as one that
    # declined.  A configured station with no wish on file predates v3.71; the
    # switch reads the wish from what stands, once the switch exists.
    want=$(head -1 "$MARK_DIR/rac-desired" 2>/dev/null)
    case "$want" in on|off) ;; *) want="" ;; esac
    if [ -z "$want" ] && [ ! -e "$CONF_MARK" ]; then
        want=on
        mkdir -p "$MARK_DIR" \
            && printf '%s\n' on > "$MARK_DIR/rac-desired.new" \
            && mv -f "$MARK_DIR/rac-desired.new" "$MARK_DIR/rac-desired" \
            && printf '%s %s %s\n' on "$(date -u +%Y-%m-%dT%H:%M:%SZ)" install > "$MARK_DIR/rac-changed" \
            || say "WARN: could not record the remote-access wish in $MARK_DIR; carrying on with it on"
    fi
    rac_install_relays
    # Guard (spec 4.1, 7.1): pm-align refreshes itself on --apply; this tree is
    # never refreshed, so copying over an installed one downgrades it.
    [ -e /usr/local/sbin/pm-align ] || install -m 755 /root/sigmond-appliance/sigmond/scripts/proxmox/pm-align.py /usr/local/sbin/pm-align 2>/dev/null \
        || say "WARN: pm-align not installed (sigmond tree lacks it)"
    rac_record_inputs
    if ! rac_install_host_files; then
        RAC_STATE="FAILED: could not install the remote-access files on this host (the switch or its units)"
        [ -n "$want" ] && RAC_STATE="$RAC_STATE
          The wish stands on file (remote access $want)."
        RAC_STATE="$RAC_STATE
          To try again, run on this host: sigmond-setup --reconfigure"
        say "WARN: $RAC_STATE"
        return 0
    fi
    if [ -z "$want" ]; then
        # A silent switch is no decision.  Clear the old answer first, so that
        # only this run's answer can stand.
        rm -f "$RAC_STATE_FILE"
        "$RAC_SWITCH" status >/dev/null 2>&1
        asked=yes
        want=$(sed -n 's/^wish=//p' "$RAC_STATE_FILE" 2>/dev/null | head -1)
        case "$want" in
            on|off) ;;
            *)
                RAC_STATE="FAILED: could not read the remote-access switch's state on this host; look at it with: $RAC_SWITCH status"
                say "WARN: $RAC_STATE"
                return 0 ;;
        esac
    fi
    if [ "$want" != on ]; then
        RAC_STATE="off, as its operator left it. Turn it on from the decoder VM: smd remote on"
        say "remote access stays off, as its operator left it"
        # The wish reads off, and the tunnel service can run all the same:
        # someone started it outside the switch.  The summary must not read a
        # plain "off" over an open door.  `status` changes nothing; the old
        # state file goes first, so that only this run's answer can stand.
        if [ "$asked" = no ]; then
            rm -f "$RAC_STATE_FILE"
            "$RAC_SWITCH" status >/dev/null 2>&1
        fi
        if [ "$(sed -n 's/^tunnel=//p' "$RAC_STATE_FILE" 2>/dev/null | head -1)" = running ]; then
            RAC_STATE="off, as its operator left it, BUT THE TUNNEL SERVICE STILL RUNS:
          this station can still be reached. Close it from the decoder VM: smd remote off"
            say "WARN: remote access reads off, but the tunnel service still runs; close it from the decoder VM: smd remote off"
        fi
        return 0
    fi
    say "remote access: bringing it up (turn it off later from the decoder VM: smd remote off)"
    # A station that registered before registers again: its reporter id may
    # have changed.  A station that never did registers inside the switch.
    if [ -s "$RAC_TOML" ] && ! rac_register fresh; then
        say "WARN: could not register afresh ($RAC_FAIL); the earlier registration stays"
    fi
    # The switch's lines reach the console and the log as they come.  A
    # registration and the wait for the channels can take minutes, and a
    # console that prints nothing for minutes reads as a hang.  The summary
    # still comes from the same lines.  (`wait` on the process substitution
    # hands back the switch's exit status.)
    out=""
    while IFS= read -r line || [ -n "$line" ]; do
        printf '  %s\n' "$line" | tee -a "$LOG"
        out="$out$line
"
    done < <(SIGMOND_RAC_BY=install "$RAC_SWITCH" on 2>&1)
    wait "$!"; rc=$?
    RAC_STATE=$(printf '%s' "$out" | sed -n '/^Remote access: /,$p' \
                | sed -e '1s/^Remote access: //' -e '2,$s/^/          /')
    [ -n "$RAC_STATE" ] || RAC_STATE="FAILED: $RAC_SWITCH gave no answer (exit $rc); try: sigmond-setup --rac-on"
    case "$(head -1 "$MARK_DIR/rac-tier" 2>/dev/null)" in
        *UNSECURED*|*unsecured*)
            RAC_STATE="$RAC_STATE
              ** this tunnel is UNSECURED (no TLS): the secure gateways did
                 not answer.  Once one is available run: sigmond-setup --rac-upgrade **" ;;
    esac
    return 0
}
rac_activate

# The switch works from the decoder VM only once the two machines pair.
PAIR_STATE="paired: in the decoder VM, smd remote on / off / status"
rac_pair_vm; _prc=$?
if [ "$_prc" = 2 ]; then
    # Another pairing holds the lock (the pairing's own timer started one) and
    # does the work.  That is no failure, and nothing is left for the reader
    # to run.
    PAIR_STATE="a pairing runs already on this host, and it does the work.
            To see when it has finished, in the decoder VM: smd remote status"
    say "remote-access switch: $PAIR_STATE"
elif [ "$_prc" != 0 ]; then
    PAIR_STATE="NOT PAIRED ($RAC_PAIR_FAIL).
            Until it pairs, smd remote cannot reach this host. Later, on this host: sigmond-setup --pair-vm"
    say "WARN: remote-access switch: $PAIR_STATE"
fi
if [ -n "$RAC_PAIR_WARN" ]; then
    PAIR_STATE="$PAIR_STATE
            WARN: $RAC_PAIR_WARN"
    say "WARN: remote-access switch: $RAC_PAIR_WARN"
fi

PSWS_STATE="skipped — add later: sigmond-setup --reconfigure"
station_is_radiod_only && PSWS_STATE="not used on a radiod-only station"
if [ -n "$PSWS_ID" ] && [ -n "$KEYS_RESTORED" ]; then
    if gexec_unit 90 psws-verify "smd psws verify"; then
        PSWS_STATE="station $PSWS_ID — registered key RESTORED from the stick, verify PASSED ✓"
    else
        PSWS_STATE="station $PSWS_ID — key restored from the stick; verify pending
            (portal may still need the key; check with: smd psws verify)"
    fi
elif [ -n "$PSWS_ID" ]; then
    PSWS_STATE="station $PSWS_ID — IDs recorded, UPLOAD KEY NOT YET REGISTERED.
            Finish from any computer: log into the VM (sigmond-vm) — the
            login banner shows the key to paste into the PSWS portal,
            then run:  smd psws verify"
fi

echo "$REPORTER $GRID $(date -u +%F)" > "$CONF_MARK"
# Station class + DASI number stick across --reconfigure / --rac-upgrade.
printf '%s\n' "$RAC_PROFILE" > "$MARK_DIR/rac-profile"
[ -n "$DASI_NUM" ] && printf '%s\n' "$DASI_NUM" > "$MARK_DIR/dasi-number"
# The station role sticks the same way: station_role_init offers it as the
# default on --reconfigure, and a host-side reader (the CPU layout) finds it
# here without asking the VM.
printf '%s\n' "$STATION_ROLE" > "$MARK_DIR/station-role"

# The wizard unit must NOT stay enabled once configured: its
# Conflicts=getty@tty1 stop job fires even when the Condition check fails
# (conditions don't remove Conflicts from the boot transaction — same bug
# class as the dasi-install tty takeover, 2026-07-26), which left every
# post-wizard boot with a BLANK console: no login prompt, no access panel
# (observed on B4 v3.1 and rob's Kamrui, 2026-07-27/28).
# disable ONLY — do NOT start getty here: Conflicts is symmetric, so a
# getty start at this point SIGTERMs the wizard itself mid-run (v3.6 field
# run 2026-07-29: summary never written/shown). The unit's ExecStopPost
# already hands the console to getty when the wizard exits.
systemctl disable sigmond-wizard.service 2>/dev/null

# ── final summary ───────────────────────────────────────────────────────────
# Print it, save it (/root/sigmond-setup-summary.txt), pin it above the tty1
# login prompt (/etc/issue) and after ssh login (/etc/motd), and HOLD the
# console until the operator acknowledges — getty resets the tty the moment
# we exit, which used to erase everything (observed 2026-07-03).
HOSTIP=$(ip -4 -o addr show vmbr0 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
# ⚠ NOT `hostname -I | awk '{print $1}'`: that lists EVERY address, and since
# the decoder VM moved behind a host-only bridge this host also holds
# 10.99.0.1.  Ordering is not guaranteed, so the panel/summary could announce
# the management /30 -- an address reachable only from the VM -- as the
# station's address (rob, 2026-09-21: "it was using 10.99.0 ... I think you
# need to exclude 10.99").  Ask vmbr0 directly, and fall back excluding it.
# ⛔ THE v4-ONLY PROBE ABOVE RETURNS NOTHING ON AN IPv6-ONLY SITE, and this
# fallback then had to carry the whole job with two exclusions.  That is not
# enough.  `hostname -I` also lists the CLAT's own 192.0.0.0/29 translation
# endpoint (RFC 7335), present on every v6-only station and reachable from
# nowhere but itself, and IPv6 link-local, which is not an address anyone can
# connect to without a scope id.  firstboot-v3.sh excludes both; this summary
# did not, so a v6-only station could be told to ssh to 192.0.0.1.
# Order matches sigmond-net.sh: a real global IPv6 beats a leftover, and v4
# still wins outright when the site has both.
[ -n "$HOSTIP" ] || HOSTIP=$(ip -6 -o addr show scope global 2>/dev/null \
    | grep -v -e temporary -e deprecated -e ' lo ' \
    | awk '{print $4}' | cut -d/ -f1 | head -1)
[ -n "$HOSTIP" ] || HOSTIP=$(hostname -I 2>/dev/null | tr ' ' '\n' \
    | grep -vE '^(10\.99\.0\.|127\.|192\.0\.0\.|fe80:)' | head -1)
SINK_NOTE=""
[ -n "${UPLOADS_TOML:-}" ] && SINK_NOTE=" Site sink switch: off — the station records and decodes but sends
            no data.  Check reception and
            identity, then run in the VM: smd sink upload"
# A radiod-only station uploads nothing, so the sink note does not apply.
ROLE_NOTE=""
if [ "${STATION_ROLE:-full}" = radiod-only ]; then
    SINK_NOTE=""
    ROLE_NOTE="
 Radiod-only: radiod publishes on the LAN; decode it from your decoder host"
fi
SUMMARY=$(cat <<SEOF
──────────────────────────────────────────────────────
 Sigmond station configured: $REPORTER @ $GRID
 Host (Proxmox):
   login:   $(_hl login root) — this station's own password, shown at
            install; the decoder VM's accounts use the same one
   ssh:     ssh $(_hl login root)@$(_hl addr "${HOSTIP:-<host-ip>}")
   web GUI: $(_hl addr "https://$(ipurl "${HOSTIP:-<host-ip>}"):8006")
 Decoder VM $VMID:
   IP:      ${VMIP:-none yet — check: qm guest exec $VMID -- ip -4 -br addr}
   login:   sigmond or hamsci — SAME password as this host's root
            (ONE password per appliance; remote root ssh is disabled)
   shell:   sigmond-vm   ← run this on the host: finds the VM's
            current IP and logs you in as sigmond ($SSH_STATE)
   ssh:     ssh sigmond@${VMIP:-<vm-ip>}   (from other machines;
            sigmond-vm --ip prints the current address)
   console: qm terminal $VMID  (Ctrl+O exits; sigmond or root)
 SDR/radiod: $RADIOD_STATE$ROLE_NOTE
 RAC:       $RAC_STATE
 Switch:    $PAIR_STATE
 PSWS:      $PSWS_STATE
$SINK_NOTE
 Rerun wizard:  sigmond-setup --reconfigure
 This summary is saved in /root/sigmond-setup-summary.txt
──────────────────────────────────────────────────────
SEOF
)
# The console gets the colour; the log and the saved copy get plain text, so
# that anything grepping either is unaffected by the highlighting above.
echo "$SUMMARY"
echo "$SUMMARY" | _plain >> "$LOG"
echo "$SUMMARY" | _plain > /root/sigmond-setup-summary.txt
# The persistent, boot-surviving login panel is sigmond-issue's job
# (pvebanner rewrites /etc/issue every boot and DHCP addresses go stale —
# it regenerates with live IPs).  Fall back to the old one-shot append on
# hosts that don't have it yet.
if [ -x /usr/local/sbin/sigmond-issue ]; then
    SIGMOND_VMID="$VMID" /usr/local/sbin/sigmond-issue || true
else
    for f in /etc/issue /etc/motd; do
        sed -i '/^─* Sigmond setup ─*$/,/^─* end Sigmond setup ─*$/d' "$f" 2>/dev/null
        { echo "────── Sigmond setup ──────"
          echo "$SUMMARY"
          echo "────── end Sigmond setup ──────"; } >> "$f"
    done
fi
echo ""
rd -r -p "Press Enter to finish (this summary stays on the login screen)... " _ 2>/dev/null || true
exit 0
