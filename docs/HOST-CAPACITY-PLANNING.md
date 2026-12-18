# Planning a station's capacity: from the job to the machine

> **Audience:** contributor, operator
> **Status:** draft (for Rob and Michael to review; the limits in section 5 are proposals, except loss)
> **Verified against:** sigmond a970764 on 2026-12-18 — code, and a day of live read-only measurements on ten machines
> **Canonical for:** matching a station's work to the machines that carry it

We have built stations from the computers at hand.  When a computer fell behind, data went missing, and we learned to
ask less of it or to ask more cleverly.  Both skills still matter.  But they start from the machine.  This page starts
from the job: what must the station do, what does that take, and which machine, or which set of machines, supplies it?

[CAPACITY-MEASUREMENT-PLAN.md](CAPACITY-MEASUREMENT-PLAN.md) says how to measure what this page needs: a test that finds
which parts of a computer matter.

## 1. One comparison, three questions

Everything here rests on one comparison:

    what the work demands  +  a reserve  <=  what the machines supply

Each question we ask holds two parts fixed and solves for the third.

| The question | We know | We look for |
|---|---|---|
| "I have a 5825U running one RX888.  Which clients can I add?" | the machine, the reserve | the work |
| "I want these clients.  What should I buy?" | the work, the reserve | the machine |
| "One machine can't carry it.  How do I split it?" | the work, the machines, the reserve | what runs where |

ka9q-radio sends its channels over the network, so the receiver and the clients need not share a computer.  That makes
the third question a real one.

Two rules keep the comparison honest:

- **Check each resource by itself.**  A station fails at whichever runs out first.  Spare memory cannot make up for a
  late FFT.
- **Keep work that cannot wait apart from work that can.**  Radiod must finish an FFT every 20 ms, always.  A decoder
  must finish before its next cycle, and nobody minds when within it.

## 2. The work that cannot wait: one RX888 and radiod

Think of a conveyor belt that delivers a 13 MB crate every 20 ms.  Radiod must empty each crate before the fourth one
after it arrives.  If it falls about 76 ms behind, new samples overwrite old ones it has not read.  We call that a
garbled block.  Nothing in the USB counters shows it.

At the full rate of 129.6 million samples a second, one receiver asks for:

| Resource | Demand | Where the number comes from |
|---|---|---|
| USB | 259 MB/s, without a pause | arithmetic: two bytes a sample |
| FFT | one core that finishes 3,240,000 points in under 20 ms, every time | radiod's block and overlap |
| The rest of radiod | 0.4 to 0.5 core for a full set of channels | measured, four stations |
| Each extra 12 kS/s channel | about 0.2 % of a core | measured on an N100, 20 to 200 channels |
| Memory traffic | 4.9 to 5.2 GB/s on AMD hosts that reserve cache for radiod | measured, three hosts |
| Memory | about 0.1 GB, plus the sample rings | measured |

The FFT reads and writes about 26 MB each time.  No cache we own holds that much, so it must go to main memory again and
again.  When other programs crowd that path, the FFT slows down although it has a core to itself.

Halving the rate to 64.8 million samples a second halves all of this.  It also gives up 6 m, needs a 30 MHz low-pass
filter, and moves the TS-1 pilot.  That changes the job, so treat it as a decision about science first.

## 3. The work that can wait: the cost table

**Read this first.**  These numbers come from one 15-minute sample, 02:08 to 02:23Z on 2026-12-17, on SIGMA, B4, N8UR
and KPH2.  A range gives the lowest and highest station.  Band activity changes the decoders' work, so a contest weekend
will cost more.  "Busy second" means a level passed in only one second of a hundred.

