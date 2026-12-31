# CLAUDE.md — Sigmond Development Briefing

## What this project is

**Sigmond** ("Dr. SigMonD" — a play on Sigmund Freud) is the unified
installer, configurator, and lifecycle manager for the HamSCI SDR suite:
ka9q-radio / ka9q-web plus the ka9q-python decode clients (wspr-recorder,
psk-recorder, hf-timestd, mag-recorder, chirp-recorder, hfdl-recorder,
hf-tec, meteor-scatter) and future HamSCI clients.

The CLI entry point is **`smd`**.

## Contributing

Human-facing working agreements — where work happens, how hosts get
updated, pins, deploy-tree hygiene, PR expectations and graphify
maintenance — live in [CONTRIBUTING.md](CONTRIBUTING.md).  This file is
the assistant-facing companion; when the two overlap, CONTRIBUTING.md is
the one a collaborator reads first.

## Authors

- Rob Robinett (AI6VN, GitHub: rrobinett) 
- Michael Hauan (AC0G, GitHub: mijahauan) 
- Repo: https://github.com/HamSCI/sigmond

## Architecture reference

**DASI2** = *Distributed Array of Small Instruments, Track 2*, the NSF-funded
project this station serves (not "daisy" — that was a bad invented term, since
deleted; see `docs/install-redesign.md`).

For the whole-suite picture (DASI2 hardware → radiod → core/additional
clients → shared sink → uploaders, under sigmond oversight) see
`docs/architecture.svg` / `docs/architecture.png` (rendered in
`README.md`).

See `tui-configurator.md` for the full design — three-panel Textual TUI,
topology registry, harmonization rules, screen flow, and open questions.

Other design discussions in `docs/`:

- `HOST-CAPACITY-PLANNING.md` — from the job to the machine: what
  radiod and each client demand (measured cost table), what our
  machines supply, the reserve, and how to place work. Draft; its
  limits are proposals.
- `PACKET-LOSS-DIAGNOSTICS.md` — six-layer model for tracking RTP
  gaps from kernel UDP buffer through USB starvation.
- `networking.md` — IGMP-snooping silent-failure mode and the
  igmp-querier mitigation.

## CPU pinning & the Proxmox host

Sigmond stations typically run as a **KVM guest on a Proxmox host**, and
this shapes the CPU strategy in ways not visible from inside the guest:

- **CPU frequency/governor control lives on the HOST, not the guest.**
  The guest has no `cpufreq` at all (`/sys/.../cpufreq` is absent). Any
  frequency work must be done on the Proxmox host.
- **Each local radiod runs on a hyperthread sibling PAIR.** A radiod
  instance's FFT and block threads share L1/L2 when placed on the two
  logical CPUs of one physical core — a large efficiency win, and the
  difference between clean capture and USB packet drops. So each *local*
  radiod is pinned to its own sibling pair (first local radiod → the
  first pair, a second → the next physical core's pair, etc.), and
  everything else is kept off those cores.
- **Decoder clients run on the remaining cores, never radiod's.**
  wspr-recorder / psk-recorder / hfdl-recorder decode threads pollute
  radiod's L3 and steal its cores if left unconfined — the standard
  symptom is USB packet drops. They are pinned to the worker cores via
  per-template `smd-cpu-affinity.conf` drop-ins, driven by
  `AFFINITY_UNITS` in `lib/sigmond/cpu.py`. **If you add a new decoder
  client, add it to `AFFINITY_UNITS`** or it silently runs on radiod's
  cores (this exact regression hit wspr-recorder, which was missing from
  the map).  Being in the map writes nothing by itself: `smd apply`,
  `smd admin diag cpu-affinity --apply`, `smd align`'s bring-up (which
  runs `--apply --services`, the non-radiod drop-ins alone) and
  `smd admin chirp convert` (which pins chirp-recorder@ before it starts
  it) write the drop-ins.  A new path that starts a unit must do the same
  (`_pin_service_units` in bin/smd), or the unit runs on radiod's pair until
  the next apply (AC0G-B4, 2026-12-13).

### How it's wired

- **Host side** — `scripts/proxmox/bootstrap.sh` discovers the host's
  hyperthread pairing and computes the layout (radiod pair, worker
  cores, one HT pair reserved for the host), then `host-apply.sh`
  renders `cpu-pin-VMID.sh.template` into a Proxmox **hookscript**
  (`/var/lib/vz/snippets/cpu-pin-<VMID>.sh`, registered via
  `qm config <VMID>` → `hookscript:`). On VM `post-start` the hookscript
  (a) sets per-pCPU `scaling_max_freq` caps — radiod cores fast, worker
  cores capped so the package can sustain radiod's clock under full
  decode load — and (b) does **strict 1:1 vCPU→pCPU pinning**
  (`taskset` per `CPU N/KVM` QEMU thread). The hookscript is the single
  source of truth for host-side freq caps and pinning; **do not add a
  separate systemd freq service** — it just duplicates the hookscript.
- **Any uniform 2-way-SMT pairing is auto-configured** — sequential
  (`{0,1},{2,3},…`) *and* split (`{0,8},{1,9},…`, common on AMD/Intel).
  `host-discover.sh` emits the real sibling pairs (`HT_PAIRS`);
  `sigmond.cpu.compute_host_cpu_layout` (unit-tested) maps each local
  radiod onto a real host sibling pair and emits the vCPU→pCPU map
  (identity for sequential, interleaved for split). Set
  `LOCAL_RADIOD_COUNT=N` for a host with multiple local RX888 triplets;
  each gets its own sibling pair. Non-SMT / asymmetric hosts still fall
  back to manual config (`docs/proxmox/wsprdaemon-proxmox-cpu-clock-tuning.md`).
