# Planning a station's capacity: from the job to the machine

> **Audience:** contributor, operator
> **Status:** draft (for Rob and Michael to review; the limits in section 5 are proposals, except loss)
> **Verified against:** sigmond ffb232a on 2026-12-17 — code, and live read-only measurements on nine stations
> **Canonical for:** matching a station's work to the machines that carry it

We have built stations from the computers at hand.  When a computer fell behind, data went missing, and we learned to
ask less of it or to ask more cleverly.  Both skills still matter.  But they start from the machine.  This page starts
from the job: what must the station do, what does that take, and which machine, or which set of machines, supplies it?

[CAPACITY-MEASUREMENT-PLAN.md](CAPACITY-MEASUREMENT-PLAN.md) says how to measure what this page needs.  It dates from
August and waits for its own rewrite.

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

These come from 10 minutes of read-only sampling at 14:33Z on 2026-12-17, with each station doing its normal work.

| Station | CPU | Cores | L3 | Memory | Clients on board | FFT, average % of a core | FFT, busy (p95) |
|---|---|---|---|---|---|---|---|
| W0WWV | Ryzen 8745HS | 8 | 16 MB | DDR5-5600 | no CODAR or chirp | 32 | 35 |
| N8UR | Ryzen 5825U | 8 | 16 MB | DDR4-3200 | no chirp | 52 | 63 |
| B4 | Ryzen 5825U | 8 | 16 MB | DDR4-3200 | full set | 53 | 64 |
| SIGMA | i5-1340P | 12, two kinds | 12 MB | LPDDR5-6000 | full set | 53 | 66 |
| N0AX-S | Ryzen 5825U | 8 | 16 MB | DDR4-2933 | no HFDL, CODAR or chirp | 58 | 76 |
| B1 | Ryzen 5700U | 8 | 2 x 4 MB | DDR4-3200 | none | 63 | 65 |
| KPH2 | Ryzen 5560U | 6 | 8 MB | DDR4-3200 | no chirp | 65 | 82 |
| Firebat | Intel N100 | 4 | 6 MB | LPDDR5-3200 | none; one remote trial | 70 | 77 |

The client sets differ, so compare the busy figures with care.  A low average leaves room.  A small gap between average and busy says the clients hardly disturb the FFT.  Both matter:
the first second in which the FFT cannot keep up starts to eat the 76 ms.

What the cards suggest so far, from one morning:

- **The kind of instructions may matter most.**  W0WWV does the same FFT with about 40 % fewer instructions than a 5825U,
  at about the same clock and the same instructions per clock tick.  Its CPU has AVX-512, which handles twice as much
  data in one instruction.  None of the others has it.  Its faster memory may help too; we have not separated the two.
- **The FFT plan matters.**  KPH2 runs 14 % more instructions than a 5825U for the same FFT.  Without a patient plan, the
  N100 could not keep up at all.
- **More memory speed or more cores on a data sheet proves little.**  On one 5560U, blocks garbled while total memory
  traffic ran near a third of what its memory can carry in theory.  That assumes its memory matches KPH2's.

No card yet says how much client traffic a machine tolerates before blocks garble.  That number matters most, and it
takes a bench test.  A card without it remains half empty.

## 5. The reserve: when do we call a machine full?

**The standard is zero loss with the full set of clients.**  Michael confirmed it on 2026-12-17; Rob has yet to answer.
Zero covers all three places where samples vanish: USB, garbled blocks inside radiod, and packets that never reach a
client.  We still have to agree how long a station must run clean before we say it passes.  I suggest seven days.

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

If the early reading of W0WWV holds, prefer a CPU with AVX-512 and DDR5 for any machine that carries radiod.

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

1. Agree on the rest of the limits in section 5, and on how long a clean run must last.
2. Give each client a measured `costs.toml`.
3. Run the bench test on machines we can spare, and finish their cards.
4. Teach the check about bursts, memory traffic, memory and the network.  Then run it for every station, and let an
   operator ask: "what if I add this client?"
5. Compare each answer with the loss counters afterwards.  When they disagree, believe the counters and fix the table.

## 9. What we don't know

- How much client traffic each machine tolerates before blocks garble.
- Whether most stations lose blocks now.
- Why W0WWV needs so little: instructions, memory, or both.
- What each client costs per channel, per band, and on a busy day.
- How the full set behaves when it receives its channels over a wire.
- Whether two logical CPUs on one core do 1.2 or 1.6 cores' worth of our decoding.

## Where the numbers come from

Client costs, network and memory come from the report in hamsci-ops,
`reviews/2026-12-17-rx888-radiod-requirements/`, with its data.  The machine cards come from the passive readings that run
until 2026-12-18 14:00Z; this page should take the full day's figures when they arrive.  The AI6VN-1 figures come from
Rob's tests of 2026-12-16.  Memory traffic on AMD comes from the hosts' own counters.

## Lessons and course check consulted

From hamsci-ops `lessons/`:

- A setting no code reads (fault class 15): this page adds no data file, because nothing would read it yet.
- Success claimed without proof (fault classes 6 and 7): "not counted" never becomes "no loss".
- Course check 2026-12-15, D1 (memory budget), D2 (minute bursts) and D4 (load campaign): sections 3, 5 and 8 serve them.