| Client, with its present channels | Average cores | Busy second, cores | Work per cycle, core-seconds | Must finish within | Memory, GB |
|---|---|---|---|---|---|
| psk-recorder, FT8 and FT4, 19 channels | 1.3 – 2.0 | 4.1 – 4.8 | 19 – 30 | 15 s | 0.3 – 1.4 |
| hf-timestd recorder, 8 channels | 0.8 – 1.1 | 1.2 – 1.7 | steady | always keeps up | 0.8 |
| hf-timestd metrology, 6 processes | 0.2 – 0.6 | 2.5 – 3.1 | 14 – 34 | 60 s | 1.5 – 1.6 |
| hfdl-recorder | 0.6 – 1.1 | 1.0 – 1.6 | steady | always keeps up | 0.2 – 0.4 |
| chirp-recorder (SIGMA and B4) | 0.5 – 0.6 | 1.1 | steady | always keeps up | 1.3 – 1.8 |
| codar-sounder, 2 channels | 0.4 – 0.6 | 2.1 – 2.3 | 25 – 36 | 60 s | 0.4 – 0.5 |
| wspr-recorder, 17 channels | 0.2 – 0.3 | 2.2 – 4.1 | 26 – 36 | 120 s | 0.8 – 0.9 |
| meteor-scatter, 2 channels | 0.2 – 0.3 | 1.8 – 2.1 | 3 – 5 | 15 s | 0.1 |
| grape-daily, a few hours a day | 0.06 – 0.4 | 0.6 | one daily job | a day | up to 0.9 |
| sigmond's own timers, together | 0.2 – 0.3 | single jobs reach 3.8 | varies | minutes | small |

"Work per cycle" multiplies the average by the cycle length, so it includes each client's steady work and errs high.
The "must finish" column states the longest time that keeps up with the cycle.  A science goal may ask for less.

Four more costs belong to the station as a whole:

- **Memory traffic:** about 1 GB/s for each core the clients keep busy, on the three AMD hosts.  Those hosts cap the
  clients at 8 or 12 GB/s, so free-running bursts would show more.  We cannot yet split this by client.
- **Network:** 10 to 16 MB/s for our full sets of 54 to 71 channels.  That fills about an eighth of a 1 Gb/s link, and
  only if the clients live on another machine.
- **Disk:** roughly 25 to 100 GB written a day, averaged since each station last booted.
- **Bursts:** most clients start on the same clock.  WSPR, metrology and FT8 all begin in the first seconds of a minute.

**Every client should carry its own costs.**  chirp-recorder already does, in `data/costs.toml`: cores and memory for one
channel, by code version and sample rate, with the station and date of the measurement.  I suggest the others follow
that file and add the work per cycle.  Then the cost changes in the same commit as the code that changes it.  This
table holds the numbers until they do.

## 4. What the machines supply: the machine cards

These come from a day of read-only sampling: 10 minutes every 2 hours, twelve times, from 14:33Z on 2026-12-17 to
12:33Z on 2026-12-18, with each station doing its normal work.  Two Firebat samples overlapped its own tests and stay
out.  Every station ran at the full rate unless the row says otherwise.

| Station | CPU | Cores | L3 | Memory | Clients on board | FFT, average % of a core (lowest–highest sample) | FFT, busy (highest p95) |
|---|---|---|---|---|---|---|---|
| KFS-SW and KFS-OMNI, half rate | Ryzen 5560U | 6 | 8 MB | DDR4-3200 | two receivers, light set | 26 and 28 | 32 and 35 |
| W0WWV | Ryzen 8745HS | 8 | 16 MB | DDR5-5600 | no CODAR or chirp | 32 (32.0–32.3) | 37 |
| N8UR | Ryzen 5825U | 8 | 16 MB | DDR4-3200 | no chirp | 51 (50.5–52.2) | 65 |
| SIGMA | i5-1340P | 12, two kinds | 12 MB | LPDDR5-6000 | full set | 52 (46.6–65.0) | 83 |
| B4 | Ryzen 5825U | 8 | 16 MB | DDR4-3200 | full set | 53 (51.5–53.8) | 65 |
| N0AX-S | Ryzen 5825U | 8 | 16 MB | DDR4-2933 | no HFDL, CODAR or chirp | 53 (49.7–57.5) | 81 |
| B1 | Ryzen 5700U | 8 | 2 x 4 MB | DDR4-3200 | none | 63 (62.6–62.8) | 65 |
| KPH2 | Ryzen 5560U | 6 | 8 MB | DDR4-3200 | no chirp | 65 (61.5–68.9) | 83 |
| Firebat | Intel N100 | 4 | 6 MB | LPDDR5-3200 | none; one remote trial | 71 (69.1–72.4) | 79 |