- **`HOST_RESERVE_PAIRS`** sets how many physical cores the host keeps
  for itself: the env value, else the one saved in
  `/etc/sigmond/host-layout.env`, else 0 when the host records the
  radiod-only role (`/etc/sigmond-appliance/station-role`), else 1
  (`choose_host_reserve_pairs` in `scripts/proxmox/radiod-count.sh`).
  The layout is first computed before the wizard records the role, so on
  a radiod-only host re-run it afterwards with
  `bash scripts/proxmox/host-setup.sh --skip-rac` on the host.  That
  recomputes the layout and grub's isolcpus but does NOT re-bind the VM
  (host-apply runs with `VMID=''`), and `bootstrap.sh` is no re-bind either
  (a no-op once DONE, a full install on an appliance VM).  Until a supported
  re-bind exists the hookscript, `qm set` and herding units are redone by
  hand: `docs/operator/radiod-only.md`.

Verify on a host: `cat /sys/devices/system/cpu/cpu0/topology/thread_siblings_list`
(the real pairing), `qm config <VMID> | grep hookscript`, and the live
per-vCPU pin via `taskset -pc <tid>` on the QEMU `CPU N/KVM` threads.

## Cross-process upload wake (notification vs. state)

In a multi-receiver merge fleet each receiver
(`wspr-recorder@B4-100`, `@bee1`, `@bee2`) is a **separate process**
writing spots/noise into one shared `/var/lib/sigmond/sink.db`, but only
the merge instance runs the uploader. Decoders signal "cycle committed"
to the uploader through a **Unix datagram socket** —
`/var/lib/sigmond/upload-wake.sock` (the `s`-type file, group-writable by
`sigmond` so any recorder can send). See `wspr_recorder/upload_wake.py`
(`notify()` = the ping, `WakeListener` = the answering thread;
`WSPR_WAKE_DEBUG=1` traces send/receive), wired in `spot_sink.py`
(`_on_per_rx_committed` calls `notify()` on every commit) and
`hs_uploader_shim.py` (uploader binds the listener → sets the pump's wake
Event).

**The principle to preserve when touching this:** the socket is a
**stateless edge trigger** — the datagram is a content-free `b"w"` from an
*unbound* sender, so it carries **no identity and no count**; it only
means "something changed, go look." The **shared `sink.db` is the source
of truth.** On any wake the uploader *re-derives* completeness from the
sink — it never tallies pings. "All N receivers done with cycle C" is a
query (`wspr_completion.cycle_complete`): every `WD_MERGE_REPORTERS` name
must have a noise row for C (noise is written last, so its presence ==
that receiver is done). Because the trigger is decoupled from the truth,
a **lost** ping (uploader restarting → ENOENT), a **duplicate** ping
(fragmented commit), or **reordered** pings can't desync it; a 15 s
polling backstop (`WSPR_PUMP_INTERVAL_SEC`) covers missed pings and
`WD_MERGE_BACKSTOP_SEC` force-ships if a receiver dies. **Never** try to
make the socket carry per-receiver state and count to N in memory — one
lost/dup datagram would desync permanently and you'd lose the count
across restarts. Treat notifications as hints; re-derive correctness from
durable shared state.

## Developer commands

`smd` itself is stdlib-only at runtime, but the test suite and TUI need
extras. The dev venv lives at `.venv/` (separate from the installed
`/opt/git/sigmond/sigmond/venv`); `scripts/dev-setup.sh` builds it:

```bash
./scripts/dev-setup.sh        # creates .venv with [tui,dev] extras +
                              # editable ka9q-python from a sibling checkout.
                              # Safe to re-run; recreates the venv.
                              # Uses uv when available, falls back to pip+venv.
```

### Tests

`pyproject.toml` configures pytest with `testpaths = ["tests"]`. **`.venv/bin/pytest`
is the canonical runner** — not a bare `pytest`, which would miss the dev extras.
Fixtures and shared scaffolding live in `tests/fixtures/` and `tests/conftest.py`.

### Linting & typing

No ruff / black / mypy / pre-commit configured. There is no formal
formatter or type-checker gate; match the surrounding style and the
existing stdlib-first convention. Don't introduce one without a
conversation about scope (the core-must-be-stdlib-only constraint
already forecloses most options).

### Running `smd` from the dev tree without reinstalling

`bin/smd` is plain Python and works from a checkout:

```bash
PYTHONPATH=lib ./bin/smd component list # uses your editable source tree
PYTHONPATH=lib ./bin/smd tui            # TUI also (needs .venv with [tui])
```

Or use the installed symlink (`/usr/local/bin/smd`); on a sigmond-installed
host that symlink already points at the repo, so an editable workflow is
automatic — no `pip install -e` step needed for the core. The dev venv is
only required for tests and the TUI extras.

## Sink backend selection

Since v3.70 the sink writer lives in hs-uploader as `hs_uploader.sink`
(`tasks/plan-sink-control.md` D14).  Clients import `hs_uploader.sink` first
and fall back to `sigmond.hamsci_sink` for one release.  Every client that
writes a sink declares hs-uploader: psk-recorder, meteor-scatter,
wspr-recorder, hf-tec and superdarn-sounder, beside the
mag-recorder, hamsci-physics and hf-timestd that carried it already.  `sigmond.hamsci_sink` hands a
caller one of two copies of the same writer:

- `hs_uploader.sink.writer` when the venv can import it.
- `lib/sigmond/hamsci_sink/_bundled.py` otherwise: older client checkouts that
  hold no hs-uploader, and an hs-uploader older than v3.70 with no `sink`
  package.

`sigmond.hamsci_sink.SINK_IMPL` names the copy in use, `"hs_uploader"` or
`"bundled"`.  `sigmond.hamsci_sink.writer` names the chosen module itself.
Tests steer `sink_path` through its `config_file=`, `legacy_path=` and
`state_dir=` arguments or the env; rebinding a module global does not reach
`Writer.from_env`.

