# Planning a station's capacity: from the job to the machine

> **Audience:** contributor, operator
> **Status:** draft for Rob and Michael.  Rob's answers of 2026-12-18 and 2026-12-19 sit in section 5.  The limits there,
> other than loss, remain proposals.
> **Verified against:** sigmond 80bdfb4 on 2026-12-18 and ka9q-radio 5766ec5c on 2026-12-19 — code, a day of live
> read-only measurements on ten machines, B4's live channel list and B2's packet counters on 2026-12-19, retail prices
> read on 2026-12-18, loss readings at KFS, W2NAF and N0AX-S on 2026-12-20, and the planner's runs of 2026-12-20 on sites
> read that day from each machine's running units and client configs
> **Canonical for:** matching a station's work to the machines that carry it

We have built stations from the computers at hand.  When a computer fell behind, data went missing, and we learned to
ask less of it or to ask more cleverly.  Both skills still matter.  But they start from the machine.  This page starts
from the job: what must the station do, what does that take, and which machine, or which set of machines, supplies it?

The job keeps changing.  The DASI kit came from the grant, and someone judged it fit for the work of its day.  Since then
we have added chirp-recorder, hfdl-recorder, hf-tec and SuperDARN, and more will follow.  So no kit can serve as the
measure.  The measure has to come from the work itself.  This page aims to let two questions answer each other: what
should a Personal Space Weather Station do, and what must it have to do it?  Name the tasks, and section 2 turns them into
demand that no particular machine colours.  The machine cards in section 4 then say which machines meet that demand, and
section 7 prices them on the day.  The market will move.  The arithmetic will not.

[CAPACITY-MEASUREMENT-PLAN.md](CAPACITY-MEASUREMENT-PLAN.md) says how to measure what this page needs: a test that finds
which parts of a computer matter.

## 1. One comparison, six questions

Everything here rests on one comparison:

    what the work demands  +  a reserve  <=  what the machines supply

We ask it of three arrangements, and each arrangement can be asked from either end:

| Arrangement | Given the machines and the network, what can we expect to run? | Given what we want to run, what machines and network will do? |
|---|---|---|
| **One machine** carries radiod and its clients | "I have a 5825U with one RX888.  Which clients fit?" | "I want the full set on one box.  What should I buy?" |
| **A receiver machine** feeds one or more **client machines** | "The Firebat runs radiod.  Can B2 take all its clients?" | "Radiod on a small box, clients elsewhere: which boxes, which switch?" |
| **A site with several radios** shares machines and a network (AC0G, KFS) | "Can B2 carry the clients of both B1 and the Firebat?  Does the radionet carry KFS's streams?" | "Two RX888s, each with the full set: what hardware and networking?" |

ka9q-radio sends every channel over the network, so a client can run on any machine on the LAN.  A machine that carries
radiod may keep a few clients and send the rest to one, two or three nearby stations.  The three arrangements therefore
differ only in where each piece sits.  One description covers all of them: the machines, the radiods, each client
instance and the radiod that feeds it, and the networks that join the machines.  One program,
[capacity/planner.py](capacity/planner.py), reads that description and checks every machine, every radiod and every
network, one resource at a time.  Section 6 explains how it works and answers the six questions for the machines we
run.

### 1.1 Make the problem smaller: three pieces joined by one list

On one machine that carries radiod and every client, the variables multiply faster than we can count them.  Each client
takes CPU time.  It also fills the shared cache, gives the kernel memory to rearrange, and adds packets for the network
card.  Radiod feels all of it.  Two days in December 2026 showed three ways the trouble travels:

| Machine | What the clients saw | Where the samples vanished | What caused it |
|---|---|---|---|
| B2, clients only | hfdl-recorder and hf-timestd lost about 206,000 packets a minute | in the clients' own receive queues | a clock cap meant to protect radiod, on a machine with no radiod |
| KFS-MAIN, clients only, fed by KFS-OMNI | gaps of 1 to 9 packets, every hour, for days | on KFS-OMNI before the packets left it, then in reassembly on KFS-MAIN | the shared radio network splits each radiod packet in two, and bursts overflow radiod's send buffer |
| W2NAF, radiod and clients | gaps of whole 20 ms blocks, four times the old rate after a restart | inside the machine, before the recorder got the packets; no socket dropped any | the kernel stalled while rearranging fragmented memory for large pages.  With large pages off, the gaps fell from 48 to 0 per ten minutes |

Load grew, and each machine failed at the stage with the least margin.  Only once did a fix cause the harm: the clock
cap, applied to every machine, starved the one that ran only clients.  Each repair then showed us the next tightest
stage, which can look like one fix breaking another.

A dedicated receiver machine cuts most of the coupling.  The station then falls into three pieces, and we can size each
one by itself:

1. **The receiver machine.**  Its work follows from the sample rate and the channel list (sections 2.1 and 2.2).  No
   client runs there to fill its cache, fragment its memory or slow its clock.  The Firebat, an N100 mini PC, has run one
   RX888 at 129.6 MS/s this way since 2026-12-18, its FFT using about 70 % of one core, with no block overwritten and no
   USB fault.  Its clients run on B2.
2. **The wire.**  The channel list also fixes the network's load: bytes and packets per second for every stream
   (section 2.3).  B4's full set needs 131 Mb/s, an eighth of a gigabit link.  Two things matter beyond the rate.  Each
   packet must cross the path whole, without splitting (KFS).  And the switch must handle multicast.
3. **The client machines.**  Each client's cost follows the streams it takes (section 2.4).  Clients still share their
   machine with each other, but none of them carries radiod's 20 ms deadline.  A client that falls behind loses its own
   data and no one else's, and its own socket counter shows it (section 5).  It must still keep up on average, with a
   reserve.  B2 shows what happens when it can't.

The channel list joins the three pieces.  Write it first, from the tasks.  It fixes the receiver's channel work, the
wire's load, and what each client machine must take in.  When a task changes, the list says which piece must grow, and
by how much.

This does not make everything simple.  The receiver still sends every packet, so its send path needs sizing for packets
per second, not only bits.  The client machines still need the clock, memory and receive buffers their clients ask for.
A dedicated receiver costs a second computer and a cable at every site.  But each piece now holds a handful of
variables, and we can measure them one at a time.

**Have we reached the limit of one machine?**  For the full set of clients on a 5825U guest with 9.8 GB, the evidence
points that way.  W2NAF and N0AX-S run that arrangement.  At the start of each minute, when the decoders start, radiod's
FFT needs about twice its usual CPU for some six seconds, and it falls up to 59 blocks behind (section 8).  KPH2 runs
short of CPU for the first ten seconds of most minutes (section 5).  B4 carries the same set on the same CPU without
falling behind.  So tuning may still buy room, though we don't yet know which of B4's differences does it (section 10).

Two rules keep the comparison honest:

- **Check each resource by itself.**  A station fails at whichever runs out first.  Spare memory cannot make up for a
  late FFT.
- **Keep work that cannot wait apart from work that can.**  Radiod must finish an FFT every 20 ms, always.  A decoder
  must finish before its next cycle, and nobody minds when within it.
