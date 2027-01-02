#!/bin/bash
# scripts/proxmox/sigmond-host-vhost-cpu.sh install|remove|status|apply
#
# Runs ON THE PROXMOX HOST, as root.  OPT-IN: nothing installs it by default.
#
# host-apply.sh leaves the host a CPU pair of its own and puts everything that
# is not a vCPU there: host services, IRQs, kernel threads, and the VM's
# vhost-net threads, which carry every packet the VM sends or receives.  On a
# VM that multicasts radio streams to other hosts, a burst of host work can
# then hold up a vhost thread long enough to lose RTP packets
# (docs/proxmox/CLAUDE.md, "A CPU for the VM's network threads").
#
# This splits that set: its last CPU carries only vhost threads, and
# everything movable goes to the rest.
#
#   install  check the layout, install the script + timer, apply now
#   remove   disable it and undo it (kernel threads: at the next reboot)
#   status   say which CPU is which and what is out of place; changes nothing
#   apply    what the timer runs: move only what is out of place, log it
#
# The host's CPU set is read from radiod-vm-fence's own arguments on every
# run.  The fence re-pins any thread that can leave its target, so a second
# opinion here would have the two fighting every 30 s.
#
# Re-applied by a timer because none of it lasts: a restarted VM has new vhost
# threads, the kernel makes new threads, and host-apply re-spreads the IRQs.
set -u
MODE="${1:-status}"
R="${SIGMOND_TEST_ROOT:-}"                  # tests/test-host-vhost-cpu.sh only
NAME=sigmond-host-vhost-cpu
SBIN="$R/usr/local/sbin"; UNITS="$R/etc/systemd/system"
WQ="$R/sys/devices/virtual/workqueue/cpumask"
SLICES="system.slice user.slice init.scope"  # never qemu.slice: the vCPUs

die() { echo "$NAME: $*" >&2; exit 1; }