**Never edit `_bundled.py` by hand.**  Change hs-uploader's
`src/hs_uploader/sink/writer.py`, commit it there, then refresh the copy below
its marked header from this checkout:

```bash
{ sed '/^# ---- END sigmond bundled-copy header/q' lib/sigmond/hamsci_sink/_bundled.py
  cat ../hs-uploader/src/hs_uploader/sink/writer.py; } > lib/sigmond/hamsci_sink/_bundled.py.new
mv lib/sigmond/hamsci_sink/_bundled.py.new lib/sigmond/hamsci_sink/_bundled.py
```

`tests/test_hamsci_sink_compat.py` fails while the two copies differ, and skips
that comparison when no `../hs-uploader` checkout sits beside this one.

Either copy picks the sink at construction time:

`sink_path()` resolves the path, first match wins:

1. `HAMSCI_SINK_PATH`, then `SIGMOND_SQLITE_PATH` (env overrides).
2. `path` in `/etc/hs-uploader/sink.toml` (hs-uploader's install writes it).
3. `/var/lib/sigmond/sink.db`, if that file exists (legacy stations keep it).
4. `<HS_UPLOADER_STATE_DIR or /var/lib/hs-uploader>/sink.db`, if writable.
5. Otherwise a no-op writer (preserves standalone-safety).

Tests pass `config_file=`, `legacy_path=` and `state_dir=` to `sink_path`, or
set the env, and never touch the host's real sink files.

Each row also carries `producer` and `local` (spec §6.1).  The writer adds
both columns, by `ALTER TABLE ADD COLUMN` alone, to an older `sink.db` it
opens.  `Writer(local=True)` stores `local = 1`; the default stores 0.  Every
source skips local rows: `SqliteSource` and `WsprCycleSource` add `local = 0`
to each statement that selects rows to send, and `SqliteSource`'s
delete-on-ack adds it too.  A sink without the column gets no such condition.
The writer also creates the index `idx_pending_uploads_producer`.

Since sink control step 2b part 2 (`tasks/spec-sink-2b-part2.md` §4), the
writer stores nothing for a repository while a producer's sink switch reads
`off`.  `insert()` drops a row when all four hold: the writer is not local,
the carry-over marker `/var/lib/hs-uploader/carry-over-v1.done` stands,
`/etc/hs-uploader/sinks/<producer>.toml` exists, and the producer's
effective state reads `off`.  A broken switch file reads `off`, so its rows
drop too.  `fill` and `upload` store, and so does a producer with no switch
file.  The check reads the switch at each `insert()`, so a change counts
without a restart.  A check that fails stores the row.  The writer logs one
INFO line when a producer's verdict changes, never one per row.

The check imports `hs_uploader.sinkswitch` inside a guard.  The bundled copy
runs in venvs without hs-uploader (older client checkouts), where the import
fails and nothing is enforced.  A recorder loads the writer once, at start.  So before any switch
first reads `off`, sigmond restarts each psk-recorder, meteor-scatter and
wspr-recorder instance that started before the installed hs-uploader
`sink/writer.py` last changed (`sink_levers.restart_stale_writers`).

SQLite is the sole local sink. On a host carrying a leftover legacy
ClickHouse install, use `smd admin storage migrate-to-sqlite` to clean it up.

## Architecture layers

1. **Catalog** (`etc/catalog.toml`, `lib/sigmond/catalog.py`) — registry
   of known clients.  Answers "what could be installed?"  Three layers
   merged via sparse per-field overlay; deprecation list excludes
   retired clients from discovery.  See "Catalog layering" below.

2. **Installer** (`lib/sigmond/installer.py`) — catalog-driven install:
   clone repo to `/opt/git/sigmond/<name>`, run the client's canonical `install.sh`.
   Each client's installer is authoritative; sigmond delegates, not duplicates.

3. **Lifecycle** (`lib/sigmond/lifecycle.py`, contract v0.5 §5) — resolves
   systemd units from each client's `deploy.toml`.  Expands templated units,
   discovers instances, marks orphans.  Powers start/stop/restart/reload/list.

4. **Logging** (`lib/sigmond/log_cmd.py`, contract v0.3 §10/§11) — journal
   tailing, file-log tailing via `log_paths` from inventory, runtime log-level
   control via `coordination.env` + SIGHUP.

5. **Status/diag enrichment** — `smd status` and `smd admin diag` query each
   installed client's `inventory --json` and `validate --json` to surface
   version, channels, frequencies, modes, and validation issues.

6. **Contract adapter** (`lib/sigmond/clients/contract.py`) — generic adapter
   that shells out to `<client> inventory|validate --json` and translates to
   sigmond's internal `ClientView`.

7. **Harmonization** (`lib/sigmond/harmonize.py`) — cross-client rules:
   CPU isolation, frequency coverage, radiod resolution, timing chain.

8. **Lifecycle lock** (`lib/sigmond/lifecycle.py`, contract v0.5 §5.5) —
   flock-based mutual exclusion on `/var/lib/sigmond/lifecycle.lock`.
   Mutating verbs (install, apply, start, stop, restart, reload, list --apply)
   acquire the lock; read-only verbs (list, status, log, diag) are lock-free.

9. **Start ordering** (`lib/sigmond/lifecycle.py`, contract v0.5 §5.4) —
   `order_units()` ensures radiod starts first (if enabled), then clients
   in coordination.toml declaration order. Stop is reversed.

10. **Catalog walk install** — `smd install` (no args) iterates the catalog
    + topology. Clients with `install_script` go through the catalog path;
    the C projects are built in-tree by `smd` — radiod via
    `_install_radiod_native` and ka9q-web via `_build_ka9q_web_with_onion`
    (the standalone `ka9q-update` updater is deprecated, see
    `[deprecated.ka9q-update]` in `etc/catalog.toml`).

11. **TUI configurator** (`lib/sigmond/tui/`, Textual) — three-panel layout
    accessed via `smd tui`. Left: component tree with health indicators.
    Center: various screens (install, logs, validate, cpu_affinity,
    cpu_freq, environment, gpsdo, lifecycle, apply, components, backup, restore).
    Right: contextual help. Textual is a lazy import; core smd stays stdlib-only.

12. **Environment discovery** (`lib/sigmond/commands/environment.py`,
    `lib/sigmond/discovery/`) — situational awareness of network peers:
    mDNS discovery of KIWISDRs and GPSDOs, IGMP multicast probing, NTP
    client probing, HTTP discovery. Powers `smd admin environment` and TUI screens.

13. **ka9q-radio drift watcher** (`lib/sigmond/commands/ka9q_watch.py`) —
    thin wrapper around `ka9q-python/scripts/check_upstream_drift.py`.
    Compares the pinned ka9q-radio commit against `origin/main` and
    classifies the delta as pass / warn / fail (red = stream-critical
    field shifted, RTP delivery to clients would break). Read-only, no
    sudo. Surfaced as `smd watch ka9q` (legacy `smd ka9q-watch` still
    works during the v2 deprecation window) and as the TUI Debugging →
    ka9q-watch screen. Operator-triggered; no scheduler installed —
    rerun manually before deploying a new ka9q-radio build.

14. **Storage capacity ledger** (`lib/sigmond/storage/`, `smd storage`,
    `sigmond-storage.timer`) — design and rationale in
    `docs/superpowers/specs/2026-11-04-storage-capacity-design.md`.
    Two verbs delete. `smd storage expire` runs hourly
    (`sigmond-storage-expire.timer`) and asks each client to delete its own
    rows by age; sigmond deletes no client rows or files itself. hf-timestd keeps science
    tables 30 days, timing tables 90 days, `authority_history` 30 days and six
    retired-product tables 30 days. hamsci-physics keeps `L3_dtec_timeseries`,
    `L3_dtec_diff` and `L3_gnss_vtec` 30 days and its other L3 tables 365 days.
    `smd storage compact <client> <target>` returns free pages to the disk.
    An operator runs it; v3.96 runs it on AC0G-B4 only. Without `--apply`
    it runs read-only. With `--apply` it stops the client's active timers
    (hf-timestd's pipeline watchdog would otherwise restart a stopped writer
    mid-swap), stops the processes that hold the database, swaps in a compact
    copy, and starts the processes and timers again. It writes a marker,
    `/run/sigmond/compact-in-progress.json`, while it works. hf-timestd's
    pipeline and HPPS watchdogs check nothing while the marker stands. If the
    run dies, `sigmond-recorder-watchdog` restores the stopped units and
    timers from that marker. A client's own emergency net (hf-timestd's
    resource guardian) acts only at 98 % disk use under the ledger and 95 % on
    an unmanaged station. It pauses writes first, and deletes files only
    after a 600 s grace.

