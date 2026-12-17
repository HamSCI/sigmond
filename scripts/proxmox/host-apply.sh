#!/usr/bin/env bash
# scripts/proxmox/host-apply.sh
#
# Runs *on the Proxmox host* (scp'd to /tmp by bootstrap.sh). Applies all
# host-side configuration needed for PCIe USB-controller passthrough and
# CPU isolation, idempotently.
#
# Required env vars (passed via ssh):
#   USB_VID_DID, CPU_VENDOR, ISOLCPUS_RANGE   — always
#   VMID, VM_VCPU_COUNT, VM_CORES, VM_THREADS, RADIOD_CPUS, WORKER_CPUS,
#   VCPU_TO_PCPU                              — only for VM binding
#
# Two-phase install model: with VMID EMPTY/unset, applies only the
# VM-independent host base (grub IOMMU/isolcpus flags, vfio modules,
# initramfs) — Phase 1, run by host-setup.sh BEFORE any VM exists.
# With VMID set, additionally renders the cpu-pin hookscript and binds
# the VM (qm set) — Phase 2, run by the guest bootstrap.
#
# Reads the cpu-pin template from /tmp/cpu-pin-VMID.sh.template (VM mode).
#
# Idempotent: re-runs cleanly. Backup of mutated upstream files written
# to /root/proxmox-passthrough-backup/.

set -euo pipefail

# ─── inputs ───────────────────────────────────────────────────────────────────
VMID="${VMID:-}"
: "${USB_VID_DID:?USB_VID_DID required}"
: "${CPU_VENDOR:?CPU_VENDOR required}"
: "${ISOLCPUS_RANGE:?ISOLCPUS_RANGE required}"
: "${RADIOD_FREQ_KHZ:=3200000}"
: "${WORKER_FREQ_KHZ:=1400000}"
# The fence pair outside the VM's affinity idles; hold it at the worker clock
# unless a host genuinely needs it faster.  See the HOUSEKEEPING_CPUS comment
# in cpu-pin-VMID.sh.template for what this does and does not buy.
: "${HOUSEKEEPING_FREQ_KHZ:=${WORKER_FREQ_KHZ}}"
# L3 CAT way-fraction for radiod's exclusive slice.  The generic default is
# 0.62 (10/16 ways on this generation).  AC0G-B4's measured ZERO-GAP baseline
# (gap_hourly docstring) and the KX4AZ reference both use 13/3 on a 16 MB
# part — pass RADIOD_L3_FRACTION=0.8125 for that split.
: "${RADIOD_L3_FRACTION:=0.62}"
# AMD MBA cap, in GB/s, for the pCPUs under the guest's WORKER_CPUS (the
# decoders).  bootstrap.sh and the appliance's finalizer fill it from the host
# CPU's entry in lib/sigmond/cpu_profiles.py (5560U 8, 5825U 12, both measured;
# see sigmond-host-resctrl.sh).  Empty = decoder_cap_default works one out, so
# a CPU with no entry is tuned too.  "none" = no cap.
: "${DECODER_MB_GBPS:=}"
if [[ -n "$VMID" ]]; then
    : "${VM_VCPU_COUNT:?VM_VCPU_COUNT required (VM mode)}"
    : "${VM_CORES:?VM_CORES required (VM mode)}"
    : "${VM_THREADS:?VM_THREADS required (VM mode)}"
    : "${RADIOD_CPUS:?RADIOD_CPUS required (VM mode)}"
    : "${WORKER_CPUS:?WORKER_CPUS required (VM mode)}"
    : "${VCPU_TO_PCPU:?VCPU_TO_PCPU required (VM mode)}"
    CONF="/etc/pve/qemu-server/${VMID}.conf"
    [[ -f "$CONF" ]] || { echo "ERROR: VM config $CONF does not exist" >&2; exit 1; }
fi

BACKUP_DIR="/root/proxmox-passthrough-backup"
TEMPLATE="/tmp/cpu-pin-VMID.sh.template"
SNIPPET="/var/lib/vz/snippets/cpu-pin-${VMID}.sh"