- **Count work in units that a change of machine leaves alone.**  "Cores" fails that test.  On 2026-12-19 hfdl-recorder
  took 1.40 cores on B2 and 0.81 on AC0G-ND for nearly the same bands, because sigmond held B2's cores at 1.4 GHz.  Samples,
  bytes, packets and arithmetic come from the job.  Clock cycles come close for client work.  Section 2 uses those.

## 2. The work, computed from its parameters

Much of a station's work follows from numbers we choose: the sample rate, radiod's block time, each channel's bandwidth
and encoding.  Those numbers fix the work before any computer enters.  This section does that arithmetic.  What it
cannot reach, chiefly each client's own processing, it names, so that measurement can fill it in.

The arithmetic follows radiod's own sizing rules in ka9q-radio 5766ec5c.  [capacity/demand.py](capacity/demand.py) does
it for any channel list, and [capacity/b4-channels-2026-12-19.json](capacity/b4-channels-2026-12-19.json) holds B4's
full set, read live on 2026-12-19.

### 2.1 The receiver: one RX888 and radiod's forward FFT

Think of a conveyor belt that delivers a 13 MB crate every 20 ms.  Radiod must empty each crate before the fourth one
after it arrives.  If it falls about 76 ms behind, new samples overwrite old ones it has not read.  We call that a
garbled block.  Nothing in the USB counters shows it.

The crate's size follows from three settings:

- The RX888 delivers Fs = 129.6 million real samples a second, two bytes each: 259 MB/s over USB, without a pause.
- Radiod takes a block of L = Fs × 20 ms = 2,592,000 new samples.
- To filter without seams, it keeps a quarter of the previous block (overlap 5): M − 1 = 648,000 samples.  Its forward FFT
  therefore spans N = L + M − 1 = 3,240,000 points, fifty times a second.

A real FFT of that size takes about 2.5 N log₂ N operations: 175 million a block, 8.8 billion a second.  That number
belongs to the job.  It does not change with the channels, the clients or the computer.  The machine cards in section 4
then say what it costs on each machine: 3.0 billion instructions a second on a 5825U with AVX2, 1.76 billion on an
8745HS with AVX-512, about the same share of a core on each when the clock differs.

At the full rate, one receiver asks for:

| Resource | Demand | Where the number comes from |
|---|---|---|
| USB | 259 MB/s, without a pause | arithmetic: two bytes a sample |
| FFT | 8.8 billion operations a second, on one core that finishes 3,240,000 points in under 20 ms, every time | arithmetic: radiod's block and overlap |
| The rest of radiod | 0.4 to 0.5 core for a full set of channels | measured, four stations |
| Each extra 12 kS/s channel | about 0.2 % of a core | measured on an N100, 20 to 200 channels |
| Memory traffic | 4.9 to 5.2 GB/s on AMD hosts that reserve cache for radiod | measured, three hosts |
| Memory | about 0.1 GB, plus the sample rings | measured |

The FFT reads and writes about 26 MB each time.  No cache we own holds that much, so it must go to main memory again and
again.  When other programs crowd that path, the FFT slows down although it has a core to itself.

Halving the rate to 64.8 million samples a second halves all of this.  It also gives up 6 m, needs a 30 MHz low-pass
filter, and moves the TS-1 pilot.  That changes the job, so treat it as a decision about science first.

### 2.2 Each channel inside radiod

For each channel, radiod copies the forward FFT's bins that cover the channel, multiplies them by the channel's filter,
and runs an inverse FFT back to samples.  The inverse FFT spans N × R / Fs points, where R gives the channel's output
rate:

| Channel | Output rate | Inverse FFT, points a block |
|---|---|---|
| WSPR or FT8, one band | 12 kS/s | 300 |
| hf-timestd, one time station | 24 kS/s | 600 |
| TS-1 pilot (T6) | 96 kS/s | 2,400 |
| chirp-recorder or CODAR | 128 kS/s | 3,200 |
| HFDL5, the widest HFDL band | 277.2 kS/s | 6,930 |

Then come the channel's own steps: demodulation for an audio channel, the pilot fold, radiod's dechirp, and packing the
samples for the network.

Here the arithmetic tells us something we did not expect.  B4's 55 channels together need 149 million FFT operations a
second, 1.7 % of the forward FFT's 8.8 billion.  Yet each 12 kS/s channel costs the N100 about 0.2 % of a core, and 55
channels would then cost about 11 %.  So a channel's FFT costs almost nothing.  Its cost lies elsewhere: copying its
bins, running its own thread fifty times a second, and sending its packets.  Nobody has yet split that overhead into
its parts.  Until someone does, count a channel's cost inside radiod by its count and its rate, measured, and not by its
FFT.

### 2.3 The network: each stream's bytes and packets

Radiod sends each channel as its own stream.  Every stream we run sends 32-bit floats: eight bytes for each IQ sample,
four for each audio sample.  Radiod packs at most 1,440 bytes into a packet (`BYTES_PER_PKT` in `src/audio.c`).  So:

    bytes a second   = R × bytes per sample
    packets a second = 50 × ⌈ R × 20 ms × bytes per sample / 1440 ⌉

Each packet adds 58 bytes of headers, and 20 more of preamble and gap on the wire.  B4's full set, from its live channel
list:

| Client | Channels | kS/s | MB/s | Packets a second | Mb/s on the wire |
|---|---|---|---|---|---|
| hfdl-recorder | 5 | 949 | 7.59 | 5,400 | 64.1 |
| chirp-recorder | 2 | 256 | 2.05 | 1,500 | 17.3 |
| codar-sounder | 2 | 256 | 2.05 | 1,500 | 17.3 |
| hf-timestd | 8 | 244 | 1.95 | 1,500 | 16.6 |
| psk-recorder | 19 | 228 | 0.91 | 950 | 7.9 |
| wspr-recorder | 17 | 204 | 0.82 | 850 | 7.1 |
| meteor-scatter | 2 | 24 | 0.10 | 100 | 0.8 |
| **all** | **55** | **2,161** | **15.47** | **11,800** | **131** |

Three readings follow:

- The arithmetic matches what we measured: 10 to 16 MB/s for our full sets (section 3).
- One client sends half the traffic.  hfdl-recorder's five bands carry 49 % of the bytes and 46 % of the packets.  All
  twelve HFDL bands would raise its share to 1.39 MS/s, 11.1 MB/s and 8,000 packets a second.
- A gigabit link carries this easily.  The packets weigh more than the bytes: each one costs the receiving program a
  wake-up, a copy and some bookkeeping, whatever its size.  A client that falls behind loses whole packets (section 5).

### 2.4 The clients