### Who restarts the recorder

Two agents restart `timestd-core-recorder`: systemd, and
`sigmond-recorder-watchdog` (`lib/sigmond/recorder_watchdog.py`, run by
`sigmond-recorder-watchdog.timer` every minute). No other agent restarts it
in answer to a fault. Deploy and config paths still restart it through their
own code, outside the watchdog's ledger: `smd align`, `sigmond-site-timing`
when it arms the timing tiers or T6, and hf-timestd's
`install.sh --restart-all` and `deploy.sh`.  `smd admin radiod rename`
restarts it when the recorder reads the renamed radiod; run through
`smd admin radiod follow-host`, that restart gets a row in the ledger
(`agent` "smd admin radiod follow-host").  `smd config reconcile` never
restarts it.

Reporters ask. hf-timestd's pipeline watchdog, hf-timestd's HPPS watchdog,
`sigmond-sdr-recover` and the radiod-consumer hook in `smd` each write one
request file in `/run/sigmond/recorder-restart`, named for the reporter. The
watchdog reads the files each tick and decides. It records an HPPS request and
does not act on it.

The watchdog keeps three limits. A fresh recorder gets 1320 s (two 600 s
chunks plus 120 s) before anyone judges it. One 30-minute cooldown separates
restarts. A cap of 6 restarts a day applies. Two restarts stand outside the
cooldown and the cap: a restart that follows a radiod restart, since the
recorder holds a stale anchor until it follows radiod, and systemd's own
restarts. The watchdog revives a recorder that systemd gave up on without
waiting out the cooldown, but that revival counts against the cap and starts
a new cooldown. The watchdog never undoes an operator's `systemctl stop` or
the storage ledger's stop. hf-timestd's pipeline watchdog revives metrology
and fusion only while the recorder runs, because metrology's `Requires=`
would start a stopped recorder again.

The watchdog writes every action, refusal and systemd restart to one restart
ledger, `/var/lib/sigmond/recorder-restarts.jsonl`. Read that file to learn
why the watchdog or systemd restarted the recorder; a deploy's restart does
not appear there. `sigmond-t6-stuck-watchdog` and `timestd-prune`
are retired units; `smd align --apply` stops them (CLIENT-CONTRACT 5.7).

## Uniform routing through wsprdaemon.org

Every WSPR, FT4/FT8 and MSK144 spot goes only to wsprdaemon.org.  The server
stores it and forwards copies to wsprnet.org and pskreporter.info under the
spot's own reporter id.  No station posts to either itself.  Only a merge
(`merge_into`) rewrites the reporter id, and the server carries it out.

The spots already travel in the wsprdaemon tar, so the station's second and
third uploads simply stop.  Measured on AC0G/B4, 2026-10-27, before the change:

| | MB/day |
|---|---|
| tar to wsprdaemon (sent either way) | 5.75 |
| direct POSTs to wsprnet.org | 7.91 |
| direct frames to PSKReporter | 11.10 |
| **today, all direct** | **24.77** |
| **proxied** | **5.75 (77% less)** |

