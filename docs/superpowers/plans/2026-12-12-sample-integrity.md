# Sample-integrity monitor Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every station records, minute by minute, what happened to each RX888's samples, and its
heartbeat carries an hourly `integrity` block that the fleetboard shows beside a `T6 · A1` timing label.

**Architecture:** A pure module (`sigmond.integrity`) parses journal lines, works out the A-level and the
input floor, builds one row per radiod per minute, and summarizes an hour of rows.  A thin I/O module
(`sigmond.integrity_sources`) gathers the inputs: journal by cursor, radiod status via ka9q-python,
hf-timestd sidecars, systemd, sdr-events, gpsdo-monitor files.  A oneshot timer runs the sampler each
minute as root.  The heartbeat reads the JSONL; `rollup()` skips `integrity`.

**Tech Stack:** Python 3.11+, stdlib plus ka9q-python (already a sigmond dependency), systemd, pytest
(`.venv/bin/pytest`).

**Spec:** `docs/superpowers/specs/2026-12-12-sample-integrity-design.md` (approved 12-12)

## Global Constraints

- Read-only on the station: the sampler never changes radiod config, never restarts anything.
- "Every field can say 'not measured'; nothing unmeasured reads as 0."  Unmeasured = JSON `null`.
- One transfer = 259,200 samples (2 ms at 129.6 Msps, 4 ms at 64.8 Msps).  Name it `TRANSFER_SAMPLES`.
- Rows: `/var/lib/sigmond/integrity/YYYYMMDD.jsonl` (UTC day), one JSON line per radiod per minute; keep 30 days.
- Timer: one minute, `Persistent=false`.  Service runs as root.
- Status polling: one channel per radiod each minute; every channel's FILTER_DROPS on minutes where `minute % 5 == 0`.
- `integrity` stays OUT of `heartbeat.rollup()` (Michael, 12-12) until he sets the tolerable level.
- `heartbeat_schema.py` stays stdlib-only with zero sigmond imports (it is rsynced to the server).
- Measured A-level reads `null` ("not measured") below T4.  T-levels at T4 or better: T4, T5, T6.
- A gpsdo-monitor file counts only when `schema == "v1"`, `written_utc` is under 3 × `probe_interval_sec` old (60 s if absent), and its `governs` names this radiod (`"radiod:<id>"` or `"<id>"`).
- The sampler logs its own CPU time per run.
- Develop on main.  Commits end with the two attribution lines.

## Review Focus

1. radiod restarted between two runs (INPUT_SAMPLES went down, or GPS_TIME jumped back): the row must say "re-based", not report a huge negative or positive shortfall.  Pinned in Task 3.
2. A FILTER_DROPS counter that decreased (channel recreated): delta counts from zero, never negative.  Pinned in Task 3.
3. A radiod whose status never answers (dead, wrong address): row with input fields `null` and `status_error` set; heartbeat INDETERMINATE for that radiod, not VALID.  Pinned in Tasks 3 and 6.
4. First run ever / state file missing or corrupt: no shortfall, `ruler_state: "first"`, no crash.  Pinned in Task 4.
5. Journal lines from Rob's patch and the fork both present on one host (shouldn't happen, but a mixed build might): both parsed, neither double-counted into the input total.  Pinned in Task 1 and Task 3.

---

### Task 1: Journal line parsers

**Files:**
- Create: `lib/sigmond/integrity.py`
- Test: `tests/test_integrity_parse.py`

**Interfaces:**
- Produces: `parse_line(text: str) -> Optional[dict]` returning one of
  - `{"kind": "rate", "rate_hz": float, "nominal_hz": float, "ppm": float, "xfers_ok": int, "xfers_failed": int, "xfers_short": int, "missing_samples": int, "fx3_pib": Optional[int]}`
  - `{"kind": "stepped", "move_s": float, "over_s": float, "samples": int, "missing": bool, "usb_failures": int, "cumulative_s": float}`
  - `{"kind": "fx3", "pib": int, "faults": int, "boot": int, "reset": bool}`
  - `{"kind": "rob", "xfers_ok": int, "xfers_failed": int, "xfers_short": int, "host_discarded": int, "cumulative_s": float, "cumulative_samples": int, "since_s": int}`
  - `None` for anything else.
  `TRANSFER_SAMPLES = 259_200`.

