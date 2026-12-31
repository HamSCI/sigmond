# smd commands, monitoring and debugging

> **Audience:** operator, contributor
> **Status:** current
> **Verified against:** sigmond d894d02 on 2026-12-30 — every top-level command in `smd --help` has a row (`tests/test_docs_cli_table.py` holds that); the other rows, monitoring and debugging moved from the root README 2026-11-21 and were not re-verified
> **Canonical for:** the smd command reference for operators and administrators

This page held the root README's command reference, monitoring and
debugging sections until 2026-11-21.  `smd --help` and `smd <verb> --help`
remain the authority on options; [contributor/orchestration.md](contributor/orchestration.md)
maps each verb to the code that implements it.

## Command reference

`smd`'s verbs are grouped the same way `smd --help` and the TUI present
them. Run `smd <verb> --help` (or `smd admin <verb> --help`) for the full
options on any verb.

**Lifecycle** — operate on running services. Without a component name they
act on all enabled components; a positional component (and optional
instance) narrows the scope.

| Command | Description |
|---------|-------------|
| `smd start [<component> [<instance>]]` | Start managed services |
| `smd stop [<component> [<instance>]]` | Stop managed services |
| `smd restart [<component> [<instance>]]` | Restart with reset-failed |
| `smd reload [--via=auto\|systemd\|socket] [<component>]` | Reload via SIGHUP or restart |
| `smd status [<component>]` | Service health + client inventory |
| `smd enable <name>...` | Set `enabled = true` in topology |
| `smd disable <name>...` | Set `enabled = false` and stop the units |
| `smd apply` | Reconcile running services with current config |

**Install & components**

| Command | Description |
|---------|-------------|
| `smd install [<client>]` | Install + configure a client, or run the full-suite install |
| `smd bringup` | Guided station bring-up from a catalog profile (installs dormant when hardware is absent) |
| `smd adopt <name>` | Adopt detected hardware or a discovered source — the only verb that starts anything; asks first (`--dry-run`, `--yes`) |
| `smd component list [--catalog]` | Per-component status (lifecycle + git ref + version policy); `--catalog` lists what's installable |
| `smd component update [<name>]` | Pull latest and reapply per topology version policy (root) |
| `smd component add <git-url>` / `smd component remove <name>...` | Clone a component repo; remove one and its topology entry (`--purge`, `--dry-run`) |
| `smd config show\|migrate` | Inspect or migrate coordination config |
| `smd config init\|edit <client>` | Run a client's first-run wizard or edit flow |
| `smd update [--apply] [--latest]` | Plan an update (dry run by default); `--apply` performs it.  `--latest` takes every component to the tip of its main branch and pins the station there; it serves test stations |
| `smd version` | Each component's commit, against the image and upstream |
| `smd versions` | The same as `smd version` |
| `smd align [--apply]` | How this station differs from its release (dry run by default); `--apply` moves it to the release and restarts what still runs old code |
| `smd psws status\|enroll\|verify\|save-keys\|restore-keys` | This station's PSWS key: show it, test the login, carry it across a reinstall |
| `smd archive status\|add\|test\|eject\|remove` | An external drive for raw recordings; `add` erases a drive that isn't already an archive drive |
| `smd radionet status\|apply` | Join this station's decoder VM to a radio network shared by several stations |
| `smd path [CLIENT]` | Follow each client's data: received, decoded, stored, sent, arrived.  The first NO in a row shows where it stopped.  With a client's name it prints the evidence for each step.  Exits 1 when any step reads NO |
| `smd setup status\|confirm` | A new station's four steps: its name and place, its sensors, the data it stores, and whether to send it.  `confirm` says the name and grid square are right; the station then starts storing its spots and still sends nothing |
| `smd sink status\|upload\|fill\|off` | The station sink switch: whether this station sends its data |
| `smd upload status\|on\|hold\|discard` | Older words for the same switch |
| `smd config reporters [--uploader-call NAME]` | The name this machine uploads under |
| `smd remote status\|on\|off` | Remote access for the fleet admin |

**Observe & diagnose** — most diagnostics now live under the `admin` group.