Fleet-wide that came to ~790 MB/day leaving stations' own links, against ~304
MB/day from one WD server afterwards.  Overhead dominates the WSPR share:
78 % of a direct wsprnet upload went to a fresh TLS handshake every two
minutes, and a 500-spot/day site spent ~13 kB of link per spot delivered.
Data dominates the FT8 share: 39.6 B/spot as PSKReporter frames against
~10 B/spot compressed in the tar.

### What enforces it

- **`smd config upload <client> <id> --on`** (`upload.apply_enable`) writes
  the server route: `PSK_DELIVERY_PIPELINES=server-merge` for psk-recorder,
  `METEOR_SCATTER_DELIVERY_MODE=deposit` for meteor-scatter.  It refuses the
  `--via` values `direct`, `server-raw` and `both` for psk-recorder, and
  `direct` and `off` for meteor-scatter (`upload.REFUSED_VIA`) before it writes anything.
  While the client's sink reads below `upload`, it writes the enable flag and
  leaves the delivery key alone; it reads the sink the way the migration
  does (`commands/uploader.routing_lowered`), and when that read fails it
  writes nothing and exits 1.  With no wspr-recorder enabled, it still
  writes the route and prints an ERROR naming `smd enable wspr-recorder`.
- **`uploader_manifest.apply_proxying`** flags `forward_to_wsprnet = true` on
  the wspr-wsprdaemon transport and drops the `wspr-wsprnet` pipeline, on
  every station.  When the carrier pipeline is missing it keeps
  `wspr-wsprnet` and logs ERROR (first rule below), so "never renders
  `wspr-wsprnet`" holds only where the tar renders.
  `drop_server_delivered_pipelines` does the same for the psk and meteor
  pskreporter pipelines.
- **`uniform_routing.migrate_routing`** moves running psk-recorder and
  meteor-scatter instances onto the server route and restarts only the
  instances it changed, through `sink_levers.restart_units`, which never
  touches radiod.  A second run changes nothing.  It also restarts an active
  instance already on the route whose start predates its env file (a restart
  that failed last time), and each active wspr-recorder unit (and
  `wspr-uploader.service`) that started before wspr-recorder's
  `hs_uploader_shim.py` last changed.  A file dated more than 5 s in the
  future restarts nothing.  Every instance is routed whatever its
  `*_USE_HS_UPLOADER` flag says: neither client reads it.  The one
  exception is a variant (`smd admin instance add <client> <id> --variant
  f32`, config `[instance] variant`): it records the station's own radiod
  under the station's own reporter id, so the migration never touches it,
  and meteor-scatter never delivers it.  When psk-recorder
  rides `server-merge` beside a meteor-scatter instance off `deposit`, it
  prints an ERROR: hs-uploader keeps one forward flag per receiver, so that
  receiver's FT8/FT4 spots stop reaching pskreporter.  Four verbs run it: `smd sink upload`,
  `smd update --apply`, `smd align --apply`, and
  `smd admin uploader routing --apply` (without `--apply` it only reports).

### Three rules the implementation depends on

Each guards against a bug that hides itself.

- **⛔ The two halves move together, and only together.**  Dropping a direct
  pipeline without flagging the carrier leaves nobody posting: the station
  stops, the server never starts, and spots vanish upstream with no error
  anywhere.  The carrier holds for psk and meteor too: their rows reach
  wsprdaemon.org only inside wspr-recorder's `wspr-wsprdaemon` tar.  So a
  missing carrier keeps the direct pipeline and logs ERROR, and the migration
  leaves every psk/meteor instance as it stands on a station with no enabled
  wspr-recorder.  A station that keeps posting for itself merely forfeits the
  saving; the other way round loses data.
- **⛔ A sink lever value below `upload` stays.**  Below `upload` the lever
  step writes `PSK_DELIVERY_PIPELINES=server-raw` and
  `METEOR_SCATTER_DELIVERY_MODE=off`, and keeps no undo record.  Nothing in
  the routing code raises one.  The sink state, not a record, tells a lever
  value from an operator's choice: the migration skips a client whose sink
  reads below `upload`, and a sink state it cannot read changes nothing.
  `smd sink upload` moves those instances when it raises the switch.
- **⛔ NO IDENTITY IS SENT, and `[station] wsprnet_call` is NOT it.**  The
  server posts under the spot's own rx_sign, which the station's reporter id
  sets, so the route cannot change who gets the credit.  `wsprnet_call`
  looks like the key for this, and no upload path reads it; the old direct
  wsprnet transport took `[identity] call`.  On AC0G/B4 it read `"AC0G"`
  while the station posted as `"AC0G/B4"`; honouring it would have silently
  moved a live station's wsprnet credit.  A contradiction logs a warning
  instead.  A site that needs a different wsprnet identity sets it once on
  the server, in `wsprnet_reporters.json`, where whoever debugs it can see it.

`[reporters] wsprnet_proxy` and `smd config reporters --wsprnet-proxy`
retired on 2026-11-13.  Sigmond reads the key, ignores it and warns once:
`smd config render` warns on each render while the key stays in
site-profile.toml, and the manifest render warns once per process.

### The interim, and the gap

Until Rob's server change lands, the server forwards only the rows a station
flags.  So sigmond keeps setting the flags: `forward_to_wsprnet` on the tar,
and `forward_to_pskreporter` on each psk and MSK row, which psk-recorder sets
under `server-merge` and meteor-scatter under `deposit`.

wspr-recorder's own uploader (`hs_uploader_shim.py`, armed by
`WSPR_USE_HS_UPLOADER=1`, which `smd config upload wspr-recorder <id> --on`
writes) no longer posts to wsprnet.org. It ships only the wsprdaemon tar, with
`forward_to_wsprnet` set, and its FTP fallback does the same
(wspr-recorder cb2c54c). The gap closed there.

