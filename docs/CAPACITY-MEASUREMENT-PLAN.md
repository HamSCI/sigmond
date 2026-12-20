# The machine test: which parts of a computer let radiod keep up

> **Audience:** contributor, operator
> **Status:** plan; step 0 (B4 against W2NAF, read only) started 2026-12-20.  For Rob and Michael to review.
> **Verified against:** sigmond 80bdfb4 on 2026-12-18 — a day of read-only readings on ten machines, and the Firebat's own
> tests; revised 2026-12-20 against the planner (`docs/capacity/planner.py`, HOST-CAPACITY-PLANNING section 6)
> **Canonical for:** how we measure what a machine supplies to radiod and its clients

[HOST-CAPACITY-PLANNING.md](HOST-CAPACITY-PLANNING.md) starts from the job and asks which machine can do it.  This page
says how to find out.  It does not grade machines.  It asks which parts of a machine decide whether radiod keeps up:
AVX-512, the type and speed of memory, the size and layout of the L3 cache, the number of cores, and the clock.  Once
we know which parts matter, we can name a machine for a job before we buy it.

Each step fills a named field on a machine card in `docs/capacity/cards.toml`.  The planner
(`docs/capacity/planner.py`) reads those cards to answer the planning page's six questions.  A card field with no
reading makes the planner answer "not measured" and name the field.  So the planner's list of missing readings
(planning page, section 6.5) sets this plan's order:

| Step | Reading | Card field it fills | Questions it settles |
|---|---|---|---|
| 0 | B4 against W2NAF at the top of the minute, read only | explains `burst_factor` on the 5825U | why two like machines differ |
| 3 | bursts on the clients' schedule, aligned and staggered | `burst_factor` | every one-machine question with a decoder, and the DASI2 kit (section 6.7) |
| 2 | memory traffic in steps | `contention_per_gbps`, and a level where blocks garble | any client beside radiod on the N100, the 5700U, the 7735 and 8745 classes |
| 6 | packets a second, sent and received | a packet limit for send and receive | every split arrangement |
| 7 | client-only machines | `client_clock_ghz`, and each client's cost on them | every add-on (section 6.7) |
| 1 | radiod alone | `fft_ref_avg`, `fft_ref_p95` with `ref_client_gbps = 0` | the floor for all of the above |
| 4 | the real clients for seven days | none: it compares the planner's `check` with the loss counters | whether the model holds |

Steps keep their numbers from the first version of this plan.  The table gives the order to run them.

## 1. What a day of readings already tells us

From 14:33Z on 2026-12-17 to 12:33Z on 2026-12-18 we read ten machines for 10 minutes every 2 hours, without changing
anything.  Section 4 of the planning page holds the cards.  Three facts shape this plan.

First, the FFT's work stays fixed on each machine.  The share of a core it keeps busy equals

    instructions each second  /  (instructions per clock tick  x  clock ticks each second)

and the first term never moved by more than 1.5 % on any machine all day.  So each test below asks what changes the
second and third terms, and what changes the first from one machine to the next.

Second, the machines differ in the first term.  W0WWV, the only one with AVX-512, needs 1.76 billion instructions a
second.  The 5825Us need 3.0, KPH2's 5560U 3.43 and the Firebat's N100 3.59.

Third, clients hurt the FFT in two ways.  On the AMD hosts the clock held still, and the instructions per tick fell as
client memory traffic rose: by up to 11 % on KPH2.  On SIGMA's Intel chip the clock itself fell, from 3.06 to 2.42 GHz,
as more client cores ran.  But on every machine memory traffic and busy cores rose together, so passive readings cannot
say which one does the harm.  A test must move them apart.

The Firebat has already given us two answers:

| Firebat, radiod alone | FFT average / p95, % of a core | Memory traffic average / p95, GB/s | Busy cores, p95 |
|---|---|---|---|
| As it runs, radiod up 31 h | 69.8 / 76.2 | 9.08 / 11.46 | 2.08 |
| `cached = false`, fresh start | 71.5 / 77.4 | 8.39 / 10.76 | not read |
| Cached stores, sigmond's 5-minute snapshot off | 71.7 / 73.0 | 8.94 / 9.57 | 1.20 |

