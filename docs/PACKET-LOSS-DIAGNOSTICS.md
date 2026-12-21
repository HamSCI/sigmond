# Packet-Loss Diagnostics

> **Audience:** contributor
> **Status:** shipped
> **Verified against:** sigmond 4aec0c2 on 2026-08-23 — not re-verified (header only)
> **Canonical for:** diagnosing RTP loss

When RTP streams from radiod show sequence gaps, when channels stutter,
or when downstream consumers (hf-timestd, ka9q-web, recorders) report
missing samples — this is the diagnostic loop.

The symptom (an RTP gap at a consumer) can be produced by any of six
layers: kernel UDP buffer, host NIC, switch port, IGMP, host CPU
contention, or USB controller starvation.  Sigmond collects host-side
counters from every layer it can reach and surfaces threshold breaches
as `degraded` deltas.

## Quick start

Add a `[local_system]` section to `/etc/sigmond/environment.toml` (see
`etc/environment.example.toml` for a full template).  Minimum config to
get a useful first pass on a typical RX888-on-a-Beelink host:

```toml
[local_system]
nics = ["eth0"]                                # NIC the multicast lands on
usb_devices = ["1d50:6150"]                    # RX888 vendor:product
irq_pins = { xhci_hcd = [2, 3], eth0 = [4, 5] }

[local_system.expect]
udp_rcvbuf_errors_rate_max = 0                 # any UDP loss = degraded
softirq_percent_max = 30                       # any core above 30% = degraded
irq_pin_drift_allowed = false                  # IRQs must land on the cores above
```

Then:

```bash
smd admin environment probe --source=local_resources
smd admin environment           # see healthy/degraded for local_system
```

Run it twice — the first probe records a baseline snapshot, the second
computes rates over the interval between them.

## What gets captured

Every `local_resources` probe emits one observation with five field
groups.  Each maps to a packet-loss suspect.

| Field | Source | Suspect it diagnoses |
|---|---|---|
| `udp.rcvbuf_errors_rate` | `/proc/net/snmp` | Kernel UDP buffer overrun — most common multicast loss cause |
| `udp.in_errors_rate` | `/proc/net/snmp` | Other UDP-layer kernel errors |
| `cpu_per_core[i].soft` | `/proc/stat` | Softirq contention on the NIC's handler core |
| `cpu_per_core[i].usr/sys/idle` | `/proc/stat` | Per-core load — find which thread is monopolising a core |
| `nics.<iface>.rx_missed_errors` | `ethtool -S` | NIC ring overrun — driver or DMA pressure |
| `nics.<iface>.rx_no_buffer_count` | `ethtool -S` | NIC buffer exhaustion |
| `irqs.<handler>` | `/proc/interrupts` | IRQ pinning drift — interrupts landing on wrong cores (delta since last probe, not since boot) |
| `usb.urb_errors` | `dmesg` | USB controller errors — RX888 capture stalls |
| `radiod.gap_rate_per_channel_hour` | raw_buffer sidecars | radiod dropped a filter output block — the honest loss signal (see below) |
| `llc.radiod_occupancy_mib` | `resctrl` | radiod's L3 working set being evicted by decoders — host-only |

## How to read the output

`smd admin environment --json | jq '.observations[] | select(.source=="local_resources")'`
gives the raw probe output.  In a healthy state the rates are zero and
`observed_cores` matches `expected_cores` for every declared handler.

A degraded delta means one of the four classifier rules fired:

```
udp.rcvbuf_errors_rate 0.5/s exceeds max 0
```
The kernel is dropping UDP packets.  Either the receiver process isn't
draining the socket fast enough (back-pressure from disk, GIL, downstream
work) or the socket buffer (`SO_RCVBUF`) is too small.  Check
`net.core.rmem_max` and that consumers actually request a large
`SO_RCVBUF`.

```
core softirq% 47 exceeds max 30
```
A single core is spending too much time servicing the NIC.  Check IRQ
affinity — a NIC interrupt pinned to the same core that runs radiod's
DSP thread will starve both.

```
irq xhci_hcd firing on unexpected cores [10] (expected [2, 3])
```
IRQ balancing has drifted.  Reapply `/proc/irq/<n>/smp_affinity_list`
or pin via `irqbalance`'s ban list.

## What this probe does NOT cover (yet)

