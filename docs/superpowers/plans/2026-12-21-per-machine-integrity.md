# Per-machine integrity check (sigmond side, v3.100) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every machine writes, each minute, what it lost and at which stage, names a likely cause, lets
people note it, and reports it through the heartbeat, `smd doctor loss` and `smd align --verify`.

**Architecture:** Extend `sigmond-integrity` (one sampler, one row file, one heartbeat block; spec
Approach A).  Three new modules hold the pure logic: `integrity_machine` (role and stage counters),
`integrity_capacity` (demand and supply), `integrity_events` (events, causes, notes).
`integrity_sources.sample_once` calls them; the heartbeat, doctor and align read their files.

**Tech Stack:** Python 3.11 stdlib only in the sampler path (no ka9q-python import); pytest.

**Spec:** `docs/superpowers/specs/2026-12-20-per-machine-integrity-design.md` (approved by Michael
2026-12-21).  Read it with this plan.

**Scope (Michael, 2026-12-21: "Sigmond side in v3.100; client snapshots in v3.101"):** spec sections
1-10, except the stream-quality snapshot each client writes (spec 4, "Each client's own gaps").
Until v3.101 that stage reads "not counted" for every client but hf-timestd, whose raw_buffer
sidecars already count its zero-fill.

## Global Constraints

- Sampler files stay where they are: rows in `/var/lib/sigmond/integrity/YYYYMMDD.jsonl`; events in
  `/var/lib/sigmond/integrity/events-YYYYMMDD.jsonl`; notes in
  `/var/lib/sigmond/integrity/events-notes.jsonl`.  Keep 30 days (`KEEP_DAYS`); never prune notes.
- Today's `kind: "radiod"`, `"client"`, `"timestd"`, `"load"`, `"sampler"` lines keep their fields.
  New lines: `kind: "machine"` (every minute), `"demand"` and `"supply"` (hourly, and when a config
  file they read changes).
- Every machine writes a `machine` row each minute, whatever its role.  Roles: `"receiver"`,
  `"client"`, `"both"`, `"none"`.
- No floor: any counter that moves in a minute makes an event.  The status ruler's 5 ms floor
  (`STATUS_RULER_FLOOR_S`) stays, as the spec says.
- "Not counted" is `null` plus the stage's name in the row's `not_counted` list; it never reads as 0.
- Stage names, exactly: `usb`, `fft`, `sending`, `wire`, `receive_queue`, `client`.
- Cause names and order (strongest first), exactly: `compaction`, `cpu_at_cap`, `fragmentation`,
  `sender_buffer`, `fft_late`, `minute_burst`, `usb`, `restart`; else `unknown`.
- Event id: `<machine short>-<YYYYMMDDTHHMMSSZ>-<stage>-<n>`, e.g. `B2-20261219T213412Z-receive_queue-1`.
- Event fields, exactly: `id, t, end, machine, stage, counter, amount, unit, client, stream, cause,
  causes, evidence, note`.  `cause` = `causes[0]` or `"unknown"`; `note` stays `null` in the events
  file (notes live in the side file).
- A rule names a likely cause; nothing corrects anything (no auto-fix).
- The sampler stays inside its 35 s run deadline (`RUN_DEADLINE_S`) and its hardening
  (`User=sigmond`, `ProtectSystem=strict`, no new capabilities).
- Times are UTC, stamped to the second (`%Y-%m-%dT%H:%M:%SZ`).
- Tests run with `pytest -o addopts=""`; full suite before merge.

## Rulings (made in planning; each costs rework if wrong)

1. **Client-gaps stage and the verdicts.**  The spec makes "not counted" INDETERMINATE (heartbeat) and
   a non-zero exit (doctor).  With snapshots deferred, every client machine would read INDETERMINATE
   until v3.101, and integrity now sits in the headline.  So `DEFERRED_STAGES = {"client":
   "stream-quality snapshot, v3.101"}`: the row, the block data and doctor still show "not counted",
   but the verdict and doctor's exit ignore a deferred stage.  Emptying the dict in v3.101 restores
   the spec's rule.  Cost if wrong: one constant.