The recorder still prints `wsprnet=0` in its cycle line. `smd watch uploads`
reads that field with a regex that needs the field present (`bin/smd`, grep
`wsprnet=(`), so dropping the field would blind the watcher.

Server side (the `proxy_upload` column, the forwarder, the batching window):
`rrobinett/wsprdaemon-server`, CLAUDE.md § "wsprnet.org forwarder".
`tests/test_uploader_manifest_proxy.py` holds a cross-repo test that the
manifest keys match what hs-uploader's `pipeline_factory` reads; a rename on
either side would otherwise pass silently.

## Still to build

- **TUI per-client config screens** — wspr-recorder, hf-timestd, psk-recorder
  settings editors with live probing.
- **Start ordering validation** — warn if clients declare cross-client
  After=/Requires= systemd dependencies.

## Topology registry

```toml
# /etc/sigmond/topology.toml — controls what's enabled on this host
[component.radiod]
enabled = true
managed = true

[component.hf-timestd]
enabled = true

[component.psk-recorder]
enabled = true

[component.wspr-recorder]
enabled = false
```

Old topology names (`grape`, `wspr`) are accepted as aliases with deprecation
warnings.  The canonical names match `etc/catalog.toml`.

### Install implies enable; core vs discretionary

`smd install <name>` sets `enabled = true` in topology by default
(`_enable_after_install` in `bin/smd`; `--no-enable` opts out), and naming a
component to `smd start` auto-enables it if it's installed-but-disabled
(`_autoenable_named_on_start`; bare `smd start` with no args only acts on what's
already enabled).  So the operator mental model is **download → install →
configure → start** — `enable` is never a required step.  The remaining
off-switch is `smd disable <name>` (disable-not-delete: stop the units + clear
the flag, reversibly; `smd start <name>` brings it back).  `smd enable` still
exists for scripting and is emitted internally by the bring-up planner, but it's
demoted in the operator help — don't reintroduce a mandatory manual `enable`
step in the forward path.

Clients split into a **core set** that installs by default and a
**discretionary set** installed at the operator's choice.  This is encoded in
the catalog profiles (`etc/catalog.toml`): `[profile.dasi2].clients` is the core
(hf-timestd, wspr-recorder, psk-recorder, mag-recorder, gmag-webui, meteor-scatter,
hamsci-physics, hfdl-recorder, chirp-recorder, station-web, frc-contesting) and
`[profile.dasi2].optional` is the discretionary set (hf-tec,
superdarn-sounder).  chirp-recorder took codar-sounder's place in v3.100.  Its
`config init` writes one receiver's file, so bring-up runs it once per
reporter (`bringup._CONFIG_PER_RECEIVER`); a refusal there, such as no CODAR
transmitter in range, does not fail bring-up.  `smd bringup dasi2` installs core;
`--with-optional` adds the optional set; the TUI Guided bring-up screen exposes
the same choice as an "Optional clients" checkbox.

## Catalog layering

`load_catalog()` merges three layers, lowest precedence first, via
*sparse per-field overlay* — only the keys present in a higher layer
override the same keys from earlier layers; missing keys fall through:

1. **Discovery** — synthesized from each `/opt/git/sigmond/<name>/deploy.toml`.
   This is Wave 2's "drop-in client" path: clone a contract-conformant
   repo, no sigmond-side edits required.
2. **Repo default** — `etc/catalog.toml` shipped with sigmond.  Adds
   entries that can't be discovered (`ka9q-radio` has no
   `/opt/git/sigmond/` checkout), source-only dep declarations
   (`callhash`, `hs-uploader`), and `[deprecated.<name>]` blocks.
3. **Operator override** — `/etc/sigmond/catalog.toml` (per-host).
   Should contain *only* the fields a host genuinely overrides —
   e.g. `repo = "git@my-fork:foo"`.

### Why sparse overlay (and not first-file-wins)

The pre-`7d172b4` design read the first existing file and replaced
whole `CatalogEntry` objects.  An operator file that predated a new
repo-side entry silently shadowed the whole catalog, so new clients
(and source-only deps like `callhash` / `hs-uploader`) stayed
invisible until each host manually re-synced
`/etc/sigmond/catalog.toml`.  Sparse overlay makes new repo entries
propagate on `git pull` with zero per-host sync work.

### `[deprecated.<name>]` blocks

Names listed here are *excluded* from the catalog returned by
`load_catalog()`, so a stale `/opt/git/sigmond/<name>/deploy.toml`
cannot revive a removed client through discovery.  `smd component list` shows
deprecated entries in a separate section when their checkout still
lingers on disk.  `smd remove <name>` is a full purge for these
names — stop+disable units, remove the deploy.toml link symlinks,
`rm -rf` source / venv / `/etc/<name>/`, plus any paths in the
block's `extra_paths = [...]` list (legacy dirs that don't follow
the `<name>`-suffix convention — e.g. wsprdaemon-client's config
lived at `/etc/wsprdaemon/`, not `/etc/wsprdaemon-client/`).

Two keys change that, both set for codar-sounder (v3.100):

- `purge_on_remove = false`: `smd remove <name>` stops the units and drops
  the name from topology, as for any client, and deletes nothing.  Only an
  explicit `--purge` deletes.  codar-sounder needs this because
  `smd admin chirp convert` reads `/etc/codar-sounder`, and
  `/var/lib/codar-sounder` holds its JSONL record.
- `install_replacement = true`: `smd align --apply` installs each
  `replaced_by` client that has no checkout while topology still enables
  the deprecated name.

### The codar-sounder cutover (v3.100)

v4.0 ships no codar-sounder: no release row, no catalog entry, and its name in
`doctor.RETIRED_CHECKOUTS`, so nothing updates or reports a checkout left on a
station.  The cutover and the `[deprecated.codar-sounder]` block stay for
stations that update from before v3.100.

