# Per-machine integrity check: design

2026-12-20.  Approved by Michael 2026-12-21, for v3.100.  Ledger: `loss-accounting-per-stage`.  Builds on
`2026-12-12-sample-integrity-design.md` (the sampler) and `docs/HOST-CAPACITY-PLANNING.md`
(branch `capacity-demand-supply-reserve`, sections 1.1, 2, 5 and 9).

## Why

Michael, 2026-12-20: "We want no data loss but know that some has and will occur.  If it occurs we
want to know that it did, where it did, why (so we can fix it), and document it. ... We will not set
a level of loss below which we will take no action."

And: "We have a variety of hardware configurations so will need a per-machine integrity check that
matches what we ask it to do with its capacity to do it."

So the check answers four questions for each machine, every hour:

1. What did we ask this machine to do?  (Its demand.)
2. What can it do?  (Its supply, measured where it stands.)
3. Did it lose anything, and at which stage?  (Events, never a rate under a threshold.)
4. Why, and has someone written it down?  (A cause, or "cause unknown"; a note.)

`sigmond-integrity` collects.  `smd doctor` reads and explains.  The heartbeat carries the summary to
the fleetboard.

## What exists today, and where it falls short

The sampler from 12-12 runs on every station once a minute.  It writes
`/var/lib/sigmond/integrity/YYYYMMDD.jsonl` and keeps 30 days.  It reads radiod's USB and rate lines,
FFT LATE, host UDP counters, NIC drops, PSI, client restarts and hf-timestd's zero-fill.  The heartbeat
sums an hour of rows into the `integrity` block.  The board shows that block but keeps it out of the
headline.

Four gaps, each seen this month:

| Gap | Seen where | Effect |
|---|---|---|
| The sampler writes a row only for a radiod on the same host | B2 runs no radiod.  Its timer fires every minute; `/var/lib/sigmond/integrity/` holds nothing (checked 2026-12-20 14:47Z) | A client machine has no record at all, though B2 dropped UDP for lack of CPU on 12-19 |
| Host-wide counters only, never per client | B2 12-19: RcvbufErrors rose, but no row said which client lost what | We cannot say *where* |
| Three stages unread: IP reassembly, memory compaction, each client's own gap count | KFS: ReasmFails on MAIN tracked OMNI's send failures.  W2NAF: compaction stalls under THP `always` caused the gaps | We cannot say *why* without a hand-run investigation |
| The verdict compares a sum with a threshold "until Michael sets the tolerable level" | Michael set no level, on purpose | The verdict has nothing to stand on |

Nothing on the machine states its demand.  Admission (`capacity.py`, `INSTANCE_COST_CORES`) checks CPU
once, at bring-up, against cost estimates.  No one compares demand with supply while the station runs.

## Approaches considered

- **A. Extend `sigmond-integrity` and add a doctor section.**  One sampler, one row format, one
  heartbeat block.  The sampler learns the machine's role and its demand; doctor reads the rows.
  Chosen: Michael asked for both pieces, and the sampler already reads most counters.
- **B. A separate loss daemon per machine.**  Cleaner separation, but a second sampler, a second
  file format and a second heartbeat block.  It would duplicate the minute loop and the load line.
- **C. Judge on the server only.**  wd30 holds every station's heartbeat and could join streams across
  machines.  But an operator at a station without the board learns nothing, and the heartbeat sends
  hourly sums, too coarse to name a cause.  Kept for one job only: joining a stream's two ends (below).

## Design

### 1. The machine's role

Each machine plays one or both parts.  The sampler reads them from what runs and what is configured:

| Role | How the sampler knows | Stages it accounts |
|---|---|---|
| Receiver | a `radiod@<id>` unit enabled or running | USB, FFT, sending |
| Client | client units running (`*-recorder@*`, `timestd-core-recorder`, `codar-sounder@*`, ...) | wire arrival, receive queue, the client's own gaps |
| Both | both of the above | all |

