# The station password: proof it was saved, and a reset that only the station shows

Status: design, approved (Michael, 2026-12-24: "Build both").  Short design.

## Why

Each new station makes its own root password at first boot and shows it on
the console panel until someone runs `sigmond-password-recorded`
(sigmond-proxmox, security/no-default-password).  Two gaps remain:

- Running that command proves nothing.  An installer can hide the password
  without ever writing it down.
- Nobody can recover a forgotten password except by hand.  You and Rob reach
  every host as root by key, but no tool sets a new password, keeps it in
  the vault, and gives it to the right person.

## Goals

- Hiding the password from the panel requires typing it back from the written
  copy.
- The screen that shows the password says how to keep it safe.
- An administrator can reset a station's password remotely.  The new password
  goes into the vault, and only the station's own screen shows it, so a caller
  cannot learn it without standing at the station.

## Non-goals

- Forcing a change at install.  Installers choose weaker passwords than the
  generated one (NIST SP 800-63B advises against forced changes), and a
  changed password would leave HamSCI's vault copy stale.
- A command for choosing one's own password with strength rules.  `passwd`
  still works; this design leaves that path alone.
- Reset for a station whose tunnel is down, or one without our keys.  Someone
  has to be at the station for that.

## Approaches considered

1. **Type back, plus a reset shown on the station's screen (chosen).**  No
   weaker password, and the vault stays right.  A reset leaks nothing to
   whoever asked for it.
2. Force a change at install.  Rejected for the reasons under Non-goals.
3. A reset that gives the new password to the administrator, who passes it
   on.  Rejected: it invites social engineering and passwords sent by email.

## Design

**`sigmond-password-recorded`** (bash).  The wizard writes it as a quoted
heredoc and pm-align carries it.  sigmond-proxmox firstboot writes the same
text at install, because the installer may run it before the wizard does.  A
test in sigmond holds the two copies identical when a sigmond-proxmox
checkout sits beside it.

- Root only.  With no `/root/sigmond-station-password`, it says there is
  nothing to record and exits 0.
- Asks `Type the station password from your written copy:` with echo off,
  three tries at most.  On a match it removes the file, repaints the panel
  (`systemctl start --no-block sigmond-issue.service`), and prints the
  safekeeping advice.  After three misses it exits 1, and the panel keeps
  showing the password.
- `--vaulted` skips the type-back.  It serves HamSCI after `station-pw
  reset` has put the password in the vault, over ssh with no terminal.
- With no terminal and no `--vaulted`, it refuses and exits 2.
- Test knob: `SIGMOND_STATION_PW_FILE`.

**The advice**, printed on the firstboot summary and by
`sigmond-password-recorded`: "Keep it in a password manager, or in a sealed
envelope with your site's IT office.  Never tape it to the station.  Whoever
has it controls the station.  HamSCI holds a recovery copy for funded
stations."

**`sigmond-password-reset`** (Python stdlib).  A wizard heredoc, carried by
pm-align.

```
sigmond-password-reset            make a new station password
sigmond-password-reset --stdin    take it from standard input (station-pw reset)
sigmond-password-reset --sync-vm  copy the host's current password to the VM accounts
```

- Root only.  A password on standard input must be 14 to 128 printable ASCII
  characters, with no `:` and no space.  Otherwise it generates one the way
  firstboot does: 20 symbols from the 31-symbol alphabet, in groups of four.
- Sets host root with `chpasswd`.  Then copies root's hash to the VM's
  `sigmond`, `hamsci` and `root` accounts through the guest agent, base64
  as an argument, as the wizard does.
- Writes `/root/sigmond-station-password` (0600) and repaints the panel.  The
  panel shows the new password until someone types it back.
- Prints no password.  Exit codes: 0 done; 1 the host was not changed; 2
  usage, or a refused password; 6 the host changed but the VM did not (the
  message says to run `--sync-vm`).

**`station-pw reset <pm-name> --ssh <target> [--vm <vm-name>]`** (hamsci-ops).

- Generates a password and runs `ssh <target> sigmond-password-reset --stdin`
  with the password on standard input, so it never appears in an argv or a
  log.
- On exit 0 or 6 it writes the vault: `<pm-name>` gets `root`, and
  `<vm-name>` gets `root`, `hamsci` and `sigmond`, all with the same
  password.  It uses rotate when the file exists (the old password stays
  under `[previous]`) and new when it does not.
- On any other exit it writes nothing.
- It prints no password.  It tells the administrator that the station's
  screen now shows the password, and that a reset should get a ledger note
  naming who asked.

**Who gets a reset** (docs): a managed station's named contact, on request,
recorded in the ledger.  A community station only if its owner enabled
remote access and has our keys; otherwise the owner recovers at the station.

## Tests

- sigmond-proxmox `test-password-recorded.sh`:
  - a match removes the file;
  - three misses keep it;
  - `--vaulted` skips the type-back;
  - no terminal without `--vaulted` exits 2;
  - no file exits 0.
- sigmond `tests/test_password_tools.py`:
  - the two copies of `sigmond-password-recorded` match;
  - reset's password rules;
  - every guest-agent request is ASCII;
  - the host and VM order, and exit 6 when the VM fails;
  - `--sync-vm`;
  - no password on stdout.
- sigmond `tests/test_pm_align.py`: pm-align carries both commands.
- hamsci-ops `tests/test_station_pw.py`:
  - reset passes the password on stdin and never in argv;
  - the vault is written on exit 0 and exit 6;
  - nothing is written on a failure;
  - rotate keeps `[previous]`.

## Left to the builder

The exact wording beyond the advice above, and how the type-back reads a
password with echo off.