> **Fixed 2026-08-18:** IRQ drift used to share the same since-boot flaw as
> the NIC counters below, and it mattered more, because *every* boot produces
> pre-pin interrupts.  On AC0G-B4 the xhci vector took 60,020 interrupts on
> CPU5 in the ~60 s between boot and `sigmond-rx888-irq-affinity` pinning it
> to 12-13; cumulative counters then reported cores `[5, 13]` indefinitely
> even though CPU5's delta was zero.  `irqs.<handler>.observed_cores` is now
> the delta since the previous probe.  With no previous snapshot,
> `delta_available` is `false` and `observed_cores` is empty — the first
> probe after boot reports "not measured" rather than guessing, so
> `irq_pin_drift_allowed = false` no longer false-alarms on every host.

- **Switch-side counters.**  `ifInDiscards` / `ifOutDiscards` and IGMP
  querier health require an SNMP-extended `network_device` probe.
  Tracked in `tasks/plan-local-resources-probe.md` Phase 3.
- **NIC error rates.**  `ethtool -S` counters are reported as absolute
  since-boot values, not rates.  A nonzero `rx_missed_errors` means
  loss happened *at some point*, not necessarily recently.  Per-counter
  delta math is a follow-up.
- **Per-USB-device error attribution.**  `dmesg` lines don't reliably
  carry `vendor:product` info, so the USB error tally is host-wide.
  RX888 firmware control-endpoint counters would fix this; deferred.
- ~~**radiod-internal drops.**~~  **Now covered** (2026-08-18) as
  `radiod.gap_rate_per_channel_hour`, threshold `radiod_gap_rate_max`.
  The earlier note that these "come from the radiod adapter's
  `inventory --json`" was wrong in an important way: **that path cannot
  see them.**  radiod emits a block of *zeros* when it drops a filter
  output block, and the recorder faithfully writes those zeros, so
  `samples_written` and `completeness_pct` both still report 100% while
  data is genuinely missing.  `gap_count` in the raw_buffer sidecars is
  the only honest field.  Measured on AC0G-B4: 3.53 gaps/channel-hour
  with radiod pinned to the boot CPU, 0.68 once moved off it, 0.00 with
  L3 CAT reserving 13 of 16 ways.  Note each gap costs up to +/-25.6 s
  of GRAPE spectrogram validity, so the *count* matters far more than
  the duration -- roughly a 1000x amplification.
- **RTP sequence gaps at consumers.**  Live in the consumer projects
  (hf-timestd, ka9q-web) and surface via the contract adapter.

## Garbled input blocks

radiod can lose data before any packet exists.  When its FFT falls more than a few
blocks behind, the SDR's new samples overwrite input the FFT has not read.  Every
channel then gets a wrong block at full strength.  FILTER_DROPS and the packet
counters all stay at 0.