Every machine writes a row each minute, whatever its role.  A machine with neither part writes a row
that says so.  Today's per-radiod rows stay as they are; a new per-machine row joins them (`kind:
"machine"`).

### 2. Demand: what we ask the machine to do

The sampler computes demand once an hour, and whenever a config file it read changes.  It writes a
`demand` row.  Everything comes from files already on the machine:

- **Streams out** (receiver): each radiod channel from `/etc/radio/radiod@<id>.conf` and its
  `.conf.d`, plus channels clients create at run time, read from radiod status.  Per stream: sample
  rate, encoding, bytes per second and packets per second (HOST-CAPACITY-PLANNING 2.3).
- **Streams in** (client): each client config's status address and channel list (wspr, psk, hfdl,
  chirp, codar, hf-timestd, meteor).  Per stream: the same numbers, and the radiod (status address)
  that sends it.
- **Client work**: each running instance and its measured cost, from `capacity.py` and each client's
  own `data/costs.toml` where it ships one (chirp-recorder does).  An unmeasured client reads
  "cost unmeasured", never a guess dressed as a number.
- **radiod's FFT**: the input rate and FFT size, so the FFT's expected busy share follows from the
  machine card (HOST-CAPACITY-PLANNING 4).

### 3. Supply: what the machine can do

Read once an hour, beside demand, from the machine itself:

- logical CPUs, the clock cap sigmond set (`cpu_freq`), the CPUs fenced for radiod;
- memory total and available; THP mode; swap;
- each interface: link speed, MTU, socket buffer limits (`rmem_max`, `wmem_max`);
- the measured headroom over the hour: client CPU average and p95, FFT busy p95, PSI, memory
  available low-water mark (all from the load lines the sampler already writes).

The `demand` row and the `supply` row together give doctor its first table: what we asked, what the
machine has, and where the reserve (HOST-CAPACITY-PLANNING 5) stands.  The reserve limits stay
proposals.  A machine inside every limit that still loses data proves a limit wrong, and the check
says so.

### 4. Counters, stage by stage

Each row carries, per stage, the counter's change over the minute.  New reads marked **new**.

| Stage | Machine | Counter | Unit |
|---|---|---|---|
| USB | receiver | radiod rate line: failed, short, zero-filled; STEPPED | samples |
| FFT | receiver | FFT LATE: garbled blocks, worst lag | blocks |
| Sending | receiver | `/proc/net/snmp` Udp SndbufErrors | packets |
| Wire | client | **new** Ip ReasmFails, ReasmTimeout; Udp InErrors less RcvbufErrors (Linux raises InErrors with every RcvbufErrors, which the receive queue counts), never below zero; NIC rx_missed, rx_dropped | packets |
| Receive queue | client | **new** per-socket drops from `/proc/net/udp` (last field), mapped to the owning unit | packets, per client |
| Client | client | **new** each client's own count of RTP sequence gaps and zero-filled samples, per stream | packets and samples, per client and stream |
| Cause evidence | any | **new** `/proc/vmstat` compact_stall, pgscan_direct, thp_fault_fallback; PSI; CPU at cap | counts |

Two reads need a word:

- **Per-socket drops.**  `/proc/net/udp` gives each socket's inode and drop count.  The sampler maps
  inodes to processes only for PIDs in client units' cgroups (`cgroup.procs`), not by scanning all of
  `/proc`.  A drop count that falls means the socket closed; the sampler counts from zero again, as it
  does for FILTER_DROPS.
- **Each client's own gaps.**  ka9q-python's `StreamQuality` already counts lost packets per stream.
  Each client writes a small snapshot, `/run/<client>/<instance>/stream-quality.json`, once a minute;
  the sampler reads it.  hf-timestd's sidecars stay as they are.  Until a client writes its snapshot,
  its row reads "not counted" for that stage.  This follows the plan in
  `tasks/plan-stream-quality-surface.md` (04-29), which the 12-12 design deferred as Approach B.

"Not counted" never reads as zero.  Rob's rule: no counter, no pass.

### 5. Events

Any counter that moves in a minute makes an event.  There is no floor below which loss goes
unrecorded.  (The input ruler keeps its 5 ms floor from 12-12: below that the status ruler reads its
own noise, not loss.  The fork's rate line, where present, counts single transfers.)

The sampler writes events to `/var/lib/sigmond/integrity/events-YYYYMMDD.jsonl`, one line each:

```
{"id": "B2-20261219T213412Z-queue-1", "t": "2026-12-19T21:34:12Z", "machine": "AC0G-B2",
 "stage": "receive_queue", "counter": "socket_drops", "amount": 412, "unit": "packets",
 "client": "hf-timestd", "stream": {"status": "ac0g-b1a-status.local", "ssrc": 10000000},
 "cause": "cpu_at_cap", "evidence": {"cpu_busy_pct": 97, "freq_cap_mhz": 1400, "psi_cpu_avg10": 31},
 "note": null}
