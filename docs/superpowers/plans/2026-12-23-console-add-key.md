# sigmond-add-key Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let an operator at the station console (or over ssh on the host) grant someone a key login to the decoder VM's `sigmond` and `hamsci` accounts, traceably and revocably, with no password login involved.

**Architecture:** One Python stdlib script, `/usr/local/sbin/sigmond-add-key`, written by the wizard as a quoted heredoc and carried to the fleet by pm-align.  It fetches and checks keys on the host, then writes root-owned files in the VM through `qm guest exec`, base64-encoded.  The console menu gains an item that runs it.

**Tech Stack:** Python 3 stdlib (on the Proxmox host), bash (the VM-side script and the menu), pytest.

**Spec:** `docs/superpowers/specs/2026-12-23-console-add-key-design.md`

**Branch:** `security/no-default-password` (sigmond worktree); the docs in Task 7 also touch sigmond-proxmox's branch of the same name.

## Global Constraints

- Keys go only to the VM accounts `sigmond` and `hamsci`, never the host's root.
- Key files: `/etc/ssh/operator_keys.d/<user>` in the VM; directory 755, files 644, owner root.
- Accepted types: `ssh-ed25519`, `ecdsa-sha2-nistp256`, `ecdsa-sha2-nistp384`, `ecdsa-sha2-nistp521`, `sk-ssh-ed25519@openssh.com`, `sk-ecdsa-sha2-nistp256@openssh.com`, and `ssh-rsa` of at least 3072 bits.
- A key line must be exactly `type base64 [comment]`; any line with options (`command=`, `from=`, …) is refused.
- Comments lose every byte above 0x7F.
- GitHub user names match `^[A-Za-z0-9-]{1,39}$`; keys come from `https://github.com/<user>.keys`.
- Stored record: `<type> <base64> [<comment>] added=<source>,<UTC YYYY-MM-DDTHH:MMZ>`, where source is `github:<user>`, `usb:<file name>`, `file:<file name>` or `pasted`.
- No byte above 0x7F in any guest-agent request (sigmond CLAUDE.md).
- The VMID comes from `SIGMOND_VMID`, then the import unit's `Environment=SIGMOND_VMID=`, then the only VM in `qm list`, then 100: the wizard's `resolve_vmid` order.
- sshd drop-in: `/etc/ssh/sshd_config.d/10-sigmond-operator.conf`; its `AuthorizedKeysFile` line gains `/etc/ssh/operator_keys.d/%u`.
- Host log: `/var/log/sigmond/add-key.log`, one line per add or remove.
- The script refuses to run unless it runs as root.

## Review Focus

1. A GitHub user with no keys, a 404, or no network: a clear one-line reason, exit 1, nothing written (Task 2).
2. A guest agent that is not running, or a write that succeeds for `sigmond` and fails for `hamsci`: report which account holds what; never claim success (Task 3, Task 4).
3. A USB stick with no `.pub` file, or an error while reading: the stick is unmounted every time (Task 2).
4. A `.pub` file made on Windows (CRLF endings, trailing spaces, a BOM): accepted as the same key (Task 1).
5. Run by a non-root user over ssh: refused before any fetch or write (Task 4).

---

### Task 1: Key lines: parse, check, record, merge, remove

