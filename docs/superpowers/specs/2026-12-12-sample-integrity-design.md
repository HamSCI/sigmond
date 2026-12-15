# Sample-integrity monitor: design

2026-12-12.  Ledger: fleet-sample-integrity-assessment.  Approach A of
tasks/integrity-monitor/2026-12-12-approaches.md (on the devbox), chosen by Michael 12-12.

## Why

Michael wants a strict accounting of every sample each RX888 takes: how many reach the clients as real
data, how many as zeros and where those zeros came from, how many never existed because something
was down, and an honest bound on how many vanished silently.  Each station reports this continuously.
The fleetboard shows it, with the station's timing level, and flags a station whose loss passes a
tolerable level (the level comes later, from the data).

## What already exists

- The station heartbeat (`lib/sigmond/heartbeat.py`, `sigmond-heartbeat.timer`) sends one envelope
  every 5 minutes.  Each envelope holds a fixed set of blocks, each with a verdict (VALID, INVALID,
  INCONCLUSIVE, INDETERMINATE), a reason and data.  The fleetboard draws one column per block.
- The `timing` block already carries the station's active T-level (`tier`, from hf-timestd's
  authority snapshot).  The board shows it only inside the reason text.
- The `gaps` block counts radiod block drops from hf-timestd's sidecars, hourly
  (`lib/sigmond/gap_hourly.py`).  Stations without hf-timestd report nothing.

## Design

### 1. A per-minute sampler: `sigmond-integrity`

A oneshot service on a one-minute timer (`Persistent=false`, like the heartbeat).  It runs as root,
read-only, so it can read radiod's journal.  For each running `radiod@<id>` on the host it gathers:

| Stage | Source | What it yields |
|---|---|---|
| Input, fork build | journal: `USB xfers ok/failed/short (missing N)`, `FX3 PIB errors`, `STEPPED` | samples zero-filled for failed or short transfers; FX3 overflow events; step sizes |
| Input, Rob's patch | journal: `RX888 loss accounting ... cumulative offset` | running total of lost samples |
| Input, any build | radiod status: INPUT_SAMPLES against GPS_TIME | shortfall over the minute (the fallback ruler; the method of today's polls) |
| radiod output | radiod status: FILTER_DROPS per channel | zero blocks, as a delta (a decrease means the channel was recreated; count from zero) |
| Network and client | hf-timestd sidecars closed in the minute (where hf-timestd runs) | client zero-fill samples and runs |
| Downtime | systemd (`ActiveEnterTimestamp`, `NRestarts`) for radiod and clients; sdr-events.jsonl | seconds down, restart causes |

It appends one JSON line per radiod per minute to `/var/lib/sigmond/integrity/YYYYMMDD.jsonl` and
keeps 30 days.  Each row holds the counts per stage in samples, the cause of each loss it can
name, and the input floor (below).  Every field can say "not measured"; nothing unmeasured reads as 0.

### 2. The input floor

Each row states the smallest input loss the station could have seen, from two facts:

- The T-level, read from the same authority snapshot the `timing` block uses.
- The A-level: whether a GPSDO governs the RX888's sample clock (A1) or the RX888 runs on its own
  crystal (A0).  The sampler learns it two ways and reports both (Michael, 12-12):
  - Declared: gpsdo-monitor publishes `/run/gpsdo/<serial>.json` (schema v1), whose `governs` list
    names the radiods a GPSDO drives and whose `a_level_hint` reads A1 or A0.  The sampler takes a
    fresh file that governs this radiod.  No fresh file means "not declared", never A0 or A1.
    (hf-timestd's authority snapshot also carries an `a_level`, but where gpsdo-monitor is absent it
    falls back to a config default of A1, so the sampler records it only for comparison.)
  - Measured: the RX888's sample rate against the host clock, from the fork's per-minute rate line
    or from radiod status.  A governed RX888 against a disciplined host holds within a small fraction
    of a ppm; a crystal runs off by ppm and wanders.
  When the two disagree the row says so; the sampler resolves nothing silently.

| Station | Steps seen down to | Running total |
|---|---|---|
| any | about one USB transfer (2 ms at 129.6 Msps, 4 ms at 64.8 Msps) | — |
| A1 and T4 or better | one transfer | yes |
| A0, or T3 and below | one transfer | no: steps only |

T6 stations will later report a floor of tens of samples, from the TS-1 pulse.  That needs the pulse's
per-second offset published by hf-timestd or radiod's pilot detector, which neither does yet.  Until
then T6 stations report the host-side floor.

### 3. A new heartbeat block: `integrity`

A schema change on both sides (`BLOCK_NAMES` gains `integrity`).  It summarizes the last hour of
sampler rows:

- data: per radiod and stage, samples lost, samples zero-filled, zero blocks, downtime, causes,
  the floor, and whether the total is a running total or steps only.
- verdict: INDETERMINATE when the sampler has no fresh row; INVALID when any loss or fill above the
  floor appears in the hour (the threshold starts at zero until Michael sets the tolerable level);
  VALID otherwise.
- reason: one line, e.g. `B4: input 0 (floor 4 ms, total) · zeros 3 blk · down 0 s`.

Because the heartbeat goes out every 5 minutes, a station losing data shows on the board within 5
minutes.  That gives the "urgent" cadence without a separate alert path.

### 4. The fleetboard

- An `integrity` column, drawn like the others.
- A timing column that leads with the two levels: `T6 · A1`, `T2 · A0`.  The timing block's reason
  gains the A-level (declared and measured) so the board needs only the reason text.

### 5. Rollout

B4 and SIGMA first (canary rule; bus post before B4), then the fleet through the usual sigmond
update.  The server side (schema, board) deploys with the station side, since an unknown block would
otherwise read as a schema error.

## Not in this piece

- Client counters in ka9q-python for clients other than hf-timestd (Approach B).  Next.  It should
  build on `tasks/plan-stream-quality-surface.md` (draft, 04-29): ka9q-python's `StreamQuality`
  already counts each client's losses, and that plan has each daemon write a snapshot file that
  this sampler could then read.
- The FX3-counter test on B4 and the carrier-phase detector on B1-B: separate experiments.
- Push notifications.  The board shows the state; alerts come once we know the rates.
- Setting the tolerable level.

## Settled after the review (12-12)

The reviewer's questions, and how each was settled.  "My call" marks a builder's decision Michael can
overturn.

1. Rollup: decided by Michael (see the end of this section).
2. Rob's line.  His patch lives outside our repos, on Phil's aa52698c, and runs on AI6VN-1, KFS-OMNI,
   KFS-SE, KFS-SW, KFS-NW, KPH1 and KPH2.  Its line, from his 12-12 email:
   `RX888 loss accounting: USB xfers ok +29669 fail +0 (total 0) short +0; host discarded 0 samples
   total; cumulative offset -0.000269 s = -34889 samples = -0.1 xfers since 1139 s ago`.
   The sampler parses it where present.  Elsewhere the sampler keeps its own running total (my call):
   the sum of each minute's shortfall from the status ruler, valid only where the floor table says
   a total means anything.
3. The floor.  The fork's `STEPPED` line fires only above `clock-step-threshold` (default 0.05 s,
   about 25 transfers at 129.6 Msps), so it can't give the one-transfer floor.  The floor comes from
   the per-minute shortfall instead: radiod status (INPUT_SAMPLES against GPS_TIME) each minute, or
   the fork's per-minute rate line.  A one-transfer loss in a minute reads as 33 ppm at 129.6 Msps,
   far above a disciplined host's wander.  STEPPED lines stay as causes, not as the ruler.  No radiod
   config changes in this piece (my call).
4. Stations without the rate line (stock builds, older configs, other front ends) use the status
   ruler and say so in each row (`ruler: status`).  No fleet-wide flag change, no radiod restart
   (my call).
5. The measured A-level reads "not measured" below T4: an NTP-disciplined host wanders as much as a
   crystal would (my call).
6. Client downtime goes in a per-client line, not in the RX888's account: the samples existed; that
   client missed them.  The RX888 account counts radiod and RX888 downtime only.  Clients:
   every enabled component unit that reads radiod streams (my call).
