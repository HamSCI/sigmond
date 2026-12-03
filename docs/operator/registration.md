# Getting your data accepted — registration

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond f3b0c6e on 2026-11-18 — whole page re-read; the sink-switch start state and the destinations checked against `smd sink --help` and the routing code. Earlier: sigmond 5554c6e on 2026-11-13 — `smd psws` and `smd config psws` against `--help` and psws.py, timers against the unit files, uploader unit names against bin/smd; sample outputs dated 2026-08 not re-run. Routing passages: sigmond 37c46f1 on 2026-11-13 — every spot goes to wsprdaemon.org, checked against uniform_routing.py, uploader_manifest.apply_proxying, upload.py, bin/smd `watch uploads` and wspr-recorder's hs_uploader_shim.py. Earlier: sigmond 913bfed on 2026-10-23 — sink words checked against commands/sink.py and commands/config.py (sink control step 2b part 2); earlier, at 6406025 on 2026-10-10: remote-access words and the addresses the host relays checked against commands/remote.py, the wizard's switch and the appliance console panel; held packages against sink_doors.py
> **Canonical for:** getting a station's uploads accepted (PSWS, wsprnet, pskreporter, wsprdaemon; airframes.io, optional)

Your station starts hearing signals the moment the install finishes. This page
is about the other half: making the four places your data goes **accept** it and
file it under your name. Unfamiliar words are in the [glossary](glossary.md).

The good news first, because it saves most people an afternoon of worry:

- **wsprdaemon.org** — nothing to register; it registers itself on your first
  upload. Your station sends its WSPR, FT8/FT4 and MSK144 spots here.
- **wsprnet.org** — nothing to register. Ever. wsprdaemon.org forwards your
  WSPR spots to it.
- **pskreporter.info** — nothing to register. Ever. wsprdaemon.org forwards
  your FT8, FT4 and MSK144 spots to it.
- **PSWS (HamSCI)** — **the only place you fill in a form.** One account, one
  site, one instrument per product, then paste one key.

One more place stays **off unless you turn it on**: airframes.io, which collects the aircraft
messages hfdl-recorder decodes.  It needs an account of your own.  See §9.

So: read the first three sections to learn *where to look* for your data, and
budget your real effort for PSWS.

