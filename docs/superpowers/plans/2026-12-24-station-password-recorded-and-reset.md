# Station password: type-back and reset — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Require proof that the station password was written down before the panel hides it, and let an administrator reset a forgotten password that only the station's screen then shows.

**Architecture:** Two host commands in the wizard, carried by pm-align: `sigmond-password-recorded` (bash, also written by sigmond-proxmox firstboot) and `sigmond-password-reset` (Python).  A `station-pw reset` subcommand in hamsci-ops drives the reset over ssh and keeps the vault right.

**Tech Stack:** bash, Python 3 stdlib, pytest (sigmond), unittest (hamsci-ops), bash test scripts (sigmond-proxmox).

**Spec:** `docs/superpowers/specs/2026-12-24-station-password-recorded-and-reset-design.md`

**Repos:** sigmond and sigmond-proxmox worktrees on `security/no-default-password` (`/home/mjh/hamsci/tasks/UI-revision/wt/{sigmond,sigmond-appliance}`); hamsci-ops at `/home/mjh/hamsci/ops` (main, pushed directly as before).

## Global Constraints

- Root only, for both host commands.
- The password file is `/root/sigmond-station-password`, mode 0600.  Its test knob is `SIGMOND_STATION_PW_FILE`.
- The generated password: 20 symbols from `abcdefghjkmnpqrstuvwxyz23456789`, in groups of four joined by `-`.
- A password from standard input: 14 to 128 printable ASCII characters, with no `:` and no space.
- No password ever on stdout, in argv, in a log, or in the journal.  The panel is the only place it shows.
- No byte above 0x7F in a guest-agent request.
- The VM accounts that take the host's hash: `sigmond`, `hamsci`, `root`.
- The advice text: "Keep it in a password manager, or in a sealed envelope with your site's IT office.  Never tape it to the station.  Whoever has it controls the station.  HamSCI holds a recovery copy for funded stations."

## Review Focus

1. A guest agent that is down during a reset: the host has changed, the VM has not; exit 6 says to run `--sync-vm`, and `station-pw` still vaults the password (Task 2, Task 3).
2. A wrong password typed three times: the file stays, the panel keeps showing it, exit 1 (Task 1).
3. `station-pw reset` against an unreachable host: nothing is vaulted (Task 3).
4. A password from stdin with a trailing newline, or CRLF from a Windows paste: the line ending is stripped, not refused (Task 2).
5. The type-back run over ssh with no terminal: it refuses unless `--vaulted` (Task 1).

---

### Task 1: sigmond-password-recorded, type-back

**Files:**
- Modify: sigmond-proxmox `firstboot-v3.sh`: the SPREOF heredoc body and the summary's advice lines.
- Modify: sigmond `scripts/proxmox/sigmond-wizard.sh`: a new heredoc `cat > /usr/local/sbin/sigmond-password-recorded <<'SPREOF'` with the same body, placed after the add-key heredoc, then `chmod 755`.
- Create: sigmond-proxmox `test-password-recorded.sh`.
- Test: sigmond `tests/test_password_tools.py` (new), for the copies matching.

**Interfaces:**
- `sigmond-password-recorded [--vaulted]`.  Exit codes: 0 recorded, or nothing to record; 1 three misses; 2 no terminal without `--vaulted`, or not root.  The password is read from `/dev/tty` with echo off; the test knob `SIGMOND_PW_TTY` names another file to read answers from.

- [ ] Step 1: Write `test-password-recorded.sh`, covering the five cases in the spec.  It runs the heredoc cut out of firstboot, with `SIGMOND_STATION_PW_FILE`, `SIGMOND_PW_TTY` and a fake `systemctl` and `id` on PATH.  In sigmond, write `test_the_two_copies_of_password_recorded_match`, which skips without a sibling checkout.
- [ ] Step 2: Run both and see them fail.
- [ ] Step 3: Implement the body in firstboot, copy it into the wizard, and add the advice to the summary.
- [ ] Step 4: Run both and see them pass, along with `test-panel-colour.sh`.
- [ ] Step 5: Commit in each repo.

### Task 2: sigmond-password-reset

**Files:**
- Modify: sigmond `scripts/proxmox/sigmond-wizard.sh`: a heredoc `cat > /usr/local/sbin/sigmond-password-reset <<'PWRESETEOF'` (Python), then `chmod 755`.
- Modify: sigmond `tests/test_wizard_guest_senders.py`: the mention count rises by one, with the reason given.
- Test: sigmond `tests/test_password_tools.py`.

**Interfaces:**
- `check_password(pw: str) -> str | None`: returns the reason a password is refused, or None.
- `make_password() -> str`
- `main(argv, *, stdin=sys.stdin, out=sys.stdout, run=subprocess.run, euid=os.geteuid, env=os.environ, pw_file="/root/sigmond-station-password") -> int`.  The modes: no argument, `--stdin`, and `--sync-vm`.
- The order: check, then `chpasswd` (`root:<pw>` on stdin), then read root's hash from `getent shadow root`, then a VM `usermod -p` through `qm guest exec`, then the file, then the repaint.  It reuses `resolve_vmid` in the add-key form, copied into this script.

- [ ] Step 1: Write the failing tests:
  - `test_check_password_rules`: refuses too short, too long, colon, space, non-ASCII; accepts 14 characters.
  - `test_reset_sets_host_then_vm_then_file`.
  - `test_reset_reads_stdin_and_strips_crlf`.
  - `test_reset_prints_no_password`.
  - `test_a_dead_agent_leaves_exit_6_and_the_file_written`.
  - `test_sync_vm_copies_the_hash_only`.
  - `test_every_request_is_ascii`.
  - `test_non_root_refused`.
  - `test_pm_align_carries_both_commands` (in `tests/test_pm_align.py`).
- [ ] Step 2: Run them and see them fail.
- [ ] Step 3: Implement.  Add both paths to `WIZARD_HEREDOCS_SINCE_V3101`.
- [ ] Step 4: Run them and see them pass, along with the guest-sender and pm-align tests.
- [ ] Step 5: Commit.

### Task 3: station-pw reset

**Files:**
- Modify: hamsci-ops `bin/station-pw`: a `reset` subcommand.  `cmd_rotate` gains an optional given password.
- Test: hamsci-ops `tests/test_station_pw.py`.

**Interfaces:**
- `station-pw reset <pm-name> --ssh <target> [--vm <vm-name>]`
- `reset(pm, target, vm, run=subprocess.run) -> int`: the ssh argv is `["ssh", target, "sigmond-password-reset", "--stdin"]`, with the password as `input`.

- [ ] Step 1: Write the failing tests:
  - `test_reset_sends_the_password_on_stdin_only`.
  - `test_reset_vaults_on_0_and_6`.
  - `test_reset_writes_nothing_on_failure`.
  - `test_reset_rotate_keeps_previous`.
  - `test_reset_creates_missing_files`.
- [ ] Step 2: Run them and see them fail: `python3 -m unittest tests.test_station_pw`.
- [ ] Step 3: Implement.
- [ ] Step 4: Run them and see them pass.
- [ ] Step 5: Commit and push hamsci-ops.

### Task 4: Docs

- [ ] sigmond-proxmox INSTALL.md section 10 and QUICKSTART: the type-back and the advice.  sigmond `docs/operator/day-2.md`: "If you forget the password", covering who may ask, how the reset shows the password, and what a community station does.  hamsci-ops `vault/README.md`: `reset`.  CHANGELOG v3.101.
- [ ] Run the doc tests in both repos; commit.