# "10-11,14" -> "10 11 14"
expand() {
    local p c out=""
    for p in ${1//,/ }; do
        for (( c=${p%%-*}; c<=${p##*-}; c++ )); do out+="${out:+ }$c"; done
    done
    printf '%s' "$out"
}
overlap() { local c; for c in $1; do case " $2 " in *" $c "*) return 0;; esac; done; return 1; }
# has 11 "0-3,10-11": is that CPU in the list?  No subshell: it runs per thread.
has() {
    local p
    for p in ${2//,/ }; do [ "$1" -ge "${p%%-*}" ] && [ "$1" -le "${p##*-}" ] && return 0; done
    return 1
}
# "10 11" -> "c00"
mask() { local m=0 c; for c in $1; do m=$(( m | (1 << c) )); done; printf '%x' "$m"; }
same_mask() { [ $(( 16#$(tr -d ',\n' < "$1") )) -eq $(( 16#$2 )) ]; }

# Sets HERD (the host's CPUs), VH (vhost only) and HK (the rest), or dies.
layout() {
    local argv pf vm aff
    argv=$(systemctl show -p ExecStart --value radiod-vm-fence.service 2>/dev/null \
        | sed -n 's/.*argv\[\]=\([^;]*\);.*/\1/p' | tail -n 1)
    # shellcheck disable=SC2086
    set -- $argv
    [[ "${3:-}" =~ ^[0-9]+([-,][0-9]+)*$ ]] \
        || die "no radiod-vm-fence on this host; run Sigmond's host setup first"
    HERD=$(expand "$3")
    overlap "$HERD" "$(expand "$(cat "$R/sys/devices/system/cpu/isolated")")" \
        && die "CPUs $3 are isolated for the VM; the host has none of its own"
    for pf in "$R"/run/qemu-server/*.pid; do      # running VMs only
        [ -e "$pf" ] || continue
        vm=$(basename "$pf" .pid)
        # the live section only: snapshots follow, each under a [name] line
        aff=$(awk '/^\[/{exit} /^affinity:/{print $2; exit}' "$R/etc/pve/qemu-server/$vm.conf")
        [ -n "$aff" ] || die "VM $vm has no CPU affinity, so it can run on the host's CPUs"
        overlap "$HERD" "$(expand "$aff")" \
            && die "VM $vm runs on the host's CPUs ($3)"
    done
    VH=${HERD##* }; HK=${HERD% *}
    [ "$VH" != "$HERD" ] || die "the host has only CPU $HERD; splitting needs two"
    [ "$VH" -lt 63 ] || die "CPU $VH is past this script's mask arithmetic"
    HKLIST=${HK// /,}
}

# Every thread that matters, one "tid kind name cpus" line each.  One grep and
# one awk, not a taskset per thread: this runs every two minutes for good.
# Kinds: vhost, qemu (a VM's other non-vCPU threads), kthread.  vhost threads
# belong to QEMU since kernel 6.4 and are kernel threads before that.
threads() {
    local pf pid
    for pf in "$R"/run/qemu-server/*.pid; do
        [ -e "$pf" ] || continue
        pid=$(cat "$pf") && grep -sE '^(Name|PPid|Cpus_allowed_list):' "$R/proc/$pid"/task/*/status \
            | sed 's/^/qemu /'
    done
    grep -sE '^(Name|PPid|Cpus_allowed_list):' "$R"/proc/[0-9]*/status | sed 's/^/kthread /'
}
classify() {
    awk '{
        kind=$1; path=$2; sub(/\/status:.*/, "", path); tid=path; sub(/.*\//, "", tid)
        key=$2; sub(/.*\/status:/, "", key)
        rest=$0; sub(/^[^\t]*\t/, "", rest)
        if (key=="Name:") name=rest
        else if (key=="PPid:") ppid=rest
        else {
            if (kind=="kthread" && ppid!=2) next
            if (kind=="qemu" && name ~ /^CPU /) next
            if (name ~ /^vhost-/) kind="vhost"
            gsub(/ /, "_", name); print tid, kind, name, rest
        }
    }'
}

# run CHANGE — with CHANGE=1 fix what is out of place, with 0 only report it.
run() {
    local change="$1" s cur d a tid kind name cpus n_irq=0 n_k=0 n_q=0 n_v=0 found=()
    for s in $SLICES; do
        cur=$(systemctl show -p AllowedCPUs --value "$s")
        [ "$(expand "$cur")" = "$HK" ] && continue
        [ "$change" = 0 ] || systemctl set-property --runtime "$s" "AllowedCPUs=$HKLIST" || continue
        found+=("$s")
    done
    for d in "$WQ" "$R/proc/irq/default_smp_affinity"; do
        same_mask "$d" "$(mask "$HK")" && continue
        [ "$change" = 0 ] || mask "$HK" 2>/dev/null > "$d" || continue
        found+=("$(basename "$d")")
    done
    # IRQs that can fire on VH.  Kernel-managed queues refuse the write; they
    # only fire for I/O their own CPU submitted.
    for d in "$R"/proc/irq/[0-9]*; do
        { read -r a < "$d/smp_affinity_list"; } 2>/dev/null || continue
        has "$VH" "$a" || continue
        [ "$change" = 0 ] || echo "$HKLIST" 2>/dev/null > "$d/smp_affinity_list" || continue
        n_irq=$((n_irq+1))
    done
    while read -r tid kind name cpus; do
        case "$kind" in
            vhost)   [ "$cpus" = "$VH" ] && continue
                     [ "$change" = 0 ] || taskset -pc "$VH" "$tid" >/dev/null 2>&1 || continue
                     n_v=$((n_v+1)) ;;
            qemu)    has "$VH" "$cpus" || continue
                     [ "$change" = 0 ] || taskset -pc "$HKLIST" "$tid" >/dev/null 2>&1 || continue
                     n_q=$((n_q+1)) ;;
            # A thread bound to VH alone is that CPU's own (ksoftirqd/11): it stays.
            kthread) [ "$cpus" = "$VH" ] && continue
                     has "$VH" "$cpus" || continue
                     [ "$change" = 0 ] || taskset -pc "$HKLIST" "$tid" >/dev/null 2>&1 || continue
                     n_k=$((n_k+1)) ;;
        esac
    done < <(threads | classify)
    [ $n_irq -gt 0 ] && found+=("irqs:$n_irq")
    [ $n_k -gt 0 ] && found+=("kthreads:$n_k")
    [ $n_q -gt 0 ] && found+=("qemu:$n_q")
    [ $n_v -gt 0 ] && found+=("vhost:$n_v")
    if [ ${#found[@]} -gt 0 ]; then
        if [ "$change" = 1 ]; then echo "moved: ${found[*]}"
        else echo "out of place: ${found[*]}  (kernel work-queue threads and disk-queue IRQs refuse to move and stay listed)"; fi
    elif [ "$change" = 0 ]; then
        echo "everything is in place"
    fi
    return 0
}

case "$MODE" in
status)
    layout
    echo "CPU $VH: the VMs' network (vhost) threads only.  CPUs $HKLIST: the rest of the host."
    systemctl is-enabled --quiet $NAME.timer 2>/dev/null || echo "not installed"
    run 0
    ;;
apply)
    layout; run 1
    ;;
install)
    layout
    mkdir -p "$SBIN" "$UNITS"
    [ "$(readlink -f "$0")" = "$(readlink -f "$SBIN/$NAME.sh")" ] || install -m 755 "$0" "$SBIN/$NAME.sh"
    cat > "$UNITS/$NAME.service" <<UNIT
[Unit]
Description=Keep one host CPU for the VMs' network (vhost) threads
After=radiod-vm-fence.service sigmond-host-irq-affinity.service pve-guests.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/$NAME.sh apply
UNIT
    cat > "$UNITS/$NAME.timer" <<UNIT
[Unit]
Description=Re-apply $NAME (new kernel threads, a restarted VM)

[Timer]
OnBootSec=30s
OnUnitActiveSec=2min
AccuracySec=10s

[Install]
WantedBy=timers.target
UNIT
    systemctl daemon-reload
    systemctl enable --now $NAME.timer || die "could not enable $NAME.timer"
    run 1
    echo "installed: CPU $VH carries only the VMs' network threads; CPUs $HKLIST the rest of the host"
    ;;
remove)
    systemctl disable --now $NAME.timer
    systemctl stop $NAME.service
    rm -f "$UNITS/$NAME.service" "$UNITS/$NAME.timer" "$SBIN/$NAME.sh"
    systemctl daemon-reload
    for s in $SLICES; do systemctl set-property --runtime "$s" AllowedCPUs=; done
    layout      # past here it needs to know the CPUs; the timer is gone either way
    mask "$HERD" > "$WQ"
    while read -r tid kind _; do
        [ "$kind" = kthread ] || taskset -pc "${HERD// /,}" "$tid" >/dev/null 2>&1
    done < <(threads | classify)
    systemctl restart sigmond-host-irq-affinity.service    # IRQs and their default
    echo "removed; kernel threads already moved stay on $HKLIST until the next reboot"
    ;;
*)  die "usage: $NAME.sh install|remove|status|apply" ;;
esac