- [ ] **Step 1: Write the failing tests** — one per kind, using these exact lines (from `ka9q-radio/src/rx888.c` at 6ebb569a and Rob's 12-12 email; thousands separators are `'` locale commas and may appear as `,`):

```python
RATE = ("RX888 measured sample rate: 129,600,003.2 Hz vs nominal 129,600,000.000000 Hz (+0.02 ppm); "
        "USB xfers ok +30000 failed +0 short +1 (missing 4,096 samples); FX3 PIB errors +2")
RATE_NA = RATE.replace("FX3 PIB errors +2", "FX3 PIB errors n/a")
STEPPED = ("RX888 RTP<->GPS offset STEPPED +0.012 s over 1.0 s (~1,555,200 samples missing; "
           "USB xfer failures +0; cumulative +0.036 s) — SAMPLE LOSS (no USB failure flagged — investigate)")
FX3 = ("RX888 FX3 reports PIB errors +3 (last arg 0x0001), streaming faults +0, boot count 7 — "
       "FX3 OVERFLOW: ADC samples dropped before USB")
FX3_RESET = FX3.replace("boot count 7", "boot count 8 (CHANGED: firmware reset)")
ROB = ("RX888 loss accounting: USB xfers ok +29669 fail +0 (total 0) short +0; host discarded 0 samples "
       "total; cumulative offset -0.000269 s = -34889 samples = -0.1 xfers since 1139 s ago")

def test_rate_line(): r = parse_line(RATE); assert r["kind"] == "rate" and r["ppm"] == 0.02 and r["xfers_short"] == 1 and r["missing_samples"] == 4096 and r["fx3_pib"] == 2
def test_rate_line_fx3_na(): assert parse_line(RATE_NA)["fx3_pib"] is None
def test_stepped_line(): r = parse_line(STEPPED); assert r["move_s"] == 0.012 and r["samples"] == 1555200 and r["missing"] is True and r["cumulative_s"] == 0.036
def test_fx3_line(): r = parse_line(FX3); assert (r["pib"], r["boot"], r["reset"]) == (3, 7, False)
def test_fx3_reset(): assert parse_line(FX3_RESET)["reset"] is True
def test_rob_line(): r = parse_line(ROB); assert r["cumulative_samples"] == -34889 and r["cumulative_s"] == -0.000269 and r["since_s"] == 1139
def test_unrelated_line(): assert parse_line("radiod: starting") is None
def test_journal_prefix_tolerated(): assert parse_line("radiod[812]: " + ROB)["kind"] == "rob"
```

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_integrity_parse.py -q` — Expected: FAIL (module missing).
- [ ] **Step 3: Implement `parse_line`** with one compiled `re.search` per kind (search, not match, so a journal prefix is fine); strip `,` and `'` from numbers before conversion.
- [ ] **Step 4: Run** the same command — Expected: 8 passed.
- [ ] **Step 5: Commit** `feat(integrity): parse the fork's and Rob's input-loss journal lines`.

### Task 2: A-level and input floor

**Files:**
- Modify: `lib/sigmond/integrity.py`
- Test: `tests/test_integrity_floor.py`

**Interfaces:**
- Produces:
  - `declared_a_level(reports: list[dict], radiod_id: str, now: float) -> dict` → `{"a_level": "A1"|"A0"|None, "serial": Optional[str], "note": str}`.  `reports` are parsed `/run/gpsdo/*.json` (excluding `index.json`).  None when no fresh v1 report governs the radiod (note `"not declared"`); two or more governing → `a_level` None, note `"ambiguous: <serials>"`.
  - `measured_a_level(ppm_values: list[float], t_level: Optional[str]) -> dict` → `{"a_level": "A1"|"A0"|None, "median_ppm": Optional[float], "note": str}`.  None when `t_level not in ("T4","T5","T6")` (note `"not measured below T4"`) or fewer than 10 values (note `"too few minutes"`).  A1 when `abs(median) <= 0.1`, else A0.
  - `input_floor(t_level: Optional[str], a_level: Optional[str]) -> dict` → `{"floor_samples": TRANSFER_SAMPLES, "total": bool}`; `total` True only when `a_level == "A1"` and `t_level in ("T4","T5","T6")`.  The A-level used is the declared one when present, else the measured one.

- [ ] **Step 1: Write the failing tests**

```python
NOW = 1_765_550_000.0
def rep(governs, hint="A1", age=10, serial="S1", interval=10):
    return {"schema": "v1", "written_utc": iso(NOW - age), "probe_interval_sec": interval,
            "governs": governs, "a_level_hint": hint, "device": {"serial": serial}}

def test_declared_governed(): assert declared_a_level([rep(["radiod:b4"])], "b4", NOW)["a_level"] == "A1"
def test_declared_bare_id(): assert declared_a_level([rep(["b4"], hint="A0")], "b4", NOW)["a_level"] == "A0"
def test_declared_stale(): r = declared_a_level([rep(["radiod:b4"], age=31)], "b4", NOW); assert r["a_level"] is None and r["note"] == "not declared"
def test_declared_other_radiod(): assert declared_a_level([rep(["radiod:b1-a"])], "b4", NOW)["a_level"] is None
def test_declared_ambiguous(): r = declared_a_level([rep(["radiod:b4"]), rep(["radiod:b4"], serial="S2")], "b4", NOW); assert r["a_level"] is None and r["note"].startswith("ambiguous")
def test_measured_below_t4(): assert measured_a_level([0.0]*30, "T3")["a_level"] is None
def test_measured_locked(): assert measured_a_level([0.02, -0.03]*10, "T6")["a_level"] == "A1"
def test_measured_crystal(): assert measured_a_level([-2.0]*20, "T4")["a_level"] == "A0"
def test_measured_too_few(): assert measured_a_level([0.0]*9, "T6")["a_level"] is None
def test_floor_total(): assert input_floor("T6", "A1") == {"floor_samples": 259200, "total": True}
def test_floor_steps_only_a0(): assert input_floor("T6", "A0")["total"] is False
def test_floor_steps_only_t3(): assert input_floor("T3", "A1")["total"] is False
def test_floor_unknown(): assert input_floor(None, None)["total"] is False
```

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_integrity_floor.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement** the three functions in `lib/sigmond/integrity.py`.
- [ ] **Step 4: Run** — Expected: 13 passed.
- [ ] **Step 5: Commit** `feat(integrity): declared and measured A-level, input floor`.

### Task 3: The minute row

**Files:**
- Modify: `lib/sigmond/integrity.py`
- Test: `tests/test_integrity_row.py`

**Interfaces:**
- Consumes: Task 1 `parse_line` dicts; Task 2 functions.
- Produces: `build_row(radiod_id: str, now: float, prev: Optional[dict], status: Optional[dict], drops: Optional[dict], journal: list[dict], sidecars: list[dict], downtime: dict, t_level: Optional[str], declared: dict, measured: dict) -> tuple[dict, dict]` returning `(row, new_prev)`.
  - `status`: `{"gps_time_ns": int, "input_samples": int, "samprate": float}` or None (with `downtime["status_error"]` carrying why).
  - `drops`: `{ssrc: filter_drops}` for every channel, or None on minutes it wasn't read.
  - `prev`: last call's `new_prev` (`{"gps_time_ns", "input_samples", "drops": {ssrc: n}, "rob_cumulative_samples"}`) or None.
  - Row keys (all present, `null` when unmeasured): `utc`, `radiod`, `ruler` (`"rob"` when a Rob line arrived this minute, else `"fork"` when a rate line did, else `"status"`), `ruler_state` (`"ok"|"first"|"re-based"|"no-status"`), `input_shortfall_samples`, `input_ppm`, `input_total_samples` (Rob's cumulative, else null), `usb_failed_samples` (fork's `missing_samples` summed), `fx3_pib`, `steps` (list of stepped dicts), `zero_blocks` (sum of non-negative per-channel deltas, null when `drops` None), `client_fill_samples`, `client_fill_runs`, `sidecar_spans` (list of `[start, end]`), `radiod_down_s`, `restarts`, `causes` (sdr-event kinds and STEPPED verdict text), `t_level`, `a_declared`, `a_measured`, `a_disagree` (bool, null if either None), `floor_samples`, `floor_total`.
  - Shortfall: `d_gps_s * samprate - d_samples`, as an int.  `re-based` when `d_samples < 0` or `d_gps <= 0` or `d_gps > 600 s`; then shortfall and ppm are null.  `input_ppm = -1e6 * shortfall / (d_gps_s * samprate)`.

- [ ] **Step 1: Write the failing tests** (each builds inputs with a small helper; values exact):

```python
def test_clean_minute_zero_shortfall()      # 60 s, 129.6e6 Hz, d_samples = 7_776_000_000 -> shortfall 0, ruler "status", ruler_state "ok"
def test_one_transfer_lost()                # d_samples short by 259_200 -> shortfall 259200, ppm ≈ -33.3
def test_radiod_restart_rebases()           # input_samples went down -> ruler_state "re-based", shortfall None
def test_first_run()                        # prev None -> ruler_state "first", shortfall None, new_prev filled
def test_no_status()                        # status None -> ruler_state "no-status", input fields None, status_error carried
def test_drops_delta_and_recreated_channel()  # prev {1: 5, 2: 9}, now {1: 7, 2: 1, 3: 4} -> zero_blocks 2 + 1 + 4 = 7
def test_drops_not_read_this_minute()       # drops None -> zero_blocks None, new_prev keeps old drops
def test_rob_and_fork_both_present()        # one rob + one rate line -> ruler "rob", input_total_samples from rob, usb_failed_samples from rate; shortfall still from status
def test_disagreement_flag()                # declared A1, measured A0 -> a_disagree True; declared None -> a_disagree None
def test_sidecar_fill_summed()              # two sidecars fill_runs [[0,480],[100,580]] and [[0,480]] -> client_fill_samples 1440, client_fill_runs 3
```

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_integrity_row.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement `build_row`.**
- [ ] **Step 4: Run** — Expected: 10 passed.
- [ ] **Step 5: Commit** `feat(integrity): build one row per radiod per minute`.

### Task 4: Sources and the sampler

**Files:**
- Create: `lib/sigmond/integrity_sources.py`, `scripts/sigmond-integrity`
- Test: `tests/test_integrity_sampler.py`

**Interfaces:**
- Consumes: Task 3 `build_row`; Task 2 functions; `heartbeat._read_authority` (for `t_level_active`).
- Produces:
  - `INTEGRITY_DIR = "/var/lib/sigmond/integrity"`; state at `INTEGRITY_DIR/state.json` (`{radiod_id: {"prev": ..., "cursor": str, "channels": [ssrc], "ppm": [last 60 ppm values], "sidecar_mtime": float}}`).
  - `running_radiods(run=subprocess.run) -> list[tuple[str, str]]` (id, status address; from `/etc/radio/radiod@<id>.conf` and its `.conf.d/*.conf` `status =` key, default `<id>-status.local`, as today's poll did).
  - `journal_since(unit: str, cursor: Optional[str], run=subprocess.run) -> tuple[list[dict], Optional[str]]` via `journalctl -u <unit> -o json --after-cursor` (first run: `--since -70s`); returns parsed lines (Task 1) and the new cursor.
  - `poll_status(addr: str, ssrcs: list[int], all_channels: bool) -> tuple[Optional[dict], Optional[dict], Optional[str]]` (status, drops, error), via `ka9q.RadiodControl(addr).poll_status(ssrc, 2.0)`; channel list from `ka9q.discover_channels(addr, listen_duration=3.0)` only when the cached list is empty or a poll failed.
  - `closed_sidecars(base: str, since_mtime: float) -> list[dict]` from `/var/lib/timestd/raw_buffer/*/*/*.json` with mtime > since.
  - `unit_downtime(unit: str, since: float, run=...) -> dict` (`systemctl show -p ActiveState,ActiveEnterTimestamp,InactiveEnterTimestamp,NRestarts`).
  - `sdr_events_since(path, since: float) -> list[str]` (kinds of records whose `opened` ≥ since).
  - `client_lines(now, since, run=...) -> list[dict]`: one dict per running unit matching `timestd-core-recorder.service` or `*-recorder@*.service`: `{"utc", "client": unit, "down_s", "restarts"}`; written to the same JSONL with `"kind": "client"`.  Radiod rows carry `"kind": "radiod"`.
  - `sample_once(now: float, paths: dict, sources) -> list[dict]`: one call = one minute; `sources` bundles the functions above so tests inject fakes.  Appends rows, saves state atomically (write temp + rename), deletes `*.jsonl` older than 30 days, appends a `{"kind": "sampler", "utc", "cpu_s"}` line (`time.process_time()` at end).
  - `main(argv=None) -> int`.  `scripts/sigmond-integrity` = the gap-hourly wrapper plus smd's venv re-exec block (so ka9q-python imports).

- [ ] **Step 1: Write the failing tests** with fake sources and a `tmp_path` integrity dir:

```python
def test_writes_one_row_per_radiod_and_a_sampler_line()   # two radiods -> 2 radiod rows + 1 sampler line in YYYYMMDD.jsonl
def test_state_survives_between_runs()                     # second call at now+60 gets ruler_state "ok"
def test_corrupt_state_file_is_first_run()                 # state.json = "{" -> rows with ruler_state "first", no exception
def test_all_channels_polled_on_fifth_minute()             # fake poll records all_channels True only when minute % 5 == 0
def test_prunes_files_older_than_30_days()                 # 20261111.jsonl removed at now=2026-12-12, 20261113.jsonl kept
def test_status_error_still_writes_row()                   # poll raises -> row with status_error, ruler_state "no-status"
def test_status_address_from_conf(tmp_path)                # "status = b4-status.local  # comment" parsed
```

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_integrity_sampler.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement** `integrity_sources.py` and the wrapper script.
- [ ] **Step 4: Run** — Expected: 7 passed.
- [ ] **Step 5: Run the real script on the devbox, which has no radiod: `.venv/bin/python scripts/sigmond-integrity --dry-run --integrity-dir "$TMP"`.  Expected: exit 0, prints "no radiod running".**  `--dry-run` prints rows instead of writing them.
- [ ] **Step 6: Commit** `feat(integrity): per-minute sampler`.

### Task 5: Units and install

**Files:**
- Create: `systemd/sigmond-integrity.service`, `systemd/sigmond-integrity.timer`
- Modify: `install.sh` (beside the gap-hourly symlink and enable lines, ~901-910 and ~1274)
- Test: `tests/test_integrity_units.py`

- [ ] **Step 1: Write the failing test**: the timer has `OnCalendar=*:*:30` and `Persistent=false`; the service is `Type=oneshot`, `User=root`, `Nice=10`, `ExecStart=/usr/local/sbin/sigmond-integrity`, `ConditionPathExistsGlob=/etc/radio/radiod@*.conf`; `install.sh` symlinks `scripts/sigmond-integrity` to `/usr/local/sbin/sigmond-integrity`, `install -d -m 0755 /var/lib/sigmond/integrity`, and runs `systemctl enable --now sigmond-integrity.timer`.
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_integrity_units.py -q` — Expected: FAIL.
- [ ] **Step 3: Write the units** (comment why `Persistent=false`, as the heartbeat timer does) **and the install.sh lines.**
- [ ] **Step 4: Run** — Expected: PASS.  Also `bash -n install.sh`.
- [ ] **Step 5: Commit** `feat(integrity): systemd timer and install`.

### Task 6: Heartbeat `integrity` block, out of the rollup; timing gains the A-level

**Files:**
- Modify: `lib/sigmond/heartbeat_schema.py` (`BLOCK_NAMES` gains `"integrity"` after `"gaps"`)
- Modify: `lib/sigmond/heartbeat.py` (`rollup`, `_MAPPERS`, `default_readers`, `_map_timing`, `_read_authority`, `HeartbeatPaths`)
- Test: `tests/test_heartbeat_integrity.py`; update counts in existing heartbeat tests that assert seven blocks.

**Interfaces:**
- Consumes: the JSONL from Task 4.
- Produces:
  - `ROLLUP_EXCLUDED = ("integrity",)` in `heartbeat.py`; `rollup()` ignores those blocks.
  - `HeartbeatPaths.integrity_dir = "/var/lib/sigmond/integrity"`.
  - `_read_integrity(dir, now) -> dict`: rows from the last 3600 s (today's and yesterday's files), grouped by radiod; raises `ReaderUnavailable("integrity sampler has no row in the last 180 s")` when the newest row is older than 180 s or none exist.
  - `_map_integrity(raw) -> dict`.  Per radiod: sums of `input_shortfall_samples` (over minutes with `ruler_state == "ok"`), `usb_failed_samples`, `zero_blocks`, `client_fill_samples`, `radiod_down_s`, `restarts`; `fx3_pib` sum; steps; minutes measured; `floor_samples`, `floor_total`.  A **loss event** = a minute whose shortfall exceeds `floor_samples` (when `floor_total`), or exceeds the hour's median shortfall by more than `floor_samples` (steps only); or any `usb_failed_samples`, `fx3_pib`, `zero_blocks`, `client_fill_samples` > 0, or `radiod_down_s` > 0.  Verdict: INVALID if any loss event; INDETERMINATE if any radiod had no `ok` minute; else VALID.  Reason format: `"<id>: input <N> smp (floor 1 xfer, total|steps) · zeros <Z> blk · down <D> s"`, radiods joined by `"; "`.
  - `_map_timing` reason begins `"<tier> · <A>"`, where `<A>` is the newest integrity row's `a_declared`, else `a_measured`, else the authority's `a_level` followed by `?`, else `A?`; then `" (declared X, measured Y)"`; then the existing text.  `_read_authority` also returns `a_level`.

- [ ] **Step 1: Write the failing tests**

```python
def test_integrity_not_in_rollup()                 # integrity INVALID, all else VALID -> rollup VALID
def test_integrity_block_validates()               # assemble with integrity block -> heartbeat_schema.validate() == []
def test_integrity_stale_is_indeterminate()        # newest row 200 s old -> INDETERMINATE
def test_integrity_clean_hour_valid()              # 60 ok rows, zeros -> VALID, reason "b4: input 0 smp (floor 1 xfer, total) · zeros 0 blk · down 0 s"
def test_integrity_one_transfer_step_invalid()     # one minute shortfall 300_000 with floor_total -> INVALID
def test_integrity_steps_only_drift_is_not_loss()  # A0: every minute shortfall 15_552 (-2 ppm) -> VALID
def test_integrity_no_status_radiod_indeterminate()  # all rows ruler_state "no-status" -> INDETERMINATE
def test_timing_reason_leads_with_levels()         # tier T6, a_declared A1, a_measured A1 -> reason startswith "T6 · A1 (declared A1, measured A1)"
def test_timing_reason_falls_back_to_authority()   # no integrity rows, authority a_level "A1" -> startswith "T6 · A1?"
```

- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_heartbeat_integrity.py -q` — Expected: FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `.venv/bin/pytest -q tests/test_heartbeat*.py tests/test_pm_heartbeat.py` — Expected: all pass (fix block-count assertions that expected seven).
- [ ] **Step 5: Commit** `feat(heartbeat): integrity block, out of the rollup; timing names its A-level`.

### Task 7: Fleetboard

**Files:**
- Modify: `server/heartbeat/fleetboard.py` (`_verdict_cell` / `render_html`)
- Test: `tests/test_fleetboard.py`

**Interfaces:**
- Consumes: the timing reason format from Task 6.
- Produces: the timing cell's visible label is the reason's leading `T<n> · A<n|?>[?]` token (regex `^(T\d|T\?) · (A\d\??|A\?)`), falling back to the verdict label when the reason doesn't start with one.  The `integrity` column appears automatically from `ALL_BLOCK_NAMES`.

- [ ] **Step 1: Write the failing tests**: `test_timing_cell_shows_levels` (reason "T6 · A1 (declared A1, measured A1), T6 active..." → cell text contains "T6 · A1"); `test_timing_cell_old_reason_falls_back` (reason "T6 active, ..." → verdict label); `test_integrity_column_rendered` (header has `<th>integrity</th>`).
- [ ] **Step 2: Run** `.venv/bin/pytest tests/test_fleetboard.py -q` — Expected: the two timing tests FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `.venv/bin/pytest -q` (whole suite) — Expected: all pass.
- [ ] **Step 5: Commit** `feat(fleetboard): timing column leads with T- and A-level; integrity column`.

### Task 8: Rollout (server first, then canaries)

Not code; each step names its machine.  Auto mode blocks station root exec, so station steps are staged scripts Michael runs.

- [ ] **Step 1:** Push sigmond main (Michael's OK to push).
- [ ] **Step 2 (wd30):** deploy the board and schema with `server/heartbeat/deploy-wd30.sh` **before any station sends the new block**: an old server rejects an unknown block.  Confirm the board shows an empty `integrity` column (NOT_CLAIMED) for every station.
- [ ] **Step 3:** bus post (B4 timer + deploy); line in `/etc/sigmond/CLAUDE-COORDINATION.md` on B4.
- [ ] **Step 4 (B4, SIGMA):** staged `~/hf-integrity-<host>.sh`: `smd update` path for sigmond (git ff + `install.sh` unit/symlink section), then `systemctl enable --now sigmond-integrity.timer`.  No radiod restart.
- [ ] **Step 5:** after 15 minutes: rows present each minute per radiod, `cpu_s` per run noted, heartbeat `integrity` block VALID or a named reason, board shows `T6 · A1` on B4.  Ledger note with the numbers.
- [ ] **Step 6:** fleet through the usual sigmond update after Michael's look at the canaries.