The FFT's own counters say why each machine lands where it does.  The busy share of a core equals the instructions the
FFT needs each second, divided by the instructions the core finishes in each clock tick and by the ticks each second:

| Station | Instructions each second, billions | Instructions per tick | Clock, GHz | Cache misses, millions a second |
|---|---|---|---|---|
| KFS-SW and KFS-OMNI, half rate | 1.49 | 1.77 – 1.87 | 3.06 | 18 – 19 |
| W0WWV | 1.76 | 1.73 | 3.16 | 25 |
| N8UR, B4, N0AX-S | 3.00 | 1.67 – 1.94 | 3.11 | 35 – 43 |
| B1 | 3.31 | 1.72 | 3.07 | 28 |
| SIGMA | 3.35 | 2.13 – 2.37 | 2.42 – 3.06 | 41 – 45 |
| KPH2 | 3.43 | 1.59 – 1.79 | 3.12 | 42 – 46 |
| Firebat | 3.59 | 1.57 – 1.62 | 3.18 | 67 – 70 |

What the full day shows:

- **Each machine needs a fixed amount of FFT work.**  Within a machine, the instructions each second never moved by more
  than 1.5 % all day.  Every change in the busy share came from the other two terms.
- **AVX-512 cuts the work.**  W0WWV needs 1.76 billion instructions a second where a 5825U needs 3.0, and none of the
  others has AVX-512.  Its DDR5 may also help; these readings cannot separate the two.
- **Clients slow the FFT through memory on AMD, and through the clock on SIGMA.**  The AMD hosts held their clocks within
  0.02 GHz all day.  When their clients moved more data, the FFT finished fewer instructions per tick.  On KPH2 that
  cost 3.8 points of FFT for each extra GB/s; on B4, 1.5; on N8UR, 2.0.  On SIGMA the clock fell too, from 3.06 to
  2.42 GHz, as the clients' busy cores rose from 5.6 to 8.6.  Its instructions per tick fell from 2.37 to 2.13 at the
  same time, and its FFT rose from 47 to 65 %.
- **KPH2 differs from the 5825U in two ways at once.**  Both use the same kind of core and the same memory.  KPH2 has half
  the L3, needs 14 % more instructions, reacts about twice as strongly to client traffic, and carries a different
  client set.  Its FFT plan may explain the instructions and its cache the sensitivity, but nothing here proves either.
- **radiod alone runs steady.**  On B1, with no clients, the FFT stayed between 62.6 and 62.8 % all day.  The Firebat,
  also without clients, moved between two levels about 3 points apart, and we don't know why.
- **The Firebat misses cache most.**  It misses about 68 million cache reads a second, nearly twice the 5825U's figure, with no
  client on board.  Its one 64-bit channel of memory at 3200 MT/s gives it the narrowest path to memory of any machine here.

Read these figures with their limits:

- The client sets differ, so a lower FFT figure may only mean fewer clients.
- Memory traffic and busy client cores rose and fell together on every machine.  Passive readings cannot tell which of
  them slows the FFT; the bench test in [CAPACITY-MEASUREMENT-PLAN.md](CAPACITY-MEASUREMENT-PLAN.md) can.
- The AMD figures come from the Proxmox hosts' own memory counters, the Intel ones from the memory controller.  The two
  methods count different things.
- On N0AX-S, a guest, the FFT's timing goes wrong now and then: one sample averaged −25,038 %, and single readings
  passed 200 %.  That sample stays out.  SIGMA, on bare metal, also gave three single readings above 150 %, so the
  sampler can cause them too.  Averages and p95 figures barely feel them.  Its instructions per tick also rose from 1.67 to 1.94 between 18:33 and 20:33Z
  on 12-17 with no change in its load that we could see.