After routing, `smd align --apply` runs `chirp_migrate.cutover` in process
(`_align_chirp_cutover`).  A station whose codar-sounder still runs from the
shared `codar-sounder-config.toml` first gets `smd admin instance split
codar-sounder --as-station --apply`: with no `[[receiver]]` in the site
profile and one radiod in that config, the station's own reporter id stands
in for the receiver (AC0G-ND, 2026-12-21), and the site profile stays as it
is.  For each codar-sounder receiver on the station it
runs `smd admin chirp convert` (or adopts a chirp-recorder that already runs
from its own config), then `smd admin chirp retire` with the verdict gate
lifted.  The state file records the reason (`cutover`).  A receiver it cannot
move keeps codar-sounder running.  The step then reads `retire failed`,
align exits 1, and the next align tries again.  A station with codar-sounder
enabled but no receiver to move (no SDR) gets codar-sounder stopped and taken
out of topology; its checkout and `/var/lib/codar-sounder` stay.
`--no-restart` and a locally managed codar-sounder or chirp-recorder leave it.

### `smd config catalog-prune`

Trims `/etc/sigmond/catalog.toml` to only the fields that diverge
from the repo file.  If the operator file ends up empty, it's
removed (sparse overlay reads the repo file directly when no
operator file exists).  A `.bak` snapshot is written before any
destructive change.

Runs automatically at the end of `install.sh` (after the smd
symlink is in place) so each upgrade trims any drift.  Safe to
re-run manually: `smd config catalog-prune` (add `--dry-run`
to preview).

### Where to edit which file

