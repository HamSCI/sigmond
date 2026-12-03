# Glossary — the words this guide uses

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond f3b0c6e on 2026-11-18 — whole page re-read; release, dormant/adopt, storage, archive, instance-split, sink-path and time-station entries checked against bin/smd, the catalog, hf-timestd's README and `smd <verb> --help`. Earlier: sigmond 5554c6e on 2026-11-13 — terms, defaults, timers and sink wording checked against bin/smd, commands/sink.py, the catalog, systemd units and mag-recorder 418bd57. Routing passages: sigmond 37c46f1 on 2026-11-13 — every spot goes to wsprdaemon.org, checked against uniform_routing.py, uploader_manifest.apply_proxying, upload.py, bin/smd `watch uploads` and wspr-recorder's hs_uploader_shim.py. Earlier: sigmond 913bfed on 2026-10-23 — sink words checked against commands/sink.py and commands/config.py (sink control step 2b part 2); earlier, at 0340629 on 2026-10-10: remote-access words checked against commands/remote.py and the wizard's switch
> **Terms site, station, receiver, reporter ID, radio host, transporter and PSWS station ID** defined 2026-12-02 (Michael): a site is a place, a station is one computer running Sigmond, a reporter ID names a receiver.
> **Canonical for:** plain-English definitions of station vocabulary

Alphabetical. If a word in any operator page is not obvious, it should be here;
if it isn't, that is a bug in the docs — tell your fleet admin. The
[scientist guide](../scientist/README.md) defines its own vocabulary inline,
where the mechanism is, and sends you here for station and operator words —
plus the handful below that its pages use without defining.

> **"Verified against" names the commit *this page* was checked against — not
> your station.** Every operator page carries one, and they differ from page to
> page because pages are re-verified in batches. `smd version` on your station
> will print different commits again. That is expected and is not a sign your
> station is wrong or the page is stale; the line is there so you can tell your
> fleet admin *what* the page was true of.