Every command below is tagged `[VM]` or `[host]` on the line above it, so a
whole block is safe to copy. Nearly all of them are `[VM]` — the decoder VM,
which you reach with `ssh -p 2222 hamsci@<host address>` (see
[the operator front page](README.md#two-machines-in-one-box)). The console panel
prints that address for your station.

---

## 1. What the wizard already did

The setup wizard you answered during the install
([INSTALL.md §7](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#7-answer-the-setup-questions))
collected your whole identity and wrote it to one file,
`/etc/sigmond/site-profile.toml`, from which every recorder is configured. You
do not edit that file by hand and you do not repeat yourself per program.

| The wizard asked | What it becomes | Who uses it |
|---|---|---|
| **Reporter ID** (e.g. `AC0G/B4`) | `[reporters] reporter_id` | wsprnet, wsprdaemon — this *is* your identity there |
| **Grid square** (e.g. `EM38ww`) | `[station] grid_square` | all four; also the station's own coordinates |
| **Station designator** | `site-profile.toml` `[host].hostname` | names the VM and the radio's channels |
| **PSWS station + instrument IDs** *(optional, skippable)* | `[psws]` and `[psws.instruments]` | PSWS only |
| **Remote access** *(no question; every install registers)* | the RAC tunnel | your fleet admin, not a data path |

Note what is **not** on that list: the wizard never asks for your callsign. It
takes the part of the reporter ID before the `/` or `-` — `AC0G/B4` and
`AC0G-B4` both give `AC0G` (source: `scripts/proxmox/sigmond-wizard.sh`,
`CALLSIGN="${REPORTER%%[/-]*}"`) —
and stores it as `[station] callsign`. That derived, unsuffixed call is exactly
what pskreporter wants (§3), which is why you never typed it twice.

If you gave it PSWS IDs, it also **generated your PSWS upload key** —
`/etc/hs-uploader/keys/id_ed25519_host` — and armed the login banner that keeps
reminding you about it, but it deliberately did **not** try to register the key:
that step needs copy-and-paste, and the install console has none (source:
`lib/sigmond/commands/config.py`, `_report_station_key()`). §5 is where you
finish it.

To see what it recorded — `[VM]`:

```bash
smd psws status
```

On a station that is fully enrolled this looks like AC0G/B4 does today:

```
PSWS enrollment — site
  ✓ station id         S000170
  ✓ hf-timestd id      171
  ✓ mag-recorder id    372
  ✓ station key        /etc/hs-uploader/keys/id_ed25519_host
  ✓ key verified       2026-08-17T22:33:29Z
```

On a station that skipped PSWS at the wizard it says so plainly, and nothing is
wrong — that is DASI002 today:

```
PSWS enrollment — site
  [psws] disabled in site-profile.toml — nothing to do
```

> **If you skipped the PSWS questions and now have IDs**, don't re-run the whole
> wizard from scratch: from the **host**, run `sigmond-setup --reconfigure`. It
> asks the questions again but pre-fills only some answers: type your reporter
> ID again, and type the PSWS IDs at their questions
> ([INSTALL.md §12](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#12-moving-a-station-staged-in-one-place-deployed-in-another)).

---

## 2. wsprnet.org — nothing to register

There is no account, no key, no form, and no waiting on anyone. WSPR reporting
works on the honour system: your **reporter ID** is your identity, and the
first spot that reaches wsprnet creates you in the database.

Your station sends its WSPR spots to wsprdaemon.org (§4). wsprdaemon.org keeps
them and forwards a copy to wsprnet under the reporter ID each spot carries,
which is your station's own.

That is exactly why the reporter ID matters. It is one per receiver *and*
antenna — `AC0G/B4`, `AC0G/B1`, `AC0G/S` are three different reporters at one
callsign — so that a site with several receivers doesn't blur them together
(source: `hs-uploader/docs/PER-SITE-SETUP.md` §2).

**On a testbed it may not be a callsign at all.** A station that is not meant to
put data in the public databases — no antenna, or still being built — can be
given a plain [designator](glossary.md) instead: our own DASI002 reports
`DASI002`, with no callsign anywhere in it, and `smd admin instance list` shows
that for all three of its recorders. That is legitimate and is **not** a wizard
answer to go and correct. A real station's reporter ID is `CALL` or
`CALL/SUFFIX`; whatever `smd admin instance list` prints is what to search on.

**How to confirm:** go to [wsprnet.org](https://wsprnet.org), open the
**Database** tab, and search for your reporter ID in the *Reporter* field. Rows
should appear about fifteen minutes after you run `smd sink upload`
([INSTALL.md §9](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#9-fifteen-minutes-later--check-its-alive)).
That command refuses while GRAPE or the magnetometer packages a day (about
01:00 to 05:00 UTC); run it again when that finishes.

You can also watch it happen from the station, which is faster than reloading a
web page and tells you *why* if nothing is shipping — `[VM]`:

```bash
smd watch uploads
```

That prints one line per two-minute WSPR cycle, e.g.
`[21:48:05] cycle 21:48   wsprnet    0   wsprdaemon  199   ft8  312   ft4    0   tar 12.3kB`.
It keeps printing until you press Ctrl-C; it changes nothing. The `wsprdaemon`
count tells you the cycle left the station. The `wsprnet` count always reads 0.
wspr-recorder posts nothing to wsprnet itself; wsprdaemon.org forwards the
spots there.

#### When it says "no active uploader"

There is a **fourth** answer, and it is the one you get on a station whose
recorders are switched off. It **returns immediately** — there is nothing to
Ctrl-C, and the command has not failed:

```text
  ✗  uploads-watch: no active uploader on this host (wspr-uploader.service,
     wspr-recorder@*, psk-recorder@*, wd-upload-hs@* all inactive).
```

It means exactly what it says: none of the units that could be shipping spots
are running on this station, so there is nothing for the watcher to watch. On a
station like DASI002 that is **correct and deliberate** — no HF antenna, so the
spot recorders are not [enabled](glossary.md) and its station sink switch holds
uploads back (§6). Confirm which it is — `[VM]`:

```bash
smd sink status
smd component list
```

`⚠ site sink: off`, `⚠ site sink: fill` or `⚠ site sink: hold (legacy)` in the first, or a LIFECYCLE of
`binary, on PATH` / `configured` rather than `enabled, running` for
`wspr-recorder` and `psk-recorder` in the second, and you have your answer:
nothing is wrong, this station is not meant to be uploading spots
([day-2.md → *Installed, enabled, shown*](day-2.md#installed-enabled-shown)).
If instead `smd sink status` says `site sink: upload` and you still get this line, that is a real
finding — send it to your fleet admin.

The four unit names in the message are internal plumbing and appear nowhere else
in these pages: `wspr-uploader.service` is the standalone WSPR uploader that a
station with several receivers runs, `wd-upload-hs@*` is a legacy
wsprdaemon-client unit that the check still looks for, and the two `@*`
recorder patterns are the per-reporter recorder instances, which ship their
spots from inside the recorder. That an operator-facing message names units
no operator page explains is
[docs-gap ledger row 27](../contributor/docs-gap-ledger.md).

---

## 3. pskreporter.info — nothing to register

Same story: no account, no key. Your station puts its FT8/FT4 spots, and its
MSK144 spots if it runs meteor-scatter, into each WSPR cycle's upload to
wsprdaemon.org. wsprdaemon.org forwards them to pskreporter; your station does
not connect to pskreporter itself. Which name pskreporter shows for those
spots, your bare callsign (`AC0G`) or your full reporter ID (`AC0G/B4`), is
not settled yet. We are confirming it with the owner of the wsprdaemon.org
server. Until then, search for both.

**How to confirm:** at [pskreporter.info](https://pskreporter.info), look
yourself up as the **receiver** (sometimes labelled *monitor*) — "signals
received by `AC0G`" or by `AC0G/B4` — **not** as a sender. This trips up nearly everyone: a
station that is working perfectly shows nothing at all if you search it as a
transmitter. It cost one of our sites an afternoon of debugging a system that
was never broken.

Or, again from the station — `[VM]`:

```bash
smd watch uploads
```

The `ft8` and `ft4` counts on each WSPR cycle line are the FT8 and FT4 spots
that left in that cycle's upload to wsprdaemon.org, which forwards them to
pskreporter. A line that starts `PSKReporter` comes only from a psk-recorder
that still posts to pskreporter itself; a station on the wsprdaemon.org route
prints none. If it returns at once with
`✗ uploads-watch: no active uploader on this host`, see
[when it says "no active uploader"](#when-it-says-no-active-uploader) — that is
a station with its recorders switched off, not a fault.

> **Don't poll pskreporter's query API.** It is rate-limited, and a script that
> checks it in a loop will get you blocked. Look at the web page, or use
> `smd watch uploads` locally as often as you like.

---

## 4. wsprdaemon.org — it registers itself

wsprdaemon.org receives your station's spots: WSPR, with the noise readings
of each cycle, plus FT8/FT4 and MSK144. It keeps them and forwards copies to
wsprnet (§2) and pskreporter (§3). You do **not** email anyone and you do **not** pre-register a key. The first time your station
tries to upload, this happens by itself (source:
`hs-uploader/docs/PER-SITE-SETUP.md` §4):

1. The station tries a secure (SFTP) login to the gateway as your reporter ID
   with `/` turned into `_` — `AC0G/B4` logs in as `AC0G_B4`. On a brand-new
   station this is refused, because the gateway has never seen you.
2. It automatically falls back to a plain FTP drop that carries your reporter
   ID **and your public key** alongside the data.
3. The gateway registers that key for you and the station switches to the
   secure path on its own. That provisioning is **gateway-paced and can take a
   while** — it is not something your station controls or can hurry
   (`hs-uploader/docs/PER-SITE-SETUP.md` §4.3).

**Your data flows the whole time** — during step 2 as much as after step 3.
There is nothing for you to do at any point, and nothing to check up on unless
data stops.

**How to confirm:** the `wsprdaemon=` counter in `smd watch uploads` — `[VM]`:

```bash
smd watch uploads
```

A number bigger than zero means the cycle shipped. The gateway side of it (has
wsprdaemon.org actually got your rows?) is not visible from your station; ask
your fleet admin, who can query the collector directly. An immediate
`✗ uploads-watch: no active uploader on this host` means the recorders are not
running here at all —
[when it says "no active uploader"](#when-it-says-no-active-uploader).

---

## 5. PSWS — the one portal step

[PSWS](https://pswsnetwork.eng.ua.edu/) is HamSCI's Personal Space Weather
Station network. Your station's **daily** products go here: the GRAPE
time-standard dataset from `hf-timestd`, and the magnetometer day-file from
`mag-recorder` if you have an RM3100. Unlike the three spot networks, PSWS
files data under IDs it issues to you, and it accepts uploads only from a key
you have registered. Hence a form.

This is the only part of registration with an outside dependency — a portal you
do not control — so start it early rather than last.

### 5a. Get the IDs (in a browser, once)

1. Go to **<https://pswsnetwork.eng.ua.edu/>** and create an account.
2. Create a **Site** — one per physical location. PSWS assigns it a **station
   ID** that looks like `S000418`.
3. Add an **Instrument** under that one site for each product you will send:
   the RX888 (GRAPE, from `hf-timestd`) and, if you have one, the
   magnetometer (`mag-recorder`). Each gets its own **instrument ID**, a plain
   number. AC0G's bare-metal station `sigma` has two under `S000418`: `367`
   for the RX888 and `401` for the magnetometer.

One station ID with an instrument ID per product: sigmond expects this
arrangement first. The portal used to allow one instrument per station, so an
older site may hold its magnetometer under a station ID of its own. That still
works; the last command below shows how.

> **There is one address: `https://pswsnetwork.eng.ua.edu/`.** It is both the
> portal you register in and the SFTP server your station uploads to, and it is
> what `smd psws enroll` prints (`lib/sigmond/psws.py`, `PSWS_PORTAL`).
>
> Two older names circulated in HamSCI docs — `pswsnetwork.caps.ua.edu` and
> `pswsnetwork.org`. **Neither resolves any more** (checked 2026-09-19, from
> three networks). If you find one in a document, it is stale; nothing is
> served there to fall back to.
>
> ⚠ The portal's TLS certificate expired 2026-09-16, so a browser will warn and
> `curl` without `-k` returns nothing. That is cosmetic for *stations*: uploads
> go over SFTP on port 22 and are unaffected. Report it upstream rather than
> teaching operators to bypass certificate checks.

If you already gave these to the wizard, or to `smd bringup` on your own
Linux machine, skip to 5b. If not:

- **On a Proxmox appliance**, put them in from the **host** with
  `sigmond-setup --reconfigure` (§1). That is easier and safer than editing
  files.
- **On your own Linux machine** (no Proxmox host) — `[VM]`:

  ```bash
  smd config psws --station S000418 \
                  --instrument hf-timestd=367 --instrument mag-recorder=401
  ```

  `smd config psws` writes the ids into `/etc/sigmond/site-profile.toml`,
  creating that file when the machine has none, and then runs
  `smd config render`. Render copies them into each recorder's own
  configuration. Ids you leave out stay as they were.

  For a magnetometer that the portal enrolled under its own station, add
  `--instrument-station mag-recorder=S000082` (with that station's ID).

### 5b. Register the key

Your station already has a key; PSWS needs the public half. Log into the VM
over ssh and **the login banner shows it to you**, along with what to do with
it — that is what the banner is for, and it keeps nagging at every login until
the job is done.

To print the same thing on demand — `[VM]`:

```bash
smd psws enroll
```

It creates the key if it is somehow missing, then prints your station ID, the
public key (one long `ssh-ed25519 AAAA…` line), and the portal steps. Copy that
whole line — no line breaks, nothing trimmed — and paste it into the SSH-key
field for your **site** on the PSWS portal.

`enroll` and `verify` write files that belong to root, so `smd` re-runs itself
under `sudo` and **you should expect a password prompt** (source: `bin/smd`,
`_need_root()`). That is normal, not a failure. `smd psws status` and the login
banner never ask.

> **Two key names, one of them stale — and you will meet both.** Your station key
> is `/etc/hs-uploader/keys/id_ed25519_host` — note the **`_host`** suffix. That
> is what `smd psws enroll`
> creates (`lib/sigmond/psws.py`, `STATION_KEY`) and what the uploader manifest
> writes into `/etc/hs-uploader/pipelines.toml`. The name **without** that
> suffix — `/etc/hs-uploader/keys/id_ed25519` — is the *legacy shared*
> key from an older scheme, and sigmond's own checks accept either
> (`lib/sigmond/upload_creds.py` says so in as many words). But **mag-recorder
> still defaults to the legacy name** (`mag_recorder/config.py:191`), so on a
> station that has only the new key it prints
> `⚠ uploader.ssh_key_file does not exist: /etc/hs-uploader/keys/id_ed25519` in
> `smd status` — true about that filename, misleading about your enrolment.
> Live 2026-08-23: dasi002 has only `id_ed25519_host` and prints the ⚠; b4 has
> both files and does not. ⛔ Do not run the `ssh-keygen` that message suggests —
> `smd psws enroll` is what creates the key. Tracked as
> [docs-gap ledger row 30](../contributor/docs-gap-ledger.md).

> **Older guides describe something else** — a per-recorder RSA key pushed with
> `ssh-copy-id` and a TOKEN from the portal, via a `setup-psws-keys.sh` script.
> That procedure is retired (2026-10-01).  One key per uploading machine,
> `/etc/hs-uploader/keys/id_ed25519_host`, serves every PSWS product, and
> `smd psws enroll` / `smd psws verify` are the whole flow.  Follow this page.

While the station sink switch reads `upload`, waiting costs nothing. The recorders
keep recording and the day's files queue up locally; they upload once the key is
accepted. Files built while the switch read `off` stay on the station and never
ship ([§6](#6-confirming-everything-flows) explains the switch).

### 5c. Prove it works

Back on the VM — `[VM]`:

```bash
smd psws verify
```

This makes one real login to PSWS as your station ID. On success it prints
`✓ SFTP login OK as S000NNN@pswsnetwork.eng.ua.edu`, records the fact in
`/etc/sigmond/.psws-verified`, and the login banner stops nagging. If it fails
it tells you which of the two ways it failed:

| What it says | What it means | What to do |
|---|---|---|
| `cannot reach pswsnetwork.eng.ua.edu:22` / `timed out` | network or firewall, not registration | check the station's internet; retry later |
| `SFTP login FAILED … public key not registered at the portal yet?` | the key isn't on the portal (or is a different one) | re-run `smd psws enroll`, paste the key again — carefully, whole line |

Then check the recorded state — `[VM]`:

```bash
smd psws status
```

`✓ key verified <timestamp>` is the finish line for registration.

> **The remedy that block prints is not the operator's path.** Each line of the
> `━━━ PSWS upload not finished ━━━` block ends with
> `finish:  smd config hf-timestd edit   (records locally regardless)`.
> (You will also see the same verb written the other way round —
> `smd config edit hf-timestd` — in `smd component list`'s upload-readiness
> block. Both orders parse, but they are **two different flows**: `smd config
> hf-timestd edit` is the recorder-first form and runs the guided PSWS
> key/station-id wizard (`psws.cmd_edit`); `smd config edit hf-timestd` is the
> verb-first form and runs the client's own `deploy.toml [contract.config]`
> edit entry point (`cmd_config_edit_client`) — `bin/smd`'s `config_command`
> dispatch routes them to different functions (read live on b4 2026-08-23).
> Neither is yours to run unless your fleet admin says so.) Do
> **not** run it: `smd config <client> edit` opens and rewrites a client's own
> configuration file, which is your fleet admin's job, not yours
> ([do-not-touch.md](do-not-touch.md#the-table)). The operator path for putting
> PSWS ids in is the one in §5a — `sigmond-setup --reconfigure` from the
> `[host]`, typing your reporter ID and the PSWS ids at their questions. The
> parenthesis is the useful half: *records locally regardless* means nothing is
> being lost while the ids are missing. That `smd status` hands the operator a
> command the operator guide forbids is
> [docs-gap ledger row 28](../contributor/docs-gap-ledger.md).
>
> **And one warning to expect and ignore.** `smd status` may still print that
> block naming an SSH key under
> `/home/timestd/.ssh/` or `/etc/mag-recorder/keys/` even after
> `smd psws status` says verified. Those are the paths of an older
> per-recorder key scheme; today one station key serves everything. If
> `smd psws status` shows `✓ key verified`, your uploads are enrolled. This is
> tracked as a docs-gap (row 7 in
> [`../contributor/docs-gap-ledger.md`](../contributor/docs-gap-ledger.md)).

### 5d. If you have a magnetometer

Nothing extra to do. It is worth knowing *why* there used to be, in case a
future problem looks like this one: PSWS only ingests a magnetometer day if the
daily zip contains exactly one file named `<site>-<YYYYMMDD>-runmag.log` in the
sensor's native line format. For several days in August 2026 this station's
zips arrived, were stored, and were never ingested for exactly that reason.
`mag-recorder` has produced the right file automatically since 2026-08-22
(commit `d0a37b9`), so a current station gets this for free.

**What this means for you:** nothing — unless the PSWS page shows GRAPE data
but no magnetometer data for the same days. If you see that, tell your fleet
admin and quote this paragraph; it is a known failure shape, not a mystery.

---

## 6. Confirming everything flows

Registration is done when all of these show data. The waits are typical, not
guarantees — propagation may simply be poor, and a band with nothing on it
produces no spots no matter how healthy your station is. Each wait starts when
the station sink switch reads `upload`: a new station sends no data until someone
runs `smd sink upload`, and the end of this section explains the switch.

| Product | Where to look | Typically appears |
|---|---|---|
| **WSPR, FT8/FT4 and MSK144 spots** → wsprdaemon.org | `smd watch uploads`, the `wsprdaemon` count | each 2-minute cycle; the very first ever may go the slower FTP route until the gateway registers you (§4) |
| **WSPR spots** → wsprnet.org, forwarded by wsprdaemon.org | [wsprnet.org](https://wsprnet.org) → Database → *Reporter* = your reporter ID | within ~15 minutes (2-minute cycles, then wsprdaemon.org's forwarding) |
| **FT8 / FT4 and MSK144 spots** → pskreporter.info, forwarded by wsprdaemon.org | [pskreporter.info](https://pskreporter.info) → your **callsign as receiver** | after wsprdaemon.org receives the cycle that carried them; the server sets the pace |
| **GRAPE daily dataset** → PSWS | your site's page on the PSWS portal | next day — packaged and uploaded at **01:00 UTC** for the previous UTC day |
| **Magnetometer daily file** → PSWS | your site's page on the PSWS portal | next day — uploaded at **03:00 UTC** |

The two PSWS rows are vaguer than the rest on purpose: **nobody has yet written
down what the portal's data view actually looks like** or how to navigate to
your site's files (docs-gap row 8). If you get an account and work it out, tell
your fleet admin so those two cells can name the page properly.

The daily timers are real and checkable — `[VM]`:

```bash
systemctl list-timers --all grape-daily.timer mag-recorder-upload.timer
```

Those are the correct names (verified live on both fleet stations, 2026-08-23).
On b4, which has a magnetometer, **both** rows appear —
`grape-daily.timer → grape-daily.service` at 01:0x UTC and
`mag-recorder-upload.timer → mag-recorder-upload.service` at 03:0x UTC.

⚠ **On a station where the magnetometer timer was never enabled, only
`grape-daily.timer` is listed, and systemd says nothing about the other one.**
dasi002 printed exactly one row and `1 timers listed.` — no error, no mention of
the name it could not show, even with `--all`. The timer is **installed and
loaded but not enabled**: `systemctl show mag-recorder-upload.timer` reads
`UnitFileState=linked  LoadState=loaded  ActiveState=inactive` there, against
`UnitFileState=enabled  ActiveState=active` on b4 (live, 2026-08-23). A timer
that is not enabled is never started, so it never gets a next-elapse time and
`list-timers` has nothing to print. That is about **enablement**, not about
whether `mag-recorder` happens to be running right now. So a missing second row
means "the magnetometer upload was never switched on here", not "the timer is
broken". If you *do* have an RM3100 and only one row appears, that is worth
reporting — start at
[troubleshooting.md → *Magnetometer flat line, or mag-recorder says failed*](troubleshooting.md#magnetometer-flat-line-or-mag-recorder-says-failed).

Once its station sink switch reads `upload`, a station finished on Tuesday
afternoon shows spots the same afternoon and its first PSWS products on
Wednesday. A new station starts at `off` until someone runs `smd sink upload`. A station
installed from the repositories rather than the USB image holds every upload the
same way. Don't judge PSWS on day one.

> **One switch that stops every upload at once.** The station sink switch (older pages call it the site sink switch, and `smd sink status` still prints `site sink`) decides what
> leaves the station, and someone may have set it to send no data on purpose. Check it
> with `smd sink status` — `[VM]`:
>
> ```bash
> smd sink status
> ```
>
> | It says | Meaning |
> |---|---|
> | `✓ site sink: upload (store and send)` | normal |
> | `⚠ site sink: off — no data ships and no backlog builds` | no data leaves; only the heartbeat goes out, on a station that still sends one. A new station starts here, with the reason `new station: …`, until someone checks it and runs `smd sink upload`; a bench machine being provisioned sits here too. `smd sink upload` sends the GRAPE and magnetometer packages for today and yesterday (UTC), even if the station built them while off. Older packages stay on the station, and nothing else recorded before it ships. Some stations built before v3.69 run senders of their own, and the station sink switch does not stop them: psk-recorder or meteor-scatter set to `direct`, B4's wspr-uploader, hfdl-recorder's airframes.io feed, if someone turned it on. Ask your fleet admin |
> | `⚠ site sink: hold (legacy) — stores for a while and sends no data; …` | an older pause, set with `smd upload hold`. The station keeps FT8 spots for one hour and WSPR spots for 24 hours, then drops them. `smd sink upload` sends what remains; `smd sink off` drops it. DASI002 reads `no HF antenna; no PSWS station/instrument ids` |
>
> A station whose software carries the sink switch files (sink control step 2b
> part 2) words the site line differently, and adds a line for each client after it:
>
> | It says | Meaning |
> |---|---|
> | `✓ site sink: upload (store and send); set <time> by <who> — <reason>` | normal |
> | `⚠ site sink: fill (store and send nothing); set … by … — <reason>` | a pause: the station stores and sends no data. Until v3.79, the station keeps FT8 spots for one hour and WSPR spots for 24 hours, sent or not. `smd sink upload` sends what remains, oldest first |
> | `⚠ site sink: off (nothing ships and nothing new is stored for upload); set … by … — <reason>` | no data leaves and nothing new is stored for upload; data stored before `off` waits and ships when the switch rises. A new station starts here, with the reason `new station: …` |
> | `<client>: its file reads fill; effective fill, set by its own switch` | that one client sends nothing, even while the station sink switch reads `upload`. Only your fleet admin raises it |
> | `✗ UNMANAGED: …`, `✗ cannot check: …`, `✗ mirror mismatch: …` | a fault: a sender that still runs outside the switch, one sigmond could not read, or `[uploads]` disagreeing with the switch. Ask your fleet admin |
>
> When the switch leaves `off`, `smd sink upload` moves every GRAPE package and
> magnetometer zip still waiting from before yesterday (UTC) into `/var/lib/timestd/upload-held/<UTC time>/` and
> `/var/lib/mag-recorder/upload-held/<UTC time>/`, where nothing removes them; ask
> your fleet admin before you delete them.  The packages for today and yesterday stay
> in place and ship.
>
> `smd upload hold` and `smd upload discard` still work.  On a station with the sink
> switch files they set `fill` and `off`; on an older one, the legacy modes that
> `smd sink status` reports as `hold (legacy)` and `off`. Ask your fleet admin
> before changing the switch, unless the reason reads `new station: …` and you have
> just finished INSTALL.md §9. On a station that still sends the 5-minute
> [heartbeat](glossary.md) (on hold since v3.84), the heartbeat ignores the
> switch, so such a station still shows up on the fleet board while it sends no data.
>
> On a station that has not enrolled in PSWS the command also prints one or more
> lines like `uploader-manifest: skipping pipeline grape-psws (hf-timestd) —
> unresolved identity: instrument_id, station_id`. Read that as: *"I know how to
> ship this product, but I have not been told which PSWS ids to file it under, so
> I am leaving it alone."* A **pipeline** is one product-to-destination route
> (`grape-psws`, `mag-psws`), and **unresolved identity** names the ids that are
> missing. One line per product you have not enrolled; they disappear as §5 gets
> finished, and the recorder keeps recording locally either way.

---

## 7. Returning station, or moving a station

**Reflashing a station, or replacing it with new hardware?** Save the old
machine's keys before you wipe it. On the old station, `smd psws save-keys`
writes `site-keys.tar.gz` into your home directory; copy it off the station and
onto the install stick. The installer restores the keys, and **your PSWS
registration carries over**, so you never touch the portal again. If the file
missed the stick, copy it to the new station and run
`smd psws restore-keys site-keys.tar.gz`. Either way, finish with
`smd psws verify`. [INSTALL.md §4](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#4-reflashing-or-replacing-a-station-keep-its-keys) gives the steps. Skipping them costs you
a fresh registration.

If you did not save them, that is recoverable: register the new station's key
at the portal exactly as in §5b, under the same site. Your station ID and
instrument IDs do not change.

**Moving a station that was built somewhere else?** Very common — stations are
staged at a workbench and shipped to their real home, which means the grid
square is wrong. After it is physically installed, from the **host**:

```bash
# [host] — on the Proxmox host, not the VM
sigmond-setup --reconfigure
```

Type the new grid square. The wizard asks for your reporter ID and PSWS ids
afresh, and pressing Enter at the PSWS station ID skips PSWS, so have them at
hand. It keeps your remote-access number, your PSWS key registration and the
station sink switch. The wizard restarts the recorders itself, so you restart
nothing. Then check the identity in the `[VM]` with
`grep -E 'reporter_id|callsign|grid' /etc/sigmond/site-profile.toml`. If
`smd sink status` says `site sink: off` with the reason `new station: …`, run
`smd sink upload`. For any other reason, ask your fleet admin. Check wsprnet
about fifteen minutes later
([INSTALL.md §12](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#12-moving-a-station-staged-in-one-place-deployed-in-another)).

---

## 8. What can go wrong here

Five failures account for nearly all of it. Each has a first move you can make
yourself; the full diagnosis for each lives in
[troubleshooting.md](troubleshooting.md), under the heading named below.

| Symptom | First move | Then see |
|---|---|---|
| **No spots on wsprnet** after 30 minutes | `smd watch uploads` — three answers to tell apart. If it **returns at once** with `✗ uploads-watch: no active uploader on this host`, this station's recorders are switched off and zero spots is expected ([above](#when-it-says-no-active-uploader)). If it sits there printing **nothing at all**, the problem is decoding, not registration. If it prints cycle lines with a `wsprdaemon` count above 0, the station is shipping, and a `wsprnet` count of 0 is normal (§2). Check that you are searching the right identity with `smd admin instance list` (its REPORTER ID column, e.g. `AC0G/B4`) or in `/etc/sigmond/site-profile.toml` under `[reporters] reporter_id`; if the identity is right, wsprdaemon.org's forwarding is the next suspect, and only your fleet admin can check it | [troubleshooting.md → *No spots on wsprnet*](troubleshooting.md#no-spots-on-wsprnet) |
| **Nothing on pskreporter** | Search your callsign **as receiver**, not sender (§3) — that is the answer more often than not | [troubleshooting.md → *Nothing on pskreporter*](troubleshooting.md#nothing-on-pskreporter) |
| **Uploads pending, and the number keeps growing** | `smd sink status` first (§6); the station sink switch may hold uploads back | [troubleshooting.md → *Uploads pending and growing*](troubleshooting.md#uploads-pending-and-growing) |
| **PSWS not verified** | `smd psws verify` and read which of the two failures it reports (§5c) | [troubleshooting.md → *PSWS not verified*](troubleshooting.md#psws-not-verified) |
| **PSWS has GRAPE data but no magnetometer data** | Nothing to fix locally — tell your fleet admin, and quote §5d | [troubleshooting.md → *PSWS not verified*](troubleshooting.md#psws-not-verified) |

When you ask for help, send the four outputs listed on
[the operator front page](README.md#getting-help--what-to-send), plus
`smd psws status`.

---

## 9. airframes.io — optional, off by default

If your station runs **hfdl-recorder**, it decodes the HFDL data links between aircraft and their
ground stations, on 3 to 22 MHz.  It always keeps those decodes on the station, one file per band
under `/var/lib/hfdl-recorder/`.  HamSCI uses hfdl-recorder for timing, from the ground stations'
squitters, and needs nothing from airframes.io.

[airframes.io](https://app.airframes.io) gathers HFDL decodes from listeners around the world and
maps the aircraft.  hfdl-recorder can send your decodes there as they arrive.  The feed ships
**switched off**, because airframes.io needs an account and a station registered in your name.
Turn it on only if you want to share.

**To turn it on** — the steps live in hfdl-recorder's README, under
[*Feeding airframes.io*](https://github.com/HamSCI/hfdl-recorder#feeding-airframesio).  In short:

1. Create an account at <https://app.airframes.io>.
2. Register a station under it, with the software set to `HFDL-DUMPHFDL`.  Note the station name
   you chose; airframes.io matches it exactly, capitals included.
3. In `/etc/hfdl-recorder/hfdl-recorder-config.toml`, under `[sinks]`, set
   `airframes_io = true` and `airframes_station_id` to that name.  Leave `station_id` under
   `[station]` as it is: your own HFDL records keep that name.
4. Check the file and restart — `[VM]`:

   ```bash
   sudo -u hfdlrec hfdl-recorder validate --json | jq .ok    # → true
   sudo systemctl restart hfdl-recorder@<radiod-id>
   ```

5. Within about 15 minutes of the first aircraft heard, your station appears at
   `https://app.airframes.io/stations/<your-station-name>`.

**Things to know:**

- airframes.io accepts the connection even when the station name does not match a registered
  station, then throws the messages away.  An empty station page after an hour, with traffic on
  the bands, almost always means a mismatched name.
- This feed runs outside the station sink switch (§6, and the
  [glossary](glossary.md)): `smd sink` does not stop it.  To stop it, set `airframes_io = false`
  and restart hfdl-recorder.
- To turn it off, reverse step 3.  Nothing else on the station depends on it.