2. **Per-socket drops map by socket uid, not by `/proc/<pid>/fd`.**  Reading another user's fds needs
   CAP_SYS_PTRACE, which the sandbox refuses.  Each client runs as its own user (`wsprrec`, `pskrec`,
   `hfdlrec`, `chirprec`, `timestd`, `meteorscat`, `superdarn`, ...), so the uid column of
   `/proc/net/udp` names the client.  Instances of one client share a uid and sum together.  A uid
   no client unit uses reads `uid:<n>`.  Cost if wrong: per-instance attribution waits for v3.101's
   snapshots.
3. **Join by status address, not SSRC.**  Receive-side counters (socket drops, reassembly) know the
   client, not the SSRC.  An event's `stream` is `{"status": <radiod status address>}` from the
   client's inventory (`radiod_status_dns`); `ssrc` appears only where a counter knows it.  The join
   (spec 8) runs in `server/heartbeat/fleetboard.py` at render time; doctor's fetch of joined causes
   from wd30 waits for v3.101.  Deploying the server change to wd30 is Rob's.
4. **Demand reads each client's `inventory --json`** (the client contract; it must run as an
   operator, so it runs as `sigmond`).  Use `sigmond.inventory_cache.run_inventory` when that module
   exists (branch `inventory-cache-storage-timer`), else a direct call; 10 s timeout each; hourly only.
   Stream rates come from radiod status (the sampler already decodes it), matched by destination
   group, the planner's own rule (`docs/capacity/demand.py`).