* **New entry that all hosts should see** — `etc/catalog.toml` in
  the repo.  Commit + push; other hosts pick it up on `git pull`
  thanks to sparse overlay (re-running `install.sh` not required,
  though it's also the trigger for the next prune).
* **Deprecate a retired client** — `[deprecated.<name>]` block in
  the repo's `etc/catalog.toml`.  Include `extra_paths` if the
  legacy install put files under a non-conventional name.
* **Host-specific override** — `/etc/sigmond/catalog.toml`.  Write
  *only* the diverging fields; everything else falls through to
  discovery + the repo file.  The next prune leaves your edits
  alone (it only drops keys that re-duplicate the repo value).

## Fleet upgrade pattern

Sigmond consumers (`mag-recorder`, `psk-recorder`, `wspr-recorder`,
`hf-timestd`, `chirp-recorder`, `hfdl-recorder`, `hf-tec`,
`meteor-scatter`, plus the `hs-uploader` + `gpsdo-monitor`
clients-with-CLIs) all use
**uv** ([astral.sh/uv](https://astral.sh/uv)) as both their development
and production installer.  Each per-consumer `install.sh`:

1. Sources `scripts/install/ensure_uv.sh` from this repo (with an
   inline fallback when sigmond isn't yet cloned), which guarantees
   `uv` is on `$PATH` (installing it system-wide to `/usr/local/bin`
   via the Astral installer if needed).
2. Runs `uv venv $INSTALL_DIR/venv --python 3.11 --seed --quiet` once
   (creates the per-consumer venv at `/opt/<consumer>/venv`).
3. Runs
   `UV_PROJECT_ENVIRONMENT=$INSTALL_DIR/venv uv sync --project $REPO_ROOT --frozen --no-dev --quiet`
   which reads the project's `pyproject.toml` + committed `uv.lock`,
   resolves `[tool.uv.sources]` entries to local sibling paths
   (declared as `path = "../<repo>", editable = true`), and produces
   the venv in one shot.  Editable installs of every sibling
   (`ka9q-python`, `callhash`, `hs-uploader`, the consumer itself)
   land automatically; the `editable = true` flag is what keeps the
   "single source tree, many consumers" convention from degrading to
   "many wheel snapshots, independent of upstream changes."
4. Optionally adds `sigmond` (the orchestrator, not declared in each
   consumer's pyproject because it's lazy-imported with a fallback)
   via `uv pip install --quiet --python $INSTALL_DIR/venv/bin/python3 -e /opt/git/sigmond/sigmond`.
   **Note:** `uv pip install` honors `--python`, NOT
   `UV_PROJECT_ENVIRONMENT` — the latter applies only to project-level
   commands like `uv sync` / `uv lock`.  Confusing them silently
   installs into the wrong place.

The consequence — and the deliberate design payoff — is that **a
`git pull` of any sigmond-suite library propagates to every consumer's
venv with zero further action**.  Every venv sees the new source on
disk; every venv's `importlib.metadata.version()` reflects the bumped
`pyproject.toml` immediately; no per-venv `pip install --upgrade` or
re-run of `install.sh` is needed.  `smd component update` exploits this
to drive fleet upgrades.

### The two layers to consider

1. **Source on disk.**  `git pull` (or `smd component update`).  Editable
   installs auto-track.  If a consumer ever ends up with a wheel-style
   install of a sibling (e.g. someone hand-ran `uv pip install ka9q-python`
   from PyPI rather than `uv sync`), it stops auto-tracking until the
   next `uv sync` cycle re-resolves through `[tool.uv.sources]`.
   ⚠ **`hf-timestd`'s `deploy.sh` does NOT re-resolve siblings.**  It runs
   `pip install -e .` for hf-timestd itself only, so it will neither create
   nor repair the editable ka9q-python / hamsci-dsp links.  A venv that has
   somehow acquired a *copy* of a sibling stays stale through any number of
   `git pull` + `deploy.sh` cycles — observed on DASI002 2026-08-15, where
   hf-timestd sat on ka9q-python 3.22.0 while four sibling venvs had already
   moved to 3.24.0, and the new code was silently absent from the one service
   that needed it most.  The repair is the consumer's `install.sh` (uv sync,
   which honours `[tool.uv.sources]`), not pip.  `smd doctor` detects this
   class as `venv-skew`.

2. **Code loaded in memory.**  Python imports modules once at process
   start.  A long-running service still holds its start-time bytecode
   until restarted.  Identify stale services by `systemctl show
   -p ActiveEnterTimestamp <unit>` and compare against the library's
   change timestamps.  Restart only the stale ones to minimize
   disruption.

### Per-host commands

```bash
# Canonical, restarts everything enabled:
smd component update       # pulls all repos per topology version policy
smd restart                # restarts every enabled component

# Surgical (only what's stale; less disruption to already-fresh services):
sudo -u sigmond git -C /opt/git/sigmond/<lib> pull --ff-only
sudo systemctl restart <unit1> <unit2> ...

# After pyproject / uv.lock changes for a consumer (rare; e.g. dep added):
sudo /opt/git/sigmond/<consumer>/install.sh   # idempotent; re-runs uv sync
sudo systemctl restart <consumer>             # to load new in-memory code
```

### The shared install helper

The ten consumer `install.sh` files (`hs-uploader`, `gpsdo-monitor`,
`mag-recorder`, `psk-recorder`, `wspr-recorder`, `chirp-recorder`,
`hfdl-recorder`, `hf-tec`, `meteor-scatter`, `hf-timestd`) each source
`scripts/install/ensure_uv.sh` from this repo via:

```bash
_ENSURE_UV_SH="/opt/git/sigmond/sigmond/scripts/install/ensure_uv.sh"
if [[ -r "$_ENSURE_UV_SH" ]]; then
    source "$_ENSURE_UV_SH"
else
    _ensure_uv() { ...inline fallback... }   # keep in sync with the canonical file
fi
_ensure_uv || { ...error...; exit 1; }
```

When sigmond is present (almost always, on any host running consumers),
the helper is the single source of truth.  The inline fallback covers
the bootstrap case where an operator clones one client standalone
without sigmond — relevant for `gpsdo-monitor` and `hs-uploader` which
don't otherwise require sigmond.  If you change `ensure_uv.sh`, also
update the inline fallbacks (the changes are normally small enough
that drift isn't a practical concern).

### Identifying stale services

Editable installs make the "what version is on disk" trivial (always
HEAD of the local repo).  The harder question is "which running
processes have stale code in memory?"  The rule of thumb: a service
whose `ActiveEnterTimestamp` predates the library commit you care
about needs restart.  Concretely:

```bash
# Library commit time (UTC):
git -C /opt/git/sigmond/<lib> log -1 --format=%ci <commit>

# Each candidate service's start time:
for u in <units...>; do
  printf "  %-45s %s\n" "$u" "$(systemctl show -p ActiveEnterTimestamp --value "$u")"
done
```

### Verifying the loaded code

Python source files aren't memory-mapped (`lsof` and `/proc/PID/maps`
won't show them), so the conclusive proof is `__pycache__` mtime:

```bash
ls -la /opt/git/sigmond/<lib>/<pkg>/__pycache__/<module>.cpython-*.pyc
```

The `.pyc` is regenerated on first import after the `.py` changes.
If its mtime is at or after the library commit time, any process
started after that mtime imported the new bytecode.

### Restart-order considerations

For interdependent service groups (notably `hf-timestd`: `core-recorder`
→ `metrology@*` → `fusion` → `physics`), restart independent observers
first (`radiod-monitor`, `vtec`, `web-api`, `l2-calibration`), then
`physics`, then `fusion` last among that group.  Systemd handles
dependencies on each individual `systemctl restart`, but staggering
order reduces the size of the transient inconsistent state.

### Cross-site / cross-operator note

Each operator runs their own sigmond install on their own hardware
(AC0G's bee1, Rob Robinett's B4-100, etc.).  Topology files at
`/etc/sigmond/environment.toml` are per-site and don't reference other
operators' hosts — coordination happens via PSWS / HamSCI upstream
endpoints, not direct fleet orchestration.  When a commit message
mentions a remote host (e.g. `3a6cf26` cited B4-100), that's
contextual; cross-operator upgrades are out of scope for `smd`.

## Key constraints

- **Primary language:** Python 3.11, stdlib only for the core (`smd`).
  Textual is a runtime dep for the TUI subcommand only.
- **No wdlib dependency.** Sigmond is a separate tool; it may read
  wsprdaemon config but does not import wdlib.
- **Headless-first.** Every command must work without a terminal (for
  remote SSH, CI, and scripted installs). TUI is additive.
- **FHS-compliant paths:**
  - Config: `/etc/sigmond/`
  - Binaries: `/usr/local/bin/smd` (symlink to the repo's `bin/smd`)
  - Logs: `/var/log/sigmond/`
  - State: `/var/lib/sigmond/`
- **No byte above 0x7F in a guest-agent request.** Proxmox writes a `qm guest exec` request that holds
  non-ASCII characters short, and about one time in six the guest agent then stands deaf: it keeps its
  process, reads every request and answers none. In `sigmond-wizard.sh`, send through `gexec` or `guest_out`
  (both base64-encode). Anywhere else, keep the request's text fixed and ASCII, or encode it. A host that
  finds the agent silent sends one 0xFF byte down `/var/run/qemu-server/<vmid>.qga` before it concludes
  anything. Design: `tasks/plan-guest-agent-requests.md`.

## Planning docs (`tasks/`)

Multi-phase initiatives get a design doc at `tasks/plan-<topic>.md` — one
per initiative, written and agreed before code lands. The existing set
(`plan-ch-wsprdaemon-removal`, `plan-local-resources-probe`,
`plan-multi-rx888-sources`, `plan-proxmox-vm-bootstrap`,
`plan-stream-quality-surface`) shows the shape: a **Status** line stating
what has shipped vs. what's deferred and why, the motivation, explicit
non-goals, the architectural choice with its rationale, and per-phase task
lists. They are living documents — update the Status line as phases land
rather than deleting the doc.

These plans are also the record of *why* a design was chosen over the
alternatives; check `tasks/` before relitigating an architectural decision.