Arithmetic gives each client its input: the samples and packets above.  It also gives each client's deadline.  Some
must keep up without pause (hf-timestd's recorder, hfdl-recorder, chirp-recorder).  Others must finish each cycle before
the next: 15 s for FT8, 120 s for WSPR, 60 s for metrology.

Arithmetic cannot give the work each client does with a sample.  dumphfdl's channelizer, jt9's decodes, chirp-recorder's
correlation and hf-timestd's metrology each have their own cost.  That cost must be measured, and it should be measured
in a unit that survives a change of machine.  Clock cycles come closest, though even a cycle buys more on a newer core
and less when another program crowds the memory.

hfdl-recorder on 2026-12-19 shows the difference the unit makes:

| Station | Bands | MS/s in | Cores | Cores for each MS/s | Clock |
|---|---|---|---|---|---|
| AC0G-ND | 6 | 1.03 | 0.81 | 0.79 | a guest; host workers capped at 1.4 GHz, which a busy Zen 3 core overrides to about 2.4 |
| SIGMA | 12 | 1.39 | 1.08 | 0.78 | up to 3.2 GHz |
| B2, before the fix | 7 | 1.11 offered, about 0.67 kept | 1.40 | about 2.1 for each MS/s kept | held at 1.4 GHz, 1.3 measured |

Counted in cores, B2 looks nearly three times as costly per sample.  Counted in cycles, the three land close together:
roughly 2 to 3 billion cycles for each million samples a second.  The clocks here come from settings and spot readings,
not from counters, so take the agreement as a sign rather than a result.  Section 3's table still counts cores;
section 9 proposes that each client's `costs.toml` record cycles, the clock, and the code version.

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
| chirp-recorder, with radiod dechirping | about a ninth of the row above it, on synthetic sweeps | not measured | steady | always keeps up | not measured |
| hf-tec | not measured | not measured | not measured | not measured | not measured |
| superdarn-sounder | not measured | not measured | not measured | not measured | not measured |

The last three rows mark work we have added or plan to add.  Their input follows from section 2 once their channels
settle.  Their own work does not, and nobody has measured it on a station.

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

**These cores assume the clock each station ran at.**  SIGMA, B4, N8UR and KPH2 let their client cores run near 2.4 to
3.1 GHz.  A machine that runs its clients slower needs more cores for the same work.  B2 showed how many more: at 1.4 GHz
its hfdl-recorder needed nearly three times the cores per sample of SIGMA's (section 2.4).  So a `costs.toml` should
record the clock beside the cores, or better, the cycles.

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

**A card must say what the clients get, not only what the chip can do.**  sigmond tunes each machine, and the tuning
decides how much of the chip reaches the clients.  Three cases from 2026-12-19:

- **B2,** a Ryzen 7 5700U able to reach 4.37 GHz, runs only clients.  sigmond's default clock policy, written for
  machines that run radiod, held all 16 of its logical CPUs at 1.4 GHz.  They averaged 1.3 GHz.  The clients fell behind
  and lost packets (section 5).  Raising the limit to 3.2 GHz ended the loss within two minutes.
- **The Firebat,** an N100 that runs only radiod, carries the policy meant for it: radiod's two cores at 3.2 GHz of 3.4,
  the other two capped at 1.4.  Yet all four read about 2.9 GHz.  The N100's four cores most likely share one clock, so a
  cap on two of them does little.  We have not confirmed that.
- **Guests** on a Proxmox host get whatever the host's hookscript sets: radiod's cores at 3.2 GHz, the rest capped at 1.4,
  which a busy Zen 3 core overrides to about 2.4 (its nominal clock).

So the same chip can supply a third as much, or nearly all of itself, depending on a setting.  Each card should list
the clock its client cores actually reach under its policy, measured with the work running.

No card yet says how much client traffic a machine tolerates before blocks garble.  That number matters most, and only
a bench test finds it.

## 5. The reserve: when do we call a machine full?

**The standard is zero loss with the full set of clients.**  Michael confirmed it on 2026-12-17, and Rob agreed on
2026-12-18: "zero loss is the goal."
Zero covers every stage where samples can vanish, listed below.  To pass, a station must run clean for seven days.  Michael set that as a starting point; we may lengthen it
once we see what seven days miss.

The other limits serve that one.  They are proposals, and Rob reads them the same way: reasonable starting points that
stand in for the one limit we cannot yet state, the memory traffic each machine tolerates.  They fit what we have seen on a handful of stations, and nobody
has tested them.  If a station meets them all and still loses data, the limits are wrong.

| Resource | Proposed limit | Why |
|---|---|---|
| Loss | zero, with the full set of clients | the standard, above |
| FFT | busy (p95) at or below 80 % of its core | memory may then slow it by a quarter before it falls behind.  A proxy: it already flags SIGMA (83), KPH2 (83) and N0AX-S (81) before anyone has counted a loss there, so re-tune it once garbled-block counts exist |
| Client CPUs, average | 60 % of the logical CPUs the clients may use | two logical CPUs share one core and do less than two |
| Client bursts | each cycle's work done in two thirds of its time | leaves room for a busy band |
| Client memory traffic | below the level that garbles blocks on that machine | unknown for every machine but AI6VN-1's |
| Memory | a third free | our 12 GB guests run with 4.4 to 5.6 GB available |
| Network | half the link | bursts and other traffic |

Only a counter can say whether a station loses data, and each stage of the chain needs its own.  The recorder's gap
count gives the sum at the end, but it never says where the samples went.  In December 2026 three faults each hid from
the counter we happened to watch (section 1.1).  The stages, from antenna to client:

- **USB:** radiod's failed, short and zero-filled transfers.  Every station counts them.
- **Garbled blocks inside radiod:** "FFT LATE" counts input blocks the front end overwrote before the FFT read them.
  ka9q-radio 5766ec5c carries it, so the whole fleet has it now.  These blocks still go out, carrying newer samples
  under an older block number.  So they cost correctness, not gaps, and need counting apart from gaps.  In six hours on
  2026-12-20 only W2NAF (384 episodes) and N0AX-S (126) reported any.  N0AX-S shows no gaps at all.
- **Sending:** the radiod machine's `Udp SndbufErrors` in `/proc/net/snmp`.  KFS-OMNI refused about 100,000 sends in
  ten minutes, before any packet left it.  B4 and KFS-NW count none.
- **The wire:** reassembly failures (`ReasmFails`, `ReasmTimeout`) on the receiving machine, and missed or dropped
  frames on the network cards at both ends.
- **Packets that never reach a client:** the kernel counts these for each socket, as drops in `/proc/net/udp`.  Nothing of
  ours reads them yet.  B2 shows why that matters.  After 82 days up, its kernel had counted 16.5 billion lost packets, and
  every check we run called it healthy.  On 2026-12-19 two sockets held all of it: hfdl-recorder's, about 156,000 a minute, and
  hf-timestd's, about 50,000.  Both receive queues sat full at about 100 MB, so the programs fell behind; the network
  did not.  hf-timestd logged gaps of up to 13.5 s.  The cause lay in the clock (section 4).  At 3.2 GHz both counts read
  zero.

One more counter names a cause rather than a stage: the kernel's memory stalls, `compact_stall`, `pgscan_direct` and
`thp_fault_fallback` in `/proc/vmstat`.  On W2NAF they ran at thousands a second while the recorder lost whole blocks,
and no stage counter above moved.  Two sister guests of the same size read zero.

**What reads these today.**  `sigmond-integrity` samples every machine once a minute, client-only ones included,
and keeps 30 days in `/var/lib/sigmond/integrity/`.  From v3.100 it counts loss stage by stage: USB, FFT and sending
on a receiver; the wire (reassembly failures, UDP errors, network-card drops) and each client's receive queue, by the
socket's owner, on a client machine.  From v3.105 it also counts the samples hf-timestd had to fill in.  It reads the compaction counters and CPU pressure as cause evidence.  Any
counter that moves makes an event with its likely causes.  Each hour it also records what the machine gets asked to
carry and what it has.  The heartbeat turns the hour's events into the `integrity` verdict, now part of the station's
headline, and `smd doctor loss` reports them by stage.  `docs/PACKET-LOSS-DIAGNOSTICS.md` says how to read them.
The gaps each client logs remain uncounted, except hf-timestd's zero-fill: that waits for each client's
stream-quality snapshot (v3.101).  (Before v3.100, on W2NAF, the older sampler recorded the night's garbled blocks,
185 in the minute at 05:03Z, and about 2.5 s of memory stall per minute; nobody looked.)

**No loss goes unrecorded.**  Michael, 2026-12-20: "We want no data loss but know that some has and will occur.  If it
occurs we want to know that it did, where it did, why (so we can fix it), and document it ... We will not set a level of
loss below which we will take no action."  So no threshold waives a small loss.  Each loss becomes an event with its
stage, its cause or "cause unknown", and a record.  And the check runs per machine: it compares what we ask of that
machine, its channel list and clients, with what that machine can supply.  `sigmond-integrity` collects; `smd doctor`
reads its rows and explains them to an operator.

Where a station lacks a counter, write "not counted", never "none".  When the recorder's gaps exceed what the stage
counters explain, the loss sits in a stage we don't yet count.  Rob proposes going one step further: a station that
lacks a counter cannot pass the seven-day test at all, because "not counted" does not mean "clean".  That waits on
Michael.

**The rule against our own stations.**  Client average, divided by the CPUs the clients may use:

| Station | Client average, cores | CPUs for clients | Share | FFT busy | Verdict under the proposal |
|---|---|---|---|---|---|
| N8UR | 5.6 | 12 | 47 % | 63 % | fits on these two counts |
| B4 | 6.7 | 12 | 56 % | 64 % | fits, nearly full |
| KPH2 | 5.9 | 8 | 74 % | 82 % | over on both |

KPH2 does run out of CPU for the first ten seconds or so of most minutes.  The rule at least points at the right station.
We don't know whether KPH2 loses blocks.

The FFT limit reads a busy share over minutes, and that misses short bursts.  W2NAF's FFT averaged 55 % of its core
and still fell behind at the start of every minute.  Radiod's own "FFT margin" line reports the worst lag in each
minute, against the limit the input ring allows.  That reading answers the real question, so it should replace the
busy share once every station logs it.

## 6. The six questions, worked

### 6.1 How the planner answers

[capacity/planner.py](capacity/planner.py) needs four kinds of file, all in `docs/capacity/`:

- `cards.toml`: one card a machine.  It gives the logical CPUs, the memory, the network card, the clock the clients
  actually get, and radiod's FFT as read on that machine (section 4).  A card that holds an estimate, not a reading,
  lists the key under `assumed`.
- `clients.toml`: what each client costs (section 3), the streams it takes (section 2.3), and whether it runs steadily
  or in cycles.
- `sites/*.toml`: an arrangement we run.  It lists the machines, each radiod and its machine, each client instance with
  its machine and the radiod that feeds it, and the networks.  Today: `b4`, `w2naf`, `firebat-b2`, `ac0g` and `kfs`,
  read from the stations, and `dasi2-kit-base` and `dasi2-kit-addon`, proposed (section 6.7).
- `work/*.toml`: work we want, with no machines named, for the second kind of question.

Every number travels as a range, lowest to highest, because most of our readings come as ranges.  Each check compares
its range with a limit from section 5 and gives one of four answers:

- **ok:** the whole range meets the limit.
- **over:** none of it does.
- **can't tell:** the limit falls inside the range.
- **not measured:** a reading the check needs does not exist.  The planner names the missing reading and never guesses
  one.  So its "not measured" answers make a list of what to measure next (section 6.5).

A `*` marks a check that rests on an estimate a card lists as assumed.

What it checks:

| Where | Check | Limit (section 5) | How the planner computes it |
|---|---|---|---|
| each radiod | FFT, p95 | 80 % of a core | the card's reading, scaled by the sample rate, plus the card's contention for each GB/s of client traffic beyond the card's reference |
| each radiod beside a cycle client | FFT in the minute burst | 100 % of a core | the card's average, times how much the burst slows each block on that card |
| each radiod | channel work | 1 core | 0.2 % to 0.9 % of a core for each channel it serves, wherever its clients run |
| each machine | client CPU, average | 60 % | each client's cores at the clock measured for it, scaled to this machine's client clock |
| each machine | client CPU, deadlines | 100 % | steady clients at their busy second, plus each cycle's work done in two thirds of the cycle |
| each machine | memory | two thirds used | the clients' memory plus radiod's |
| each machine | link in, link out | half the link | the bytes on the wire of each stream that crosses (section 2.3) |
| each machine | packets in, packets out | none measured yet | reported, not judged |
| each network | packet fits the MTU | radiod's 1,480-byte packets | a smaller MTU splits each packet in two (KFS) |
| each client machine | a path to its radiod | some network carries the multicast | `igmp` or `flood`; `none` fails |
| each machine | hf-timestd metrology beside its recorder | same machine | metrology reads the recorder's files |

Three rules keep the model honest about what it knows:

- **sigmond's own timers belong to every card's reading.**  They ran during each FFT sample, so they add no traffic
  beyond the card's reference.
- **A Proxmox guest keeps no CPU for the system**, because its host keeps a core of its own outside the guest.  Bare
  metal keeps one.  Each radiod takes two logical CPUs, one physical core.
- **A client's cost scales with its clock.**  A client measured at 2.75 GHz needs twice the cores at 1.375 GHz
  (section 2.4).

Four commands ask the questions, run from `docs/capacity/`:

```
python3 planner.py check sites/ac0g.toml                       # the site as written: does it hold?
python3 planner.py fit SITE --machine M --radiod R --candidates psk-recorder,wspr-recorder,...
                                                               # this machine: which client sets fit?
python3 planner.py place SITE --machines B4,B2 --clients-to-move psk-recorder@B4,...
                                                               # these machines: where should each client run?
python3 planner.py size work/one-radio-full-set.toml           # this work: which machines, cheapest first?
```

`tests/test_capacity_planner.py` holds the rules as tests.

### 6.2 One machine: radiod and its clients

**Given the machine.**  `check sites/b4.toml` reads, for B4 with the full set:

| Check | Range | Answer |
|---|---|---|
| client CPU, average | 37–57 % of 12 CPUs | ok* |
| client CPU, deadlines | 59–88 % | ok* |
| memory | 49–69 % | can't tell |
| FFT, p95 | 60–67 % | ok* |
| FFT in the minute burst | 52–108 % | can't tell |

`fit` asks which sets of clients fit beside radiod on B4.  Only the steady clients pass outright: hf-timestd, hfdl-recorder
and chirp-recorder.  Add any cycle client and the answer becomes "can't tell", because of one number: how much the minute
burst slows radiod's FFT on that machine.  W2NAF, with the same chip and nearly the same set, doubles its time per block
for six seconds a minute and falls behind (section 8).  B4 does not.  Its card therefore carries a factor of 1 to 2, and
the range straddles the limit.  `check sites/w2naf.toml` fails on that check alone (110 %), but only because W2NAF's card
holds W2NAF's own reading.  The planner cannot yet predict which 5825U will double.

So for one machine the planner can answer for the steady clients now.  For the decoders it needs the burst factor of
each machine, which only the bench test in [CAPACITY-MEASUREMENT-PLAN.md](CAPACITY-MEASUREMENT-PLAN.md) can supply.

**Given the work.**  `size work/one-radio-full-set.toml`, shape "one":

| Machine | Price | Answer |
|---|---|---|
| 5825U | $260 – $400 | can't tell: the minute burst |
| 7735HS | $300 – $430 | not measured: no FFT reading of any kind |
| 8745HS | $370 – $760 | not measured: its FFT reading exists (W0WWV), but not how clients slow it |

No single machine answers "yes" yet.  The 8745HS may well hold: its FFT uses 32 % of a core where the 5825U uses 53 %.
But no reading says how its clients slow it.

### 6.3 A receiver machine and client machines

**Given the machines.**  `check sites/firebat-b2.toml` passes, the only one of our arrangements that does:

| Machine | Check | Range | Answer |
|---|---|---|---|
| Firebat | FFT, p95 | 79 % | ok, by one point |
| Firebat | link out | 96 Mb/s, 10 % of a gigabit port; 8,800 packets a second | ok |
| B2 | client CPU, average | 17–26 % of 15 CPUs | ok* |
| B2 | client CPU, deadlines | 26–40 % | ok* |
| shack LAN | packet fits the MTU | 1,480 of 1,500 bytes | ok |

The Firebat has run that way since 2026-12-18 with no block overwritten, and B2's clients have counted no network loss
since its clock cap rose (section 5).  The planner agrees with what we see.  Two things deserve watching.  The Firebat's
FFT sits one point under the limit.  And nobody has measured how many packets a second either end can take, so the
planner reports the 8,800 without judging them.

**Given the work.**  `size work/one-radio-full-set.toml`, shape "split", cheapest first:

| Receiver | Clients | Price, with an $80–95 switch | Answer |
|---|---|---|---|
| N100 | 5825U | $510 – $725 | pass |
| 5825U | 5825U | $600 – $895 | pass |
| N100 | 8745HS | $620 – $1,085 | pass |

The split passes where one machine can't tell.  It moves the decoders' minute burst away from radiod.

### 6.4 A site with several radios

**AC0G, given the machines.**  `check sites/ac0g.toml` covers all five machines on the shack LAN:

- **B1 and the Firebat run radiod alone, and pass.**  B1's FFT reads 65 % at p95.  B1 sends 114 Mb/s and 10,500 packets a
  second; the Firebat sends 96 Mb/s and 8,800 packets a second.
- **B2 carries the clients of both radios.**  It takes in 210 Mb/s and 19,300 packets a second, a fifth of its port.  Its
  clients' average reads 38–62 % of 15 CPUs, so the planner can't tell.  Its deadlines read 59–95 %: ok, but close.
  B2 holds room for little more.
- **B4 and SIGMA each run everything on one machine.**  Each reads "can't tell": B4 on memory and the minute burst, SIGMA
  on its FFT (55–94 % at p95; it already reads 83 %).

`place` then asks where B4's decoders could go, on B4 or B2:

| Moves | What changes |
|---|---|
| none | B4: memory and burst can't tell; B2: average can't tell |
| wspr-recorder to B2 | B4's memory becomes ok (0.9 GB less); the rest stays |
| psk, wspr, codar and meteor to B2 | B4's burst still can't tell; B2's deadlines reach 77–125 %, can't tell |

The last row teaches the most.  Even with every decoder gone, hf-timestd's minute work keeps B4's burst in doubt.  Its
metrology runs once a minute beside radiod and must stay beside its recorder.  And B2 has no room for B4's decoders.
So a third client machine, or a 5825U in B2's place, would serve AC0G better than any shuffle among the machines it has.

**KFS, given the machines.**  `check sites/kfs.toml` fails, and on the network first: the radionet's MTU of 1,450 bytes
splits every one of radiod's 1,480-byte packets in two.  That matches what we measured on 2026-12-20 (section 1.1).
With an MTU of 1,500 or more, the site reads "can't tell" instead.  NW's clients (45–72 % average) and MAIN's (43–67 %,
memory 44–70 %) stand near their limits.  Both rest on clocks the cards assume, so the next readings belong to KFS's
client clocks.

**Given the work: two radios, each with the full set.**  `size work/two-radios-full-sets.toml`:

| Shape | Machines | Price | Answer |
|---|---|---|---|
| shared receiver, two client machines | three 5825Us | $860 – $1,295 | pass* |
| a receiver each, two client machines | two N100s and two 5825Us | $940 – $1,355 | pass |
| shared receiver, one client machine | an N100 and a 5825U | $510 – $725 | can't tell |

Read the first row with care.  It puts two radiods on one 5825U, and the 5825U card holds readings of one radiod only.
The planner counts the second radiod's memory traffic against the first, but it knows nothing about two RX888s on one
machine's USB.  B1 ran two radiods on a 5700U, and that reading needs recording before the first row means much.  The
second row rests on readings we have.

### 6.5 What the planner cannot answer yet

Each "not measured" and each "can't tell" points at a missing reading.  In order of how many answers each would settle:

1. **The minute-burst factor on each machine that carries radiod and decoders.**  It decides every one-machine question
   with a decoder.  B4 against W2NAF first: same chip, opposite results.
2. **Contention on the N100, the 5700U, the 8745HS and the 7735HS**: FFT points for each GB/s of client traffic.  Without
   it, no client may run beside radiod on those machines.
3. **Packets a second**, on radiod's send side and on a client machine's receive side.  Every split reports the number
   with nothing to judge it against.
4. **The clock the clients actually get on each guest**, and each client's cost in cycles rather than cores.  Most `*`
   marks come from here.
5. **Two radiods on one machine:** the second FFT's effect and the USB controllers.  B1 can supply both.
6. **hf-tec and SuperDARN**: no cost readings at all.

### 6.6 Should the receiver unit carry hf-timestd?

Michael asked on 2026-12-20 whether the base unit should hold radiod and hf-timestd together.  Then every radiod would
carry its own timing, and a client machine would never have to ask which hf-timestd speaks for the stream it takes.
GRAPE's decimation already runs in hamsci-physics (`grape-daily`).  It reads the IQ that hf-timestd's recorder writes to
`/var/lib/timestd/raw_buffer` on the same machine.

Today only the one-machine stations work that way.  On the split arrangements hf-timestd runs on the client machine:

- **B2** runs hf-timestd for B1A.  The Firebat runs none.
- **KFS-MAIN** runs hf-timestd for OMNI's radiod.  KFS-NW runs one for its own radiod.

Clients read the timing authority from one file on their own machine, `/run/hf-timestd/authority.json`.  On B2 that file
names B1A's radiod, yet half of B2's clients take the Firebat's streams.  chirp-recorder correctly declines T6 for the
Firebat's channels.  Whether hfdl-recorder applies B1A's timing to the Firebat's packets nobody has checked yet
(2026-12-20).  psk-recorder already keeps one authority file for each radiod in its spool
(`<spool>/<radiod_id>/timing-authority.json`), so a per-radiod form already exists.

The planner prices the unit, radiod with hf-timestd's recorder and metrology, on four receiver cards:

| Receiver | Client CPU, average | Deadlines | FFT | Answer |
|---|---|---|---|---|
| N100 | 114–190 % of the 1 CPU left | 175–284 % | not measured | over |
| 5700U (B1, clients at 1.4 GHz) | 26–47 % of 9 | 40–71 % | not measured: no contention reading | not measured |
| 5825U | 9–15 % of 13 | 14–23 % | p95 54–59 %; minute burst 52–108 % | can't tell |
| 8745HS | 9–15 % of 13 | 14–23 % | not measured | not measured |

Two things follow:

- **The unit needs a bigger receiver box.**  An N100 runs radiod alone and has no room for hf-timestd.  The unit needs a
  machine of the 5825U's class, with about two more cores and 2.4 GB of memory.
- **The unit brings the minute burst back beside radiod.**  Metrology works once a minute, so the receiver box again
  needs the burst factor that section 6.2 lacks.  The burst comes from metrology alone, though, not from every decoder.
  So the unit makes a smaller, cleaner bench case than a full one-machine station.

The binding it buys counts for more than the CPU it costs.  The planner can show the CPU; the binding is a design
decision.  If we take the unit, each radiod's authority must reach the client machines, for example published beside
radiod's status stream, so that no client reads a machine-wide file.

### 6.7 The DASI2 kit, with an add-on machine

Nathaniel wrote the DASI2 specification when the station ran five clients: hf-timestd, hamsci-physics (GRAPE),
wspr-recorder, psk-recorder and mag-recorder.  Since then we have added meteor-scatter, hfdl-recorder, chirp-recorder
(which replaces codar-sounder) and hf-tec, and SuperDARN will likely follow.  Short-lived test clients come and go as
well, such as the Costas-array and 40 m noise experiments.  Memory and storage prices have risen meanwhile (section 7),
and the grant's hardware budget did not foresee either change.

Michael proposed on 2026-12-20 that the kit keep the job its specification assumed.  A client-only machine beside it then
takes the clients added since.  That machine can be left out, or modest, or large, or provided by the host: a ham, or an
institution such as a school, a library or a museum.  This applies the second arrangement of section 1 to kits already
in the field.

**The kit, with the five clients of its specification.**  `sites/dasi2-kit-base.toml`, on a 5825U guest like B4's:

| Check | Range | Answer |
|---|---|---|
| client CPU, average | 23–39 % of 12 CPUs | ok* |
| client CPU, deadlines | 35–61 % | ok* |
| memory, 11.4 GB | 34–58 % | ok |
| FFT, p95 | 57–63 % | ok* |
| FFT in the minute burst | 52–108 % | can't tell |

Memory sets the kit's floor.  The model puts the five clients at 48–82 % of 8 GB, which it can't call, 32–55 % of
12 GB, and 24–41 % of 16 GB.  It omits the operating system and the disk cache.  (On B4 it read 49–69 % against 51–61 %
actually used, so the omission looks small.)  A kit that runs as a Proxmox guest also gives memory to its host.  So 12 GB
for the guest marks the floor for the specified job.

The minute burst belongs to the specified job, not to the clients added since.  WSPR and FT8/FT4 decodes and hf-timestd's
metrology all start work at the top of the minute, beside radiod.  So taking the later clients off the kit can't settle
that doubt.  Spreading the specified clients' work across the minute can, as we already did with jt9's decodes (see
"The numbers will move", below).

**The add-on, with the clients added since.**  `fit`, judging the add-on alone, fed by the kit's radiod:

| Add-on | Price | What fits of meteor scatter, HFDL, chirp (and CODAR until it retires) |
|---|---|---|
| none | $0 | the kit runs its specified job |
| N100, 16 GB | $170 – $230 | meteor scatter with HFDL, or meteor scatter with chirp; all three together reads "can't tell" |
| a host's desktop: 4 cores, 8 threads, 8 GB (example card `operator-desktop`) | $0 to the grant | all |
| 5825U, 16 GB | $260 – $400 | all, using 11–15 % of its client CPUs on average |

With meteor scatter, HFDL and chirp on a 5825U add-on, the kit sends it 82 Mb/s and 7,100 packets a second
(`sites/dasi2-kit-addon.toml`).

The add-on's spare room matters more than what fits today.  hf-tec and SuperDARN have no cost readings yet, and more
clients will follow.  A test client run on the add-on cannot touch radiod or the kit's timing, so experiments can come and
go without risk to the specified job.  For that reason the add-on should be sized for growth, and the kit for its
specification.

Four things the planner does not yet weigh:

- **The host's network.**  A school's or library's network may block multicast or flood it.  A short cable, or the
  kit's own small switch with IGMP snooping ($80 – $95, section 7), keeps the streams off the host's network
  altogether.  The site file says which: `multicast = "igmp"`, `"flood"` or `"none"`.
- **Storage.**  Stations write 25 to 100 GB a day (section 3), and nobody has split that by client.  Storage belongs on
  the cards and costs next.
- **Timing on the add-on.**  Its clients must take the kit's timing (section 6.6), not a file of their own.
- **Who looks after it.**  An add-on the host provides runs our software on hardware we don't choose.  Someone must
  read its numbers first, as we read the Firebat's, before we promise what it carries.

**The numbers will move.**  We keep improving the clients: fixing bugs, cutting their work, and spreading their peaks
across the minute so they don't all land at once, as we did with jt9's decodes.  Every cost in `clients.toml` and every
reading on a card is a snapshot of one code version on one date.  So:

- Record with each cost the code version and the date it was read (section 9, item 4).  The planner then re-answers every
  question the moment a number changes, with no further work.
- Read the minute-burst factor again after any change to when clients start their work.  The burst check depends on that
  factor alone.  The deadline check does not care when within the cycle the work falls.
- A new client, or a test client, starts as a row of "not measured".  The planner then names what to measure before
  anyone can say where it fits.

### 6.8 Adding a task

**"We want to add a task.  What will it take?"**  Section 2 answers most of this before anyone installs anything.  Take
all twelve HFDL bands on B4 in place of its five.  The channels rise from 949 to 1,391 kS/s.  The network carries 3.5 MB/s
and 2,600 packets a second more.  Radiod adds seven channels: about 1.4 % of a core if each costs what a 12 kS/s channel costs the N100, more if width matters.  Its forward
FFT does not change.  hfdl-recorder needs about 0.35 more cores at SIGMA's clock, from its measured 0.78 cores for each
MS/s.  Then check the result against the reserve in section 5, resource by resource.  A task with no measured client
cost, such as SuperDARN today, gets its radiod and network demand from the arithmetic and a "not measured" for the rest,
which tells us what to measure first.

**Looking ahead.**  Some day phase-engine may combine several receivers that share one clock.  Nothing here should stand
in its way, so write plans that count receivers rather than assume one, and that can place each on its own machine.

## 7. The options and what they cost

Every answer in section 6 names an option.  An option costs money to buy, power to run, and time to set up and keep
running.  This section prices the options for the three kinds of work, so that we can choose by job and by cost
together.

Prices come from US retail listings and deal trackers, read on 2026-12-18.  Many listings carry no date, and a few date
from 2025.  Prices move week to week, so treat them as a range, and price a real purchase again on the day.  The RX888, the GPSDO, the antenna and their cables cost the same in
every option, so they stay out.

**Memory has become the expensive part.**  A 32 GB kit of DDR5 laptop memory sold for about $410 to $590 in mid-December
2026, against $66 at its low in 2023.  The 8745HS machines we found, with 32 GB of DDR5 fitted, list for about what
their memory alone costs today; some of those listings date from 2025, so expect whole machines to follow memory up.
Buy machines with the memory we need already fitted, and avoid plans that depend on adding memory later.  Several cheaper machines solder their memory, which
rules out the memory-speed and channel tests of the bench plan on them.

| Machine | What it has | Price, new, with 16–32 GB and an SSD | What we know it does |
|---|---|---|---|
| Intel N100, 16 GB | 4 cores, 6 MB L3, one memory channel | $170 – $230; brand names to $500 | carries radiod alone: 71 % of a core, no garbled block in 24 h on the Firebat |
| Ryzen 7 5825U, 16–32 GB DDR4 | 8 cores, 16 MB L3, cache and traffic controls | $260 – $400 | carries radiod and most of the full set (B4, N8UR); losses not yet counted |
| Ryzen 7 7735HS, 16–24 GB DDR5 or LPDDR5 | 8 cores, 16 MB L3, no AVX-512 | $300 – $430 on sale | none of ours yet; AC1SN has a 7735U |
| Ryzen 7 8745HS, 32 GB DDR5 | 8 cores, 16 MB L3, AVX-512 | $370 – $760 | carries radiod at 32 % of a core with most of the set (W0WWV) |

**Network.**  Splitting the work needs a switch that sends each multicast stream only to the ports that ask for it
(IGMP snooping) and that keeps track of who asked (an IGMP querier).  Without both, a small switch floods every port with
every stream, or stops forwarding after a few minutes.  An eight-port switch with both costs about $80 to $95.  A site
that already has such a switch pays nothing more.  Our full sets use 10 to 16 MB/s, an eighth of a 1 Gb/s link, so
ordinary gigabit ports suffice.

**Power.**  A machine that draws 10 W more, all year, uses 88 kWh, about $16 at the 2026 US average of 18 cents a
kWh.  So power hardly moves the choice where the mains run freely.  It matters at a site on solar or batteries, and
there we should measure each machine at the wall rather than trust reviews: published figures put an N100 near 15 to
18 W under full load and gave none for the 5825U.

**Time.**  Two machines mean two systems to install, update and watch.  sigmond already installs a receiver-only machine
([operator/radiod-only.md](operator/radiod-only.md)), and one release updates both.  The real cost lies elsewhere: the
clients must keep time without sharing radiod's clock, and we have found two faults of that kind already.

The options for each kind of work, at today's prices:

| The work | One machine | Two machines |
|---|---|---|
| radiod alone | N100: $170 – $230 | not needed |
| radiod with hf-timestd and WSPR | 5825U: $260 – $400 | not needed |
| radiod with the full set | 5825U: $260 – $400, if the bench test shows room; 8745HS: $370 – $760 | N100 for radiod and 5825U for the clients, with a switch: $510 – $725 |
| several receivers (phase-engine, later) | one machine per receiver, or a larger one the bench has not tested | one small machine per receiver, one client machine, one switch |

What the table says so far:

- **The full set on one 5825U costs least, if it holds.**  Whether it holds at zero loss, nobody has counted.  If the bench
  test says no, the two-machine option costs about $250 to $325 more than one 5825U, a modest sum beside one lost day of
  data at a site that took a trip to install.  Nobody has yet put a price on such a day; Rob suggests we do.
- **AVX-512 buys room in the one place that cannot wait.**  The 8745HS needs about 40 % fewer FFT instructions than the
  5825U, for about $110 to $360 more.  Whether that room protects against client bursts, the bench test must show.  Rob
  adds: the 7735HS on sale ($300 to $430) overlaps the cheapest 8745HS ($370) but lacks AVX-512, so where the prices meet,
  the 8745HS needs about 40 % fewer FFT instructions for the same money.
- **A two-machine site makes the receiver box small and cheap.**  The N100 needs nothing else on board and draws little.
  The client machine needs cores and memory, and it may fall behind for a moment without losing a sample.

Sources, read 2026-12-18: N100 machines, [starryhope.com](https://www.starryhope.com/minipcs/processor/intel-processor-n100/)
and [minipc.sh](https://minipc.sh/processors/intel-n100); 5825U, [lowpi.com](https://lowpi.com/us/ryzen-7-5825u) and
retailer listings; 7735HS, [Slickdeals](https://slickdeals.net/f/20302983-firebat-a6-ryzen-7-7735hs-mini-pc-w-16gb-lpddr5-512gb-ssd-303-free-s-h)
and [Minisforum](https://store.minisforum.com/products/minisforum-um773-lite-mini-pc); 8745HS,
[Slickdeals](https://slickdeals.net/f/18907855-ebay-acemagic-mini-pc-amd-7-8745hs-32gb-ddr5-1tb-ssd-367-99) and
[Bosgame](https://www.bosgame.com/products/bosgame-m4-mini-pc-ryzen-7-8745hs-32gb-ddr5-1tb-ssd); memory,
[pricesniff.com](https://pricesniff.com/trackers/ram/32gb-ddr5-sodimm) and
[camelcamelcamel](https://camelcamelcamel.com/product/B0BLTDRRLF); switch, [CDW](https://www.cdw.com/product/tp-link-omada-8-port-gigabit-smart-switch/8104840)
and [a distributor's specifications](https://www.koaedi.com/tp-link-tl-sg2008-v3-jetstream-8-port-gigabit-smart-switch);
electricity, [EIA's Short-Term Energy Outlook](https://www.eia.gov/outlooks/steo/tables/pdf/SF02.pdf); N100 power,
[a self-hosting write-up](https://dev.to/selfhostingsh/intel-n100-mini-pc-the-self-hosters-best-friend-3mcf).

## 8. Placing work inside one machine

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

**The minute burst.**  Many decoders start their work at the top of the minute: WSPR every two minutes, FT8 every
fifteen seconds, and hf-timestd's minute processing.  On W2NAF on 2026-12-20, the
FFT thread used about 55 % of its core through most of a minute.  When wsprd and jt9 started at second 0, it ran at 100 %
for about six seconds, never blocked, and still fell 275 blocks behind.  It needed about twice the CPU per block while
the decoders ran.  The fence kept every other program off its core, so the extra time most likely went to waiting on the
shared cache and memory.  The fence cannot stop that.  The cache share and the memory traffic cap can, where the
hardware offers them.  So can staggering the decoders' start times, or moving them to another machine.

[PRODUCER-THREAT-MODEL.md](PRODUCER-THREAT-MODEL.md) explains the threats to radiod and what defends it now.

**Tune each machine for the work it carries.**  Every control above protects radiod, and most of them cost the clients
something.  Where radiod runs, that trade pays.  Where it does not, the same control only slows the clients, as B2's
clock showed.  When radiod moves off a machine, its protections should leave with it.  By the role a machine plays:

| Control | radiod only | clients only | both |
|---|---|---|---|
| Clock | radiod's cores fast; the rest may run slow | no cap, or a high one | radiod's cores fast; the clients' high enough for their deadlines |
| Reserved cores | radiod gets most of them | none | radiod's core, fenced |
| USB interrupts | kept off radiod's core | not relevant | kept off radiod's core |
| Network receive | light: radiod only sends | spread across cores, with receive buffers sized to the packets of section 2.3 | both |
| Cache share | radiod's | none | radiod's share reserved |
| Memory traffic cap | not needed | not needed | on the clients |
| Memory locked in RAM (radiod's mlockall, v3.99.1) | yes | not relevant | yes |

sigmond does not yet choose by role.  Section 9 lists what it should do.

## 9. What sigmond checks today, and what it should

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

I propose this order.  Item 2 exists in part (v3.100); the rest does not exist yet.

1. Agree on the rest of the limits in section 5.
2. Count loss at every stage (section 5).  v3.100 does this in `sigmond-integrity`: which client's socket dropped
   (`/proc/net/udp`), the reassembly failures, the compaction counters, and an hourly record of demand and supply.
   `smd doctor loss`, `smd align --verify` and the heartbeat read its rows and report every loss event, and the
   integrity verdict has joined the headline.  `docs/PACKET-LOSS-DIAGNOSTICS.md` explains the output.  Still open:
   the gaps every client logs (v3.101, each client's stream-quality snapshot), and judging each machine against its
   own demand.  The hamsci-ops ledger item `loss-accounting-per-stage` holds the plan.
3. Choose tuning by role (section 8).  The clock comes first: for v3.100, sigmond stops applying its default clock cap on
   a machine whose radiod it has disabled, and lifts a cap an earlier default left behind.  Written on main on
   2026-12-19, with tests.  The other controls follow.
4. Give each client a measured `costs.toml` that records cycles, or cores with the clock they ran at, and the code
   version.
5. Turn section 2 into the check's front half.  [capacity/demand.py](capacity/demand.py) already computes a station's
   radiod and network demand from its channel list.  sigmond can build that list from the station's own radiod and client
   configuration, or from a task someone proposes, and add each client's measured cost.
6. Run the bench test on machines we can spare, and finish their cards, with the clock their client cores reach.
7. Teach the check about bursts, memory traffic, memory and the network.  [capacity/planner.py](capacity/planner.py)
   (section 6) now does this for one site file at a time, from cards and costs kept by hand.  sigmond should build the
   site file from the stations themselves and use the same model at bring-up and in `smd doctor`.  Then an operator can
   ask "what if I add this client?" or "what if I move it to the next station?"
8. Compare each answer with the loss counters afterwards.  When they disagree, believe the counters and fix the table.

## 10. What we don't know

- How much client traffic each machine tolerates before blocks garble.
- Whether most stations lose blocks now.
- How much of W0WWV's lead comes from its memory, beyond what AVX-512 explains.
- Whether memory traffic or busy cores slow the FFT; they moved together everywhere we looked.
- What each client costs per channel, per band, and on a busy day.
- How the full set behaves when it receives its channels over a wire.
- Whether two logical CPUs on one core do 1.2 or 1.6 cores' worth of our decoding.
- What each of our machines draws at the wall.
- What a channel costs inside radiod, part by part.  Its FFT costs almost nothing (section 2.2); copying, threads and
  packets must account for the rest, in shares nobody has measured.
- How much each client spends on each packet it receives, apart from what it does with the samples.
- Whether the N100's four cores share one clock, as their readings suggest.
- How much the kernel's memory housekeeping couples clients to radiod.  Rob found some FFT input stalls caused by the
  kernel moving radiod's USB buffers to make room for large pages that Python clients asked for.  v3.99.1 locks radiod's
  memory and turns that housekeeping down.  The bench should log the kernel's page-migration and compaction counters
  beside memory traffic.  W2NAF agrees with Rob's finding.  With large pages on and its memory fragmented, it lost whole
  blocks; with them off, it lost none for an hour.  Every other guest runs large pages too, without loss, so we don't
  know how much fragmentation it takes.
- Why B4 carries the full set on a 5825U without falling behind while W2NAF and N0AX-S do not.  B4 has more memory
  (12.0 GB against 9.8), more free memory on its host, v3.99.1's locked memory, and its own bench tuning.  We don't know
  which of these matters.
- How much a dedicated receiver machine changes on the client side: whether the clients, freed of radiod, fit the
  machine that used to carry both.
- What hf-tec and SuperDARN will ask of radiod, the network and the clients.

## Where the numbers come from

Client costs, network and memory come from the report in hamsci-ops,
`reviews/2026-12-17-rx888-radiod-requirements/`, with its data.  The machine cards come from twelve passive readings, 2026-12-17 14:33Z to 2026-12-18 12:33Z, summarised in the same folder's
`data/arch-passive-24h.csv`.  The AI6VN-1 figures come from
Rob's tests of 2026-12-16.  Memory traffic on AMD comes from the hosts' own counters.

Section 2's arithmetic follows ka9q-radio 5766ec5c: `src/radio.c` for the block and FFT sizes, `src/defaults.h` for
the 20 ms block and overlap 5, and `src/audio.c` for the 1,440 bytes a packet.  B4's channel list came from its radiod,
read-only, at about 22:45Z on 2026-12-19 ([capacity/b4-channels-2026-12-19.json](capacity/b4-channels-2026-12-19.json),
with group labels in [capacity/b4-labels-2026-12-19.json](capacity/b4-labels-2026-12-19.json));
[capacity/demand.py](capacity/demand.py) produced section 2.3's table from it.  hfdl-recorder's cores on AC0G-ND and SIGMA
come from systemd's CPU accounting over 30 s on 2026-12-19, and B2's from its total CPU time over 17.8 h, ending
21:48Z.  B2's packet drops come from `/proc/net/udp`, two minutes a step, 21:41 to 22:19Z on 2026-12-19.  Rob's answers
come from the claude-bus: 20261218T221307Z, 20261218T221355Z and 20261219T044046Z.  Section 1.1's KFS, W2NAF and
N0AX-S figures come from read-only readings of `/proc/net/snmp`, `/proc/vmstat`, radiod's journal and
`/var/log/gap-hourly.tsv` on 2026-12-20, and W2NAF's from a one-hour test with large pages off, 05:14 to 06:15Z.  The
hamsci-ops ledger items `radionet-mtu-fragmentation`, `fleet-roll-v399` and `fft-late-minute-burst` hold the numbers.

## Lessons and course check consulted

From hamsci-ops `lessons/`:

- A setting no code reads (fault class 15): the only data files this page adds, B4's channel list and its labels, feed
  `capacity/demand.py`, which reads both.
- Success claimed without proof (fault classes 6 and 7): "not counted" never becomes "no loss".
- Course check 2026-12-15, D1 (memory budget), D2 (minute bursts) and D4 (load campaign): sections 3, 5 and 9 serve them.