- Only the Firebat counted late FFT blocks all day: none, with the worst lag at 1.11 blocks of the 3.8 that garble.  SIGMA
  gained the counter with v3.99 at 12:05Z on 12-18 and showed none in its last sample, worst lag 0.81.  For the others,
  write "not counted".

No card yet says how much client traffic a machine tolerates before blocks garble.  That number matters most, and only
a bench test finds it.

## 5. The reserve: when do we call a machine full?

**The standard is zero loss with the full set of clients.**  Michael confirmed it on 2026-12-17; Rob has yet to answer.
Zero covers all three places where samples vanish: USB, garbled blocks inside radiod, and packets that never reach a
client.  To pass, a station must run clean for seven days.  Michael set that as a starting point; we may lengthen it
once we see what seven days miss.

The other limits serve that one.  They are proposals.  They fit what we have seen on a handful of stations, and nobody
has tested them.  If a station meets them all and still loses data, the limits are wrong.

| Resource | Proposed limit | Why |
|---|---|---|
| Loss | zero, with the full set of clients | the standard, above |
| FFT | busy (p95) at or below 80 % of its core | memory may then slow it by a quarter before it falls behind |
| Client CPUs, average | 60 % of the logical CPUs the clients may use | two logical CPUs share one core and do less than two |
| Client bursts | each cycle's work done in two thirds of its time | leaves room for a busy band |
| Client memory traffic | below the level that garbles blocks on that machine | unknown for every machine but AI6VN-1's |
| Memory | a third free | our 12 GB guests run with 4.4 to 5.6 GB available |
| Network | half the link | bursts and other traffic |

Only a counter can say whether a station loses data.  USB failures catch one kind.  The garbled-block counter catches
the other, and few stations have it yet.  Where it is missing, write "not counted", never "none".

**The rule against our own stations.**  Client average, divided by the CPUs the clients may use:

| Station | Client average, cores | CPUs for clients | Share | FFT busy | Verdict under the proposal |
|---|---|---|---|---|---|
| N8UR | 5.6 | 12 | 47 % | 63 % | fits on these two counts |
| B4 | 6.7 | 12 | 56 % | 64 % | fits, nearly full |
| KPH2 | 5.9 | 8 | 74 % | 82 % | over on both |

KPH2 does run out of CPU for the first ten seconds or so of most minutes.  The rule at least points at the right station.
We don't know whether KPH2 loses blocks.

## 6. The three questions, worked

**"I have a 5825U with one RX888.  What can I add?"**  Give radiod one core, which means two logical CPUs, with its share
of cache and a cap on the clients' memory traffic.  In our virtual machines that leaves 12 logical CPUs, so plan for an
average of about 7 cores.  The full set takes 5.6 to 6.7.  There is room for one more light client, such as a second
chirp channel, and not for a second full set.  Spreading the bursts would do more than trimming averages.

**"I want these clients.  What should I buy?"**  Add the averages, divide by 0.6, and add two logical CPUs for radiod and
two for the system.  Then check the bursts, memory and FFT.  Three rough classes follow.  They are estimates.

| The work | Where to start looking |
|---|---|
| radiod alone | 4 fast cores.  The N100 does it with little to spare |
| radiod, hf-timestd and WSPR (about 2 cores on average) | 6 cores, with radiod's cache and memory protected |
| radiod and the full set (about 6 to 7) | 8 cores, protected the same way, or two machines |

A full day confirmed that AVX-512 nearly halves the FFT's instructions, so prefer it for any machine that carries
radiod.  Whether DDR5 matters as well, the bench test must show.

**"One machine can't carry it.  How do I split it?"**  Put the work that cannot wait on one machine and the work that can
on another.  The receiver machine then needs no protection from clients, because it has none.  The client machine needs
cores and memory, and may be late now and then without losing a sample.  In exchange, you must keep a wire from losing
packets, and the clients must handle time without sharing radiod's clock.  We have already found two faults of that
second kind.

**Looking ahead.**  Some day phase-engine may combine several receivers that share one clock.  Nothing here should stand
in its way, so write plans that count receivers rather than assume one, and that can place each on its own machine.