Both later rows followed a fresh start of radiod, so compare them with each other first.  Turning off cached stores
cut memory traffic by 8 % and did not speed the FFT, so the default suits the N100.  Stopping
one housekeeping job cut the FFT's busy figure by 3 points and its memory peaks by a sixth, on a machine with no clients.
None of the three garbled a block or lost a USB transfer.  The snapshot job has since become on-demand (sigmond branch
`snapshot-on-demand`).

## 2. What we measure, every time

Each step records, for each 10-minute stretch:

- the FFT thread's busy share of a core, average and p95;
- its instructions each second, instructions per tick, clock and cache misses, from its own counters;
- radiod's late-FFT counter and its worst lag, in blocks; a block garbles at about 3.8;
- USB transfer failures;
- memory traffic, from the memory controller on Intel and from resctrl on AMD;
- busy cores outside radiod, and the clock those cores actually reach;
- each client socket's dropped packets, from `/proc/net/udp`;
- the kernel's page-migration and compaction counters (`pgmigrate_*`, `compact_*` in `/proc/vmstat`), which Rob tied to
  some FFT input stalls on 2026-12-19.

The late-FFT counter decides pass or fail.  A machine without it cannot take part in steps 2 to 4, because it cannot
tell us when it fails.  Today the Firebat, AI6VN-1, KJ6MKI and SIGMA have it; v3.99 brings it to the rest.

The sampler that took the day's readings (`passive.py`, in hamsci-ops `reviews/2026-12-17-rx888-radiod-requirements/data/`)
already records the first six, apart from the clock.  The clock, the drops and the kernel counters come new on 2026-12-19
and need adding.  [HOST-CAPACITY-PLANNING.md](HOST-CAPACITY-PLANNING.md)
sections 4 and 5 say why: B2 lost packets unnoticed because its client cores ran at 1.4 GHz, and nothing we read
counted the loss.  Single readings above 100 % appeared on N0AX-S and on SIGMA.  Use averages and p95
figures, and treat a single reading as a hint.

## 3. The machines, and what each can test

Only a bench machine may lose data on purpose.  Everything else gets read, never pushed.

| Machine | CPU | What it offers the test | What we may do |
|---|---|---|---|
| Firebat | N100, 4 cores, 6 MB L3, one channel LPDDR5 | the smallest machine that keeps up; no cache controls | anything; Michael's bench |
| B1 | 5700U, 8 cores, L3 in two 4 MB halves, DDR4-3200 | two cache halves, cache and traffic controls; ran two receivers until 12-17 | steps 2 and 3 only in a window Michael approves, because B1A's data goes to Zenodo |
| B4 | 5825U, 8 cores, 16 MB L3, DDR4-3200 | the commonest station type, with cache and traffic controls; holds the minute burst | Michael's: announce on the bus and in B4's coordination doc first, and keep clear of Rob's tests that run there |
| W2NAF | 5825U, the same set of clients as B4 but chirp | falls behind for 6 s each minute (planning page section 8) | read only |
| B2 | 5700U, 16 threads, 28 GB, no radiod | the client-only machine: the Firebat's clients run there | Michael's machine; steps 6 and 7 |
| SIGMA | i5-1340P, two kinds of core, LPDDR5-6000 | the falling clock | read only; it carries the v3.99 canary and the GPS-absent timing test |
| W0WWV | 8745HS, AVX-512, DDR5-5600 | the only AVX-512 machine | read only, unless its operator agrees to step 2 |
| KPH2 | 5560U, 8 MB L3 | the 5825U's core with half the cache | read only without Rob's OK |
| AC1SN | 7735U | a newer core without AVX-512 that takes DDR5 | read only |
| AC0G-ND, N8UR, N0AX-S, KFS | 5800H, 5825U, 5560U | more cards | read only |

AC1SN matters more than its size suggests.  If it carries DDR5, it lets us weigh DDR5 against AVX-512, the two things
that W0WWV has together.  Check its memory first.

## 4. The steps