| Command | Description |
|---------|-------------|
| `smd check` | Does this station work?  One line for each job, then PASS, WAIT or FAIL |
| `smd doctor [loss]` | Is the installed software in order?  `--fix` repairs file ownership; `loss` lists lost radio samples and their causes |
| `smd timing` | The station's time source, its offset and its uncertainty, in one line |
| `smd storage status` | How full each disk is, and what each client holds.  `share`, `directive`, `expire` and `compact` change that |
| `smd notify status\|list\|test` | Fault notices waiting to go out |
| `smd fleet status\|doctor\|roster\|update\|pubkeys` | The same questions, asked of many stations at once |
| `smd watch <target>` | Live tail for `wspr`, `psk`, `hfdl`, `chirp`, `codar`, `hf-tec`, `mag`, `meteor`, `superdarn`, `ka9q`, `radiod`, `uploads`, `verifier`, `usb`, `gpsdo`.  `wspr`, `psk`, `hfdl`, `chirp`, `meteor` and `mag` take `--json`, which station-web's client pages read |
| `smd admin log [<client>] [--files] [--level L]` | Follow journal (or `--files` for file logs); `--level` records the client's level in `coordination.env`; the client takes it when it next starts |
| `smd admin diag [net\|cpu-affinity\|cpu-freq]` | Network / CPU diagnostics; `cpu-freq --radiod-max-mhz N --other-max-mhz N --save` keeps the caps across reboots |
| `smd admin web-front` | nginx on port 8000 in front of station-web, so the FRC dashboard answers at `/frc/`: `on`, `off`, `status` |
| `smd admin validate` | Cross-client harmonization rules |
| `smd admin environment list\|probe\|describe` | Situational awareness of network peers (KIWISDRs, GPSDOs, NTP) |
| `smd admin verifier\|storage\|sources\|timing\|radiod\|instance\|rac …` | Specialized maintenance — see `smd admin --help` |
| `smd tui` | Launch the interactive TUI configurator |

> **CLI v2 note.** The verb surface was reorganized into `component` /
> `admin` / `config` groups. The old flat verbs **`smd list`, `smd log`,
> `smd diag`, `smd validate`, and `smd environment` no longer exist** — use
> `smd component list` and `smd admin {log,diag,validate,environment}`
> instead. `smd install` and `smd apply` remain available at the top level.
> Lifecycle scope is now positional (`smd start psk-recorder`); the old
> `--components X,Y` flag still works but is deprecated. Full mapping in
> [docs/CLI-V2-SPEC.md](CLI-V2-SPEC.md).

## Monitoring

### Live status

```bash
smd status
```

For each installed client, status shows the systemd unit state plus data
from the client's contract inventory: version, git commit, number of
channels, active modes, and any reported issues.

### Log viewing

Follow the systemd journal for a client:

```bash
smd admin log psk-recorder
```

Tail the client's file logs (spot logs, decode output):

```bash
smd admin log psk-recorder --files
```

### Runtime log level

Record the level you want, then restart the client so it takes it:

```bash
sudo smd admin log psk-recorder --level DEBUG
sudo smd restart psk-recorder
```

The first command writes `PSK_RECORDER_LOG_LEVEL=DEBUG` to
`/etc/sigmond/coordination.env`, which the client's services read when they
start.  DEBUG lasts 24 hours unless `--for DURATION` says otherwise; sigmond
then writes the routine level back, and the client takes that at its next
restart.

The restart interrupts the client's recording for a moment.

hf-timestd's timing services don't read this setting.  Its own
[debugging page](https://github.com/HamSCI/hf-timestd/blob/main/docs/DEBUGGING.md#27-log-verbosity)
says how to change theirs.

To set a default level for all clients:

```bash
sudo smd admin log --level WARNING
```

## Debugging

### Run diagnostics

```bash
smd admin diag
```

Checks:
- Network reachability (wsprnet.org, wsprdaemon services)
- Dependency versions against pinned commits
- Per-client self-validation (`<client> validate --json`)
- Service health

### Check multicast / IGMP readiness

```bash
smd admin diag net --listen 0   # unprivileged; reads /proc/net/igmp state only
smd admin diag net              # also listens 130 s for queriers (asks for root itself)
```

Classifies your network for multi-host radiod safety and tells you
whether to stay host-local (`ttl=0`), enable a querier, or avoid a
Wi-Fi path. See [docs/networking.md](networking.md) for the full
guide.

### Cross-client validation

```bash
smd admin validate
```

Runs harmonization rules across all enabled clients: CPU core isolation,
frequency coverage vs. radiod sample rate, radiod reference resolution,
and timing chain verification.

## Adding a discretionary client later

The additional clients (hf-tec, superdarn-sounder)
are installed at your discretion. **Installing a client enables it** — there is
no separate enable step:

```bash
# See what's available
smd component list --catalog

# Install it — this also enables it in topology
smd install hf-tec

# Configure it for your station (first-run wizard, or $EDITOR fallback)
smd config init hf-tec

# Start it
smd start hf-tec

# Verify
smd status
```

The forward path is just **install → configure → start** — there is no
separate `enable` step. `smd install` enables the component, and naming a
component to `smd start` enables it too if it was installed-but-disabled. The
only off-switch you need is `smd disable <name>`, which takes a component
offline reversibly (stops its units and clears the topology flag); `smd start
<name>` brings it back. Pass `smd install --no-enable` to install without
enabling (e.g. to stage config first).
