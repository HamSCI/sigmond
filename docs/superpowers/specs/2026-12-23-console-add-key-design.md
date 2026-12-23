# Adding a login key from the station console

Status: design, approved approach (Michael, 2026-12-23).  Short design.

## Why

Operators add their ssh keys today with `ssh-copy-id`, which logs in by
password.  Stage 1 of the station hardening plan (hamsci-ops
`docs/security/2026-12-23-hardening-stage1-plan.md`) turns password ssh off.
Before it can, an operator needs another way to put a key on the station: an
installer at a school, a community ham such as G3ZIL, or Michael and Rob.

## Goals

- From the station's console menu, or by command on the host, let a person
  log in to the decoder VM with a key, with no password login involved.
- Make each added key traceable (who added it, when, from where) and
  removable; removal is how access ends.
- Survive a rerun of the wizard and a pm-align refresh.

## Non-goals

- Keys for the Proxmox host's root.  Host root stays with the operator keys
  built into the image (operators/*.pub).  An installer gets the station, not
  the hypervisor (Michael, 2026-12-23).
- Turning password ssh off.  That stays stage 1, after this ships.
- ssh certificates.  They may replace this later (UCSS recommendation 2).

## Anti-goals

- A key that someone logged into the VM could add, change or hide.
- A key line carrying `command=` or other options the operator never saw.
- Bytes above 0x7F in a guest-agent request (CLAUDE.md constraint).

## Approaches considered

1. **Host command, root-owned key files in the VM (chosen).**  The host
   fetches and checks the keys, then writes them through the guest agent into
   `/etc/ssh/operator_keys.d/<user>`, owned by root.  The wizard's sshd drop-in
   lists that path.  Traceable, removable, untouchable from inside the VM.
2. Host command writing `~/.ssh/authorized_keys`.  No sshd change, but anyone
   in the VM can edit the file, and list or remove cannot tell our lines from
   theirs.
3. A command inside the VM.  The operator would need to log in first, by
   password, which is what we are removing.

## Design

**`sigmond-add-key`**, `/usr/local/sbin`, written by the wizard as a heredoc
and carried to the fleet by pm-align (a new `WIZARD_HEREDOCS_SINCE_*` set).

```
sigmond-add-key github <user>    keys from https://github.com/<user>.keys
sigmond-add-key usb              *.pub files on a USB stick (mounted read-only)
sigmond-add-key file <path>      one .pub file
sigmond-add-key paste            key lines on standard input (over ssh)
sigmond-add-key --list           the added keys, numbered, with fingerprints
sigmond-add-key --remove <n>     remove key n (as --list numbers it)
  --yes                          skip the confirmation (scripts, tests)
```

- **Checks before writing.**  Each line must be exactly `type base64
  [comment]`, with no options, and `ssh-keygen -l` must read it.  Types:
  ed25519, ecdsa, ed25519-sk, ecdsa-sk, and rsa of at least 3072 bits.
  Comments lose any non-ASCII byte.  A GitHub user name must match
  `^[A-Za-z0-9-]{1,39}$`; the fetch runs over https with a short timeout.
- **Confirmation.**  It prints each key's type and fingerprint, and the
  source, then asks y/N.
- **The record.**  Each stored line keeps the key and its comment, then adds
  `added=<source>,<UTC time>`, for example
  `ssh-ed25519 AAAA… gwyn@laptop added=github:g3zil,2026-12-23T18:02Z`.  A key
  already present is not added twice.
- **Accounts.**  Both VM operator accounts, `sigmond` and `hamsci`, get the
  same file content.  VM root login over ssh stays off.
- **The write.**  Through `qm guest exec`, the request base64-encoded so it
  stays ASCII.  The VM side writes a temporary file, then renames it into
  `/etc/ssh/operator_keys.d/<user>` (directory 755, files 644, owner root).
  The VMID comes from the same resolution the wizard uses (unit environment,
  then `SIGMOND_VMID`), never a fixed number.
- **sshd.**  The wizard's `10-sigmond-operator.conf` gains the path:
  `AuthorizedKeysFile .ssh/authorized_keys /etc/ssh/authorized_keys.d/%u
  /etc/ssh/operator_keys.d/%u`.  On a VM whose drop-in predates this,
  `sigmond-add-key` adds the path itself, checks with `sshd -t`, and reloads
  ssh; if the check fails it puts the old file back and stops.
- **Log.**  Each add and remove appends one line (source, fingerprint, time,
  who ran it) to `/var/log/sigmond/add-key.log` on the host.

**Console menu.**  A new item, "Let someone log in with a key", opens a
submenu: GitHub user name, USB stick, list keys, remove a key.  Each runs
`sigmond-add-key`; the menu's `run_item` and `pause` already handle the
result.

**Docs.**  INSTALL.md section 10, QUICKSTART, the install page and the
sigmond operator docs describe this in place of `ssh-copy-id` for the VM.

**Tests.**
- `tests/test_add_key.py`: line checks (options refused, short RSA refused,
  non-ASCII stripped, duplicates skipped), the stored record's shape, list
  and remove numbering, and that every guest-agent request is ASCII.  It
  stubs `qm` and `curl`.
- `tests/test_console_menu.py`: the new item and submenu.
- `tests/test_pm_align.py`: pm-align carries the new file.

## Left to the builder

The exact menu wording, the USB mount helper, and how `--list` lays out a
line.