**Step 0: B4 against W2NAF, read only.**  Both run a 5825U guest with nearly the same clients.  W2NAF's FFT doubles its
time per block for about six seconds at the top of each minute and falls behind; B4's does not.  Read both, second by
second, through the first fifteen seconds of each minute for an hour: the FFT thread's CPU, radiod's late-FFT count and
worst lag, which client processes start, PSI, free memory and the compaction counters.  Record what differs between
them: memory (12.0 against 9.8 GB), sigmond version (v3.99.1 carries radiod's mlockall), transparent huge pages, and
each machine's settings.  Nothing changes on either machine.  If one difference lines up with the falling behind, step 3
tests it on purpose.

**Step 1: radiod alone.**  Run radiod with no clients for 24 hours and record its floor: the FFT's instructions, ticks
and clock, its worst lag, and its own memory traffic.  B1 and the Firebat have already done this, passively.  On B4,
announce it on the bus first.  Stations skip it, because their clients must keep running.  Then repeat with each knob below set
one way at a time, an hour each, to see what each knob does to the floor.

**Step 2: memory traffic in steps, up to the point where blocks garble.**  On the cores radiod does not use, run a
program that only copies memory, at a rate we raise in steps of about 2 GB/s, 10 minutes a step.  Stop at the first
late block, or when the worst lag passes 3 blocks.  Read the traffic from the counters, never from the program's own
setting.  The answer for each machine and setting has two parts: how many points of FFT each GB/s costs, and the level
at which blocks start to garble.  Because the copy program keeps few cores busy, this step measures memory traffic
apart from busy cores.

**Step 3: CPU bursts on the clients' schedule.**  Our clients start together in the first seconds of each minute.  The
burst comes from the five clients the DASI2 specification assumed: WSPR and FT8/FT4 decodes and hf-timestd's metrology
(planning page, section 6.7).  On the same spare cores, start a burst at second 0 of each minute that keeps 2, 4, 6, then
8 cores busy for 15 seconds.  Run each size twice: once with arithmetic that stays in each core's own cache, and once
with a burst that also moves memory.  The first kind shows what busy cores do by themselves, as through SIGMA's falling
clock.  The second shows what the two do together.  An hour at each size.  Then run the largest size again with its
work spread across the minute instead of starting at second 0.  We expect to stagger the clients' work, as we did with
jt9's decodes, and this tells us what staggering buys.  The answer becomes the card's `burst_factor`: the FFT's time per
block during the burst, divided by its time outside it.

**Step 4: the real clients, to check the prediction.**  From steps 1 to 3, predict the FFT's busy figure and worst lag
for a client set, using the cost table on the planning page.  Then run that set on the machine for seven days, the
pass mark Michael set, and compare.  If the measured figure lands well off the prediction, the model misses something,
and we fix the model before we trust it on another machine.

**Step 5: only on bench machines.**  Steps 2 and 3 garble blocks on purpose, so they run only on the Firebat, on B1 in
an approved window, and on B4 when no test of Rob's runs there.  Post a LOCK on the bus before each window, and mark the
data a step may spoil.

**Step 6: packets a second.**  The planner reports every stream's packets but has no limit to judge them against.  On
the Firebat, raise radiod's channel count in steps and read the send side: `Udp SndbufErrors`, the network card's queue
and drops.  On B2, read the receive side: each client socket's drops and the receive queues.  Stop at the first drop.
The rate just below it becomes the card's packet limit.

**Step 7: client-only machines.**  An add-on machine carries no radiod, so it needs no FFT readings.  It needs the clock
its client cores actually reach, with the work running, and each client's cost there, in cycles.  Read B2 now.  Read an
N100 as a client machine, and any host-provided machine, before we promise what it carries.  Record each cost with the
client's code version and the date.  We keep making the clients cheaper, so these numbers will move, and the planner
re-answers when they do.

## 5. The knobs: one part at a time, on one machine

Comparing two machines changes many parts at once.  On one machine we can change one part and hold the rest:

| Part | How to change it on a bench machine | Where it works |
|---|---|---|
| Clock | cap the highest frequency with `cpupower` | all three bench machines |
| Cores for clients | take client cores offline | all |
| Cores for radiod | give radiod one core or two; the one-core rule never had a test | B1 |
| L3 for radiod | reserve or shrink radiod's share of L3 with resctrl | B1 and B4; the N100 offers no such control |
| Memory traffic | cap the other programs' traffic with resctrl | B1 and B4 |
| Memory speed | lower it in the firmware settings | wherever someone can reach the machine; needs a restart |
| Memory channels | run with one memory module instead of two | B1, by hand; the Firebat has only one |
| FFT plan | make a new plan, or borrow another machine's | all; only on a machine of the same type |
| AVX-512 | start the kernel with AVX-512 hidden, so radiod falls back to AVX2 | only W0WWV, and only if its operator agrees |

Shrinking radiod's L3 share on B4 from 16 MB toward 8 MB asks the question that KPH2 raises without the other
differences.  The AVX-512 test asks W0WWV's question without the memory difference.  We have no bench machine with
AVX-512; until we do, AC1SN's passive reading gives the nearest answer.

## 6. What the results will decide

- **Which part to pay for.**  If the copy program in step 2 garbles blocks at a level that tracks memory speed, buy
  memory.  If it tracks L3, buy cache.  If the bursts in step 3 matter more than traffic, buy cores or split the
  machine.
- **The limits on the planning page.**  Step 2's garbling point fills the empty cell, "client memory traffic below the
  level that garbles blocks on that machine".  Step 3 tests whether "FFT busy at or below 80 %" leaves enough room.
- **When to split.**  If no knob on a 5825U leaves room for the full set at zero loss, the answer becomes two machines,
  and the planning page says how.
- **Every answer goes on a card.**  A result that fills no field in `cards.toml` or `clients.toml` cannot reach the
  planner.  Record it there, with the machine, the date and the code version.

## 7. Looking ahead: more than one receiver

phase-engine may one day combine several receivers that share a clock.  We don't plan for it here, but the test should
not assume one receiver.  Record every figure per receiver.  When B1 can spare a window, run step 2 with two receivers,
one in each half of its L3, to see whether a split cache suits a machine that carries two.  Record which USB controller
each RX888 sits on, and whether the second radiod slows the first.  The planner today counts only the second radiod's
memory traffic, at the rate the first one's card gives.

## 8. What became of the August plan

This page replaces a plan written on 2026-08-12.  Three of its findings carry forward.  The margin meter it asked for now
exists: radiod's late-FFT counter and worst lag.  Its discovery that memory ran out before CPU did lives on in the memory
budget of the planning page.  And its warning about the instrument holds: a listener that starves under load reports
loss that radiod never caused, the same on every channel.  Read the loss counters inside radiod, not only at a client.
Its proposals for USB buffers, interrupts and cache reservation moved to the planning page's section 8, and its
admission control to section 9.

## 9. What we don't know yet

- Which machines garble blocks today.  Most have not had the counter long enough to say.
- Why the Firebat's FFT moves between two levels 3 points apart, with no clients on board.
- Why N0AX-S's instructions per tick rose by a sixth on the evening of 12-17.
- Whether a copy program's traffic hurts the FFT the way client traffic does.  Step 4 checks.
- What memory AC1SN carries.
- What separates B4 from W2NAF at the top of the minute.  Step 0 asks.
- How many packets a second radiod can send, and a client machine can take, before either drops one.
- What each client writes to disk each day.

## Where the numbers come from

The day's readings, their summary `data/arch-passive-24h.csv` and the scripts sit in hamsci-ops
`reviews/2026-12-17-rx888-radiod-requirements/`.  The Firebat results come from its tests early on 2026-12-18,
recorded in ledger `radiod-dedicated-box-bench`.

## Lessons and course check consulted

From hamsci-ops `lessons/`:

- Timing lesson 6, find the regime before blaming the obvious cause: memory traffic and busy cores moved together, so
  steps 2 and 3 move them apart before we blame either.
- Timing lesson 3, an average of noise can look like a measurement: section 2 trusts averages and p95 figures, never a
  single reading.
- Fault classes 6 and 8, success reported without proof and samples counted wrong: a machine without the late-FFT counter
  takes no part in steps 2 to 4.
- Course check 2026-12-15, D1 (memory budget), D3 (each loss ruler has its own floor), D4 (B4 carries two benches) and
  D7 (the one-core fence never had an A/B): D1 sets section 8; D3 sets section 2; D4 keeps B4's steps clear of Rob's running tests; the "cores for
  radiod" knob gives D7 its A/B on B1.