log() { printf '[host-apply] %s\n' "$*"; }
# vcpus_to_pcpus "<guest vCPUs, space-separated>" "<VCPU_TO_PCPU map>"
# -> the host pCPUs under them, sorted, comma-separated.  A vCPU missing
# from the map maps to itself (identity layout).
vcpus_to_pcpus() {
    local -a _map; local _g
    read -r -a _map <<< "$2"
    for _g in $1; do printf '%s\n' "${_map[$_g]:-$_g}"; done | sort -n | paste -sd, -
}

# decoder_cap_default PCPUS -> GB/s for a CPU with no cpu_profiles.py entry, or
# nothing where the hardware cannot cap.  2 GB/s per physical decoder core is
# what both measured CPUs came to (5560U: 4 cores, 8; 5825U: 6 cores, 12).
# Never under 8: 4 GB/s doubled the decode time on a 5560U (2026-11-06).
# AMD only: Intel's MBA is a percentage, and its desktop chips have none.
decoder_cap_default() {
    local cpuinfo="${CPUINFO:-/proc/cpuinfo}" sys="${SYS_CPU:-/sys/devices/system/cpu}" c n
    grep -qm1 AuthenticAMD "$cpuinfo" && grep -qwm1 mba "$cpuinfo" || return 0
    n=$(for c in ${1//,/ }; do
            cat "$sys/cpu$c/topology/thread_siblings_list" 2>/dev/null || echo "$c"
        done | sort -u | wc -l)
    n=$(( n * 2 )); [ "$n" -lt 8 ] && n=8
    echo "$n"
}
backup_once() {
    local src="$1"
    local dst="${BACKUP_DIR}/$(basename "$src").original"
    [[ -e "$dst" ]] && return 0
    [[ -e "$src" ]] || return 0
    mkdir -p "$BACKUP_DIR"
    cp -p "$src" "$dst"
    log "backup: $src → $dst"
}

# cpus_to_range "0 6 1 7" -> "0-1,6-7": a CPU list (any order, space or
# comma separated) as a compact kernel range string, the same form
# sigmond.cpu._cpus_to_range_str gives ISOLCPUS_RANGE.
cpus_to_range() {
    local out="" lo="" prev="" c
    for c in $(printf '%s\n' ${1//,/ } | sort -n -u); do
        if [ -n "$prev" ] && [ "$c" -eq $((prev + 1)) ]; then prev=$c; continue; fi
        [ -n "$lo" ] && { [ "$lo" = "$prev" ] && out+="${out:+,}$lo" || out+="${out:+,}$lo-$prev"; }
        lo=$c; prev=$c
    done
    [ -n "$lo" ] && { [ "$lo" = "$prev" ] && out+="${out:+,}$lo" || out+="${out:+,}$lo-$prev"; }
    printf '%s' "$out"
}

# fence_cpus VM_AFFINITY HOST_CPUS -> "lo-hi", the host CPUs above the VM's
# highest pCPU (the host-only pair), or "" when the VM reaches the last CPU
# (HOST_RESERVE_PAIRS=0: the host shares the VM's worker pair).
fence_cpus() {
    local hi
    hi=$(printf '%s\n' ${1//[,-]/ } | sort -n | tail -n 1)
    [ $((hi + 1)) -le $(($2 - 1)) ] && printf '%s' "$((hi + 1))-$(($2 - 1))"
    return 0
}

# herd_cpus FENCE_CPUS WORKER_CPUS -> where host IRQs and QEMU's non-vCPU
# threads go: the host's own pair when it kept one, otherwise the VM's worker
# pCPUs, which the host shares.  Never radiod's.
herd_cpus() {
    if [ -n "$1" ]; then printf '%s' "$1"; else cpus_to_range "$2"; fi
}

# install_host_herding VMID HERD_CPUS RADIOD_PCPUS RESCTRL_ARGS WHY
# Installs radiod-vm-fence (QEMU's non-vCPU threads -> HERD_CPUS, KSM held
# off), sigmond-host-irq-affinity (host IRQs -> HERD_CPUS) and
# sigmond-host-resctrl (radiod's L3 slice; RESCTRL_ARGS are its arguments:
# radiod pCPUs, other pCPUs, L3 fraction[, decoder pCPUs, MBA GB/s]).  Paths are overridable for
# tests/test-host-apply-no-fence.sh only.
install_host_herding() {
    local vmid="$1" herd="$2" radiod_pcpus="$3" resctrl_args="$4" why="$5"
    local units="${SIGMOND_HOST_UNITS:-/etc/systemd/system}"
    local sbin="${SIGMOND_HOST_SBIN:-/usr/local/sbin}"
    local src="${SIGMOND_HOST_SRC:-$(dirname "$0")}" _s
    mkdir -p "$units" "$sbin"
    for _s in radiod-vm-fence.sh sigmond-host-irq-affinity.sh sigmond-host-resctrl.sh; do
        install -m 755 "$src/${_s}" "$sbin/${_s}"
    done

    cat > "$units/radiod-vm-fence.service" <<FENCE
[Unit]
Description=Keep qemu non-vCPU threads off radiod's isolated CPUs, hold KSM off
After=qemu.slice

[Service]
Type=simple
ExecStart=${sbin}/radiod-vm-fence.sh ${vmid} ${herd} 30
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
FENCE

    cat > "$units/sigmond-host-irq-affinity.service" <<UNIT
[Unit]
Description=Pin host IRQs off VM ${vmid} isolated pCPUs
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=${sbin}/sigmond-host-irq-affinity.sh ${herd}

[Install]
WantedBy=multi-user.target
UNIT

    cat > "$units/sigmond-host-resctrl.service" <<UNIT
[Unit]
Description=L3 CAT partition for guest radiod pCPUs (VM ${vmid})
After=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=${sbin}/sigmond-host-resctrl.sh ${resctrl_args}

[Install]
WantedBy=multi-user.target
UNIT

    systemctl daemon-reload
    systemctl enable --now radiod-vm-fence.service >/dev/null 2>&1 \
        && log "radiod-vm-fence armed (VM ${vmid} non-vCPU threads -> ${herd}, ${why}; KSM held off)" \
        || log "WARNING: radiod-vm-fence failed to start"
    # ksmtuned would turn KSM back on behind the fence's back.
    systemctl disable --now ksmtuned >/dev/null 2>&1 || true
    systemctl enable --now sigmond-host-irq-affinity.service >/dev/null 2>&1 \
        && log "host IRQs herded -> cpus ${herd}, ${why} (persistent)" \
        || log "WARNING: sigmond-host-irq-affinity failed to start"
    # Never restart an active resctrl unit: on 2026-11-06 a live restart
    # stepped both guests' clocks ~2 s and lost a WSPR cycle on every
    # reporter (sigmond-host-resctrl.sh header).  `enable --now` would not
    # restart it either, so say plainly that the new arguments wait.
    if systemctl is-active --quiet sigmond-host-resctrl.service 2>/dev/null; then
        systemctl enable sigmond-host-resctrl.service >/dev/null 2>&1 || true
        log "L3 CAT: sigmond-host-resctrl already active; left running. The partition (${resctrl_args}) applies at the next host boot -- a live restart steps the guests' clocks ~2 s"
    else
        systemctl enable --now sigmond-host-resctrl.service >/dev/null 2>&1 \
            && log "L3 CAT: radiod pCPUs ${radiod_pcpus} get an exclusive slice (persistent; no-op without cat_l3)" \
            || log "WARNING: sigmond-host-resctrl failed to start"
    fi
}

# ─── sigmond-vm-guard: autostart only once the passthrough has proven safe ────
# Writes /usr/local/sbin/sigmond-vm-guard plus a boot service and a check
# timer.  `boot` (once per boot): if onboot is already 1 there is nothing to do;
# otherwise start the VM, unless the last two starts never reached GUARD_SECS of
# uptime -- the signature of a host that dies when the VM starts.  `check`
# (every 2 min): once the VM has been up GUARD_SECS, set onboot=1, clear the
# count and retire both units.  A station that is fine ends where it always
# did, with onboot=1 and pve-guests starting the VM.
# The paths are overridable for tests/test-vm-guard.sh only.
install_vm_guard() {
    local vmid="$1"
    local bin="${SIGMOND_GUARD_BIN:-/usr/local/sbin/sigmond-vm-guard}"
    local units="${SIGMOND_GUARD_UNITS:-/etc/systemd/system}"
    mkdir -p "$(dirname "$bin")" "$units"
    cat > "$bin" <<'GUARDEOF'
#!/bin/bash
# sigmond-vm-guard <boot|check> <vmid> — written by sigmond host-apply.
# Starts the decoder VM at boot until it has proven it can run for GUARD_SECS
# with its USB passthrough, then hands autostart back to Proxmox (onboot=1).
# Two starts in a row that never got that far = this host dies when the VM
# starts (AC1SN, 7735U, 2026-10-15): stop starting it and say so, rather than
# crash-loop.  To retry after fixing the cause:  rm <state file>; reboot
set -u
MODE="${1:?boot|check}"; VMID="${2:?vmid}"
GUARD_SECS="${GUARD_SECS:-600}"
MAX_FAILED="${MAX_FAILED:-2}"
STATE="${SIGMOND_GUARD_STATE:-/var/lib/sigmond/vm-guard-${VMID}}"
say(){ logger -t sigmond-vm-guard "$*" 2>/dev/null; echo "sigmond-vm-guard: $*"; }
# disable, never stop, the boot service: retire() can run inside it
retire(){ systemctl disable sigmond-vm-guard.service >/dev/null 2>&1
          systemctl disable --now sigmond-vm-guard.timer >/dev/null 2>&1; true; }

if qm config "$VMID" 2>/dev/null | grep -q '^onboot: 1'; then
    rm -f "$STATE"; retire; exit 0
fi
status=$(qm status "$VMID" --verbose 2>/dev/null)
up=$(awk '/^uptime:/{print $2; exit}' <<<"$status")
if grep -q '^status: running' <<<"$status"; then
    if [ "${up:-0}" -ge "$GUARD_SECS" ]; then
        qm set "$VMID" --onboot 1 >/dev/null && say "VM $VMID ran ${up}s with its passthrough: autostart enabled"
        rm -f "$STATE"; retire
    fi
    exit 0
fi
[ "$MODE" = boot ] || exit 0
mkdir -p "$(dirname "$STATE")"
n=$(cat "$STATE" 2>/dev/null); n=${n:-0}
if [ "$n" -ge "$MAX_FAILED" ]; then
    say "NOT starting VM $VMID: its last $n starts never reached ${GUARD_SECS}s; the host may hang when the VM starts. To retry: rm $STATE; reboot"
    exit 0
fi
echo $((n + 1)) > "$STATE"; sync "$STATE" 2>/dev/null
say "starting VM $VMID (attempt $((n + 1)) of $MAX_FAILED before autostart is trusted)"
qm start "$VMID"
GUARDEOF
    chmod 755 "$bin"
    cat > "$units/sigmond-vm-guard.service" <<UNIT
[Unit]
Description=Start VM ${vmid} until its USB passthrough has proven safe, then enable onboot
After=pve-guests.service pve-cluster.service

[Service]
Type=oneshot
ExecStart=${bin} boot ${vmid}

[Install]
WantedBy=multi-user.target
UNIT
    cat > "$units/sigmond-vm-guard-check.service" <<UNIT
[Unit]
Description=Enable onboot for VM ${vmid} once it has stayed up

[Service]
Type=oneshot
ExecStart=${bin} check ${vmid}
UNIT
    cat > "$units/sigmond-vm-guard.timer" <<UNIT
[Unit]
Description=Check whether VM ${vmid} has earned autostart

[Timer]
OnBootSec=3min
OnUnitActiveSec=2min
Unit=sigmond-vm-guard-check.service

[Install]
WantedBy=timers.target
UNIT
    rm -f "${SIGMOND_GUARD_STATE:-/var/lib/sigmond/vm-guard-${vmid}}"
    systemctl daemon-reload >/dev/null 2>&1 || true
    systemctl enable sigmond-vm-guard.service sigmond-vm-guard.timer >/dev/null 2>&1 || true
    systemctl start sigmond-vm-guard.timer >/dev/null 2>&1 || true
    log "sigmond-vm-guard armed: VM ${vmid} autostarts via the guard until it has run 10 min"
}

# ─── /etc/default/grub.d/sigmond.cfg ──────────────────────────────────────────
backup_once /etc/default/grub
mkdir -p /etc/default/grub.d

if [[ "$CPU_VENDOR" == "AuthenticAMD" ]]; then
    IOMMU_FLAGS="amd_iommu=on iommu=pt"
elif [[ "$CPU_VENDOR" == "GenuineIntel" ]]; then
    IOMMU_FLAGS="intel_iommu=on iommu=pt"
else
    IOMMU_FLAGS="iommu=pt"
fi

cat > /etc/default/grub.d/sigmond.cfg <<EOF
# /etc/default/grub.d/sigmond.cfg — managed by sigmond. Do not edit by hand.
# Re-run \`bash sigmond/install.sh\` (or the Proxmox bootstrap) to update.
GRUB_CMDLINE_LINUX_DEFAULT="\${GRUB_CMDLINE_LINUX_DEFAULT} ${IOMMU_FLAGS} isolcpus=${ISOLCPUS_RANGE} nohz_full=${ISOLCPUS_RANGE} rcu_nocbs=${ISOLCPUS_RANGE} tsc=reliable processor.max_cstate=1"
EOF
log "wrote /etc/default/grub.d/sigmond.cfg"

# ─── /etc/modules ─────────────────────────────────────────────────────────────
backup_once /etc/modules
for mod in vfio vfio_iommu_type1 vfio_pci; do
    if ! grep -qE "^${mod}\$" /etc/modules; then
        echo "$mod" >> /etc/modules
        log "added $mod to /etc/modules"
    fi
done

# ─── /etc/modprobe.d/vfio.conf ────────────────────────────────────────────────
backup_once /etc/modprobe.d/vfio.conf
cat > /etc/modprobe.d/vfio.conf <<EOF
# /etc/modprobe.d/vfio.conf — managed by sigmond. Do not edit by hand.
# Bind USB controllers ($USB_VID_DID) to vfio-pci at boot.
# softdep ensures vfio-pci binds *before* xhci_pci tries to claim them —
# critical on AMD APUs where live detach causes a host reboot.
options vfio-pci ids=${USB_VID_DID} disable_vga=1
softdep xhci_pci pre: vfio-pci
EOF
log "wrote /etc/modprobe.d/vfio.conf"

# ─── rebuild grub + initramfs ─────────────────────────────────────────────────
log "running update-grub…"
update-grub >/dev/null
log "running update-initramfs -u -k all (this can take a minute)…"
update-initramfs -u -k all >/dev/null

# ─── VM-independent base done — report whether a reboot is still needed ──────
# The guest bootstrap / host-setup use this to skip a redundant reboot when
# the base config (isolcpus cmdline + vfio-pci binding) is already active.
REBOOT_REQUIRED=1
if grep -qw "isolcpus=${ISOLCPUS_RANGE}" /proc/cmdline; then
    first_addr="$(lspci -nn | grep -E "\[(${USB_VID_DID//,/|})\]" | awk '{print $1; exit}')"
    if [[ -n "$first_addr" ]] && \
       [[ "$(basename "$(readlink -f /sys/bus/pci/devices/0000:${first_addr}/driver 2>/dev/null || true)")" == "vfio-pci" ]]; then
        REBOOT_REQUIRED=0
    fi
fi
echo "REBOOT_REQUIRED=${REBOOT_REQUIRED}"

if [[ -z "$VMID" ]]; then
    echo "host-apply: base complete (no VM bound — phase 1)"
    exit 0
fi

# ─── cpu-pin hookscript ───────────────────────────────────────────────────────
[[ -f "$TEMPLATE" ]] || { echo "ERROR: $TEMPLATE not found (scp it before running this)" >&2; exit 1; }

mkdir -p /var/lib/vz/snippets

# The VM's affinity is every pCPU its vCPUs map to.  With a host-only pair
# that equals ISOLCPUS_RANGE; with HOST_RESERVE_PAIRS=0 isolcpus covers only
# radiod's pairs (the host shares the worker pair), so it must not be the
# affinity — that would shut the VM's worker vCPUs out of their own pCPUs.
VM_AFFINITY="$(cpus_to_range "$VCPU_TO_PCPU")"
# The fence pair = every pCPU above the VM's affinity.  Derived here rather
# than hardcoded, and hoisted above the render because the hookscript now caps
# it too; the radiod-vm-fence / IRQ-herding block further down reuses these.
HOST_CPUS="$(nproc)"
FENCE_CPUS="$(fence_cpus "$VM_AFFINITY" "$HOST_CPUS")"
HOUSEKEEPING_CPUS=""
if [ -n "$FENCE_CPUS" ]; then
    HOUSEKEEPING_CPUS="$(seq -s' ' "${FENCE_CPUS%-*}" "${FENCE_CPUS#*-}")"
fi

# Render the hookscript by parameter substitution. The template uses sentinel
# placeholders: @@VMID@@, @@RADIOD_CPUS@@, @@WORKER_CPUS@@, @@VCPU_TO_PCPU@@,
# @@RADIOD_FREQ_KHZ@@, @@WORKER_FREQ_KHZ@@, @@HOUSEKEEPING_CPUS@@,
# @@HOUSEKEEPING_FREQ_KHZ@@.
sed \
    -e "s|@@VMID@@|${VMID}|g" \
    -e "s|@@RADIOD_CPUS@@|${RADIOD_CPUS}|g" \
    -e "s|@@WORKER_CPUS@@|${WORKER_CPUS}|g" \
    -e "s|@@VCPU_TO_PCPU@@|${VCPU_TO_PCPU}|g" \
    -e "s|@@RADIOD_FREQ_KHZ@@|${RADIOD_FREQ_KHZ}|g" \
    -e "s|@@WORKER_FREQ_KHZ@@|${WORKER_FREQ_KHZ}|g" \
    -e "s|@@HOUSEKEEPING_CPUS@@|${HOUSEKEEPING_CPUS}|g" \
    -e "s|@@HOUSEKEEPING_FREQ_KHZ@@|${HOUSEKEEPING_FREQ_KHZ}|g" \
    "$TEMPLATE" > "$SNIPPET"
chmod +x "$SNIPPET"
log "wrote $SNIPPET"

# ─── qm config ────────────────────────────────────────────────────────────────
backup_once "$CONF"

# Discover existing USB device passthrough lines to remove.
mapfile -t USB_LINES < <(grep -E '^usb[0-9]+:' "$CONF" | sed -E 's/:.*//' || true)
if [[ ${#USB_LINES[@]} -gt 0 ]]; then
    log "removing existing USB device passthrough lines: ${USB_LINES[*]}"
    qm set "$VMID" --delete "$(IFS=,; echo "${USB_LINES[*]}")"
fi

# Reset existing hostpci lines so we can re-apply cleanly.
mapfile -t PCI_LINES < <(grep -E '^hostpci[0-9]+:' "$CONF" | sed -E 's/:.*//' || true)
if [[ ${#PCI_LINES[@]} -gt 0 ]]; then
    log "clearing existing hostpci lines: ${PCI_LINES[*]}"
    qm set "$VMID" --delete "$(IFS=,; echo "${PCI_LINES[*]}")"
fi

# Find USB controller PCI addresses (host-side, sysfs).
# USB_VID_DID may name SEVERAL controller ids, comma-separated (a front
# USB-C port is often a different xHCI from the rear ports), so match any of
# them.  Every one of these becomes a hostpci line: a controller left behind
# means every device on it is invisible to the VM.
mapfile -t USB_ADDRS < <(lspci -nn | grep -E "\[(${USB_VID_DID//,/|})\]" | awk '{print $1}')
[[ ${#USB_ADDRS[@]} -gt 0 ]] || { echo "ERROR: no PCI devices match $USB_VID_DID" >&2; exit 1; }

i=0
for addr in "${USB_ADDRS[@]}"; do
    qm set "$VMID" "-hostpci${i}" "0000:${addr},pcie=1"
    log "set hostpci${i} = 0000:${addr}"
    i=$((i+1))
done

# Rembrandt (7735U) single-jack controllers: keep them out of D3cold while the
# VM owns them.  This is the configuration AC1SN has run on since 2026-10-16;
# the other Rembrandt functions are refused by host-discover.  Ids not listed
# here are left exactly as before.
D3COLD_OFF_IDS=()
for _id in 1022:15d6 1022:15d7; do
    case ",${USB_VID_DID}," in *",${_id},"*) D3COLD_OFF_IDS+=("$_id");; esac
done
if [[ ${#D3COLD_OFF_IDS[@]} -gt 0 ]]; then
    {
        echo "# written by sigmond host-apply: passed-through Rembrandt xHCIs stay out of D3cold"
        for _id in "${D3COLD_OFF_IDS[@]}"; do
            echo "ACTION==\"add\", SUBSYSTEM==\"pci\", ATTR{vendor}==\"0x${_id%%:*}\", ATTR{device}==\"0x${_id##*:}\", ATTR{d3cold_allowed}=\"0\""
        done
    } > /etc/udev/rules.d/90-sigmond-no-d3cold.rules
    for addr in "${USB_ADDRS[@]}"; do
        _f="/sys/bus/pci/devices/0000:${addr}/d3cold_allowed"
        [[ -w "$_f" ]] && echo 0 > "$_f" 2>/dev/null || true
    done
    log "D3cold disabled for ${D3COLD_OFF_IDS[*]} (/etc/udev/rules.d/90-sigmond-no-d3cold.rules)"
fi

qm set "$VMID" --machine q35
qm set "$VMID" --cpu host
qm set "$VMID" --boot order=scsi0
# ⛔ NOT `--onboot 1` HERE.  This is the moment the VM is handed its USB
# controllers, and nothing has yet proven the host survives that.  On AC1SN
# (7735U, 2026-10-15) it did not: the host locked up seconds after every VM
# start, and onboot=1 turned that into a crash-reboot loop that only GRUB
# surgery at the console could break.  sigmond-vm-guard starts the VM at boot
# instead, gives up after two starts that never reached 10 minutes, and sets
# onboot=1 itself (then retires) once the VM has stayed up that long.
qm set "$VMID" --onboot 0
install_vm_guard "$VMID"
qm set "$VMID" --hookscript "local:snippets/cpu-pin-${VMID}.sh"
qm set "$VMID" --affinity "$VM_AFFINITY"
qm set "$VMID" --cores "$VM_CORES" --sockets 1
# -cpu flags beyond topoext (tuning doc Part 12, each one measured):
#   host-cache-info=on — without it QEMU advertises a FICTIONAL cache topology
#     (16 MB L3 claimed on an 8 MB host); FFTW plans codelets for the fake
#     cache and the FFT thread pegs from constant DRAM evictions (12a).
#   +kvm_pv_eoi,+kvm_pv_unhalt — Proxmox adds these from `cpu: host`, but a
#     hand-rolled -cpu in args: silently REPLACES Proxmox's list, dropping
#     them; fewer VM exits on interrupt EOI and spinlock waits (12b).
#   -svm — no nested virt in an SDR guest; exposing it costs overhead (12d).
qm set "$VMID" --args "-smp ${VM_VCPU_COUNT},sockets=1,cores=${VM_CORES},threads=${VM_THREADS},maxcpus=${VM_VCPU_COUNT} -cpu host,host-cache-info=on,topoext=on,+kvm_pv_eoi,+kvm_pv_unhalt,-svm"
log "qm set complete"

# ─── radiod VM fence + KSM hold, host IRQ herding + L3 CAT partition ─────────
# qemu's NON-vCPU threads (io_uring iou-wrk, the main loop) inherit the VM-wide
# affinity and land on the very CPU pair radiod's threads are isolated onto.
# io_uring spawns those threads at RUNTIME, so a one-shot fence decays — hence a
# service that re-applies every 30 s.  It also holds KSM off: with a single VM
# KSM merges ~76 pages out of billions scanned, and its TLB shootdowns hit
# exactly the CPUs being protected.
# Measured on AC0G-B4: the pair is worth ~3x on sample loss (30 s/day/channel
# -> ~8 s/day/channel).  It was hand-applied there on 2026-08-14 and was NOT in
# the image — so every DASI unit has been running without it.
#
# Two more things isolcpus does NOT do (both observed on AI6VN-PM, 2026-08-26):
#   1. Interrupts: the vfio-msix vectors for the passed-through USB controllers
#      kept a wide mask and fired on isolated vCPU pCPUs — every RX888 URB
#      completion stole time from a pinned vCPU thread.  Herd every movable
#      host IRQ onto the housekeeping CPUs (same set the fence protects).
#   2. Cache: the L3 is shared; decoder walls on the worker pCPUs evict
#      radiod's FFT working set.  resctrl CLOS follows the physical cpu, so an
#      exclusive L3 slice for radiod's pCPUs protects the guest's radiod with
#      no guest-side support.
# Both are boot-volatile, hence oneshot units.
#
# Target: the host-only pair above the VM's affinity when there is one.  A
# radiod-only host laid out with HOST_RESERVE_PAIRS=0 has none — the host
# shares the VM's worker pair — so the target is the VM's worker pCPUs.  Left
# unherded, those IRQs and threads could land on radiod's cores.
if [ -n "${FENCE_CPUS:-}" ]; then
    HERD_WHY="the host's own pair"
else
    HERD_WHY="the VM's worker pCPUs (no host-only pair; the host shares them)"
fi
HERD_CPUS="$(herd_cpus "${FENCE_CPUS:-}" "$WORKER_CPUS")"
RADIOD_PCPUS="$(vcpus_to_pcpus "${RADIOD_CPUS}" "${VCPU_TO_PCPU}")"
# The decoders' pCPUs: a group of their own only when a cap is given
# (and the script finds AMD MBA); otherwise they stay in `others`.
if [[ -z "${DECODER_MB_GBPS}" ]]; then
    DECODER_MB_GBPS="$(decoder_cap_default "$(vcpus_to_pcpus "${WORKER_CPUS}" "${VCPU_TO_PCPU}")")"
elif [[ "${DECODER_MB_GBPS}" == none ]]; then
    DECODER_MB_GBPS=""
fi
DECODER_PCPUS=""
if [[ -n "${DECODER_MB_GBPS}" ]]; then
    DECODER_PCPUS="$(vcpus_to_pcpus "${WORKER_CPUS}" "${VCPU_TO_PCPU}")"
fi
_others=()
for (( _c=0; _c<HOST_CPUS; _c++ )); do
    case ",${RADIOD_PCPUS}," in *",${_c},"*) ;; *) _others+=("$_c");; esac
done
OTHER_PCPUS="$(printf '%s\n' "${_others[@]}" | paste -sd, -)"
RESCTRL_ARGS="${RADIOD_PCPUS} ${OTHER_PCPUS} ${RADIOD_L3_FRACTION}"
if [[ -n "${DECODER_PCPUS}" ]]; then
    RESCTRL_ARGS+=" ${DECODER_PCPUS} ${DECODER_MB_GBPS}"
fi
if [ -n "$HERD_CPUS" ]; then
    install_host_herding "$VMID" "$HERD_CPUS" "$RADIOD_PCPUS" "$RESCTRL_ARGS" "$HERD_WHY"
    if [[ -n "${DECODER_PCPUS}" ]]; then
        log "MBA: decoder pCPUs ${DECODER_PCPUS} -> ${DECODER_MB_GBPS} GB/s cap requested (applied on AMD MBA only; the unit's journal says which)"
    fi
else
    log "WARNING: radiod-vm-fence and host IRQ herding SKIPPED: no fence pair and no WORKER_CPUS"
fi

# Snapshot the working configuration alongside the originals.
cp -p "$CONF" "${BACKUP_DIR}/${VMID}.conf.applied"
date -Iseconds > "${BACKUP_DIR}/applied-on.txt"

echo "host-apply: complete"
