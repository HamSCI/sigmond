# When something is wrong

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond f3b0c6e on 2026-11-18 — whole page re-read; the disk section rechecked against `smd storage --help` and hf-timestd's ledger gate. Earlier: sigmond 5554c6e on 2026-11-13 — verbs and flags against `smd <verb> --help`, the restart table against etc/catalog.toml, doctor findings against sdr_events.py, console-panel lines against sigmond-appliance, disk numbers against hf-timestd b7f5a56; sample outputs dated 2026-08 not re-run. Routing passages: sigmond 37c46f1 on 2026-11-13 — every spot goes to wsprdaemon.org, checked against uniform_routing.py, uploader_manifest.apply_proxying, upload.py, bin/smd `watch uploads` and wspr-recorder's hs_uploader_shim.py. Earlier: sigmond 913bfed on 2026-10-23 — sink words checked against commands/sink.py and commands/config.py (sink control step 2b part 2); earlier, at 16f47bc on 2026-10-11: the console panel's bring-up and guest-agent lines checked against sigmond-appliance 68e966a (`firstboot-v3.sh`) and `bin/sigmond-firstrun-bringup`; earlier checks, at 007bf72 on 2026-10-10: remote-access words, the addresses the host relays and the keyboard note checked against commands/remote.py, the wizard's switch and the appliance's console panel and split console; sink words checked at 58fb909 against commands/sink.py and commands/config.py
> **Amended 2026-09-02** (not re-walked): the SDR sentinel was retired, so a
> re-seated RX888 is now brought back with `smd status` + `smd adopt`, not by
> waiting two minutes.
> **Amended 2026-10-30** (not re-walked): added the symptom "Two RX888s, and
> the antennas may be swapped", the `smd admin sdr list` / `identify` walk.
> **Amended 2026-10-31** (not re-walked): added the step "Renaming a radiod
> instance" to that symptom, `smd admin radiod rename` and `describe`; its
> port-map, history and exit-code sentences rechecked against the handler.
> **Canonical for:** symptom-first troubleshooting of an appliance station

Start with the symptom you can actually see, not with a theory. Every section
below follows the same four beats — **likely causes**, most common first;
**what to check**, with what good and bad look like; **what to do**; and **when
to stop and ask**. That last beat is the important one: this station belongs to
a fleet, somebody is paying attention to it, and a false alarm costs far less
than a week of lost science.

Words you don't recognise are in the [glossary](glossary.md). What *healthy*
looks like — and which ✗ and ⚠ marks are normal — is
[day-2.md](day-2.md); this page assumes you have read it and something still
looks wrong.