`smd status` reports this under "radiod input", from two lines radiod writes to its
log: `FFT LATE` for each episode and `FFT margin` once a minute.  A radiod without
that counter (ka9q/ka9q-radio#326) writes neither, and status says it cannot tell.

The sample-integrity monitor records the same lines each minute, in
`/var/lib/sigmond/integrity/<day>.jsonl` (`fft_garbled_blocks`, `fft_worst_lag`).  The
board's hourly integrity block then reads `garbled 0 blk`, or turns INVALID with the
count.  `garbled ? blk` means this radiod has no counter: nothing was measured.

The usual cause is not a busy radiod core but memory traffic from the decoders on
the other cores.  On AI6VN-1 (Ryzen 5 5560U, 2026-12-16) radiod garbled 79 blocks in
16 minutes with the decoders free to use up to 13 GB/s, and none in 93 minutes with
them held to 8 GB/s.

On a Proxmox station with an AMD CPU, CPU tuning sets that limit
(`scripts/proxmox/host-apply.sh`): the measured value from
`lib/sigmond/cpu_profiles.py`, else 2 GB/s per decoder core, 8 at least.  To see it, on
the host:

    cat /sys/fs/resctrl/decoders/schemata      # MB:0=64 is 8 GB/s; 2048 is no limit

No `decoders` directory means no limit is set.  Do not restart
`sigmond-host-resctrl.service` on a running station to set one: that steps the
decoder VM's clock by about 2 s.

On a bare-metal station `smd apply` and `smd admin diag cpu-affinity --apply` do the
same, and `smd-cpu-partition.service` does it again at every boot:

- 62 % of the L3 cache is reserved for radiod's cores, where the CPU can divide it;
- the other cores' memory traffic is capped, on AMD CPUs that can;
- AMD cores stay out of deep sleep, and KSM is off;
- 64 huge pages are set aside for radiod's input ring.

Under `[cpu_affinity]` in `/etc/sigmond/topology.toml`, `decoder_mem_gbps` and
`radiod_l3_fraction` set other numbers (`"none"` turns that part off), and
`partition = false` turns all of it off.

Intel desktop CPUs and Raspberry Pis have neither limit.  There, run fewer decoders or
lower the SDR's sample rate.

## Suspect-to-counter quick reference

You suspect…                       | Look at…
------------------------------------|----------
Receiver socket buffer overflow     | `udp.rcvbuf_errors_rate`
Socket buffer too small             | `udp.rcvbuf_errors_rate` AND `net.core.rmem_max`
NIC ring saturation                 | `nics.<iface>.rx_missed_errors`, `rx_no_buffer_count`
Wrong NIC counter? Check link speed | `nics.<iface>.multicast` should be increasing
Softirq starving DSP thread         | `cpu_per_core[i].soft` for the NIC's IRQ core
DSP thread itself overloaded        | `cpu_per_core[i].usr` for radiod's pinned cores
USB controller stalling             | `usb.urb_errors`, `usb.overruns`, `usb.resets`
IRQ landing on wrong core           | `irqs.<handler>.observed_cores` vs `expected_cores`
Switch port congestion              | (Phase 3 — not yet implemented)
IGMP querier flapping               | (Phase 3 — not yet implemented)

## Per-machine loss accounting

The sections above chase one fault by hand.  This section describes the check
that runs on every machine, every minute, and answers four questions: did the
machine lose anything, at which stage, why, and has someone written it down?

The rule behind it: sigmond sets no level of loss below which it takes no
action.  Any counter that moves makes an event.  A "not counted" stage never
passes as zero.

### Roles and stages

`sigmond-integrity` reads what runs on the machine and gives it a role.

| Role | How sigmond decides | Stages it accounts |
|---|---|---|
| receiver | a radiod is configured | USB, FFT, sending |
| client | a client unit runs (recorder, decoder, sounder) | wire, receive queue, client gaps |
| both | both of the above | all six |
| none | neither | none; the machine writes a row that says so |

What each stage counts:

| Stage | Counter | Unit |
|---|---|---|
| USB | radiod's failed, short and zero-filled transfers; STEPPED shortfalls | samples |
| FFT | garbled blocks from FFT LATE | blocks |
| sending | `Udp SndbufErrors` | packets |
| wire | `Ip ReasmFails`, `ReasmTimeout`; `Udp InErrors`; NIC receive drops | packets |
| receive queue | each socket's drop count in `/proc/net/udp`, summed per client by the socket's owner | packets |
| client gaps | the client's own count of lost RTP packets and zero-filled samples | packets, samples |

### Causes

When an event happens, the sampler checks the same minute's evidence against
a short list of rules.  An event lists every cause whose evidence moved,
strongest first.  When no rule fits, the cause reads `unknown`, and that
stays visible.

| Cause | Evidence in the same minute |
|---|---|
| `compaction` | `compact_stall` or `pgscan_direct` rose, and THP does not read `never` |
| `cpu_at_cap` | a client CPU ran above 90 % busy, or PSI cpu avg10 passed 20 %, with the clock at its cap (a guest that cannot see the clock needs busy or PSI alone) |
| `fragmentation` | `ReasmFails` or `ReasmTimeout` rose |
| `sender_buffer` | `SndbufErrors` rose on this machine; the fleetboard also adds it from the sending station (below) |
| `fft_late` | radiod logged garbled FFT blocks |
| `minute_burst` | FFT LATE fell in the first seconds of the minute |
| `usb` | failed or short USB transfers |
| `restart` | radiod or a client restarted |

A cause names the likely mechanism.  It fixes nothing.

### Read `smd doctor loss`

```
smd doctor loss [--hours N] [--since 2026-12-19T21:30Z]
```

The default window runs 24 hours.  `--since` takes UTC and replaces `--hours`.
Here a client machine reads its own day:

```
Loss, AC0G-B2 (client; radiod on AC0G-B1, Firebat), last 24 h

Demand   18 streams in, 7.4 MB/s; 9 client instances, 3.1 cores (2 unmeasured)
Supply   16 CPUs, cap 3200 MHz; 12.0 GB, 5.1 free; eth0 1 Gb/s, MTU 1500; THP madvise
Reserve  clients 38 % avg (limit 60) · memory 42 % free (limit 33) · link 6 % (limit 50)

Stage            events  amount         cause                      noted
USB              -       (no radiod here)
FFT              -       (no radiod here)
wire             0       0 packets
receive queue    3       1,204 packets  cpu_at_cap (3)             1 of 3
  hf-timestd     2       1,190          cpu_at_cap
  hfdl           1       14             cpu_at_cap
client gaps      2       1,190 packets  (same as above)            2 of 2
  psk, wspr      not counted (no stream-quality snapshot yet)

5 events, 2 without a note.  Not counted: client gaps for psk, wspr.
```

The top three lines compare what sigmond asked of the machine (demand) with
what the machine can do (supply), against the reserve limits in
`HOST-CAPACITY-PLANNING.md`.  Those limits remain proposals.  A machine
inside every limit that still loses data shows a limit set wrong.

Each stage row counts events, sums the amount, lists the causes, and shows
how many events carry a note.  Under receive queue and client gaps, one line
per client follows.

The command exits 1 when any event lacks a note, or when a stage the machine
plays reads "not counted".  It exits 0 otherwise.  It never folds an event
into a summary.  `smd doctor` without an argument runs the deploy report and
then this section.  It exits 1 on un-noted events and prints a `loss:` line,
which `smd fleet doctor` shows for each station.

### Write a note

Every event has an id such as `AC0G-B2-20261219T213412Z-queue-1`.  Attach what
you learned:

```
smd doctor loss --note AC0G-B2-20261219T213412Z-queue-1 "cron job ate the CPUs; moved to 03:00"
```

`--note` needs root.  `smd` elevates itself, then writes `events-notes.jsonl`
as the owner of the integrity directory, `/var/lib/sigmond/integrity`.  The
note records your name.  The sampler never rewrites an event; the note sits
beside it.

A note documents loss.  It never excuses it.  A noted event still counts in
the doctor tally, in the heartbeat verdict and in `smd align --verify`.  The
note only removes the "no note" complaint.

### Not counted

A stage reads "not counted" when sigmond cannot measure it.  Three cases
occur.

- The first minute after a reboot, or after the sampler stood silent for more
  than 10 minutes, has no earlier reading to subtract from.  That minute's
  counters read "not counted".  The heartbeat's integrity block then reads
  INDETERMINATE for one minute.  Events in the same hour still make it
  INVALID.
- A client has not yet written its own stream-quality snapshot.
- The machine hides a counter, as some guests hide the CPU clock.

Not counted never reads as zero.  A stage nobody counted cannot pass.

The client gaps stage waits for v3.101.  Each client that uses ka9q-python
must write a snapshot of its own lost-packet counts, and those changes ride
that release.  Until then doctor shows the stage as "not counted", yet the
exit code and the heartbeat verdict ignore it.  Emptying
`DEFERRED_STAGES` in `integrity_events.py` at v3.101 makes the stage count
in full.

### The heartbeat verdict

Each hour the heartbeat folds the events into the `integrity` block.

- INVALID: the hour holds any event.  The reason names stages and causes.
- INDETERMINATE: the newest sampler row lies more than three minutes back, or
  a stage the machine plays reads "not counted" (client gaps excepted until
  v3.101).
- VALID: no events, and every stage counted.

The block joins the fleetboard's headline rollup.  A machine that writes a
machine row with role `none`, or a station with no machine row and no radiod,
reads n/a and stays out of the verdict.

The fleetboard joins the two ends of a stream.  A sender that fails a packet
and a receiver that loses it can describe the same packet, yet each machine
sees only its half.  When a receiver's wire or receive-queue event shares a
status address and an overlapping time window with a `sending` event on any
station, the board adds `sender_buffer (joined)` to the receiver's causes.
The station itself never reports this cause.

### Check a release with `smd align --verify`

`smd align --verify` reads the loss events since the alignment.  Under the
default `--loss fail` it exits 1 when:

- an event since the alignment has no note;
- any event remains open;
- the newest sampler row lies older than the heartbeat's three-minute limit
  (180 s), or no row exists, or the integrity directory does not exist.

`--loss report` prints the `loss:` line and does not fail on it.  Gaps and
uploads still decide the exit.

## Related

- `docs/PRODUCER-THREAT-MODEL.md` — the complement to this document: what
  threatens radiod's data production and what defends it. This file tells
  you where to look after loss; that one tells you what to protect so it
  does not happen.
- `tasks/plan-local-resources-probe.md` — full design and remaining
  phases
- `etc/environment.example.toml` — operator-facing config template
- `lib/sigmond/discovery/local_resources.py` — probe implementation