| Term | What it means |
|---|---|
| **appliance** | The ready-made Sigmond USB image that installs a whole station — Proxmox host, decoder VM and all the software — onto a blank machine in one pass. The image carries one *release*. To put a station on a Linux machine you already run, follow [install-bare-metal.md](../install-bare-metal.md) instead. |
| **adopt** (`smd adopt`) | Start a component that bring-up installed but left *dormant*. `smd status` lists such a component under "adoptable"; `smd adopt <name>` shows the plan and asks before it acts. Use it after you plug in the hardware the component needs. |
| **archive drive** | An optional USB drive that holds raw IQ for weeks. `smd archive add` attaches it; hf-timestd's `timestd-archive.timer` copies each closed raw file onto it. See [day-2.md §3](day-2.md#3-disk--df--h-). |
| **dormant** | Installed but not started. Bring-up installs a component dormant when the hardware it needs does not answer (an RX888, a GPSDO, a magnetometer). `smd adopt` starts it once the hardware appears. |
| **canary** | One of two fleet stations, one Proxmox and one bare metal, that take every release first, so a bad release breaks two stations instead of all of them. |
| **client** | A *component* that records or ships a science product — `wspr-recorder`, `psk-recorder`, `hf-timestd`, `mag-recorder`, `meteor-scatter`, `hfdl-recorder`, `codar-sounder`, `gpsdo-monitor`. Every component that owns systemd units gets a block in `smd status`; the recording clients also get a summary line — see [day-2.md §1](day-2.md#1-smd-status--is-everything-running). |
| **component** | Anything `smd` manages and versions: a *client*, a shared library (`ka9q-python`, `hs-uploader`, `hamsci-dsp`), the radio server itself, or `smd`. `smd version` lists **every** component; `smd status` shows only the enabled clients among them, which is why the two lists are different lengths. |
| **client sink** (**sink**) | One client's store of data bound for a repository: its rows in `sink.db` and any upload spool waiting to ship. Each client has its own, even where several share one database file: `sink.db` names only that file, which every recorder writes into and the uploader reads from. Sigmond uses `/var/lib/sigmond/sink.db` where that file exists (older stations) and otherwise `/var/lib/hs-uploader/sink.db`. A *site* with several *stations* has the client sinks of every station's clients. |
| **client sink switch** (`smd sink <client>`) | A switch for one *client sink*: `off`, `fill` or `upload`, for that client alone. Planned; `smd sink` refuses a client name today, and `smd sink status` already says whether a client is held by its own switch or by the *station sink switch*. A client's data ships only when both switches allow it. |
| **codar-sounder** | A core client since 2026-11-12. It records CODAR ocean-radar transmitters and sends their arrival times to wsprdaemon.org. HamSCI uses those times to learn each transmitter's timing offset, which in turn sharpens the timing every station takes from WWV and WWVH. On a station with several receivers, `smd admin instance split codar-sounder` gives each receiver its own instance. A station brought up before that date may not run it yet. |
| **Costas array** | A pattern of tones whose time/frequency shifts never repeat, so a receiver can find *when* a burst started even in noise. The 2026-08-12 eclipse experiment transmitted one on 14.110 MHz; "the Costas client" is the recorder built for it. |
| **dBFS** | Decibels relative to full scale — signal level measured against the largest number the digitiser can represent, so it is always ≤ 0 and more negative means quieter. A receiver with nothing plugged in reads around −127 dBFS. |
| **decoder VM** (**VM**) | The virtual machine running inside the station computer, where `radiod` and every recorder actually run. Named after the *designator* (e.g. `AC0G-B4`). Commands tagged `[VM]` run here. |
| **designator** | The station name you give the *wizard* (e.g. `AC0G-B4`, `DASI2-01`). The VM takes the designator; the Proxmox host takes `<designator>-PM`. |
| **docs-gap ledger** | [`../contributor/docs-gap-ledger.md`](../contributor/docs-gap-ledger.md) — the project's running list of places where the software does not yet let a page say what it wants to say. Several of the ⚠ and ✗ lines you see every week are explained by a row in it, and the operator pages link straight to those rows. You may read it freely; it is written for contributors, so it names source files rather than actions. |
| **enabled** | A client this station has been told to run, so its systemd units exist and are started at boot. **`smd status` lists only enabled clients** (`smd status --help`: *"component names (default: all enabled)"*), so a client that is *installed* but deliberately switched off prints no block at all — which is not a fault. To see both at once, run `smd component list` and read its **LIFECYCLE** column. |
| **`fill`** (`smd sink fill`) | The pause: the station stores its data and sends none. Until v3.79 it keeps FT8 spots for one hour and WSPR spots for 24 hours; the station's trim then drops them, sent or not. `smd sink upload` sends what remains, oldest first. A station whose software predates the sink switch files reports this pause as `hold (legacy)`, and there `off` drops the stored backlog. |
| **fleet admin** | The person who gave you the image and watches the fleet board. Your first contact whenever something looks wrong. |
| **frpc** | The small program that holds the *RAC* tunnel open. It runs on the `[host]`, dials out to the gateway and keeps the six channels alive; you meet the name in `/etc/sigmond/frpc-host.toml` and in the host's `journalctl -u sigmond-rac-host`. |
| **GPSDO** | GPS-disciplined oscillator — a reference clock steered by GPS instead of by the temperature of your shack. We run the Leo Bodnar LBE-1421; it is required. |
| **GRAPE** | HamSCI's HF time-standard data product, and the reason the timing client records at all: one packaged dataset per UTC day, built by `hf-timestd` from the time-station channels and uploaded to *PSWS* at 01:00 UTC by `grape-daily.timer`. When these pages say "no GRAPE", they mean that daily dataset is not being produced. |
| **grid square** | Your Maidenhead locator. Strictly, the grid square is the first 4 characters (`EM38`, about 100 by 200 km), and with your callsign it names your *site*. Sigmond stores 6 characters (`EM38ww`, the subsquare, a few km) in its `grid_square` setting, and the *wizard* asks for those once. |
| **heartbeat** | A small status record a station sent to the fleet board every 5 minutes. If it stopped arriving the board turned the station red. **On hold:** since v3.84 the setup wizard turns it off, so a newer station sends none. A new way to report status, over the same upload path the data takes, is planned ([day-2.md](day-2.md#the-heartbeat--what-your-station-tells-the-fleet)). |
| **hfdl-recorder** | A core client since 2026-11-12. It decodes the HFDL data links between aircraft and their ground stations, and sends the ground stations' timing signals (*squitters*) to wsprdaemon.org for the same timing work as *codar-sounder*. Like codar-sounder, it runs one instance per receiver where a station has several (`smd admin instance split hfdl-recorder`). Sending decodes to airframes.io stays off unless you turn it on ([registration.md §9](registration.md#9-airframesio--optional-off-by-default)). |
| **holdover** | What a *GPSDO* does when it loses its GPS fix: it keeps producing a clock from its own oscillator, coasting and drifting slowly away from GPS. `smd status` prints `gpsdo=holdover` and marks it ⚠. The station keeps recording and keeps producing spots the whole time — it only loses timing quality, and it is a thing to report, not a thing to fix. |
| **host** (**PM**, **Proxmox**) | The bare machine itself, running the Proxmox virtualisation system; named `<designator>-PM`, web GUI on port 8006. Commands tagged `[host]` run here. |
| **igmp-querier** | A tiny always-on service on the VM that keeps your LAN switch forwarding the station's *multicast* streams. Switches stop forwarding multicast a few minutes after the last query, and then the recorders go deaf, so this exists to ask the question nothing else on a home network asks. One of the four components that are cheap to restart. |
| **in-process sender** | A sender that runs inside a recorder or in its own unit, outside hs-uploader: wspr-recorder's own uploader (or wspr-uploader), which sends to wsprdaemon.org alone; psk-recorder or meteor-scatter on a route that posts from the station; the magnetometer's fallback. With the sink switch files, sigmond turns each one off whenever its client reads below `upload`. `smd sink upload` and `smd update --apply` move every enabled psk-recorder and meteor-scatter instance onto the wsprdaemon.org route, whatever its upload flag says, unless its sink reads below `upload`. On that route neither one posts from the station. hfdl-recorder's airframes.io feed, off unless someone turned it on, stays outside the switch. |
| **installed** | Present on the station: the code is checked out and `smd version` prints its commit. Installed does **not** mean running and does not mean *enabled* — dasi002 listed 23 installed components while `smd status` showed 7 client blocks (live, 2026-08-23). |
| **ka9q-web** | The live receiver web page on the VM, port 8081: waterfall plus the channel list. The quickest "is the radio hearing anything?" check. |
| **multicast** | How `radiod` hands each channel to the recorders — one stream on your local network that many programs subscribe to at once. It is why the station needs wired Ethernet; Wi-Fi handles multicast badly. |
| **orphaned** | The tag `smd status` puts on a running unit that the station's current configuration no longer declares — usually left behind by a rename. Harmless, but worth naming to your fleet admin so it gets tidied. |
| **PPS** | "Pulse per second", the once-a-second tick a GPS receiver produces. The edge statistics `gpsdo-monitor` reports over USB are a liveness/health check only (OS-millisecond), not precision metrology — but hf-timestd does use the GPSDO's GPS/PPS as timing tier T5. |
| **preset** (radiod) | A named recipe in `radiod` for how to demodulate one channel — `iq`, `usb`, `lsb`, `am`, `fm`, `cw` and others the station's `presets.conf` defines. `iq` is raw complex baseband and is what every timing and archive channel uses. **Not** systemd's `preset` (below), which is a different word about whether a unit starts at boot. |
| **pskreporter** | [pskreporter.info](https://pskreporter.info) — the public database that shows your FT8, FT4 and MSK144 *spots*. *wsprdaemon* forwards them there; your station does not post to it. |
| **PSWS** | HamSCI's Personal Space Weather Station network and its [data portal](https://pswsnetwork.eng.ua.edu/), where the daily time-standard and magnetometer products land. Needs a PSWS station ID plus per-instrument IDs. |
| **PSWS station ID** (PSWS's term) | PSWS's name for a set of instruments at a *site* (an `S000123`-style id, with an instrument id for each of, say, its magnetometer and its RX888). It is not the same thing as a Sigmond *station*, which is one computer. These pages always write "PSWS station ID" for it, never bare "station". |
| **RAC** | Remote Access Channel — an outbound tunnel that lets your fleet admin reach the station from outside your router with no ports opened and no firewall changes. Every install sets it up; you switch it with `smd remote off` and `smd remote on`. |
| **radio host** | A *station* whose instruments are radios and that runs no clients: Sigmond on it orchestrates only `radiod`, one instance per RX888, while a *transporter* at the same *site* runs the clients for its *receivers*. AC0G-B1 is one: it runs the two radiods for AC0G/B1A and AC0G/B1B, and AC0G-B2 runs their clients. KFS-OMNI is another. |
| **radiod** | The ka9q-radio program that reads the RX888 and publishes every channel to the recorders. If `radiod` is not running, nothing else on the station works. |
| **receiver** | One antenna and the radio that digitises it: an RX888 and the `radiod` that reads it, or a KiwiSDR (wspr-recorder's `kiwisdr` source). Everything a station reports, from spots to noise to timing, is reported for a receiver. A *station* serves one or more receivers; they may sit on the station's own computer (AC0G/B4) or on a *radio host* (AC0G/B1A and AC0G/B1B on AC0G-B1). |
| **reporter ID** | The name of one *receiver*, and the identity its *spots* are reported under — normally your callsign with an optional `/suffix`, e.g. `AC0G/B4`, `AC0G/B1A`. One per receiver, never one for a computer: a *transporter* has none of its own. Set by the *wizard*; `smd admin instance add` gives each further receiver its own. On a **testbed** it may legitimately be a plain *designator* with no callsign in it at all — our own no-antenna station reports as `DASI002` — so a reporter ID that is not a callsign is not automatically a wizard answer to correct. Whatever `smd admin instance list` prints in its **REPORTER ID** column is the string to search on *wsprnet*. |
| **RM3100** | The PNI magnetometer sensor, optional. It produces the station's daily geomagnetic product for PSWS. |
| **RTP** | The real-time streaming format `radiod` uses on the local network. You will meet the word in log messages about "RTP gaps", which mean lost samples. |
| **RX888** | The wideband SDR receiver (Mk II) that digitises 10 kHz–64 MHz all at once and streams it over USB 3. One per *receiver*; most stations have one, and a *radio host* may carry two. |
| **RX_SITE** (wsprdaemon's term) | In wsprdaemon's upload format, the field that names the *receiver* a file of spots came from; wsprdaemon.org turns it into the spot's `rx_sign`. Despite the word, it names a receiver, not a *site*. These pages keep wsprdaemon's word inside its own domain and say "receiver" or "reporter ID" everywhere else. |
| **storage ledger** (`smd storage`) | Sigmond's measure of every data store on the station. A timer (`sigmond-storage.timer`, every two minutes) reads each store's fill and asks clients to trim before a disk fills. `smd storage status` shows it. |
| **site** | A callsign and a *grid square* (the 4-character Maidenhead square, e.g. AC0G@EM38): one operator's place, which holds one or more *stations*. An operator with receivers in more than one square has more than one site, as AC0G has AC0G@EM38 in Missouri and AC0G@EN16 in North Dakota. AC0G@EM38 holds AC0G-B1, AC0G-B2, AC0G-B4 and SIGMA; the KFS site holds KFS-MAIN, KFS-OMNI and the other KFS computers. Two names predate this meaning and belong to one station, not to a whole site: the *site sink switch* (now the *station sink switch*) and `site-profile.toml`. |
| **release** (sigmond vN) | A blessed list of component versions, such as sigmond v3.93. Two install paths deliver it: the Proxmox USB image, and a bare-metal install from the repositories. `smd align` moves a running station to a release. |
| **site sink switch** | The old name for the *station sink switch*. |
| **smd** | The single command that runs the station ("SigMonD") — `smd status`, `smd doctor`, `smd version`. Run it as yourself inside the VM; it refuses to run under `sudo`. |
| **spot** | One report that you heard one station, at one time, on one frequency. The unit of WSPR and FT8/FT4 data. |
| **SSRC** | The 32-bit stream id `radiod` assigns to each channel; it shows up in status output and logs. `radiod` assigns it, so don't try to work it out from the frequency. |
| **station** | One computer running Sigmond, which orchestrates the clients and instruments on it. Most stations hold their own receiver and its clients together; at some *sites* the work splits across computers, with a *radio host* holding the receivers and a *transporter* running their clients. Not the same as a *PSWS station ID*. Version and health reports describe a station; spots, noise and timing describe a receiver. |
| **station sink switch** (`smd sink`) | The switch for every *client sink* on one *station*: what leaves this computer. `off` sends no data and stores nothing new for upload. `fill` stores and sends no data. `upload` stores and sends. A new station starts at `off`, and a station installed from the repositories holds every upload the same way. `smd sink upload` raises it once you have checked reception and identity. A *site* with several stations has one such switch per station. The heartbeat ignores the switch. Older pages call it the *site sink switch*, and the file that holds it is still `/etc/hs-uploader/sinks/site.toml`. Ask your fleet admin before you change it ([registration.md §6](registration.md#6-confirming-everything-flows)). |
| **timing judge** (**OFFSET VIOLATION**) | The part of `hf-timestd` that compares each `radiod` channel's advertised epoch against the station's best clock evidence and prints the `judge T<n> σ=… gpsdo=…` summary line in `smd status`. A channel that disagrees by more than *k×σ* for over a minute gets its own `OFFSET VIOLATION` line. It is a **detector, not a fault** — hf-timestd's own data labels stay corrected regardless — and both fleet stations carry violations while producing good data ([day-2.md](day-2.md#1-smd-status--is-everything-running)). |
| **timing tier** (**T1–T6**) | How good the station's clock evidence is right now, best first: T6 TS-1 injector (ns class), T5 the GPSDO's GPS/PPS over USB, T4 a LAN GPS timeserver over NTP, T3 HF broadcast fusion (WWV, WWVH, BPM and WWVB), T2 internet NTP, T1 GPSDO rate only (source: `hf-timestd/docs/METROLOGY.md` §"Axis T"). `smd status` prints the current tier — b4 T4, dasi002 T3 on 2026-08-23. |
| **transporter** | A *station* whose receivers all live on a *radio host*: it runs every client, one instance per receiver, and passes their data on, but has no radio of its own and so is never a *reporter ID*. AC0G-B2 (for AC0G-B1's receivers) and KFS-MAIN (for receivers on the KFS radio hosts) are transporters. |
| **TS-1** | The Turn Island Systems time injector, optional. It feeds a GPS-locked signal into the receive path so the station can measure its own clock at tier T6. |
| **vTEC** (`hamsci-physics-vtec`) | Vertical total electron content — a measure of how much ionosphere is overhead. `hamsci-physics` computes it when the station has a **dual-frequency GNSS receiver** (a u-blox ZED-F9P or similar), an optional extra most stations do not have. The unit reads `/etc/hamsci-physics/gnss-vtec.toml`. Where that file is absent, `hamsci-physics-vtec.service` sits `inactive` because its condition is not met, and that is the correct state, not a fault. |
| **wizard** (`sigmond-setup`) | The setup questions asked on first boot — reporter ID, grid square, station name, PSWS IDs. Rerun it from the host as `sigmond-setup --reconfigure` to fix an answer. |
| **wsprdaemon** | [wsprdaemon.org](https://wsprdaemon.org) — the service that receives your WSPR, FT8, FT4 and MSK144 *spots*. It keeps them for fleet-wide analysis and forwards copies to *wsprnet* and *pskreporter*. |
| **wsprnet** | [wsprnet.org](https://wsprnet.org) — the global WSPR spot database. *wsprdaemon* forwards your WSPR spots there, and you search them by your *reporter ID*. |
| **WWV / WWVH / BPM / WWVB** | The time stations the timing client listens to. WWV (Colorado) sends on 2.5, 5, 10, 15, 20 and 25 MHz, and WWVH (Hawaii) on 2.5, 5, 10 and 15 MHz only. The client also hears BPM (China) and decodes WWVB (Colorado, 60 kHz); WWVB's feed into fusion stays off until a station's decodes pass validation. CHU (Canada) went silent in 2026, so the client no longer counts on it. These stations supply the HF evidence behind timing tier T3, and the standard signal to test a capture against. |

---

## Words you will see in command output

The table above covers the words these pages *write*. This one covers words the
station's own commands *print* at you, which is a different list. Nothing here
is something you act on; it is here so you can read your own output.

### systemd, and how the station is run

| Term | What it means |
|---|---|
| **systemd** | The Linux service manager. It is what actually starts, stops and restarts everything on the station at boot and keeps it running. `smd` mostly talks to systemd on your behalf. |
| **unit** | One thing systemd manages, named like `radiod@AC0G-B4.service` or `grape-daily.timer`. A `.service` is a program; a `.timer` is a schedule that starts one. The lines under each client in `smd status` are its units. |
| **`active` / `inactive` / `failed`** | A unit's state. `active` = running. `inactive` = not running, and nobody asked it to be. `failed` = it tried to run and gave up — the only one of the three that is always worth reporting. |
| **`enabled` / `disabled` / `linked` / `preset`** | Whether systemd starts a unit at boot. `enabled` yes, `disabled` no; `linked` means the unit file lives outside systemd's own directory and was linked in, which on this station still means "not enabled unless something enabled it". `preset: enabled` is just the packaged default. |
| **`status=78` / `EX_CONFIG`** | A program exited with code 78, which by long Unix convention (`sysexits.h`) means *"my configuration is wrong or missing"* — not "the hardware broke". `mag-recorder` exits 78 only when its configuration cannot run at all. Builds before 2026-09-20 also exited 78 on a station with no magnetometer configured; newer builds record anyway and log a warning. |
| **chrony** | The clock daemon that keeps the machine's system time disciplined. The timing client feeds it; you never configure it. |

### Words from `smd status`

| Term | What it means |
|---|---|
| **`contract=0.8`** | Which version of sigmond's client contract that client implements — the agreed interface between `smd` and a recorder. Bookkeeping between components; nothing for you. |
| **`default: 6 ch, 6 freqs`, `default: [other]`** | A client's inventory: how many radio channels its instance named `default` uses, and on how many frequencies. `[other]` means "this client does not consume radio channels". |
| **`σ`, `age 0s`, `seg 3`, `rate +0.066 ppm`** | The timing judge's working numbers: σ is the spread of the clock evidence (smaller is better), `age` how long since it was updated, `seg` which measurement segment, and `rate` how fast a channel's error is changing in parts per million. Your admin reads these; the word you watch is `gpsdo=`. |
| **`other pool: 10 CPUs`** | The CPUs *not* reserved for `radiod` — the ones everything else is allowed to run on. |
| **`lan-capable`, `querier: v2 <address> on ens18`** | The network self-check: the station can carry *multicast* on its LAN, and something is issuing the periodic membership queries that keep the switch forwarding it. `ens18` is just the network interface's name. |
| **`IQ`** | In-phase and quadrature — the pair of numbers that make up one raw radio sample. "Raw IQ" is the unprocessed recording the timing client writes, and it is what fills the disk. |
| **`raw_buffer` / `phase2` / eviction** | Two directories under `/var/lib/timestd`: `raw_buffer` holds the raw IQ on a rolling window, `phase2` holds the derived analysis products and database. **Eviction** is the timing client deleting its own oldest data to stay under the disk limit — see [day-2.md §3](day-2.md#3-disk--df--h-). |
| **`uploader.ssh_key_file`, `Grape uploader`** | mag-recorder's own config keys and its name for the shared upload path to *PSWS*. "Grape uploader" is the same thing as *GRAPE* above. |

### Words from `smd component list` and `smd doctor`

| Term | What it means |
|---|---|
| **VERDICT** | The state of a component's *source checkout*, not of the running station: `up to date`, `behind main (run update)`, `N unpushed commit(s)`, `on branch <name>`, `pinned to …`, or `dirty: <reason>`. Colour follows the same axis. Not an alarm — see [day-2.md](day-2.md#installed-enabled-shown). |
| **INDEX** | How many commits deep the checkout is. A serial number, nothing more. |
| **BEHIND** | How many commits behind its upstream branch that checkout is. `-` means level. |
| **HEAD DATE / POLICY / `latest`** | The date of the checked-out commit, and the version policy the catalog sets for that component — `latest` means "track the branch", anything else names a pin. |
| **`detached@<hash>` / `origin/main` / "feature branch"** | Git bookkeeping: the checkout is parked on one specific commit rather than following a branch; `origin/main` is the upstream it is compared against. |
| **`dirty` / `detached` / `untracked` / `ownership` / `venv-skew`** | `smd doctor`'s finding categories — a tracked file changed locally, a deliberate commit pin, files git does not track, files with the wrong owner, and a virtual environment that has drifted from its checkout. All explained at [day-2.md §4](day-2.md#4-smd-doctor--only-when-something-looks-off). |
| **`.pin`, `egg-info`** | Small housekeeping files a build leaves behind. They show up as `untracked` and are harmless. |

### Words from the other verbs

| Term | What it means |
|---|---|
| **`CONFIG` / `ENV` / `SOURCES`** (`smd admin instance list`) | Three ✓/✗ checks on one recorder instance: does it have a config file, has its environment file been rendered, and are its radio sources resolved. Three ✓ means fully wired. Anything else goes to your fleet admin. |
| **`uploader-manifest`, pipeline, unresolved identity** (`smd sink status`) | See [registration.md §6](registration.md#6-confirming-everything-flows) — a *pipeline* is one product-to-destination route, and *unresolved identity* names the ids it has not been given. |
| **`PLL`, `A-level` / `A0`, `no_fix`, `ANT`, `OUT1/OUT2 MHz`** (`smd watch gpsdo`) | The GPSDO's own report. **PLL** is its phase-locked loop — `yes` means the oscillator is locked to its reference. `A0`/`A1` is a coarse health grade with the reason spelled out beneath. `no_fix` means zero satellites. `ANT` is whether the antenna reads as connected. OUT1/OUT2 are the frequencies on its two outputs. |
| **`FX3`** | The USB controller chip inside the *RX888*. It is the part that latches up and needs a full power-off rather than a reboot. |

### Other components you may see listed

`smd version` and `smd component list` name everything sigmond knows about, not
just what your station runs. **None of these is missing from your station by
mistake**; unless your fleet admin enabled one, it is simply not part of the
standard DASI2 kit.

| Name | What it is |
|---|---|
| **callhash** | A small shared library for hashing callsigns consistently across clients. |
| **hf-tec** | An optional client for total-electron-content work from HF. |
| **superdarn-sounder** | An optional client that records SuperDARN radar signals. |
| **sigmond-rac** | The packaging of the remote-access tunnel — see [remote-access.md](remote-access.md). |
| **ft8_lib** | The FT8/FT4 decoder library the spot recorders are built against. A build ingredient, not a service. |
| **wsjtx** | Upstream WSJT-X source, built only for its `wsprd` and `jt9` decoders. A build ingredient, not a service. |
| **onion** | The small C web-server library `ka9q-web` is built on. A build ingredient, not a service. |

The last three have no row in `smd component list` for exactly that reason —
they are things other components are *made of*, so they have no lifecycle of
their own.