```

Events in consecutive minutes with the same stage, client and cause merge into one event with a
start, an end and a total.

### 6. Causes

The sampler names a cause only from evidence in the same minute, by a short list of rules.  Each rule
names its evidence.  When no rule fits, the event reads `cause: "unknown"`, and that stays visible.

| Cause | Evidence in the same minute | Example |
|---|---|---|
| `compaction` | compact_stall or pgscan_direct rose; THP not `never` | W2NAF, 12-20 |
| `cpu_at_cap` | the client CPUs ran above 90 % busy, or PSI cpu avg10 above 20 %, with the clock at sigmond's cap | B2, 12-19 |
| `fragmentation` | ReasmFails or ReasmTimeout rose on this machine | KFS-MAIN |
| `sender_buffer` | the sending radiod's machine logged SndbufErrors (known only on the server; see 8) | KFS-OMNI |
| `fft_late` | radiod logged FFT LATE in the minute | W2NAF, N0AX-S |
| `minute_burst` | the loss fell in seconds 0-10 of the minute, with no other cause | proposal; W2NAF's FFT |
| `usb` | radiod's rate line showed failed or short transfers | ND, 09-09 |
| `restart` | the radiod or the client restarted in the minute | any |

A rule names the likely cause; it never corrects anything.  Several rules may fit one event; the
event lists them all, strongest first (the order of the table).  A rule applies only to the stages its
evidence can explain (`STAGE_CAUSES` in `lib/sigmond/integrity_events.py`, derived from this
table); a stage no rule fits reads `unknown`.

### 7. Documentation

Every event can carry a note: `smd doctor loss --note <event-id> "<text>"`, or a ledger item id.
The note goes into a side file (`events-notes.jsonl`), so the sampler never rewrites an event.  A note
records what someone learned; it never removes the event from the count.  Doctor and the heartbeat
report "events this hour" and "events with no note" apart.

### 8. Joining a stream's two ends

A packet the sender failed to send and a packet the receiver failed to reassemble can be the same
packet.  Each machine sees only its half.  The heartbeat carries each hour's events with their stream
(status address and SSRC).  wd30 joins them by stream: a receive-side loss on KFS-MAIN that coincides
with SndbufErrors on KFS-OMNI gains `sender_buffer`.  The joined cause appears on the board, and the
next doctor run on the station fetches it, when the station can reach wd30.

### 9. `smd doctor`: reading the rows

A new section, also callable alone as `smd doctor loss [--hours N] [--since T]` (default 24 h):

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

Doctor exits non-zero when the window holds an event with no note, or a stage the machine plays that
nothing counts.  It never hides an event behind a summary.

### 10. Verdicts

- **Heartbeat `integrity` block, per hour:** INVALID when the hour held any event; the reason names
  the stages and causes.  INDETERMINATE when the sampler wrote no fresh row, or a stage the machine
  plays reads "not counted".  VALID otherwise.  This replaces the threshold.
- **The headline:** the block joins the rollup now.  Michael set no tolerable loss level (12-19)
  and, on 12-21, put the integrity block in the rollup for v3.100 without waiting for a week of
  events (`ROLLUP_EXCLUDED` emptied).  This design's events give that INVALID its reason.
  A client-only machine gets the full block, judged on its own stages; the client-gaps stage
  waits for v3.101 and does not hold the verdict meanwhile.  The block reads n/a
  (`not_applicable`) only when the newest machine row says role "none" and the hour holds no
  event, or when the machine has no machine row yet and no radiod conf (an older sampler;
  Ruling 10).
- **Roll verify and the seven-day pass** (HOST-CAPACITY-PLANNING 5) read the event files: a station
  passes when seven days hold no events and every stage it plays was counted for all seven.

## Rollout

1. B2 and Firebat first: the client-only and receiver-only cases, and no other station depends on
   them.  (Firebat needs a `fleet.toml` entry; today `fleet-ssh` does not know it.)
2. B4 and SIGMA: the canary rule; a bus post before B4.
3. W2NAF and KFS-MAIN: the two known faults, to check that the rules name `compaction` and
   `fragmentation` on their own.
4. The fleet, through the usual release.

The stream-quality snapshot needs a change in each client that uses ka9q-python.  Those changes ride
the same release; a client without one shows "not counted" until it ships.

## Not in this piece

- Changing any limit in HOST-CAPACITY-PLANNING 5.  The check reports against them; the data will tell
  us which to move.
- Push notifications.  The board shows events within 5 minutes, as it does now.
- The T6 one-transfer input floor (12-12 design, still waiting on a pulse-offset publisher).
- Any automatic fix.  The check names; people fix.

## Open questions for Michael

1. Should doctor's non-zero exit on an un-noted event apply in roll verify too, so a release cannot
   roll past an unexplained loss?  (My call in this draft: yes for the canaries, report-only for the
   fleet.)
2. `minute_burst` names a pattern, not a mechanism.  Keep it as a cause, or report it as `unknown`
   with a timing tag until we know the mechanism?
3. Who writes notes for stations we do not run (Phil's, Rob's)?  The draft lets anyone with shell
   on the station write one; wd30 could take notes too.

## Left to the builder

Exact field names; the merge window for consecutive events; how doctor fetches joined causes from
wd30; the stream-quality snapshot format (keep it close to `StreamQuality`'s own fields).