7. Polling cost.  Each minute the sampler reads one channel's status per radiod (enough for the input
   ruler); every 5 minutes it reads every channel's FILTER_DROPS.  The counter accumulates, so the
   5-minute read loses no drops (my call).  The sampler logs its own CPU time per run, so the cost
   shows.
8. Sidecars cover a 10-minute chunk (gap_hourly.py's 300 s note is stale).  The sampler attributes a
   sidecar to the minute it closes and carries the chunk's span in the row.

### Decided (Michael, 12-12): `integrity` stays out of the station's rollup

`heartbeat.rollup()` takes the worst block.  With a zero threshold, one zero block would turn a
station's headline INVALID for an hour, on most stations.  So the board shows the `integrity` column
from day one, but `rollup()` skips it until Michael sets the tolerable level.

## Left to the builder

File layout inside sigmond, the journal cursor mechanics, how the sampler finds each radiod's status
address (today's poll read it from `/etc/radio/radiod@<id>.conf`), and the exact JSON field names.

## Changed after the B4 trial and Rob's 12-12 report

- The status ruler's floor is 5 ms, not one transfer.  radiod stamps GPS_TIME when its status thread
  answers, so each one-minute read lands up to a few ms late; an hour on B4 wandered ±3.5 ms with no
  loss.  A 3-minute envelope with a 5 ms floor gave no false step there and caught injected 5 and
  10 ms steps.  The one-transfer floor belongs to a check inside radiod (Rob's line, the fork's).
- The measured A-level is deferred: the status ruler cannot resolve 0.1 ppm in an hour.  It returns
  with a multi-hour method, calibrated on B4.
- A radiod's reference can be declared in sigmond's own config, for a GPSDO this host's gpsdo-monitor
  cannot see (KFS-MAIN's Mini drives four radiods on other hosts; B1's radios sit on a splitter):
  `[radiod.<id>] reference = "gpsdo:<serial>"` or `"crystal"` in coordination.toml.  A local
  gpsdo-monitor file still wins, because it sees the device's health; a disagreement is reported.
- Rob's running total joins the hourly verdict (positive = samples lost, Rob 12-12), at a floor of one
  transfer; on a steps-only station the hour's typical minute change is removed first.
- The ruler inside radiod outranks the status ruler (12-14).  On B4 and SIGMA the fork's rate and
  STEPPED lines showed no loss for 11 hours, while the status ruler read 5-12 ms of noise each hour
  and turned 9 of 10 hours INVALID.  The sampler had parsed the fork's lines all along, but every
  row named `ruler: status` and only the status shortfall judged the hour.  Now a row names the
  ruler it heard (`fork`, `rob` or `status`).  When the fork's lines cover at least 75 % of the
  minutes radiod ran, the hour's input loss comes from them: STEPPED samples missing, failed and
  short transfers, zero-filled samples and FX3 PIB errors.  Rob's line plays the same part where
  it runs and the fork's does not.  The status ruler's reading stays in the block
  (`status_lost_samples`) for information only.  A stock radiod keeps the status ruler.
- A STEPPED line within 2 s of radiod stopping (systemd's "Stopping radiod@…" or rx888.c's
  "rx888 stopped") marks the sample count halting while the clock runs on.  The sampler counts it
  in `shutdown_steps`, never as loss; the stop itself shows as downtime.
- Each minute the sampler also writes a `load` line (12-14), so a loss can be tied to what the box
  was doing: per-core busy % from `/proc/stat` (steal apart), MemAvailable, PSI for cpu, memory
  and io (avg60 and stall time), UDP InErrors and RcvbufErrors from `/proc/net/snmp` (the host's
  own packet-drop count), rx bytes/s and drops on radiod's `iface` (else all interfaces but `lo`),
  and the client units running.  Each radiod row carries radiod's CPU (% of one core, from its
  cgroup's `cpu.stat`, else its PID) and its channel count.  The heartbeat sums the hour into
  `data.load` and per-radiod `radiod_cpu_pct_mean/max` and `channels`.  Load never moves the
  verdict.  A missing file reads null.  The reads cost under 1 ms of CPU per run.