**Files:**
- Modify: `scripts/proxmox/sigmond-wizard.sh` (new quoted heredoc `cat > /usr/local/sbin/sigmond-add-key <<'ADDKEYEOF'`, placed right after the console menu's `CHOOKEOF` block, then `chmod 755`)
- Test: `tests/test_add_key.py` (new)

**Interfaces:**
- Produces (module-level, in the heredoc):
  - `KEY_TYPES: frozenset[str]`, `MIN_RSA_BITS = 3072`, `ACCOUNTS = ("sigmond", "hamsci")`
  - `@dataclass Key(type: str, blob: str, comment: str, added: str)` with `line() -> str`
  - `stamp(source: str, now: datetime) -> str` → `"github:g3zil,2026-12-23T18:02Z"`
  - `parse_offered(text: str, source: str, now: datetime, keygen) -> tuple[list[Key], list[str]]`: keys and one rejection message per refused line.  `keygen(key: Key) -> tuple[int, str] | None` returns (bits, `SHA256:…`), or None when ssh-keygen cannot read the key.
  - `ssh_keygen(key: Key, run=subprocess.run) -> tuple[int, str] | None`: runs `ssh-keygen -l -f -` with the line on stdin.
  - `parse_stored(text: str) -> list[Key]`, `render(keys: list[Key]) -> str`
  - `merge(stored: list[Key], offered: list[Key]) -> tuple[list[Key], list[Key]]`: (new stored list, the keys actually added); a blob already stored is skipped.
  - `remove(stored: list[Key], n: int) -> tuple[list[Key], Key]`: n counts from 1; out of range raises `ValueError`.
  - The script ends with `if __name__ == "__main__": sys.exit(main(sys.argv[1:]))`; Task 4 defines `main`.
- Tests load the heredoc with pm-align's `extract_heredocs` (as `tests/test_console_menu.py` does), write it to `tmp_path/add_key.py`, and import it with `importlib`.

- [ ] **Step 1: Write the failing tests** in `tests/test_add_key.py`, with a fake `keygen` returning `(256, "SHA256:x")` for ed25519 and `(2048, …)` or `(4096, …)` for RSA as the test needs:
  - `test_a_plain_ed25519_line_is_accepted`: one Key, `added == "pasted,2026-12-23T18:02Z"`, comment kept.
  - `test_a_line_with_options_is_refused`: `'command="x" ssh-ed25519 AAAA… c'` → no keys, one message containing `options`.
  - `test_short_rsa_is_refused` (2048 bits → message names `3072`); `test_rsa_4096_is_accepted`.
  - `test_an_unknown_type_is_refused` (`ssh-dss`).
  - `test_an_unreadable_key_is_refused` (keygen returns None).
  - `test_non_ascii_is_stripped_from_the_comment`: `"gwyn@caf\u00e9"` → `"gwyn@caf"`; `Key.line().isascii()`.
  - `test_windows_line_endings_bom_and_trailing_space_are_accepted`: `"\ufeffssh-ed25519 AAAA c \r\n"` → one Key, blob intact.
  - `test_blank_and_hash_lines_are_ignored` (no messages).
  - `test_the_record_round_trips`: `parse_stored(render(keys)) == keys`, including a comment with spaces.
  - `test_merge_skips_a_blob_already_stored`: second merge adds nothing.
  - `test_remove_counts_from_one` and `test_remove_out_of_range_raises`.

- [ ] **Step 2: Run them and see them fail**

Run: `.venv/bin/pytest -q tests/test_add_key.py`
Expected: errors, since the wizard has no `/usr/local/sbin/sigmond-add-key` heredoc yet.

- [ ] **Step 3: Implement the heredoc with the functions above.**  Normalise each line first (strip a BOM, `\r`, outer whitespace).  A line counts as options when its first token is not in `KEY_TYPES` but a later token is.  `parse_stored` splits off a last token that starts with `added=`.

- [ ] **Step 4: Run the tests and see them pass**

Run: `.venv/bin/pytest -q tests/test_add_key.py`
Expected: all pass.

- [ ] **Step 5: Commit**: `git commit -m "sigmond-add-key: key lines, checks and the stored record"`

### Task 2: Where keys come from: GitHub, a file, a USB stick, standard input

**Files:**
- Modify: the `sigmond-add-key` heredoc in `scripts/proxmox/sigmond-wizard.sh`
- Test: `tests/test_add_key.py`

**Interfaces:**
- Consumes: nothing from Task 1 beyond the module.
- Produces:
  - `GITHUB_USER_RE`, `FETCH_TIMEOUT = 15`, `MAX_KEYS_BYTES = 65536`
  - `class SourceError(Exception)`: its message is what the operator reads.
  - `from_github(user: str, urlopen=urllib.request.urlopen) -> str`: a bad name, an HTTP error, a network error, or an empty answer raises `SourceError`.
  - `from_file(path: str) -> str`: a missing file, a file over `MAX_KEYS_BYTES`, or a file that is not UTF-8 raises `SourceError`.
  - `from_usb(run=subprocess.run, mkdtemp=tempfile.mkdtemp) -> list[tuple[str, str]]`: (file name, text) for each `*.pub` at the top of each removable partition.  `lsblk -J -o NAME,PATH,RM,TYPE,FSTYPE` finds partitions with `rm` true and a filesystem.  Mount with `mount -o ro,nosuid,nodev,noexec <path> <tmp>`, unmount in a `finally`.  No partition, or no `.pub` file, raises `SourceError`.

- [ ] **Step 1: Write the failing tests**:
  - `test_github_rejects_a_bad_user_name_without_fetching` (`"g3zil/../x"`; the fake urlopen records no call).
  - `test_github_fetches_the_users_keys_url` (the URL is `https://github.com/g3zil.keys`, the timeout is 15).
  - `test_github_404_says_no_such_user`, `test_github_offline_says_no_network`, `test_github_user_with_no_keys_says_so`.
  - `test_a_missing_file_is_a_source_error`, `test_an_oversized_file_is_refused`.
  - `test_usb_reads_pub_files_and_unmounts` (a fake `run` answers lsblk with one removable vfat partition; the test checks the mount options and that umount follows).
  - `test_usb_unmounts_even_when_reading_fails` (Review Focus 3).
  - `test_usb_with_no_removable_partition_says_so`.

- [ ] **Step 2: Run them and see them fail**: `.venv/bin/pytest -q tests/test_add_key.py -k "github or file or usb"`; expect failures on the missing names.

- [ ] **Step 3: Implement the four sources** in the heredoc.  Standard input needs no function; `main` reads it.

- [ ] **Step 4: Run them and see them pass**: same command, all pass.

- [ ] **Step 5: Commit**: `git commit -m "sigmond-add-key: GitHub, file and USB sources"`

### Task 3: The VM side, through the guest agent

**Files:**
- Modify: the `sigmond-add-key` heredoc
- Modify: `scripts/proxmox/sigmond-wizard.sh`, the `10-sigmond-operator.conf` printf (the `AuthorizedKeysFile` value gains ` /etc/ssh/operator_keys.d/%%u`)
- Modify: `tests/test_wizard_guest_senders.py::test_every_direct_request_in_the_wizard_is_ascii_and_counted`: raise the counts by what the new heredoc adds, and say why in the docstring
- Test: `tests/test_add_key.py`

**Interfaces:**
- Produces:
  - `VM_SCRIPT: str`: fixed ASCII bash.  `R="${SIGMOND_KEYS_ROOT:-}"` prefixes every path, for tests.  Three operations, chosen by `$1`:
    - `get <user>`: prints the key file, or nothing.
    - `put <user> <base64>`: writes `<file>.tmp` with mode 644, owner root, then `mv`s it into place; creates the directory 755.
    - `ensure-sshd`: does nothing if the drop-in already lists the path.  Otherwise it copies the drop-in to `.bak` and appends the path to the `AuthorizedKeysFile` line (or adds the full line when the drop-in has none).  It runs `sshd -t`; on failure it restores the `.bak`, prints `sshd -t refused`, and exits 1.  On success it reloads `ssh` or `sshd`.  A missing drop-in exits 2 with `no sigmond ssh settings in the VM: run sigmond-setup --reconfigure`.
  - `resolve_vmid(env=os.environ, unit="/etc/systemd/system/sigmond-import.service", run=subprocess.run) -> str`
  - `vm_call(vmid: str, op: str, *args: str, run=subprocess.run) -> tuple[int, str]`: runs `qm guest exec <vmid> --timeout 30 -- bash -c 'eval "$(printf %s "$1" | base64 -d)"' bash <b64>`.  `<b64>` encodes `VM_SCRIPT` with the op and its arguments shell-quoted.  It returns (exitcode, out-data) from the JSON answer.  A "guest agent is not running" answer, or any answer without an exitcode, raises `VMError`.
  - `class VMError(Exception)`

- [ ] **Step 1: Write the failing tests**:
  - `test_vm_script_put_get_round_trip(tmp_path)`: runs `bash -c VM_SCRIPT` locally with `SIGMOND_KEYS_ROOT=tmp_path`; checks the file content and its 644 mode.
  - `test_ensure_sshd_appends_the_path_once`: a fake `sshd` on PATH exits 0, and a fake `systemctl` logs.  Run twice: one append, one reload.
  - `test_ensure_sshd_restores_the_file_when_sshd_t_refuses` (the fake sshd exits 1 → the file is unchanged, exit 1).
  - `test_ensure_sshd_without_a_dropin_exits_2`.
  - `test_every_vm_call_request_is_ascii`: a fake `run` captures argv, and a key comment held non-ASCII before stripping.
  - `test_a_dead_agent_raises_vm_error`.
  - `test_resolve_vmid_order` (env, then unit, then one VM in `qm list`, then 100).
  - `test_the_wizard_dropin_lists_operator_keys`: the wizard's `10-sigmond-operator.conf` printf contains `/etc/ssh/operator_keys.d/%%u`.

- [ ] **Step 2: Run them and see them fail**: `.venv/bin/pytest -q tests/test_add_key.py -k "vm or sshd or vmid or dropin"`

- [ ] **Step 3: Implement** `VM_SCRIPT`, `resolve_vmid`, `vm_call` and the wizard drop-in change.  Then update the guest-sender counts.

- [ ] **Step 4: Run them and see them pass**: `.venv/bin/pytest -q tests/test_add_key.py tests/test_wizard_guest_senders.py`, all passing.

- [ ] **Step 5: Commit**: `git commit -m "sigmond-add-key: root-owned key files in the VM, sshd path"`

### Task 4: The command

**Files:**
- Modify: the `sigmond-add-key` heredoc
- Test: `tests/test_add_key.py`

**Interfaces:**
- Consumes: everything above.
- Produces: `main(argv: list[str], *, stdin=sys.stdin, out=sys.stdout, run=subprocess.run, urlopen=urllib.request.urlopen, now=None, euid=os.geteuid, log_path="/var/log/sigmond/add-key.log") -> int`
  - Usage: `github <user>`, `usb`, `file <path>`, `paste`, `--list`, `--remove <n>`, and `--yes` with any of them.
  - Exit codes: 0 done; 1 an error (source, VM, sshd); 2 usage; 3 the operator said no; 4 nothing new to add.
  - Order for an add:
    1. refuse non-root;
    2. fetch;
    3. parse, printing each rejection;
    4. print each new key's type, bits, fingerprint and source;
    5. ask `Add these keys for sigmond and hamsci on the station? [y/N]` unless `--yes`;
    6. `ensure-sshd`;
    7. for each account, `get`, `merge`, `put`;
    8. log;
    9. print `Added N key(s).` and the login line `ssh -p 2222 sigmond@<host address>`.

    `--list` reads `sigmond`'s file and numbers its keys.  `--remove n` removes key n from both accounts, after the same confirmation.
  - When `put` fails for one account after the other succeeded, it prints which account holds the new keys and exits 1.
  - Log line: `<UTC time> add|remove <source> <fingerprint> <type> by=<SUDO_USER or SSH client address or "console">`.

- [ ] **Step 1: Write the failing tests** (fake `run` serving `qm` and `ssh-keygen`; fake urlopen):
  - `test_non_root_is_refused_before_any_fetch` (Review Focus 5).
  - `test_github_add_writes_both_accounts_and_logs` (with `--yes`; the record carries `added=github:g3zil,`).
  - `test_answering_no_writes_nothing_and_exits_3`.
  - `test_a_key_already_present_exits_4`.
  - `test_a_failed_put_for_hamsci_names_the_split_and_exits_1` (Review Focus 2).
  - `test_list_numbers_the_keys`, `test_remove_takes_the_key_from_both_accounts`.
  - `test_paste_reads_stdin`.
  - `test_usage_errors_exit_2`.

- [ ] **Step 2: Run them and see them fail**: `.venv/bin/pytest -q tests/test_add_key.py -k "main or root or list or remove or paste or usage or github_add or answering or already or failed_put"`

- [ ] **Step 3: Implement `main`.**

- [ ] **Step 4: Run the whole file and see it pass**: `.venv/bin/pytest -q tests/test_add_key.py`

- [ ] **Step 5: Commit**: `git commit -m "sigmond-add-key: the command"`

### Task 5: pm-align carries it

**Files:**
- Modify: `scripts/proxmox/pm-align.py`: a new set `WIZARD_HEREDOCS_SINCE_V3101 = {"/usr/local/sbin/sigmond-add-key": 0o755}`, added to the `{**WIZARD_HEREDOCS_SINCE_V372, **WIZARD_HEREDOCS_SINCE_V382}` merge in `desired_files`
- Test: `tests/test_pm_align.py`

- [ ] **Step 1: Write the failing tests**, in the shape of the three v3.82 menu tests:
  - `test_desired_files_carries_add_key_when_the_wizard_has_it`
  - `test_desired_files_tolerates_a_wizard_without_add_key`
  - `test_the_real_wizard_carries_add_key`
- [ ] **Step 2: Run them and see them fail**: `.venv/bin/pytest -q tests/test_pm_align.py -k add_key`
- [ ] **Step 3: Add the set and the merge.**
- [ ] **Step 4: Run them and see them pass**: `.venv/bin/pytest -q tests/test_pm_align.py`
- [ ] **Step 5: Commit**: `git commit -m "pm-align: carry sigmond-add-key"`

### Task 6: The console menu item

**Files:**
- Modify: the `sigmond-console-menu` heredoc in `scripts/proxmox/sigmond-wizard.sh` (`menu_loop`, plus a new `keys_menu` function)
- Test: `tests/test_console_menu.py` (add a `sigmond-add-key` stub that logs, like `sigmond-setup`)

**Interfaces:**
- The main menu gains `keys "Let someone log in with a key"` before `net`.
- `keys_menu` is a whiptail submenu:
  - `github "Keys from a GitHub user name"`: an inputbox, then `run_item sigmond-add-key github <name>`;
  - `usb "Keys from a USB stick (.pub files)"`: `run_item sigmond-add-key usb`;
  - `list "List the keys that can log in"`: `run_item sigmond-add-key --list`;
  - `remove "Remove a key"`: `--list`, then an inputbox for the number, then `run_item sigmond-add-key --remove <n>`.

  Esc or Cancel returns to the main menu.  The text stays ASCII.

- [ ] **Step 1: Write the failing tests**:
  - `test_keys_item_offers_the_submenu`
  - `test_keys_github_runs_add_key_with_the_name`
  - `test_keys_usb_runs_add_key_usb`
  - `test_keys_remove_lists_then_removes`
  - `test_keys_esc_returns_to_the_main_menu`

  `test_menu_text_is_ascii` must still pass.
- [ ] **Step 2: Run them and see them fail**: `.venv/bin/pytest -q tests/test_console_menu.py -k keys`
- [ ] **Step 3: Implement `keys_menu` and the item.**
- [ ] **Step 4: Run the file and see it pass**: `.venv/bin/pytest -q tests/test_console_menu.py`
- [ ] **Step 5: Commit**: `git commit -m "console menu: let someone log in with a key"`

### Task 7: Docs, and the full run

**Files:**
- Modify (sigmond): `docs/operator/remote-access.md`, `docs/operator/day-2.md`, `CHANGELOG.md` (the v3.101 draft)
- Modify (sigmond-proxmox worktree): `INSTALL.md` section 10, `QUICKSTART.txt`, `docs/install-page.html`

- [ ] **Step 1: Write the docs.**  "To log in with a key: at the station's console, choose *Let someone log in with a key*, or run `sigmond-add-key github <your GitHub name>` on the host."  Mark `ssh-copy-id` to the VM as the old way, which stops working once password login goes off.  Keep the INSTALL.md section 10 heading and anchor unchanged.
- [ ] **Step 2: Run the full suites.**
  - `.venv/bin/pytest -q tests/`: expect everything but the known `test_docs_components` failure (it fails on main too).
  - In sigmond-proxmox: `bash test-panel-colour.sh; bash test-instructions-remote.sh`, both passing.
- [ ] **Step 3: Commit in each repo**: `git commit -m "docs: add a login key from the console"`