Every command is tagged `[VM]` or `[host]` on the line above it, so a whole
block is safe to copy. Nearly all are `[VM]` — the [decoder VM](glossary.md),
which you reach with `ssh -p 2222 hamsci@<host address>`
([two machines in one box](README.md#two-machines-in-one-box)). The console panel
prints that address for your station.

---

## First, the 2-minute triage

Do these four before anything else. They are all read-only — nothing here
changes your station.

`[VM]` — on the decoder VM:

```bash
smd status
smd doctor
df -h /
```

Then, from any computer on your network, open the live receiver page:
`http://<host address>:8081`.

Read them in this order:

| What you saw | Go to |
|---|---|
| `radiod@<designator>.service` is **not** `active` | [RX888 not found, or the waterfall is blank](#rx888-not-found-or-the-waterfall-is-blank) |
| `mag-recorder.service` says `failed` | [Magnetometer flat line, or mag-recorder says failed](#magnetometer-flat-line-or-mag-recorder-says-failed) — start there even with no power cut; on a station with no RM3100 this is the normal state |
| Any **other** unit says `failed` | [After a power cut everything is back except one client](#after-a-power-cut-everything-is-back-except-one-client) — that is the general "one unit is down" tree, whether or not you lost power |
| `df -h /` is 80 % or more | [Disk filling up](#disk-filling-up) |
| The waterfall is blank or empty | [RX888 not found, or the waterfall is blank](#rx888-not-found-or-the-waterfall-is-blank) |
| `smd doctor` names `sdr-lost`, `sdr-needs-replug`, `sdr-down-long`, `sdr-flapping`, `sdr-recovered` or `sdr-record-unreadable` | [RX888 not found, or the waterfall is blank](#rx888-not-found-or-the-waterfall-is-blank) |
| No page loads at all | [Web pages don't load but ssh works](#web-pages-dont-load-but-ssh-works) |
| It all looks fine but no data is arriving upstream | [No spots on wsprnet](#no-spots-on-wsprnet) |

**Everything else on that output is probably normal.** A handful of ✗ and ⚠
marks appear on a perfectly healthy station, and
[day-2.md's annotated `smd status`](day-2.md#1-smd-status--is-everything-running)
explains each one line by line. Do not chase the `OFFSET VIOLATION` lines, the
`N pinned process(es) overlap radiod cores` warning, or the
`━━━ PSWS upload not finished ━━━` block on their own — all three are known,
tracked, and true on healthy stations.

### One thing to know before you type anything that changes the station

**Never write `sudo smd`.** `smd` refuses to run that way, on purpose, and tells
you so:

```text
don't run smd under sudo — it elevates itself when a verb needs root.
```

The verbs that change the station — `start`, `stop`, `restart`, `reload` — call
for root themselves and re-run the whole command under `sudo` for you (source:
`bin/smd`, the top-of-`main` guard and `_need_root()`, which re-execs
`sudo -- env SIGMOND_ALLOW_SUDO=1 smd <same arguments>`). **Logged in as
`hamsci`, that is silent — you are not asked for a password**, because the
appliance image gives `hamsci` passwordless sudo
(`hamsci ALL=(ALL) NOPASSWD:ALL` in `/etc/sudoers.d/hamsci`, written by
`sigmond-appliance/provision-components.sh`).

So the shape is always:

`[VM]` — on the decoder VM:

```bash
smd restart mag-recorder
```

`smd restart` takes component names, or the word `all`, and defaults to
everything enabled (`smd restart --help`, read live on AC0G/B4 2026-08-23).
The names it accepts are the ones in the **NAME** column of
`smd component list`.

### Restarting one client is often not one client

**`smd restart <name>` restarts that component *and everything it declares it
needs*.** Before it resolves a single unit it walks the dependency graph —
`_expand_requires_closure`, called from `cmd_restart` in `bin/smd` — and
restarts the dependencies **first**. For most names on this station the
dependency is the radio itself, so "restart the FT8 recorder" is really
"restart the radio, then the FT8 recorder", and every *other* recorder is left
running against a radio that just went away — which is exactly the stale-anchor
fault [Spots stopped](#spots-stopped-were-fine-before) is about.

Here is the split, read from `etc/catalog.toml` (`requires =` on each
`[client.<name>]` block; `kind = "library"` entries are skipped by the walk, so
they cost nothing):

| Name | `requires =` | What a restart actually touches |
|---|---|---|
| `mag-recorder` | `["hs-uploader", "hamsci-dsp"]` — both `kind = "library"` | **Cheap.** Just the magnetometer |
| `gpsdo-monitor` | `[]` | **Cheap.** Just the GPSDO reader |
| `igmp-querier` | `[]` | **Cheap.** Just the querier |
| `gmag-webui` | `["mag-recorder"]` | Cheap, but **drags `mag-recorder` with it** |
| `wspr-recorder` | `["ka9q-python", "ka9q-radio"]` | ⛔ **Bounces the radio for the whole station** |
| `psk-recorder` | `["ka9q-python", "ka9q-radio"]` | ⛔ **Bounces the radio** |
| `meteor-scatter` | `["ka9q-python", "ka9q-radio"]` | ⛔ **Bounces the radio** |
| `hfdl-recorder` | `["ka9q-python", "ka9q-radio", "hamsci-dsp"]` | ⛔ **Bounces the radio** |
| `codar-sounder` | `["ka9q-python", "ka9q-radio"]` | ⛔ **Bounces the radio** |
| `hf-timestd` | `["ka9q-python", "ka9q-radio"]` | ⛔ **Bounces the radio** *and* restarts the whole metrology stack |
| `ka9q-web` | `["ka9q-radio"]` | ⛔ **Bounces the radio**, to restart a web page |
| `ka9q-radio` | (it *is* the radio; `kind = "server"`, topology alias `radiod`) | ⛔ **Bounces the radio** |

**So, before you restart anything, look up its row.**

- A **cheap** name: go ahead.
- A **radio-bouncing** name: `smd` will order the radio first, but it does
  **not** wait for the radio to settle, and it does **not** re-anchor the
  recorders you did not name. Either restart everything in one go — `[VM]`:

  ```bash
  smd restart all
  ```

  which costs one bounce and brings every recorder back against the same fresh
  radio — or restart the one name and then **watch the other recorders**, and
  expect to restart them too when their spots stop.

⚠ **A radio bounce is not free for timing.** `hf-timestd`'s metrology needs
minutes to re-settle afterwards, so a station's timing numbers will look worse
for a while and that is the restart, not a fault. Give it ten minutes before
reading the judge summary in `smd status`
([day-2.md](day-2.md#1-smd-status--is-everything-running)); a timing-stack
restart has been observed to inflate the station's stability figures several-fold
for about three minutes.

> **If it answers that your account may not use sudo, tell your fleet admin.**
> That is a provisioning problem on the station, not something to work around.

---

## Symptoms

### No spots on wsprnet

**Likely causes, most common first**

1. **Not enough time, or the wrong search.** Rows appear about fifteen minutes
   after the station is up and its station sink switch reads `upload`, and you
   must search the **Reporter** field with your
   [reporter ID](glossary.md) (`AC0G/B4`), not your bare callsign
   ([registration.md §6](registration.md#6-confirming-everything-flows)).
2. **You are searching the wrong identity.** The reporter ID is whatever the
   wizard recorded, which may not be what you remember typing.
3. **The station sink switch holds uploads back.** A new station starts at `off`
   until someone runs `smd sink upload`. A station with no antenna, or one still
   under construction, stays out of the public databases on purpose.
4. **wsprdaemon.org has not forwarded them.** Your station does not post to
   wsprnet itself. It sends its spots to wsprdaemon.org, which forwards them to
   wsprnet under your reporter ID. For now the server forwards only the spots
   your station marks for forwarding; sigmond sets that mark, and a change on
   the server will drop the need for it. You cannot see the server side from
   the station; your fleet admin can.
5. **Nothing is being decoded at all** — which is a different problem, and a
   bigger one.
6. **Propagation.** An hour with no spots is weather. A week with zero is a
   fault ([day-2.md §2](day-2.md#2-are-your-spots-arriving)).

**What to check**

Check three things, in this order: that your station sends its upload, that
wsprdaemon.org receives it, and that wsprdaemon.org forwards it. You can check
only the first from the station. Start there — `[VM]`:

```bash
smd watch uploads
```

It follows the uploader until you press Ctrl-C; it changes nothing. There are
**three** answers:

| What you see | What it means |
|---|---|
| One line per two-minute cycle, e.g. `[21:48:05] cycle 21:48   wsprnet    0   wsprdaemon  199   ft8  312   ft4    0   tar 12.3kB` | *Good.* The station is shipping to wsprdaemon.org. The `wsprnet` count always reads 0: wspr-recorder posts nothing to wsprnet itself, and wsprdaemon.org forwards your spots there. |
| **Nothing printed at all** for more than five minutes | Nothing is reaching the uploader; the problem is upstream of uploading. |
| It **returns immediately** with `✗ uploads-watch: no active uploader on this host (wspr-uploader.service, wspr-recorder@*, psk-recorder@*, wd-upload-hs@* all inactive).` | The spot recorders and uploaders are **not running on this station** — usually because they were deliberately switched off (no antenna, or a station still being built). This is DASI002's answer, and it is correct there. Nothing has failed and there is nothing to Ctrl-C. |

That third answer is the one most likely to be mistaken for a crash. Confirm it
with the next two commands: if `smd sink status` says
`site sink: off`, `site sink: fill` or `site sink: hold (legacy)`, or `smd component list` shows `wspr-recorder` and
`psk-recorder` at LIFECYCLE `binary, on PATH` rather than `enabled, running`,
then this station is not meant to be uploading spots
([registration.md → *when it says "no active uploader"*](registration.md#when-it-says-no-active-uploader);
[day-2.md → *Installed, enabled, shown*](day-2.md#installed-enabled-shown)).
If `smd sink status` says `site sink: upload` and you still get it, that is a real finding for your
fleet admin. The four unit names it lists are internal plumbing and appear
nowhere else in these pages — [docs-gap ledger row 27](../contributor/docs-gap-ledger.md).

Then confirm which identity you should be searching — `[VM]`:

```bash
smd admin instance list
```

The **REPORTER ID** column is the answer (b4 prints `AC0G/B4` for
`wspr-recorder`, `psk-recorder` and `meteor-scatter`, live 2026-08-23). The same
value is in `/etc/sigmond/site-profile.toml` under `[reporters] reporter_id`.

Then check the station sink switch — `[VM]`:

```bash
smd sink status
```

*Good:* `✓ site sink: upload (store and send)`. *Silent on purpose:*
`⚠ site sink: hold (legacy) — stores for a while and sends no data; … — no HF antenna; no PSWS station/instrument ids`,
DASI002's answer and correct for that station. A new station answers
`⚠ site sink: off — no data ships and no backlog builds — new station: …` until
someone checks it and runs `smd sink upload`.

On a station with the sink switch files (sink control step 2b part 2) the same
answers read `⚠ site sink: fill (store and send nothing); set … by … — <reason>`
and `⚠ site sink: off (nothing ships and nothing new is stored for upload); set …
by … — new station: …`. A line such as `psk-recorder: its file reads fill;
effective fill, set by its own switch` means that one client sends nothing, even
while the station sink switch reads `upload`.

**What to do**

- Cycles printing with a `wsprdaemon` count above 0 → your station is healthy
  and shipping. Search the reporter ID `smd admin instance list` printed. If
  that finds nothing after an hour, the spots stop somewhere past the station:
  at wsprdaemon.org's receipt or at its forwarding (cause 4). Ask your fleet
  admin.
- Nothing printed at all → the problem is upstream of uploading. Go to
  [Spots stopped](#spots-stopped-were-fine-before). (Only if it **sat there**
  silently. An *immediate* `✗ … no active uploader on this host` is the third
  row of the table above, and does not belong on that path.)
- `site sink: off` with the reason `new station: …` → nobody has raised the switch
  since the install. Check the station
  ([INSTALL.md §9](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#9-fifteen-minutes-later--check-its-alive)),
  then run `smd sink upload`. It refuses while GRAPE or the magnetometer
  packages a day (about 01:00 to 05:00 UTC); run it again when that finishes.
- `site sink: off`, `site sink: fill` or `site sink: hold (legacy)` with any other reason →
  **do not change it yourself.** Somebody set it for a reason
  ([registration.md §6](registration.md#6-confirming-everything-flows)).
  Ask your [fleet admin](glossary.md).

**When to stop and ask**

`site sink: upload`, `radiod` active, signals visible on the waterfall, cycles
printing with real `wsprdaemon` counts — and still nothing on wsprnet an hour
later. That combination is not something you can fix from the station: ask
your fleet admin whether wsprdaemon.org received your cycles and forwarded
them.

---

### Nothing on pskreporter

**Likely causes, most common first**

1. **You searched yourself as a transmitter.** This is the answer far more often
   than anything else. A station working perfectly shows nothing at all when you
   look it up as a sender; you have to look yourself up as the **receiver**
   (sometimes labelled *monitor*)
   ([registration.md §3](registration.md#3-pskreporterinfo--nothing-to-register)).
   It cost one of our sites an afternoon.
2. **You searched one name only.** Which name pskreporter shows, the bare
   callsign `AC0G` or the full reporter ID `AC0G/B4`, is not settled yet;
   we are confirming it with the owner of the wsprdaemon.org server. Search
   for both (same section).
3. **`psk-recorder` is not enabled on this station at all.** If `smd status`
   shows **no `psk-recorder:` block**, the client is installed but switched off
   — the same case as the wsprnet section's third outcome. Confirm with
   `smd component list` (LIFECYCLE `binary, on PATH` or `configured` rather than
   `enabled, running`) and `smd sink status`; if it says `site sink: off`,
   `site sink: fill` or `site sink: hold (legacy)`, this station does not report FT8/FT4 on purpose and
   there is nothing to fix
   ([day-2.md → *Installed, enabled, shown*](day-2.md#installed-enabled-shown)).
4. **`psk-recorder` is enabled but not running.**
5. **No wspr-recorder carries the spots.** Your FT8/FT4 and MSK144 spots leave
   the station inside wspr-recorder's upload to wsprdaemon.org. A station that
   runs psk-recorder or meteor-scatter without wspr-recorder has nothing to
   carry them.
6. **wsprdaemon.org has not forwarded them.** Your station does not post to
   pskreporter itself; wsprdaemon.org forwards your spots. For now the server
   forwards only the spots your station marks for forwarding, and sigmond sets
   that mark. Only your fleet admin can see the server side.
7. **Nothing is being decoded** — see [Spots stopped](#spots-stopped-were-fine-before).

**What to check**

Check three things, in this order: that your station sends its upload, that
wsprdaemon.org receives it, and that wsprdaemon.org forwards it. You can check
only the first from the station. `[VM]`:

```bash
smd watch uploads
```

The `ft8` and `ft4` counts on each WSPR cycle line are the FT8 and FT4 spots
that left in that cycle's upload to wsprdaemon.org. *Good* is a non-zero
`ft8`. A line that starts `PSKReporter` comes from a psk-recorder that still
posts to pskreporter itself; a station on the wsprdaemon.org route prints none.

Then ask sigmond whether each psk-recorder and meteor-scatter instance sends
via wsprdaemon.org. This changes nothing — `[VM]`:

```bash
smd admin uploader routing
```

*Good:* `routing: N instance(s) already deliver via wsprdaemon.org`. A line
`routing: ERROR … no wspr-recorder is enabled to carry its spots` is cause 5.
A line `routing: would set …` names an instance still on an older route; the
next `smd sink upload` or `smd update --apply` moves it. A line
`routing: left alone … its sink reads below upload` means the sink switch
holds that client back on purpose.

Then `[VM]`:

```bash
smd status
```

*Good:* `✓ psk-recorder@<designator>.service: active`. *Bad:* the unit is there
and `failed` — that is cause 4. **No `psk-recorder:` block at all** is cause 3,
not a fault: the client is installed and switched off, and no amount of
searching pskreporter will find a station that is not reporting.

**What to do**

Search pskreporter again as the **receiver**, under both `AC0G` and
`AC0G/B4`. If
the `ft8` counts are moving, your station is doing its job; the rest happens
at wsprdaemon.org.

**When to stop and ask**

`ft8` counts at zero for an hour while the waterfall shows signals and
`psk-recorder` is active. Or counts moving, the routing check clean, and still
nothing on pskreporter after an hour: ask your fleet admin whether
wsprdaemon.org received your cycles and forwarded them.

> **Don't poll pskreporter's query API** in a script — it is rate-limited and a
> loop will get you blocked ([registration.md §3](registration.md#3-pskreporterinfo--nothing-to-register)).

---

### Spots stopped (were fine before)

This is the most interesting failure on the station, because it has a specific
mechanism and the station usually repairs it without you.

**Likely causes, most common first**

1. **A stale time anchor.** `psk-recorder` works out the mapping between the
   radio's stream clock and wall-clock **once, when it starts**. If `radiod`
   restarts, or the [RX888](glossary.md) glitches its sample rate, that mapping
   silently becomes wrong: the decoder keeps running, the audio keeps arriving,
   and FT8/FT4 output collapses to zero without a single error message. WSPR
   usually rides through the same event, because it re-correlates continuously
   and its two-minute window tolerates seconds of error (source:
   `bin/sigmond-timing-watchdog`, module docstring; diagnosed on AC0G/B4
   2026-06-02).
2. **The band died.** Propagation, not you.
3. **`radiod` itself stopped** — then nothing works, not just spots.
4. **The antenna or its coax.**
5. **The station sink switch holds uploads back** — see [No spots on wsprnet](#no-spots-on-wsprnet).
6. **A recorder runs, but topology leaves it off.** `smd doctor` then prints a
   `client-outside-topology` warning. See the note under *What to do* below.

**What to check**

`[VM]`:

```bash
smd status
```

*Good:* `✓ radiod@<designator>.service: active`, and every recorder ✓. If
`radiod` is not active, everything else on this page is downstream of that —
go to [RX888 not found](#rx888-not-found-or-the-waterfall-is-blank).

Then look at the live receiver page (`http://<host address>:8081`). A waterfall
with bright horizontal traces means the antenna and the radio are fine and the
problem is in a decoder ([day-2.md, the four windows](day-2.md#the-four-windows)).

**What to do**

**Wait five minutes first.** Two watchdogs run on their own and this is exactly
what they are for: `sigmond-timing-watchdog.timer` fires every 90 seconds and
restarts a recorder whose anchor has gone stale, and
`sigmond-radiod-watchdog.timer` every two minutes (both enabled on b4, live
2026-08-23). The timing watchdog **will not act on a genuinely dead band**: its
catastrophic detector needs either a peer receiver that *is* decoding or a real
RX888 sample-rate glitch in the log before it restarts anything. Its second,
drift detector does work on a station with no peers — it gates on the FT8
dt-centre against true UTC instead (`TWD_DT_ABS_SEC`, 2.5 s, plus a
persistent-moderate gate at 1.5 s held for four consecutive runs) — so a
single-receiver station is covered too (source: `bin/sigmond-timing-watchdog`).

If it is still dead after five minutes and `radiod` is active, the thing to know
before you type anything is that **`smd restart psk-recorder` is not a narrow
action** — `psk-recorder` declares `requires = ["ka9q-python", "ka9q-radio"]`, so
it restarts the radio for the whole station first
([the table above](#restarting-one-client-is-often-not-one-client)). Restarting
one recorder that way stops the *others*' spots, because they are still holding
anchors against a radio that just went away — you would be spreading the fault
you are trying to fix.

So: since the radio is going to bounce anyway, bounce it **once** and bring
everything back against it — `[VM]`:

```bash
smd restart all
```

Recovery takes one or two decode cycles for the spot recorders, and about ten
minutes before the timing numbers mean anything again.

The one case where a single name is genuinely narrow is a **cheap** component —
`mag-recorder`, `gpsdo-monitor`, `igmp-querier` — where nothing else moves.

⚠ **Whatever you restart, the radio must come first and be allowed to settle.**
A recorder started against a restarting `radiod` picks up a bad anchor and you
will have manufactured this exact fault. `smd` does order the radio first, but
it does not wait for it — that warning is `smd update`'s own words, printed live
on b4 2026-08-23: *"radiod first, then the recorders once it is stable — a
recorder started against a restarting radiod picks up a bad anchor."*

**`smd doctor` says "client-outside-topology".** A recorder runs on this
station, but the station's topology list leaves it off. Sigmond then builds no
upload pipelines for it and holds its sink switch at `fill`, so it keeps its
data and sends none. The warning prints the fix: run `smd enable <client>`, then
`smd admin uploader manifest --write`.

**When to stop and ask**

You restarted once and it came back broken; or `radiod` will not stay active;
or spots stop again within the hour.

---

### Uploads pending and growing

**Read this before you act, because the usual answer is "nothing is wrong."**

Each client keeps what it will upload in its [sink](glossary.md), and
you can see its depth in the TUI's Resources screen (`smd tui`) or on the fleet
board your admin watches. A growing number there, with the **oldest** entry
frozen at a fixed age, is the *normal, healthy* shape for the wsprdaemon path —
not a stall. What ages those rows out is a **retention timer, not delivery**:
`sigmond-storage-trim-all.timer` fires every 15 minutes and trims each table to
its retention policy (its own unit comment, live on b4), and that is exactly
what pins the oldest entry at a fixed age. This has been mistaken for a dead
upload path on AC0G/B4 — 66,000 rows growing steadily with the oldest pinned at
precisely 24 hours, while the upstream collector had that station's spots
current to the minute (observed 2026-08-18).

Each table keeps rows for a fixed time (`lib/sigmond/storage_trim.py`), and an
environment variable on the trim unit overrides it:

| Table | Keeps | Override |
|---|---|---|
| `psk.spots` | 24 hours | `PSK_RETENTION_MIN` |
| `wspr.spots`, `wspr.noise` | 24 hours | `WSPR_RETENTION_MIN` |
| `superdarn.detections` | 30 days | `SUPERDARN_RETENTION_MIN` |
| `hfdl.spots` | 7 days | `HFDL_RETENTION_MIN` |
| `codar.spots` | 7 days | `CODAR_RETENTION_MIN` |

`hfdl.spots` goes nowhere: hfdl-recorder writes its decodes there for local use,
and no uploader reads them, so the trim alone bounds that table. At AC0G-ND,
about 14,000 rows a day arrive there.

`codar.spots` goes nowhere either. codar-sounder writes one row per peak there
beside the sigmondb rows that carry CODAR to wd30, and no uploader reads them.
At AB4EJ, about 6,000 rows a day arrive there.

**So: queue depth is not a delivery measure. Check the destination instead.**
Your spots have one destination, wsprdaemon.org, which forwards copies to
wsprnet and pskreporter; the GRAPE and magnetometer products go to PSWS. For
spots, check in order: the station's own upload (`smd watch uploads`), then
wsprdaemon.org's receipt, then its forwarding. Only the first shows from the
station; ask your fleet admin about the other two. (There is no one command
that answers "are my uploads being accepted?" across every destination — that
gap is row 8 of the [docs-gap ledger](../contributor/docs-gap-ledger.md).)

**Likely causes, most common first**

1. **Nothing** — the shape above.
2. **The station sink switch holds uploads back** (`fill` or `hold (legacy)` on a testbed or a station with no antenna).
3. **A real network outage.** Then *every* counter stops, not one queue.

**What to check**

`[VM]`, in this order:

```bash
smd sink status
smd watch uploads
```

*Good:* `✓ site sink: upload`, then counters moving each cycle. *Bad:*
`⚠ site sink: fill (store and send nothing); … — <reason>`,
`⚠ site sink: hold (legacy) — … <reason>` or `⚠ site sink: off … <reason>`
(deliberate unless the reason reads `new station: …`; ask before changing), or
counters flat while cycles keep printing. `fill` and `hold (legacy)` store and
send nothing, so the pending count grows. `off` stores nothing new for upload,
so it does not explain a growing count; on a station with the sink switch files
it keeps what it stored before the switch, and that ships when the switch rises.

Then check the outside world:
[registration.md §6](registration.md#6-confirming-everything-flows) says where
each product should appear and how long it normally takes.

**What to do**

If the counters move and the databases have your rows, you are done — say so and
stop looking at the queue. If the counters are flat, treat it as a network
problem and check the station's internet.

**When to stop and ask**

Counters flat for an hour with uploads enabled and the station otherwise
healthy.

---

### PSWS not verified

[PSWS](glossary.md) is the only one of the four upload destinations with a form
to fill in, so it is the only one that can be "not registered."

**Likely causes, most common first**

1. **The key was never registered at the portal.** The station generates a key
   at install and deliberately does not register it for you — that step needs
   copy-and-paste and the install console has none
   ([registration.md §1](registration.md#1-what-the-wizard-already-did)).
2. **The key was pasted incompletely** — a line break or a trimmed end.
3. **PSWS was skipped at the wizard**, so there is nothing to verify. Not a
   fault.
4. **Network or firewall**, not registration.

**What to check**

`[VM]`:

```bash
smd psws status
```

*Good:* `✓ key verified <timestamp>` — b4 reads `2026-08-17T22:33:29Z`.
*Not a fault:* `[psws] disabled in site-profile.toml — nothing to do` — DASI002's
answer, meaning the wizard's PSWS questions were skipped.

Then `[VM]`:

```bash
smd psws verify
```

This makes one real login. It distinguishes the two failures for you, and
[registration.md §5c](registration.md#5c-prove-it-works) has the exact table of
what each means.

**What to do**

- Key not registered → `smd psws enroll`, then paste the whole `ssh-ed25519 …`
  line into the SSH-key field for your **site** on the portal. Expect a password
  prompt: `enroll` and `verify` write root-owned files, so `smd` re-runs itself
  under `sudo` ([registration.md §5b](registration.md#5b-register-the-key)).
- PSWS disabled and you now have IDs → run `sigmond-setup --reconfigure` from
  the `[host]` and type your reporter ID and the PSWS IDs at their questions
  ([registration.md §1](registration.md#1-what-the-wizard-already-did)).

⚠ **`smd status` will keep printing `━━━ PSWS upload not finished ━━━` even
after you are fully enrolled.** It is checking for an older per-recorder key
scheme that your station does not use. `smd psws status` is the one that tells
the truth ([day-2.md's annotation table](day-2.md#1-smd-status--is-everything-running);
docs-gap rows 7 and 10).

**When to stop and ask**

`smd psws verify` still says `public key not registered` after two careful
pastes; or it says it cannot reach the server and your station's internet is
otherwise fine.

---

### RX888 not found, or the waterfall is blank

**Likely causes, most common first**

1. **First install, and the radio was handed across to the VM mid-state.** This
   happens exactly once and is expected. ⛔ **A reboot cannot fix it** — the
   radio's FX3 chip stays latched as long as USB power is held, so only a full
   power-off, or physically unplugging the radio, resets it (source:
   `scripts/proxmox/sigmond-wizard.sh`, which says so on the console and leaves
   a marker so the login panel repeats it).
2. **Wrong port or a hub in the path.** The RX888 must go straight into a blue
   USB-3 port with nothing in between; USB 2 cannot carry its data rate and a hub
   starves it ([shopping-list.md](../hardware/shopping-list.md#things-that-look-right-but-arent)).
3. **The radio is fine and the antenna is not** — a blank waterfall with the
   radio present and `radiod` active is an RF problem, not a software one.

**What to check**

`[VM]`:

```bash
lsusb | grep -i rx888
```

*Good* (live b4, 2026-08-23):
`Bus 004 Device 003: ID 04b4:00f1 Cypress Semiconductor Corp. RX888mk2`.
*Bad:* no output at all (the VM cannot see the radio), or an id ending `00f3` —
that is the FX3 boot ROM, meaning the device is present but its firmware never
loaded.

Then `[VM]`:

```bash
smd status
```

*Good:* `✓ radiod@<designator>.service: active`.

**What to do**

- Nothing in `lsusb` → **power the whole machine off**, wait, power it back on.
  Not a reboot. If it is still missing, unplug the RX888's USB cable and plug it
  back into a blue port with no hub.
- Once the radio is back in `lsusb`, bring it back yourself:

  ```bash
  smd status          # the RX888 appears under "adoptable:"
  smd adopt <name>    # the name smd status printed; it shows the plan, then asks
  ```

  Nothing starts on its own. A station that finds hardware attached reports it
  and waits — hardware appearing is never an instruction to start decoding.

  > **Changed 2026-09-02.** Until then, `sigmond-sdr-sentinel.timer` brought the
  > station up by itself within two minutes of an RX888 being attached. It was
  > retired: it started a station's whole stack unattended and unasked. If
  > `smd doctor` reports `retired-unit` on your machine, that timer is still
  > armed — the finding names the command that stops it.
- Radio present, `radiod` active, waterfall still blank → check the coax, the
  connector and the antenna itself. Nothing on the computer will fix that.

**When `smd doctor` names the RX888**

From v3.71 the station keeps a record each time it loses the RX888. Four things
write to it. The card leaves the USB bus. `sigmond-sdr-recover` cuts the card's
power. `radiod` exits on its own, for example on a stalled stream with the card
still on the bus. The radiod watchdog restarts a `radiod` that hung. When the
operator stops or restarts `radiod`, nothing gets recorded. `smd doctor` reads
the last 24 h of the record, and the fleet board shows the same finding.

The record starts only after `smd update` has run on the station.

| Finding | What happened | `smd doctor` exits |
|---|---|---|
| `sdr-recovered` | The RX888 went away once or twice, each time for 30 minutes or less, and came back by itself. | 0 |
| `sdr-down-long` | An episode stayed open longer than 30 minutes. The card may sit back on the bus now. | 1 |
| `sdr-flapping` | The RX888 went away three or more times in 24 h. It came back each time, but something keeps taking it. | 1 |
| `sdr-lost` | The card sits off the bus right now. | 1 |
| `sdr-needs-replug` | The station reset the card's hub port and the card did not come back healthy: USB2 only, a -71 or -110 in the kernel log, or not at all. Or the station found that no reset of this port can clear the card, and asked at once without trying one (see below). Unplug the RX888's USB cable and plug it in again by hand. The finding clears when the card returns. | 1 |
| `sdr-record-unreadable` | The record file is not an ordinary file (a link or a pipe, for example), so the station cannot read it. | 1 |

**When a port reset cannot help.** A USB3 hub shows each physical port twice:
a SuperSpeed half and a USB2 half. The RX888 streams on the SuperSpeed half.
While the card sits on the bus, `sigmond-sdr-recover` asks `uhubctl` which
halves of its port it can switch. If `uhubctl` reaches only the USB2 half, a
reset never touches the card. The helper then asks for a hand replug as soon as
the card vanishes, latches or wedges, and resets nothing. Some hubs switch only
the data link and keep 5 V on the port through every "off" (AC0G-B4's VIA and
Anker hubs, measured on 2026-10-14 with a meter and by the RX888's LED). Once you have measured that on
your hub, record it in `/etc/sigmond/topology.toml`:

```toml
[radiod]
recover_port_data_only = true
```

A reset there still clears a stalled stream. A card gone from the bus, or one
latched without its SuperSpeed link, asks for the replug at once. To see what
the helper learned, run `sudo sigmond-sdr-recover --probe` `[VM]`; the line
reads `power=usb2-only`, `data-only`, `unverified` or `both`.

**A dock that keeps power on while any port is on.** Some docks (the Lenovo
USB-C dock, VIA `17ef:1039` and `17ef:103a`, at WX3G and the South Pole) keep 5 V
on every port while any one of their user ports stays on. Cutting only the
RX888's port, or every empty port, then never powers the card off. When that
per-port reset leaves the card off the bus, `sigmond-sdr-recover` tries one more
step before it asks for a replug: it switches every user port on both halves of
the dock off for 15 s, then on, SuperSpeed half first. It does this only when
every other device on the dock is on a short safe list (today the Pololu USB-to-I2C
adapter of the magnetometer), and it restarts the services of whatever it
dropped. A GPSDO on the dock blocks the step unless you allow it, because a
GPSDO takes minutes to lock again:

```toml
[radiod]
recover_whole_hub = true
```

The step runs once per outage, then at most once an hour while the card stays
missing. It never runs while the card is on the bus.

**An inline power switch.** Most hubs that claim to switch port power cut
only the data link, so a card that needs a real power cycle stays dark until
someone replugs it. The [TAPR USB Power Switch](https://github.com/TAPR/usb_power_switch),
designed by John Ackermann N8UR, fixes that. It sits in the RX888's
own USB3 cable, and its USB-C control port appears as a Silicon Labs CP2104
(`10c4:ea60`, `/dev/ttyUSB*`). `sigmond-sdr-recover` tries recovery in this
order: the switch, then a hub port `uhubctl` can switch, then a request for a
hand replug.

On a machine with one RX888 and one CP2104, the helper finds the switch by
itself. The first cut proves the pairing: the card must leave the bus while
its power is off. If it stays, the helper stops using that CP2104 and moves
to the next rung. On a machine with two or more cards, name each card's
switch in `/etc/sigmond/topology.toml`; the helper never guesses which radio
to cut:

```toml
[radiod.vbus_switch]
"0009002B03C4142E" = "/dev/serial/by-id/usb-Silicon_Labs_CP2104_USB_to_UART_Bridge_Controller_02EBDC4F-if00-port0"
```

Use the `/dev/serial/by-id/` name, since `/dev/ttyUSB0` can change at boot.
`sudo sigmond-sdr-recover --probe` names the switch it will use, and
`--status` lists it beside each card. `--off --serial <card>` holds the card
dark through the switch until `--on`. A cut lasts at least 5 s, because a
shorter one can leave the card's firmware running.

The switch fails on: whenever its control side has no power, the card has
power. So `--off` is a convenience for bench work, not a safety lockout. Any
of these gives the card its power back without `--on`:

- the holder unit stopping or dying (`sigmond-vbus-hold-<card>`);
- the VM or host rebooting;
- the control cable being pulled, or its USB port losing power.

When a hold ends that way, the hold record stays, radiod stays stopped, and
the watchdogs keep standing down, so the card sits powered and idle. `--status`
does not notice. If the RX888's LED is lit during a hold, the hold was lost;
run `--on` to bring the station back. To be sure a card stays dark, unplug it.

On a Proxmox appliance, plug the switch's control cable into a port on the
same USB controller as the RX888. The appliance passes whole controllers to
the VM, so the CP2104 then appears inside the VM as `/dev/ttyUSB*`, and no
Proxmox setting is needed. If that controller locks up, the switch goes with
it. The card usually keeps its power then, but one that was held off stays
dark until the controller recovers or someone pulls the control cable.

TAPR's `usbps_setname.py` can store the name "TAPR USB Power Switch" in the
switch. Sigmond doesn't need it when the switch is the only CP2104 on the
machine. With other CP2104 devices present, the name lets the helper pick out
the switch; without it, declare the switch as above. The change is permanent.
It also changes the switch's `/dev/serial/by-id/` path. A pairing you declared
under the old path keeps working, because the helper finds the switch by its
serial number.

TAPR's `usbps_ctl.py` works on the same switch by hand. Its default cut is
2 s, too short to be sure of clearing an RX888's firmware, so ask for 6:
`usbps_ctl.py <port> 6`. It and the helper lock each other out, so
neither can end the other's cut.

The heartbeat and the fleet board show the exit-1 findings as red, marked FAIL.
They show `sdr-recovered` as amber, marked "unsure". `smd fleet doctor` lists a host that has only
`sdr-recovered` under "clean, with reports:".

To read the record itself, `[VM]`:

```bash
cat /var/lib/sigmond/sdr-events.jsonl
```

Each line holds one episode: when it opened and when its last event came (UTC),
which kinds of event it held (`usb-remove`, `port-reset`, `needs-replug`, `radiod-exit`,
`radiod-wedge`; older records say `power-cycle` for `port-reset`), how many, and when the card came back. Events that follow one
another closely join the same episode. An episode with `radiod-exit` and no
`usb-remove` means the stream stalled while the card stayed on the bus.
A `radiod-exit` can also come from a fault in `radiod` itself, for example a
configuration error after a render, and not from the RX888. To tell them apart,
read `journalctl -u radiod@<name>` on the decoder VM. A `radiod` that finds no
card in the first three minutes after boot writes nothing: at power-up the RX888
takes about a second to come back with its firmware loaded, and `radiod` can
start inside that second.
`radiod-wedge` means the watchdog found `radiod` alive but stuck, and restarted
it. The watchdog logs the time it acted, not the time `radiod` stalled, so a
wedge can look shorter than it was.

- `sdr-recovered` → nothing to do now. If it comes back day after day, treat it
  as `sdr-flapping`.
- `sdr-down-long` → the station went without its receiver for more than half an
  hour. Read the record to see which kind of event kept it down, then check the
  same things as for `sdr-flapping`.
- `sdr-flapping` → check the hub's own power supply, the USB cable and how it
  sits in the port. Then send the record with your request for help.
- `sdr-lost` → follow the steps under "What to do" in the section "RX888 not found, or the
  waterfall is blank" above.
- `sdr-record-unreadable` → send the output of `ls -l /var/lib/sigmond/` with
  your request for help. Do not delete the file yourself.

**When to stop and ask**

The RX888 appears in `lsusb` but `radiod` will not stay active; or it is still
missing after a full power-cycle *and* a replug.

---

### GPS not locked, or the timing dashboard is red

**Likely causes, most common first**

1. **The GPS antenna cannot see sky.** Moved indoors, knocked off a windowsill,
   or a cable pulled — this is nearly always it.
2. **The [GPSDO](glossary.md) was plugged in before its software was
   installed.** Device permission rules only fire when a device is plugged in, so
   a GPSDO that was already attached keeps the wrong ownership on its USB node
   and the monitor can never open it. The symptom is a monitor that runs but
   reports nothing, or a serial of `unknown`. Replugging the GPSDO fixes it
   permanently (the rules file `99-gpsdo.rules` is installed by
   `gpsdo-monitor/install.sh`; behaviour observed on AC0G/B4).
3. **Nothing at all** — the `OFFSET VIOLATION` lines under the judge summary are
   a detector, not a fault, and are true on healthy stations today
   ([day-2.md's annotation table](day-2.md#1-smd-status--is-everything-running)).

**What to check**

`[VM]`:

```bash
smd watch gpsdo --once
```

*Good* (live b4, 2026-08-23):

```text
  SERIAL        MODEL       A   PLL   FIX     SATS  ANT   OUT1 MHz     OUT2 MHz     PPS   AGE   GOVERNS
  0C7BB80D10EF  lbe-1421    A1  yes   3D      8     yes   10.000000    27.000000    yes   0s    —
      A-level A1: pll_locked && gps_fix=3D && antenna_ok && pps_present && fresh
```

*Bad* (live DASI002, same morning):

```text
  0C7BB80D5116  lbe-1421    A0  yes   no_fix  0     yes   27.000000    27.000000    no    —     —
      A-level A0: gps_fix=no_fix
```

(An empty **GOVERNS** column is normal on both stations — it fills in only once
a GPSDO has been explicitly associated with a particular radio.)

Note the shape of that bad case: the oscillator's own loop is locked (`PLL yes`)
and the antenna reads OK, but there are **zero satellites**. That is an antenna
that is plugged in and cannot see the sky.

Then, in `smd status`, read only the judge **summary** line — the word the
software actually grades is `gpsdo=`:

```text
✓  judge T4  σ=666.9 µs  age 0s  gpsdo=locked        ← b4, healthy
⚠  judge T3  σ=3107.9 µs  age 0s  gpsdo=holdover     ← dasi002, a real condition
```

`locked` is the healthy word; `holdover` or `unlocked` means the GPSDO has lost
its GPS fix. The [timing tier](glossary.md) (T3, T4…) is information for your
admin about how good the clock evidence is, not a grade
([day-2.md](day-2.md#1-smd-status--is-everything-running)).

**What to do**

- Check the GPS puck: connected, outdoors or in a window, nothing metal over it.
  Then give it fifteen minutes to acquire.
- Monitor running but reporting nothing → unplug and replug the GPSDO's USB
  cable.
- `holdover` costs you a timing tier. **It does not stop the station**: it keeps
  recording and keeps producing spots the whole time.

**When to stop and ask**

Still `no_fix` with zero satellites after an hour with a clear sky view; or
`gpsdo=holdover` persists after the fix returns.

---

### Magnetometer flat line, or mag-recorder says failed

These look similar and are two completely different things.

**Likely causes, most common first**

1. **You do not have an RM3100.** The magnetometer is optional
   ([shopping-list.md](../hardware/shopping-list.md#optional--and-what-you-lose-without-it)),
   and on a station without one `mag-recorder` will sit `failed` because it was
   never given a configuration. That is DASI002 today, and nothing about it is
   broken.
2. **The sensor stopped answering.** The recorder then re-emits the last reading
   it got, once a second, forever — so the dashboard shows a *perfectly flat,
   perfectly constant* line that looks like data. This happened on AC0G/B4 from
   2026-08-18 to 2026-08-21 and three days of frozen values were packaged and
   uploaded before anyone noticed.
3. **A genuinely quiet day.** No — geomagnetic readings always wiggle. A
   dead-flat unchanging line is a stuck sensor
   ([day-2.md, the four windows](day-2.md#the-four-windows)).

**What to check**

`[VM]`:

```bash
systemctl status mag-recorder --no-pager
```

*Bad, but harmless* (live DASI002, 2026-08-23): `Active: failed (Result:
exit-code) … Main PID: 48713 (code=exited, status=78)`.

For the reason, read the client's own file log — `[VM]`:

```bash
smd admin log mag-recorder --files
```

**It follows the log until you press Ctrl-C; it changes nothing.** Like
`tail -f`, it prints what is there and then waits for more, so a terminal that
appears to hang is the command working. Press Ctrl-C when you have read enough.

⚠ **Do not pipe it** into `head`, `grep` or `less`. A pipe makes the output
block-buffered, so the terminal hangs *and* shows nothing at all — which looks
exactly like a dead command rather than a following one. Run it bare and read
the screen.

DASI002 answers, over and over:

```text
ERROR:mag_recorder.daemon:config still at template placeholders
  (station.psws_station_id=<YOUR_PSWS_STATION_ID>) — run `mag-recorder config init`
  (or `smd config init mag-recorder`) before starting; exiting EX_CONFIG
```

That is "no magnetometer was ever set up here," not "the hardware died."

⛔ **Do not run what that message tells you to run.** The line ends by naming
`mag-recorder config init` / `smd config init mag-recorder`: those write a
client's configuration file and belong to your fleet admin, not to you
([do-not-touch.md](do-not-touch.md#the-table)). The message is addressed to
whoever installs magnetometers, and it prints on every start whether or not this
station has a sensor. On a station with no RM3100 the correct action is
**nothing** — see *What to do* below.

For a station that *does* have a sensor, read the last two samples it wrote —
`[VM]`:

```bash
tail -2 /var/lib/mag-recorder/samples-$(date -u +%F).jsonl
```

*Good* (live b4, 2026-08-23) — the numbers **move** between one second and the
next, and `rt` (the sensor's own temperature) is a real value:

```text
{"ts":"2026-08-23T04:39:38.796Z","rt":31.06,"x":-39855.631,"y":-555.743,"z":-25219.144,…}
{"ts":"2026-08-23T04:39:39.796Z","rt":31.0,"x":-39855.405,"y":-553.378,"z":-25218.806,…}
```

*Bad:* identical `x`, `y` and `z` line after line, or `rt` stuck at `0.0`. That
is the frozen-sensor shape.

⚠ **Do not judge this with `smd watch mag`.** On b4 — a station whose
magnetometer was demonstrably alive and writing a sample every second — it
reported `samples= 0 (0.0/s) — no samples; is /dev/ttyMAG0 present?` while
`/dev/ttyMAG0` was present and the file was growing (live, 2026-08-23). Its
rollup is not a reliable liveness check today; the file above is.

**What to do**

- No RM3100 → nothing to do. Mention it to your admin so the unit can be
  disabled rather than left failing.
- Flat line → unplug and replug the sensor's USB adapter, then **restart the
  recorder** — `[VM]`:

  ```bash
  smd restart mag-recorder
  ```

  ⚠ The restart is not optional after a replug: the reader does not reopen the
  device by itself, so a replug alone leaves it holding a device that is gone
  (observed on AC0G/B4, 2026-08-21).
- Data on PSWS is a separate question and has its own known failure shape —
  [registration.md §5d](registration.md#5d-if-you-have-a-magnetometer).

**When to stop and ask**

Values still constant after a replug and a restart; or the unit fails again
straight after a restart on a station that *does* have a magnetometer.

---

### Disk filling up

**This is the one number on the station that can quietly destroy data**, so it
gets a low bar for asking.

**Likely causes, most common first**

1. **Normal growth.** The timing client records a great deal of raw radio and
   manages its own housekeeping; the rates and the safety nets are in
   [day-2.md §3](day-2.md#3-disk--df--h-).
2. **Something else filled the disk** — an unexpected log, a leftover file, a
   client misbehaving.

**What to check**

`[VM]`:

```bash
df -h /
```

Live on 2026-08-23: b4 at **52 %** (126 G of 252 G), DASI002 at **86 %**
(201 G of 245 G).

Then find out **what** is using it, so your message to your fleet admin says more
than a percentage. This is read-only, changes nothing, and is safe to run any
time — `[VM]`:

```bash
du -xh --max-depth=2 /var/lib /home /var/log 2>/dev/null | sort -h | tail -15
```

It prints the fifteen largest directories two levels down in the three places
station data actually lives. `-x` keeps it on the root filesystem; the
`2>/dev/null` hides the "Permission denied" lines you will get for directories
your account cannot read — **the result is therefore incomplete but still
useful**, and it is the best an operator account can do. On both fleet stations the biggest
entry by far is the timing client's own recording buffer under
`/var/lib/timestd` — 185–196 G of a 245 G disk on dasi002 on 2026-08-23 — which
is expected ([day-2.md §3](day-2.md#3-disk--df--h-) has the measured rate).

**What "unexpected" looks like, by size.** On a 245 G station, anything under a
gigabyte or two is noise; the two entries worth recognising before you worry
are `/var/lib/timestd` (tens to low hundreds of gigabytes — that is the job) and
`/var/log/journal` (**up to 4 G, and 4 G is the ceiling, not a fault** — neither
fleet station sets `SystemMaxUse`, so systemd caps the journal at the smaller of
10 % of the filesystem and 4 G; dasi002 sat at exactly 4.0 G on 2026-08-23).
Anything *else* in the tens of gigabytes is the thing to name. **Paste the whole
output to your fleet admin either way** — an unexpected name near the top is
exactly cause #2, and it is what they need to see.

`smd storage status` is read-only too. It prints each store's fill, each
client's holding and target, and any alarm that sigmond's storage ledger has
raised; send that output along with the `du` listing. ⚠ `smd admin storage` is
**not** a read-only report — its three subcommands (`migrate-to-sqlite`,
`trim`, `tune-timestd`) change the station — so do not reach for it
(`smd admin storage --help`).

**What the numbers mean** —
[day-2.md §3](day-2.md#3-disk--df--h-) owns this table and is the canonical
version; the short form is that **80 %** is a warning and **95 %** is the number
that costs you data: the timing client pauses all writes and alerts at once, and
if the disk is *still* ≥95 % ten minutes later it begins deleting your oldest
recordings until the disk is back under 90 %.

**The storage ledger now shares this job.** Sigmond's ledger
(`sigmond-storage.timer`, every two minutes) asks each client to trim before a
store fills. While it manages hf-timestd, the ledger decides retention, and only
the 95 % emergency rule below stays with hf-timestd. The numbers below still
describe that emergency rule.

**How much warning do you get? Ten minutes — but only since 2026-08-22.** This
is worth stating plainly because the two figures in circulation are both real:

- **Before 2026-08-22** the guardian evicted **on the crossing**, with no grace
  period. That is what happened in the deliberate drill on **DASI002 on
  2026-08-21**, where an 85.5 GB archive day was deleted **two seconds** after
  the disk crossed 95 %.
- **Since 2026-08-22** (hf-timestd `4dfaaf7`, "resource guardian: hysteresis,
  pause-first, granular eviction, operator gate", issue #31) it **always pauses
  and alerts first** and deletes **only if the disk is still ≥95 % after ten
  minutes** (`EVICT_GRACE_SEC = 600.0`), and then only down to 90 %
  (`EVICT_LOW_WATER_PERCENT = 90.0`). The code comment names that same drill as
  the case the grace window now protects: *"A transient hog (the 2026-08-21
  drill) clears inside the window and costs no data."*

Both fleet stations run `4dfaaf7` or later, so **ten minutes is the number that
applies today**. It is still ten minutes, not ten hours — which is why the rule
is to call at 80 %, not to wait and watch.

**What to do**

- Over 80 % and climbing → tell your fleet admin **now**, while there is still
  time to act.
- ⛔ **Do not delete files yourself** to make room. You cannot tell which files
  are the station's regenerable scratch and which are the day's science
  (→ [do-not-touch.md](do-not-touch.md)).

**When to stop and ask**

At 80 %. Not at 94 %.

---

### The host console keyboard is dead

**Nothing is wrong.** After the first reboot following installation, the
machine's USB ports belong to the [decoder VM](glossary.md) — the radio needs
them — so the keyboard no longer types into the host. The monitor shows a panel
with the station's addresses and logins. That is correct and deliberate
([INSTALL.md §8](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#8-remove-the-stick--it-powers-off--switch-it-back-on);
[day-2.md](day-2.md#power-loss-reboots-and-moving-the-box)).

**What to do:** drive the station from another computer over the network. You
can unplug the monitor and keyboard whenever you like. A keyboard at the station
can still reach a login on the host;
[remote-access.md §4](remote-access.md#4-the-switch-off-on-status) says how, and
on which stations.

⚠ **On a laptop this is a real problem**, because the built-in keyboard is the
one that dies. That is why the parts list says not to use one
([shopping-list.md](../hardware/shopping-list.md#things-that-look-right-but-arent)).

**When to stop and ask:** never for this. If you need console access to the VM,
your fleet admin has it through remote access, when remote access is on
([remote-access.md](remote-access.md#1-what-it-is)).

---

### The VM did not start after a reboot

**Likely causes, most common first**

1. **It is still booting.** Allow about ten minutes before judging a station
   after a power cut ([day-2.md](day-2.md#power-loss-reboots-and-moving-the-box)).
   Do not power-cycle it again while you wait.
2. **The [host](glossary.md) came back but the VM did not start.**
3. **The host did not come back at all** — then nothing answers, including the
   Proxmox page.

**What to check**

From any computer on your network, open `https://<host address>:8006` — the
Proxmox page — and look for the one VM named after your
[designator](glossary.md). *Good:* it says **running**. That is the only thing
you ever need Proxmox for
([day-2.md, the four windows](day-2.md#the-four-windows)).

Or, if you can ssh to the host — `[host]`:

```bash
qm list
```

*Good* — one row, your VM, `running` (live on AC0G-B4-PM, 2026-08-23):

```text
      VMID NAME                 STATUS     MEM(MB)    BOOTDISK(GB) PID
       100 AC0G-B4              running    9831             256.00 1298
```

**What to do**

- Still within ten minutes of power-on → wait.
- Proxmox says the VM is stopped → select it and press **Start**, then wait ten
  minutes and re-check `smd status` on the VM.
- Nothing answers at all, including `https://<host address>:8006` → this is a
  power or hardware problem at the box. Check that it is powered and that its
  network cable is in.

**When to stop and ask**

The VM starts and then stops again; or the Proxmox page will not load while the
machine is clearly powered.

> When remote access is on, your fleet admin can still reach the station **while
> the VM is down** — remote access runs on the host, not in the VM, precisely
> for this
> ([remote-access.md §1](remote-access.md#it-runs-on-the-host-not-on-the-vm)).

---

### The console panel shows a line about bring-up or the guest agent

The console panel is the text on the screen of the station's host. Every five
minutes it asks the decoder VM where the first-run build stands, and it prints
a notice when the build has not finished. Seven of those lines come up in the
field. Each one starts with the words quoted below.

**Likely causes, most common first**

1. **`STATION IS STILL BUILDING`.** The first-run build is running. It clones and
   builds about 25 components, and on a cold machine that takes tens of minutes.
   Nothing has failed.
2. **`bring-up ran WITHOUT the radio`.** The build ran to its end while no SDR
   stood on the USB bus.
3. **`BRING-UP FAILED -- it tries again`.** The build failed once or twice, often
   for a reason that passes by itself (a slow SDR start, no network yet).
4. **`BRING-UP FAILED THREE TIMES`.** The build failed three times and has
   stopped trying.
5. **`BRING-UP FINISHED BUT ka9q-web IS NOT RUNNING`.** The build ended well,
   and the service behind the web page does not run.
6. **`the decoder VM's guest agent does not answer`.** The panel asks the VM its questions through
   a channel called the guest agent. The agent did not answer, even after the
   panel reset it once. The panel then says nothing about the build, because it
   cannot read it.
7. **`BRING-UP WAS STOPPED BEFORE IT FINISHED (its 90-minute limit, or a kill)`.**
   Systemd ended the build before it reached its end.

**What to check**

Read the first line of the panel's notice, and compare it with the seven above.
The panel prints nothing about bring-up before the first build starts, and
nothing once the build has ended well and ka9q-web runs.

**What to do**

1. `STATION IS STILL BUILDING`: wait. The web links in the panel answer when the
   build ends, not before. Do not power-cycle the machine.
2. `bring-up ran WITHOUT the radio`: plug the SDR into a **blue** USB 3 port,
   straight into the machine. Bring-up finishes by itself when the SDR appears,
   and the notice goes away.
3. `BRING-UP FAILED -- it tries again`: it tries again when the decoder VM next
   boots. To run it sooner, log in to the VM (`sigmond-vm` on the host, or
   `ssh -p 2222 sigmond@<host address>`). The last lines of
   `/var/log/sigmond/firstrun-bringup.log` name the command that runs bring-up
   by hand.
4. `BRING-UP FAILED THREE TIMES`: bring-up has stopped trying. Log in to the VM
   as above, read the last 30 lines of `/var/log/sigmond/firstrun-bringup.log`
   and send them to your fleet admin. The log names two commands. The second,
   `sudo /usr/local/sbin/sigmond-site-timing`, matters: it does not belong to
   `smd bringup`, and without it the station has no timing channels while every
   service reads green.
5. `BRING-UP FINISHED BUT ka9q-web IS NOT RUNNING`: log in to the VM and run
   `smd status`. Send its output to your fleet admin.
6. `the decoder VM's guest agent does not answer`: the host cannot ask the VM anything for the
   moment. The radio and the uploads do not depend on the guest agent, and they
   go on. The panel tries one reset at each refresh, every five minutes. Wait
   ten minutes. Never run `smd` through `qm guest exec` on the host: the
   agent's memory cap kills a command as large as a bring-up.
7. `BRING-UP WAS STOPPED BEFORE IT FINISHED`: log in to the VM as above, read the
   last 30 lines of `/var/log/sigmond/firstrun-bringup.log` and send them to
   your fleet admin.

**When to stop and ask**

The line `the decoder VM's guest agent does not answer` stays for more than ten minutes while the
VM runs. Or `BRING-UP FAILED THREE TIMES`, `BRING-UP WAS STOPPED BEFORE IT FINISHED`
or `BRING-UP FINISHED BUT ka9q-web IS NOT RUNNING` shows on the panel at all.

---

### Remote access says wanted on, not up

**This costs you nothing but support access.** The radio, the recorders and
every upload path are completely unaffected — remote access carries no science
data at all
([remote-access.md §7](remote-access.md#7-if-remote-access-does-not-come-up)).

**What to do** — look at the state, in the `[VM]`:

```bash
# [VM] — in the decoder VM
smd remote status
```

The second line of its answer names the case. A station that has not registered
yet needs nothing from you: the host tries again every 10 minutes and brings
the tunnel up when a gateway answers. A tunnel service that does not run starts
again with `smd remote on`.

**Three things worth knowing before you chase this:**

- **`Remote access: off` is not a fault.** The operator turned it off. `smd
  remote on` turns it on again
  ([remote-access.md §4](remote-access.md#4-the-switch-off-on-status)).
- ⛔ **If your admin says "I can reach the port but cannot log in", that is
  almost certainly the dashboard's `root@` command**, which can never work
  against the decoder VM. Send them to
  [remote-access.md §5](remote-access.md#5-how-the-admin-actually-connects--and-the-one-instruction-that-is-wrong).
- **Inside the VM, `smd admin rac status` will say "not configured".** That is
  correct output on an appliance station, not a fault, and you must **not** run
  `smd admin rac install` to "fix" it. The verb for your station is `smd remote`
  ([remote-access.md §4](remote-access.md#4-the-switch-off-on-status)).

**When to stop and ask**

`smd remote status` still says `wanted on, not up` a day later, or `smd remote`
says it holds no pairing with its Proxmox host
([remote-access.md §8](remote-access.md#8-a-station-installed-before-v371)).

---

### Web pages don't load but ssh works

**Likely causes, most common first**

1. **That page's service is not running.** Each of the three pages is a separate
   program (the live receiver page is served by nginx and a per-radiod socket,
   see the next entry) and any one of them can be down while the rest of the station is
   perfect. DASI002 shows exactly this: `✗ gmag-webui.service: inactive`, and
   nothing listening on port 8082 (live, 2026-08-23).
2. **You are on a different part of your network** — another VLAN, a guest
   Wi-Fi that isolates clients, or through a VPN.
3. **The address changed.** The VM takes a DHCP lease and a router reboot can
   move it.
4. **Not multicast.** See the note below before you go network-hunting.

**What to check**

`[VM]`:

```bash
smd status
ss -ltn
```

*Good* (live b4): ports **8081** (live receiver), **8000** (timing dashboard)
and **8082** (magnetometer dashboard, only if you have an RM3100) all listening.
DASI002 showed 8081 and 8000 only — because its magnetometer dashboard was not
running, which `smd status` had already said.

If the port *is* listening, prove it from the station itself — `[VM]`:

```bash
curl -sI http://127.0.0.1:8081 | head -1
```

*Good:* `HTTP/1.1 200 OK` — exactly what b4 returned on 2026-08-23, for 8081
and 8000 alike. If that works and your laptop still cannot reach the page, the
problem is on your network between the two machines, not on the station.

**What to do**

- Service not running → restart that page's component. `gmag-webui` is cheap
  (it drags `mag-recorder` with it); ⛔ `ka9q-web` and `hf-timestd` both pull the radio in with them
  ([why](#restarting-one-client-is-often-not-one-client)), so for those two
  prefer `smd restart all` and accept one clean bounce of the whole station.
- Listening locally but not reachable → try from a computer plugged into the
  same switch by cable. Check that you are using the **VM** address and not the
  host's.

> **This is almost never a multicast problem, and you should not go looking for
> one.** On a standard appliance station `radiod` publishes with `ttl = 0` and
> site-local multicast is routed over the loopback interface, so the radio →
> recorder traffic never touches your switch at all (live on b4:
> `ttl = 0 # 0 = loopback-only` in the radiod config, and
> `sigmond-loopback-multicast.service`, *"Route site-local multicast
> (239.0.0.0/8) via loopback for on-host radiod delivery"*). IGMP snooping only
> bites when a **second machine** subscribes to this station's streams — that
> case, and its silent 4-to-5-minute failure, is
> [networking.md](../networking.md#the-symptom).

**When to stop and ask**

The port is listening, `curl` works on the station, and a wired computer on the
same switch still cannot load the page.

---

### ka9q-web page not loading

The live receiver page runs as nginx plus one systemd socket per radiod
(`ka9q-web-<radiod>.socket`), with one worker started per browser. At most five
browsers can hold one page open. A sixth sees the page's own "server not accepting
new connections" popup; close another tab and reload.

**What to check**

`[VM]`:

```bash
systemctl status 'ka9q-web-*.socket' nginx
sudo nginx -t
smd status
```

1. **nginx is not active.** `systemctl status nginx` says why; `sudo nginx -t`
   names a bad line in the site, `/etc/nginx/sites-enabled/sigmond-ka9q-web.conf`.
2. **The page's socket is not active.** Start it with `smd start ka9q-web`. This acts on
   the sockets and never stops nginx.
3. **The station still runs the old ka9q-web.** `smd align --apply` retries a pending
   migration to nginx and sockets, and tries again on every run until it succeeds.
4. **The page loads but the waterfall stays empty.** A worker starts per browser;
   read its log with `journalctl -t ka9q-web`.

---

### After a power cut everything is back except one client

**Likely causes, most common first**

1. **It is still coming up.** Allow about ten minutes after power-on before you
   judge anything ([day-2.md](day-2.md#power-loss-reboots-and-moving-the-box)).
2. **A client is genuinely `failed`** — it started, hit a problem, and gave up.
   `inactive` on a spare unit is fine; `failed` is not
   ([day-2.md](day-2.md#1-smd-status--is-everything-running)).
3. **A client that was never configured on this station**, which will fail every
   boot — see [Magnetometer flat line](#magnetometer-flat-line-or-mag-recorder-says-failed)
   for the worked example.

**What to check**

`[VM]`:

```bash
systemctl --failed --no-pager
```

*Good:* `0 loaded units listed.` *Bad* (live DASI002, 2026-08-23): one row,
`● mag-recorder.service loaded failed failed`.

Then, for each one — `[VM]`:

```bash
systemctl status <unit> --no-pager
smd admin log <client> --files
```

`smd admin log … --files` **follows the log until you press Ctrl-C; it changes
nothing** — a terminal that seems to hang after the last line is the command
waiting for more output, not a crash.

⚠ **`journalctl -u <unit>` will not work for you, and its silence is
misleading.** Neither operator account is in the `adm` or `systemd-journal`
group — both groups are empty on b4 — so `journalctl` answers *"No journal files
were opened due to insufficient permissions"* and prints nothing, which looks
exactly like a service that logged nothing. `systemctl status` and
`smd admin log <client> --files` are the two that do work. (Verified live on
both fleet stations, 2026-08-23; row 16 of the
[docs-gap ledger](../contributor/docs-gap-ledger.md).)

**What to do**

**Check the component's row in
[Restarting one client is often not one client](#restarting-one-client-is-often-not-one-client)
first.** If it is one of the cheap ones, name it — `[VM]`:

```bash
smd restart mag-recorder
```

If it is one that pulls the radio in — `psk-recorder`, `wspr-recorder`,
`meteor-scatter`, `hfdl-recorder`, `codar-sounder`, `hf-timestd`, `ka9q-web`, or `radiod` itself — then the radio
is bouncing whatever you type, so bounce it once and bring everything back
together instead — `[VM]`:

```bash
smd restart all
```

Give the timing products about ten minutes afterwards before you judge them; see
[Spots stopped](#spots-stopped-were-fine-before) for why the order matters.

**When to stop and ask**

It fails again after one restart. One restart is your whole budget here; a
second one just hides the evidence.

**A unit "not enabled" because its user or program is missing.** sigmond
does not enable a unit whose service user or program does not exist yet
(WWV-2, 2026-11-16: `station-web` before its `stationweb` user and venv,
`mag-recorder` on a host with no magnetometer and no `magrec` user — each
crash-looped with `217/USER` or `203/EXEC`). `smd apply`, `smd enable` and
`smd start` then print a line such as
`station-web.service not enabled — user stationweb does not exist yet`.
That is not a fault to restart: the client's install or setup has not run
yet. Run it (for station-web, its setup; for a magnetometer, plug the sensor
in and `smd enable mag-recorder`), then `smd apply`. `smd config init` also
enables nothing for a client that `topology.toml` has turned off.

---

### Two RX888s, and the antennas may be swapped

This applies only to a host with two or more RX888s, one radiod each. A host
with one RX888 is left unpinned on purpose and never needs this.

**Likely causes, most common first**

1. **A radiod conf does not name its card.** With no `serial =` line a radiod
   opens whichever RX888 is free, so after a reboot or a replug the two
   antennas can swap.
2. **Two confs name the same card, or a conf names a card that is gone.**
3. **A card is at a slow USB speed or has no firmware yet**, so radiod cannot
   open it.

**What to check**

`[VM]`:

```bash
smd admin sdr list
```

*Good:* the last line reads `Every local radiod names its own RX888 and every
RX888 is on the bus.` and the exit code is 0. Otherwise it prints
`Needs attention:` with one line per problem; each line is explained in
[smd admin sdr list](../commands/smd.md#smd-admin-sdr-list).

**What to do**

0. **If you just plugged in a second card** (the list says `RX888(s) on the
   bus but only 1 radiod conf(s)`), register it first `[VM]` (as yourself; `smd` elevates itself):

   ```bash
   smd config init radiod
   ```

   Sigmond pins the first radiod to the card it already has open, records that
   serial in `coordination.toml`, and writes a new conf for the new card only.
   If it cannot see which card the first radiod has open (radiod is stopped),
   it refuses and tells you to add `serial = "<SERIAL>"` to the `[rx888]`
   section of that conf by hand, using a serial from `smd admin sdr list`.
   Then run the identify walk below only if you need to confirm which antenna
   is on which card.

   Then `smd apply` starts the new radiod. Each radiod gets a core pair of
   its own: the one already running keeps its pair, the new one takes the
   next free pair, and `smd apply` widens the kernel's isolated set to cover
   both and says `reboot to apply`. Until that reboot the new radiod runs on
   cores the kernel has not fenced off yet, which works but is not quiet.
   Reboot the VM when convenient. If the VM has no free pair left, `smd
   apply` refuses with `only N eligible core(s)`; give the VM more cores or
   pass `--allow-shared-radiod-cores` to let the radiods share.

   `smd apply` also lifts the kernel's cap on in-flight USB transfer memory
   (`usbcore.usbfs_memory_mb`, 16 MiB by default, shared by every USB user
   on the host). Each radiod wants 32 MiB, so under the default the second
   radiod to start gets no samples at all and quits with `No rx888 data for
   5 seconds` while the first keeps running. Two RX888s on separate USB
   controllers fail the same way; the cap is host-wide. The setting lands
   in `/etc/tmpfiles.d/sigmond-usbfs.conf` and takes effect at once.

Pin each radiod to its own card with the identify walk. Make sure every RX888
is plugged in first, and run it as root `[VM]`:

```bash
smd admin sdr identify
```

It refuses with no radiod conf yet (run `smd config init radiod` first), with
more RX888s on the bus than radiod confs (step 0), with one radiod, and if
there are fewer RX888s on the bus than radiod instances.
While it runs it stops the radiod units, the radiod watchdog timer and any
watchdog run in progress; when it ends, whatever the outcome, it starts again
the units and the timer that were running before it began.

For each radiod in turn:

1. It prints `Unplug the RX888 on: <antenna description>  (radiod@<id>)`.
   Unplug the card that serves that antenna.
2. It sees one serial vanish and prints `RX888 <serial> went away.  Plug it
   back in.` Plug it back in.
3. It moves to the next radiod.

If two serials vanish at once, it prints `More than one card dropped at once:
<serials>` and `Plug them all back in; I will ask again.` Plug them in and
unplug just the one it asked for. If the card you pulled was already matched
to another radiod, it says so and asks again; pull a different one.

When every radiod has a card, it prints a mapping table, warns about any card
that came back at a slow USB speed or still in the bootloader, then writes
`serial = "..."` into the `[rx888]` section of each conf and `sdr_serial` into
`coordination.toml`. Run `smd admin sdr list` again to confirm.

To see the mapping without pinning anything, add `--dry-run`. It still walks
and still stops and restarts the units, but writes no conf and no
coordination.toml.

Each step waits up to 180 seconds. `--wait-secs N` changes that; the
environment variable `SIGMOND_SDR_IDENTIFY_WAIT_SECS` does too, but it does not
survive the `sudo` that `smd` re-runs itself under, so prefer the flag.
Exit codes:

| Exit | Meaning |
|---|---|
| 0 | Done, pins written (or shown, with `--dry-run`). |
| 1 | Refused before the walk: not root, no radiod conf, more cards than radiod confs, only one radiod, or fewer cards than radiods. |
| 3 | The walk timed out with no card change. Nothing was written. Run it again. |
| 4 | The walk finished but the pins could not be computed or written. Read the error it printed, fix the file it names, run it again. |

#### Renaming a radiod instance

Do this when you want a radiod to carry a different name, for example `omni`
instead of `AI6VN`. Ids are case-sensitive. Run it as yourself `[VM]`, not
under `sudo`; `smd` elevates itself. Look first with `--dry-run`, which writes
and stops nothing:

```bash
smd admin radiod rename omni se --description "southeast antenna" --dry-run
smd admin radiod rename omni se --description "southeast antenna"
smd admin radiod rename AI6VN omni --description "TCI-530 Omni"
```

Rename the instance that is in the way first. Here `omni` becomes `se`, which
frees the name `omni` for `AI6VN`. `--description` is optional. `--yes` skips
the question.

The plan lists the files it will move and edit (the radiod conf, the status
name, `coordination.toml`, the client configs, the units and the ka9q-web
units), any file it found but will not edit, what stays under the old name,
what it stops and what it starts. When the station has a local radiod, the
plan also shows the ka9q-web port map before and after.

What restarts: radiod itself, the clients attached to that radiod and its
ka9q-web page. Only what was running before comes back. A radiod you had
parked stays parked, and its clients stay stopped. A page that was down stays
down and is disabled. Run `smd apply` to start a parked instance when you
want it, then `smd start ka9q-web` to bring its page up; `smd apply` starts
radiods, not pages.

To change only the text that describes an antenna:

```bash
smd admin radiod describe omni "TCI-530 Omni"
```

This edits the description line and restarts that radiod if it is running.

Exit codes:

| Exit | Meaning |
|---|---|
| 0 | Done. |
| 1 | Refused, nothing written. The line it printed says why, for example the new name is taken. |
| 2 | You answered no at the question. Nothing written. |
| 4 | It stopped part way through the writes, or `systemctl daemon-reload` failed. It prints a `written:` list, a `units:` line saying the old radiod is stopped and the new one not enabled, and any ka9q-web actions already taken; it starts nothing. Finish by hand from that list. |
| 5 | Renamed, but a unit did not start. It prints `renamed, but these units did not start: <units>` (for `describe`: `description set, but these units did not start: <unit>`). Check `systemctl status <unit>` and start it by hand. |

History stays under the old name: psk-recorder state and logs, meteor-scatter
logs and wspr-recorder shared-memory directories; the plan lists those. The
rows already in `sink.db` stay as they are. Nothing is lost; the old files are
just not renamed.

Uploader note: the rename does not change where your spots go or whose name
they carry. The station sends them to wsprdaemon.org under its reporter ID,
not under the radiod's name, and wsprdaemon.org forwards them to wsprnet and
pskreporter the same way.

**When to stop and ask**

Exit 4 again after you fixed what it named; a card that never shows a serial
(it stays in the bootloader); or `smd admin sdr list` still shows problems
after a clean walk.

---

## Replug, restart, reboot, reinstall — which one, when

Work down this table, never up. Each row costs more than the one above it, and
the jump from row two to row three is the big one — it is the difference between
touching one program and bouncing the whole station.

| Action | Use it when | What it costs | How |
|---|---|---|---|
| **Replug a USB device** | The device is missing from `lsusb`, or a sensor has frozen at a constant value | Seconds of that one device's data | Unplug, wait, plug back in. The RX888 goes **straight into a blue USB-3 port, no hub**. Then restart the client that owns it (`smd restart mag-recorder`); for the RX888, `smd status` then `smd adopt <name>` — nothing starts on its own |
| **Restart one *cheap* client** | `mag-recorder`, `gpsdo-monitor`, `igmp-querier` or `gmag-webui` is `failed` or stuck | A decode cycle or two of that one program — nothing else moves, **except `gmag-webui`, which drags `mag-recorder` with it** | `[VM]`: `smd restart <name>`. **Never `sudo smd`.** These four declare no radio dependency ([the table](#restarting-one-client-is-often-not-one-client)) |
| **Restart anything else — which bounces the radio** | A spot recorder, `hf-timestd`, `ka9q-web` or the radio itself needs restarting | **The whole station**: every recorder loses its anchor, and the timing products need about ten minutes to re-settle | ⛔ Not narrow. `psk-recorder`, `wspr-recorder`, `meteor-scatter`, `hfdl-recorder`, `codar-sounder`, `hf-timestd` and `ka9q-web` all pull `ka9q-radio` in with them. Prefer `smd restart all` — one bounce, everything re-anchored together — over restarting one name and leaving the rest stale |
| **Reboot — or power off** | Nothing above worked, and your fleet admin agrees | About ten minutes of everything | ⛔ **These are not the same thing.** A reboot holds USB power, so a wedged RX888 stays wedged; only a full **power-off** resets it (source: `sigmond-wizard.sh`). If the radio is the problem, power off. Otherwise a reboot is enough |
| **Reinstall** | Never on your own initiative | Everything, including your PSWS registration unless the keys were saved first | Only with your fleet admin. First run `smd psws save-keys` and put the file on the stick ([INSTALL.md §4](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#4-reflashing-or-replacing-a-station-keep-its-keys)) |

Two commands that are **not** on this table because they are decisions, not
repairs: `smd update --apply` (only when your admin says a release is
blessed — [day-2.md](day-2.md#updates--who-decides-and-what-you-run)) and
`sigmond-setup --reconfigure` on the `[host]` (for wrong answers or a new grid
square).

---

## What to send when you ask for help

Send these four outputs, plus your [designator](glossary.md) and grid square.
It is the same set the
[operator front page](README.md#getting-help--what-to-send) asks for, and it
answers most questions in one round trip — `[VM]`:

```bash
smd doctor
smd status
smd version
cat /etc/sigmond-appliance/version    # the image, not what you run now
```

That last file is written once at install time and never changes, so it says
which image you *started from*, not what you are running now —
`smd version` is what you are running now
([day-2.md](day-2.md#knowing-what-you-are-actually-running)).

**Add whatever the symptom section told you to run.** A few worth naming:

| If your symptom was | Also send |
|---|---|
| Anything about spots or uploads | `smd sink status`, and a minute of `smd watch uploads` |
| PSWS | `smd psws status` |
| GPS or timing | `smd watch gpsdo --once` |
| A failed unit | `systemctl --failed --no-pager`, then `systemctl status <unit> --no-pager` and `smd admin log <client> --files` (that last one follows the log until you press Ctrl-C; it changes nothing) |
| Disk | `df -h /` |
| Radio not found | `lsusb` |

**Paste text, don't screenshot.** A screenshot of a terminal cannot be searched,
diffed, or grepped, and it usually crops the one line that mattered. Copy the
text out of your terminal and paste it.

**Where to send it:** your [fleet admin](glossary.md) — the person who gave you
the image — or the HamSCI DASI2 operators group via <https://hamsci.org/>.

**Ask early.** A station that has been quietly broken for a week has lost a week
of science, and nobody minds a false alarm.

---

## What NOT to do while troubleshooting

The full list with the reasoning behind each one is
[do-not-touch.md](do-not-touch.md). The five that matter most while you are
chasing a fault:

- ⛔ **Don't `sudo smd`.** It refuses, and it is telling you the truth: it
  elevates itself when a verb needs root.
- ⛔ **Don't delete files to free disk space.** You cannot tell the station's
  scratch from the day's science. Ask.
- ⛔ **Don't `apt upgrade`, `pip install`, or `git pull`** anywhere on the
  station. The checkouts are pinned on purpose, and nothing on the station
  holds the packages — which is why apt is off-limits; a hand-installed one
  silently breaks the next update
  ([day-2.md](day-2.md#three-things-never-to-do-by-hand)).
- ⛔ **Don't run `smd doctor --fix` or `smd update --apply`** unless your fleet
  admin has told you to. The plain forms this page uses — `smd doctor` and
  `smd update` — are read-only; those two flags are exactly what turn them into
  changes to a working station.
- ⛔ **Don't restart things repeatedly.** One restart is diagnosis; three is
  destroying the evidence somebody needs to find the actual cause.

And one that is not a prohibition but a habit: **write down what you changed and
when.** "It started on Tuesday, and on Monday I moved the GPS antenna" is worth
more than any command on this page.