5. **`minute_burst`** (open question 2, the draft's call): kept as a cause, applied only where the
   evidence carries a time within the minute: FFT LATE journal lines stamped in seconds 0-10.
6. **Roll verify** (open question 1, the draft's call): `smd align --verify` fails on an un-noted event
   since the alignment; `--loss report` makes it report-only for a fleet roll.  The seven-day pass
   is `smd doctor loss --hours 168` and its exit code; no separate tool.
7. **Notes** (open question 3, the draft's call): anyone with a shell on the station may write one;
   `smd doctor loss --note` elevates itself (smd never runs under sudo).
8. **The heartbeat's integrity verdict keeps today's radiod judgment** (`_map_integrity`'s rulers,
   floors and steps) and adds the machine's events: INVALID when either finds loss.  Replacing the
   radiod judgment is not in v3.100.
9. **`cpu_at_cap` in a guest.**  A KVM guest has no `cpufreq` (sigmond CLAUDE.md, "CPU pinning"):
   the Proxmox hookscript sets the cap on the host, where the guest cannot read it.  So where
   `/sys/devices/system/cpu/cpu0/cpufreq` is absent, `cpu_at_cap` fires on the busy or PSI test
   alone and its evidence reads `freq_cap_mhz: null, "clock": "not visible in a guest"`.  Where
   cpufreq exists (B2, bare metal), the spec's full test applies.  Cost if wrong: the rule names
   `cpu_at_cap` for a busy guest whose clock was not the limit.
10. **n/a.**  The integrity block reads not applicable when the newest `machine` row says role
   `"none"`; with no `machine` row yet (an older sampler), the current `/etc/radio` test stands.

## Lessons and course check consulted

- **No loss floor** (Michael, 12-19; memory `feedback_no_tolerable_loss_level`): every moved counter
  makes an event (Task 3), and the headline counts it (b783e10).
- **Fault class 8, dropped or zero-filled samples counted wrong**, and **class 7, a consumer reports
  healthy while its output is zero-filled**: "not counted" stays null and listed, never 0 (Global
  Constraints); a client stage without a counter cannot read clean.
- **Fault class 4, a check that shares a term with what it checks**: causes come only from evidence
  in the same minute, read from counters other than the one that moved (Task 3's rules).
- **Fault class 13, a persistent condition logged on every cycle**: consecutive minutes merge into
  one event (Task 3), so a steady loss makes one line, not sixty an hour.
- **Fault class 2, counter wrap and re-base**: a counter that falls restarts from zero (Review
  Focus 1).
- **Timing faults: expose, never correct** (memory `feedback_timing_expose_not_correct`), extended
  here to loss: the check names; people fix.  No rule acts.
- **Measure CPU on the host, not the guest** (memory `feedback_measure_cpu_on_host_not_guest`):
  Ruling 9 records that a guest cannot see its clock cap rather than guessing it.
- **No heavy diagnostics on station VMs**: the sampler stays stdlib-only, reads `/proc` and `/sys`
  once a minute, and calls client inventories once an hour (Task 5); Task 2 checks `wall_s`.
- **Canary before bless**: rollout B2 and Firebat, then B4 and SIGMA, before the fleet (Finish).
- **Course check 2026-12-15** found faults patched locally eight times over.  This plan answers its
  finding for loss: one sampler, one event record, read by every consumer (heartbeat, doctor,
  align), instead of a fourth hand-run investigation.

## Review Focus

1. A counter that falls (socket closed, interface reset, reboot) must restart from zero, never make
   a negative or a huge event.  Tests in Tasks 2 and 3.
2. A first run, or a run after a gap longer than `MAX_LOAD_GAP_S`, must make no events: no baseline,
   no delta.  Test in Task 3.
3. A machine with no radiod and no clients writes a row with role `"none"` and makes the heartbeat
   block n/a, not INDETERMINATE.  Tests in Tasks 1 and 6.
4. A client's `inventory --json` that hangs or fails must not cost the minute's row: demand reads
   "unknown" for that client and the sampler meets its deadline.  Test in Task 5.
5. Two notes on one event, or a note naming an id that does not exist: the first is kept with the
   second appended (both shown); the second refuses with exit 2 and writes nothing.  Tests in Task 4.

---

### Task 1: The sampler runs on every machine and writes a `machine` row

**Files:**
- Create: `lib/sigmond/integrity_machine.py`
- Modify: `lib/sigmond/integrity_sources.py` (`sample_once`, `main`'s dry-run message)
- Modify: `systemd/sigmond-integrity.service` (drop `ConditionPathExistsGlob=/etc/radio/radiod@*.conf`;
  Description becomes "Sample integrity: one minute of this machine's loss accounting, by stage")
- Test: `tests/test_integrity_machine.py`, `tests/test_integrity_units.py` (or the existing unit test
  that pins the service text; find it with `grep -rl "sigmond-integrity.service" tests`)

**Interfaces:**
- Produces: `role(radiods: list, clients: list) -> str` returning one of `"receiver"`, `"client"`,
  `"both"`, `"none"`.  `radiods` is `sample_once`'s `configured_radiods()` list; `clients` its client
  lines.  Receiver = any radiod configured; client = any client line with `active` true.
- Produces: `machine_row(now: float, role: str, radiods: list, clients: list, stages: dict,
  not_counted: list) -> dict` with `kind="machine"`, `utc`, `machine` (hostname short, upper case,
  e.g. `"B2"` from `ac0g-b2`; the station name from `/etc/sigmond/coordination.toml` `[station]
  name` when present), `role`, `radiods` (ids), `clients` (unit names), `stages`, `not_counted`.
- Produces: `STAGES_BY_ROLE = {"receiver": ("usb", "fft", "sending"), "client": ("wire",
  "receive_queue", "client"), "both": all six, "none": ()}`.

- [ ] **Step 1: Write the failing tests**

```python
def test_role_from_what_runs():
    assert role([], []) == "none"
    assert role([("b4", "b4-status.local", True)], []) == "receiver"
    assert role([], [{"client": "wspr-recorder@x.service", "active": True}]) == "client"
    assert role([("b4", "a", True)], [{"client": "c", "active": True}]) == "both"
    assert role([], [{"client": "c", "active": False}]) == "none"

def test_sample_once_writes_a_machine_row_with_no_radiod(tmp_path):
    lines = sample_once(NOW, {"integrity_dir": str(tmp_path)}, FakeSources(radiods=[], clients=[]))
    m = [l for l in lines if l["kind"] == "machine"]
    assert len(m) == 1 and m[0]["role"] == "none" and m[0]["not_counted"] == []

def test_service_runs_without_a_radiod_conf():
    text = (REPO / "systemd/sigmond-integrity.service").read_text()
    assert "ConditionPathExistsGlob" not in text
```

`FakeSources` follows the fakes already in `tests/test_integrity_sources.py`; reuse them.

- [ ] **Step 2: Run them; expect ImportError / assertion failures**

Run: `pytest -o addopts="" tests/test_integrity_machine.py -q`

- [ ] **Step 3: Implement `role`, `machine_row`, `STAGES_BY_ROLE`; call them at the end of
  `sample_once`, before the `sampler` line.  `stages` stays `{}` in this task.  `main --dry-run` prints
  "no radiod here; machine role: <role>" instead of "no radiod running".  Edit the service file.**

- [ ] **Step 4: Run `pytest -o addopts="" tests/test_integrity*.py -q`; expect PASS**

- [ ] **Step 5: Commit** `integrity: the sampler runs on every machine and writes its role each minute`

### Task 2: The stage counters

**Files:**
- Modify: `lib/sigmond/integrity_machine.py`, `lib/sigmond/integrity_sources.py` (`LOAD_FILES` gains
  `"vmstat": "/proc/vmstat"`, `"udp_sockets": "/proc/net/udp"`, `"udp6_sockets": "/proc/net/udp6"`;
  `Sources` gains `client_uids()` and `cpu_freq()`)
- Test: `tests/test_integrity_machine.py`

**Interfaces:**
- Consumes: Task 1's `machine_row`, `STAGES_BY_ROLE`.
- Produces: `ip_reasm(snmp_text: str) -> Optional[tuple[int, int]]` = (ReasmFails, ReasmTimeout) from
  the `Ip:` lines of `/proc/net/snmp`.
- Produces: `vmstat(text: str) -> dict` with keys `compact_stall`, `pgscan_direct`,
  `thp_fault_fallback` (int or None each).
- Produces: `socket_drops(texts: list[str], uid_to_client: dict[int, str]) -> dict[str, int]`:
  sums the last field (drops) of `/proc/net/udp` and `/proc/net/udp6` per client by the uid column;
  unknown uids key as `"uid:<n>"`.
- Produces: `stage_counters(texts: dict, prev: dict, now: float, uid_to_client: dict,
  radiod_rows: list, client_fill: Optional[int]) -> tuple[dict, dict, list]` = (stages, new state,
  not_counted).  `stages` maps each stage to `{counter: delta}`:
  - `usb`: `failed_samples`, `short_xfers`, `zero_blocks`, `stepped_lost_samples`, summed over this
    minute's radiod rows (fields `usb_failed_samples`, `rob_xfers_short` + `fork_xfers_short`,
    `zero_blocks`, the fork steps' lost samples);
  - `fft`: `garbled_blocks`, `worst_lag` (from the radiod rows' `fft_garbled_blocks`,
    `fft_worst_lag`);
  - `sending`: `sndbuf_errors` (the `load` line's `udp_sndbuf_errors`);
  - `wire`: `reasm_fails`, `reasm_timeout`, `udp_in_errors`, `nic_rx_drops`;
  - `receive_queue`: `{client: drops}` (per-socket deltas), plus `rcvbuf_errors` host-wide;
  - `client`: `{"hf-timestd": client_fill}` where sidecars counted it; every other active client
    goes to `not_counted` as `"client:<name>"`.
  - `cause_evidence` (not a stage): deltas of the three vmstat counters, `psi_cpu_avg10`,
    `cpu_busy_max_pct`, `cpu_at_cap` (bool: median `scaling_cur_freq` ≥ 95 % of
    `scaling_max_freq`, from `Sources.cpu_freq()`), `thp` (mode from
    `/sys/kernel/mm/transparent_hugepage/enabled`).
  Only the stages in `STAGES_BY_ROLE[role]` appear.  Deltas use the `load_minute` rule: null on the
  first run, after a gap over `MAX_LOAD_GAP_S`, or when a counter fell (a closed socket restarts at
  zero: a client whose drops fell reads its new value as the delta, as FILTER_DROPS does).
- `Sources.client_uids() -> dict[int, str]`: for each active client unit, `systemctl show -p User`
  resolved with `pwd.getpwnam`; client name = unit name before `@` or `.service`.

- [ ] **Step 1: Write failing tests**, one per parser plus:

```python
def test_socket_drops_by_client_uid():
    udp = HEADER + "\n" + line(uid=1003, drops=7) + "\n" + line(uid=1003, drops=5) + "\n" + line(uid=999, drops=1)
    assert socket_drops([udp, ""], {1003: "wspr-recorder"}) == {"wspr-recorder": 12, "uid:999": 1}

def test_a_falling_socket_count_restarts_from_zero_not_negative():
    s1, st, _ = stage_counters(texts(drops=500), {}, T0, UIDS, [], None)
    s2, st, _ = stage_counters(texts(drops=500), st, T0 + 60, UIDS, [], None)
    s3, _, _ = stage_counters(texts(drops=20), st, T0 + 120, UIDS, [], None)
    assert s2["receive_queue"]["wspr-recorder"] == 0
    assert s3["receive_queue"]["wspr-recorder"] == 20

def test_first_run_has_no_deltas():
    stages, _, _ = stage_counters(texts(reasm_fails=40), {}, T0, UIDS, [], None)
    assert stages["wire"]["reasm_fails"] is None

def test_client_stage_not_counted_except_hf_timestd():
    _, _, nc = stage_counters(texts(), {}, T0, {1: "wspr-recorder", 2: "hf-timestd"}, [], 0)
    assert "client:wspr-recorder" in nc and "client:hf-timestd" not in nc
```

Use real `/proc/net/udp` and `/proc/net/snmp` text captured from a Debian 13 host as fixtures
(`tests/fixtures/integrity/`), not hand-built strings, for the parser tests.

- [ ] **Step 2: Run; expect failures**
- [ ] **Step 3: Implement; wire `stage_counters` into `sample_once` (its state under `state["_machine"]`)**
- [ ] **Step 4: Run `pytest -o addopts="" tests/test_integrity*.py -q`; expect PASS.  Run
  `sigmond-integrity --dry-run` from the worktree on the devbox (no radiod) and check the machine row
  parses and `wall_s` stays under 2 s.**
- [ ] **Step 5: Commit** `integrity: count loss at every stage this machine plays`

### Task 3: Events and causes

**Files:**
- Create: `lib/sigmond/integrity_events.py`
- Modify: `lib/sigmond/integrity_sources.py` (`sample_once` appends events; `_prune` covers
  `events-*.jsonl`, never `events-notes.jsonl`)
- Test: `tests/test_integrity_events.py`

**Interfaces:**
- Consumes: the `machine` row (Task 2) and the minute's radiod rows (for FFT LATE journal times).
- Produces: `CAUSES = ("compaction", "cpu_at_cap", "fragmentation", "sender_buffer", "fft_late",
  "minute_burst", "usb", "restart")`.
- Produces: `causes_for(stage: str, row: dict, radiod_rows: list, client_lines: list) -> list[str]`
  in `CAUSES` order, by the spec's table (section 6) with these exact tests:
  `compaction`: compact_stall or pgscan_direct delta > 0 and thp != "never";
  `cpu_at_cap`: (cpu_busy_max_pct > 90 or psi_cpu_avg10 > 20) and cpu_at_cap (Ruling 9 where no cpufreq);
  `fragmentation`: reasm_fails or reasm_timeout delta > 0;
  `sender_buffer`: sndbuf_errors delta > 0 on this machine (the server adds the cross-machine case);
  `fft_late`: fft garbled_blocks > 0;
  `minute_burst`: an FFT LATE journal time in seconds 0-10 and no earlier cause fits;
  `usb`: usb failed_samples or short_xfers > 0;
  `restart`: a radiod or client restart in the minute.
- Produces: `minute_events(row: dict, radiod_rows: list, client_lines: list, seq: int) ->
  list[dict]`: one event per (stage, counter, client) whose delta > 0.  Fields per Global
  Constraints; `unit` from `{"usb": "samples", "fft": "blocks"}` else `"packets"`
  (`stepped_lost_samples`, `failed_samples` → samples); `stream` = `{"status": addr}` for receiver
  stages (the radiod's `status_addr`) and for client stages (the client's radiod status address from
  the latest `demand` row, Task 5, else null); `evidence` = the `cause_evidence` values the causes cite.
- Produces: `merge(open_events: list, new: list, now: float) -> tuple[list, list]` = (still open,
  closed).  An event continues when the same (stage, counter, client, cause) also fired in the
  previous minute: `end` moves, `amount` adds.  Closed events are written once, never rewritten:
  the sampler keeps open events in `state["_open_events"]` and appends an event to
  `events-YYYYMMDD.jsonl` (the day of its start) when it closes, or at the latest after 60 minutes.
- Produces: `read_events(directory: str, since: float, until: float) -> list[dict]` (reads the event
  files; also returns still-open events from `state.json` so a doctor run shows loss in progress,
  marked `"open": true`).

- [ ] **Step 1: Write failing tests**, one per cause rule (each with a row where only that evidence
  moved), plus:

```python
def test_no_rule_fits_reads_unknown():
    ev = minute_events(row(receive_queue={"hfdl-recorder": 14}), [], [], 1)
    assert ev[0]["cause"] == "unknown" and ev[0]["causes"] == []

def test_several_rules_list_strongest_first():
    ev = minute_events(row(receive_queue={"x": 1}, compact_stall=3, thp="always",
                           cpu_busy_max_pct=97, cpu_at_cap=True), [], [], 1)
    assert ev[0]["causes"] == ["compaction", "cpu_at_cap"]

def test_consecutive_minutes_merge_and_a_quiet_minute_closes():
    ...   # three minutes: 10, 5, 0 drops -> one closed event, amount 15, t and end one minute apart

def test_a_null_delta_makes_no_event():
    assert minute_events(row(wire={"reasm_fails": None}), [], [], 1) == []

def test_event_id_shape():
    assert re.fullmatch(r"B2-\d{8}T\d{6}Z-receive_queue-\d+", ev[0]["id"])
```

- [ ] **Step 2: Run; expect failures**
- [ ] **Step 3: Implement; wire into `sample_once` after the machine row**
- [ ] **Step 4: Run `pytest -o addopts="" tests/test_integrity*.py -q`; expect PASS**
- [ ] **Step 5: Commit** `integrity: events by stage with their likely causes`

### Task 4: Notes

**Files:**
- Modify: `lib/sigmond/integrity_events.py`
- Test: `tests/test_integrity_events.py`

**Interfaces:**
- Produces: `add_note(directory: str, event_id: str, text: str, author: str, now: float) -> None`;
  raises `KeyError` when no event (closed or open) has that id.  Appends
  `{"id", "t", "author", "note"}` to `events-notes.jsonl`; `note` may be free text or a ledger id.
- Produces: `notes_by_event(directory: str) -> dict[str, list[dict]]`; `read_events` attaches them
  as `notes` (list, oldest first) on each event.  A noted event stays in every count.

- [ ] **Step 1: Failing tests:** a note attaches; a second note appends (both kept); an unknown id
  raises and writes nothing; a noted event still counts in `read_events`.
- [ ] **Step 2-4: Run, implement, run**
- [ ] **Step 5: Commit** `integrity: notes on events, in a side file`

### Task 5: Demand and supply

**Files:**
- Create: `lib/sigmond/integrity_capacity.py`
- Modify: `lib/sigmond/integrity_sources.py` (hourly call; `Sources.client_inventory(name)`,
  `Sources.supply_texts()`)
- Test: `tests/test_integrity_capacity.py`

**Interfaces:**
- Produces: `demand_row(now: float, radiod_channels: dict, inventories: dict, costs: dict) -> dict`
  with `kind="demand"`, `streams_out` (per radiod: channels, samples/s, bytes/s, packets/s),
  `streams_in` (per client instance: status address, destination group, channels, bytes/s,
  packets/s), `work` (per client instance: cores, or `"cost unmeasured"`), `fft` (input rate, FFT
  size), `unknown` (clients whose inventory failed, with the reason).  Byte and packet arithmetic:
  the constants and formulas of `docs/capacity/demand.py` (`BLOCKTIME = 0.020`,
  `BYTES_PER_PKT = 1440`, 8 bytes a frame for `iq`, 4 otherwise); import nothing from `docs/`, copy
  the constants with a test that pins them equal.  Costs: `capacity.INSTANCE_COST_CORES`, then a
  client's `data/costs.toml` under its checkout where present; never `DEFAULT_COST_CORES`.
- Produces: `supply_row(now: float, texts: dict, load_lines: list) -> dict` with `kind="supply"`:
  `cpus`, `freq_cap_mhz`, `radiod_cpus` (from the radiod unit's `CPUAffinity`), `mem_total_mb`,
  `mem_available_low_mb` (min over the hour's load lines), `thp`, `swap_mb`, per interface
  `{speed_mbps, mtu}`, `rmem_max`, `wmem_max`, and the hour's `client_cpu_avg`, `client_cpu_p95`,
  `fft_busy_p95` (null where the load lines lack it), `psi_cpu_avg60_max`.
- Produces: `due(state: dict, now: float, config_mtimes: dict) -> bool`: true when an hour has passed
  since the last demand row or any watched file's mtime changed (`/etc/radio/*`, each client's
  `config_path` from its last inventory).
- `Sources.client_inventory(name)`: `inventory_cache.run_inventory` when importable, else
  `subprocess.run([binary, "inventory", "--json"], timeout=10)`; returns `(dict|None, reason)`.

- [ ] **Step 1: Failing tests:** B4's channel list (`docs/capacity/b4-channels-2026-12-19.json`
  shape) gives the same MB/s and packets/s per destination as `demand.py` prints for it; an
  unmeasured client reads `"cost unmeasured"`; a timed-out inventory lands in `unknown` and the
  sampler still writes its machine row; `due` fires on an mtime change and on the hour.
- [ ] **Step 2-4: Run, implement, run** (`pytest -o addopts="" tests/test_integrity*.py -q`)
- [ ] **Step 5: Commit** `integrity: what we ask of the machine and what it has, hourly`

### Task 6: The heartbeat's integrity block reads the machine

**Files:**
- Modify: `lib/sigmond/heartbeat.py` (`_read_integrity`, `_read_integrity_here`, `_map_integrity`)
- Test: `tests/test_heartbeat_integrity.py`, `tests/test_heartbeat_not_applicable.py`

**Interfaces:**
- Consumes: `integrity_events.read_events`, the `machine` rows.  `heartbeat.py` must not import the
  sampler's modules at the top (its preload-list rule, see the `INTEGRITY_TRANSFER_SAMPLES` comment):
  import `integrity_events` inside the reader.
- Produces: `DEFERRED_STAGES = {"client": "stream-quality snapshot, v3.101"}` in `heartbeat.py`.
- Block `data` gains: `role`, `events` (this hour's, at most 50, newest first, each with `id, t,
  end, stage, counter, amount, unit, client, stream, cause, noted`), `events_total`,
  `events_unnoted`, `by_stage` (`{stage: {"events", "amount", "unit", "causes"}}`), `not_counted`.
- Verdict: INVALID when the hour held any event or the radiod judgment (today's code) finds loss;
  reason names stages and causes first, e.g. `"receive_queue 3 events (cpu_at_cap); 2 without a
  note"`.  INDETERMINATE when no `machine` row is fresh (`INTEGRITY_MAX_AGE_SEC`) or a stage the
  machine plays reads not counted, outside `DEFERRED_STAGES`.  VALID otherwise.
- n/a: Ruling 10.  A client-only machine now has rows, so it gets a block.

- [ ] **Step 1: Failing tests:** an hour with one `receive_queue` event on a client-only machine
  reads INVALID with that reason; a client machine whose only uncounted stage is `client:psk-recorder`
  reads VALID (deferred) and lists it in `not_counted`; a receiver whose `sending` reads null reads
  INDETERMINATE; role `"none"` makes the block n/a; a fresh radiod row with today's loss and no events
  still reads INVALID; `heartbeat_schema.validate` passes on each.
- [ ] **Step 2-4: Run, implement, run** (`tests/test_heartbeat*.py`)
- [ ] **Step 5: Commit** `heartbeat: the integrity block reports the machine's events by stage`

### Task 7: `smd doctor loss`

**Files:**
- Create: `lib/sigmond/doctor_loss.py` (report text and exit code; pure, takes rows and events)
- Modify: `bin/smd` (`doctor` parser: optional positional `section` with choice `loss`; `--hours N`
  default 24; `--since T` (UTC `%Y-%m-%dT%H:%MZ`); `--note EVENT_ID TEXT`), and the doctor report:
  the loss section joins the full `smd doctor` run
- Test: `tests/test_doctor_loss.py`; regenerate the CLI reference the docs tests pin
  (`tests/test_docs_cli_reference.py` says how)

**Interfaces:**
- Produces: `report(rows: list, events: list, hours: float, machine: str) -> tuple[str, int]`.  Text
  shape: the spec's section 9 sample, line for line (header with role; `Demand`, `Supply`, `Reserve`
  from the newest demand and supply rows against the limits in `docs/HOST-CAPACITY-PLANNING.md`
  section 5 (copy them as constants with their section reference); the stage table with per-client
  sub-rows; the closing count line).  Stages the machine does not play print `(no radiod here)` or
  `(no clients here)`.  Exit 1 when any event in the window lacks a note, or a counted stage the
  machine plays read null (outside `DEFERRED_STAGES`); else 0.
- `--note`: `integrity_events.add_note`; needs write access to the integrity dir, so smd elevates
  itself (`_need_root('doctor loss --note')`); exit 2 on an unknown id.

- [ ] **Step 1: Failing tests:** B2's sample from the spec renders (fixture rows and events built to
  match it); an un-noted event exits 1; all noted exits 0; `--note` on an unknown id exits 2 and
  writes nothing; a receiver-only machine prints `(no clients here)` for the client stages.
- [ ] **Step 2-4: Run, implement, run** (`tests/test_doctor_loss.py tests/test_docs_cli*.py`)
- [ ] **Step 5: Commit** `doctor: smd doctor loss reads the machine's events and notes`

### Task 8: `smd align --verify` reads the events

**Files:**
- Modify: `bin/smd` (`_align_verify`, the `align` parser gains `--loss {fail,report}` default `fail`)
- Test: `tests/test_align_cli.py` (`AlignVerifyTests`)

**Interfaces:**
- Consumes: `integrity_events.read_events(INTEGRITY_DIR, at, now)`.
- Prints `  loss:    <n> events since the alignment, <m> without a note` (or `none`); with
  `--loss fail` an un-noted event makes the exit 1.  Gaps and uploads keep their rules, including the
  n/a path from b783e10.

- [ ] **Step 1: Failing tests:** an un-noted event after the alignment exits 1; with `--loss report`
  exits 0 and still prints the line; an event before the alignment does not count; a noted event
  passes.
- [ ] **Step 2-4: Run, implement, run**
- [ ] **Step 5: Commit** `align: --verify fails on loss since the alignment that nobody noted`

### Task 9: The board joins a stream's two ends

**Files:**
- Modify: `server/heartbeat/fleetboard.py`
- Test: `tests/test_fleetboard*.py` (find the board's tests with `grep -rl fleetboard tests`)

**Interfaces:**
- Consumes: each station's newest envelope's `blocks.integrity.data.events`.
- Produces: `join_sender_buffer(envelopes: dict[str, dict]) -> dict[str, list[str]]`: event id ->
  added causes.  A receiving station's `wire` or `receive_queue` event gains `sender_buffer` when a
  station whose `sending` event names the same `stream.status` overlaps it in time.  The board shows
  joined causes beside the local ones, marked as joined.  No schema change: the join runs at render
  time.  Deploying to wd30 is Rob's (`server/heartbeat/deploy-wd30.sh`); say so in the commit.

- [ ] **Step 1: Failing test:** KFS's case: MAIN `receive_queue` event 12:01-12:03 on
  `kfs-omni-status.local`, OMNI `sending` event 12:02 with the same status -> MAIN's event gains
  `sender_buffer`; a sending event an hour away adds nothing.
- [ ] **Step 2-4: Run, implement, run**
- [ ] **Step 5: Commit** `fleetboard: join a stream's sending and receiving ends (deploy to wd30 is Rob's)`

### Task 10: Documentation

**Files:**
- Modify: `docs/PACKET-LOSS-DIAGNOSTICS.md` (a section "Per-machine loss accounting": the stages,
  the causes, how to read `smd doctor loss`, how to write a note, what "not counted" means and why
  the client stage waits for v3.101)
- Modify: `docs/INDEX.md` if the docs index test asks for it
- Test: `pytest -o addopts="" tests/test_docs*.py tests/test_check_docs.py`

- [ ] **Step 1: Write the section in Michael's style: short sentences, active voice, few uses of "is".**
- [ ] **Step 2: Run the docs tests; expect PASS**
- [ ] **Step 3: Commit** `docs: per-machine loss accounting`

### Finish

- [ ] Full suite: `timeout 3500 python -m pytest tests/ -o addopts="" -q -p no:cacheprovider`; 0 failed.
- [ ] Rollout follows the spec: B2 and Firebat first (Firebat needs a `fleet.toml` entry), then B4
  and SIGMA (a bus LOCK before B4), then W2NAF and KFS-MAIN, where the rules must name `compaction`
  and `fragmentation` on their own.  Each step is a ledger note on `loss-accounting-per-stage`.