## 7. Placing work inside one machine

When radiod and clients share a machine, rank the work, and let the higher rank win:

1. **Receiving:** radiod's USB intake and FFT.  Nothing downstream exists without it.
2. **Timing:** hf-timestd's recorder, metrology and fusion.
3. **Decoding:** FT8, WSPR, HFDL, CODAR, meteor scatter, chirps.
4. **Background:** daily jobs, status pages, uploads, clean-up.

sigmond knows only two groups today, radiod and everything else (`AFFINITY_UNITS` in `lib/sigmond/cpu.py`).  So a status
page competes with timing on equal ground, apart from its nice value.  On the Firebat, memory traffic peaked mostly while
sigmond's own snapshot job ran.

Three different controls protect radiod, and one does not replace another:

- **Which CPUs** a group may use.  This keeps programs off radiod's core.  It does not stop them
  crowding the shared cache.
- **How much cache** each group may fill.  Cores that share an L3 share it wherever programs run.  AMD hosts let us
  reserve a part for radiod.  SIGMA's and the N100's CPUs do not offer that for L3.
- **How much memory traffic** a group may cause.  On AI6VN-1 an 8 GB/s cap took garbled blocks from 79 in
  16 minutes to none in 93.  Only our AMD machines offer it.

[PRODUCER-THREAT-MODEL.md](PRODUCER-THREAT-MODEL.md) explains the threats to radiod and what defends it now.

## 8. What sigmond checks today, and what it should

`lib/sigmond/capacity.py` holds a capacity check.  It runs during bring-up, and only when a station serves two or more
receivers.  It counts psk-recorder, wspr-recorder, meteor-scatter and hf-timestd.  It adds average cores and nothing else.

Its costs look too low for our present sets:

| Client | Cost in the check | Measured here |
|---|---|---|
| psk-recorder | 0.18 | 1.3 – 2.0 |
| wspr-recorder | 0.21 | 0.2 – 0.3 |
| hf-timestd | 0.35 | 1.3 – 1.6, recorder and metrology |
| meteor-scatter | 0.25, a guess | 0.2 – 0.3 |

The old figures came from B2 on 2026-11-05.  We don't know why psk-recorder differs sevenfold.  Fewer channels, a quiet
band or changed code could each do it.  Find out before replacing the number.

I propose this order.  None of it exists yet.

1. Agree on the rest of the limits in section 5.
2. Give each client a measured `costs.toml`.
3. Run the bench test on machines we can spare, and finish their cards.
4. Teach the check about bursts, memory traffic, memory and the network.  Then run it for every station, and let an
   operator ask: "what if I add this client?"
5. Compare each answer with the loss counters afterwards.  When they disagree, believe the counters and fix the table.

## 9. What we don't know

- How much client traffic each machine tolerates before blocks garble.
- Whether most stations lose blocks now.
- How much of W0WWV's lead comes from its memory, beyond what AVX-512 explains.
- Whether memory traffic or busy cores slow the FFT; they moved together everywhere we looked.
- What each client costs per channel, per band, and on a busy day.
- How the full set behaves when it receives its channels over a wire.
- Whether two logical CPUs on one core do 1.2 or 1.6 cores' worth of our decoding.

## Where the numbers come from

Client costs, network and memory come from the report in hamsci-ops,
`reviews/2026-12-17-rx888-radiod-requirements/`, with its data.  The machine cards come from twelve passive readings, 2026-12-17 14:33Z to 2026-12-18 12:33Z, summarised in the same folder's
`data/arch-passive-24h.csv`.  The AI6VN-1 figures come from
Rob's tests of 2026-12-16.  Memory traffic on AMD comes from the hosts' own counters.

## Lessons and course check consulted

From hamsci-ops `lessons/`:

- A setting no code reads (fault class 15): this page adds no data file, because nothing would read it yet.
- Success claimed without proof (fault classes 6 and 7): "not counted" never becomes "no loss".
- Course check 2026-12-15, D1 (memory budget), D2 (minute bursts) and D4 (load campaign): sections 3, 5 and 8 serve them.
