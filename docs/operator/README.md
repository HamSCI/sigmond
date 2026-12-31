# Operator guide — hosting a HamSCI station

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond 1fa3fb2 on 2026-12-29 — the passages the documentation review of that day found wrong, checked against the code; no station contacted. Earlier: sigmond f3b0c6e on 2026-11-18 — whole page re-read; ports, relays, the `smd` verbs and the page links checked against pm-align.py, the wizard and `smd <verb> --help`. Routing passages: sigmond 0d9e879 on 2026-11-13 — every spot goes to wsprdaemon.org, checked against uniform_routing.py, uploader_manifest.apply_proxying, upload.py, bin/smd `watch uploads` and wspr-recorder's hs_uploader_shim.py. Earlier: sigmond 007bf72 on 2026-10-10 — remote-access words, the addresses the host relays and the keyboard note checked against commands/remote.py, the wizard's switch and the appliance's console panel and split console; walk-through fixes (live dasi002 + b4) as of 4aec0c2
> **Canonical for:** the operator's table of contents

You are hosting a *station*: one small computer that listens to the whole
shortwave band, all the time, and sends what it hears to science. This page is
the contents page; unfamiliar words are in the [glossary](glossary.md).

> **About the "Verified against" line at the top of every page here:** it names
> the commit *the page* was checked against, not your station. `smd version` on
> your station will print different commits, and different pages here name
> different ones — that is expected, not a warning sign.

## What you are signing up for (10-minute version)

- **The kit.** A small always-on x86-64 PC, an RX888 Mk II receiver, a
  broadband HF antenna, a GPS-disciplined clock (*GPSDO*), and a **wired**
  Ethernet cable — no Wi-Fi. Models and cost → [hardware.md](hardware.md).
- **What it does.** It runs by itself, 24/7. It sends its WSPR, FT8/FT4
  and MSK144 spots to [wsprdaemon.org](https://wsprdaemon.org), which keeps
  them and forwards copies to [wsprnet.org](https://wsprnet.org) and
  [pskreporter.info](https://pskreporter.info) under your reporter ID. It
  sends daily HF time-standard products, and magnetometer products if you
  have a magnetometer, to HamSCI's [PSWS](https://pswsnetwork.eng.ua.edu/).
  It also sends timing rows from aircraft data links (HFDL) and coastal
  ocean radars (CODAR) to wsprdaemon.org.
- **Your job.** Keep it powered, keep the cable in, glance at one page a week,
  and tell your fleet admin when something goes wrong. No Linux experience
  needed: one USB stick installs it all, and every command you need is here.
- **If you are *not* installing from the appliance USB image** — putting a station on a
  Linux machine you already run — follow [install-bare-metal.md](../install-bare-metal.md).
  Changing sigmond's code makes you a contributor: see [CONTRIBUTING.md](../../CONTRIBUTING.md).

## The path

Do these in order. Only steps 1 and 2 need you physically at the machine.

| Step | Page | Time |
|---|---|---|
| 1. Buy the parts | [hardware.md](hardware.md) | an evening of shopping |
| 2. Install from the USB stick | [install.md](install.md) | ~45 min |
| 3. Register your station's uploads | [registration.md](registration.md) | 30 min + portal waits |
| 4. Learn what "healthy" looks like | [day-2.md](day-2.md) | 15 min |
| 5. Know who can reach your station, and how to switch that off | [remote-access.md](remote-access.md) | 10 min |
| A site whose internet comes and goes (satellite) | [satellite-link.md](satellite-link.md) | 10 min |
| A second receiver box that only runs the radio | [radiod-only.md](radiod-only.md) | an afternoon, with your fleet admin |
| When it breaks | [troubleshooting.md](troubleshooting.md) | — |
| Before you touch anything | [do-not-touch.md](do-not-touch.md) | — |
| Words used in these pages | [glossary.md](glossary.md) | — |

## Two machines in one box

One physical computer runs **two** systems. This trips everybody up once:

| Tag | What it is | Its name | You reach it by |
|---|---|---|---|
| `[host]` | The **Proxmox host** — the bare machine, the thing with the power button and the USB ports | `<designator>-PM`, e.g. `AC0G-B4-PM` | `ssh root@<host address>`, or a browser at `https://<host address>:8006` |
| `[VM]` | The **decoder VM** — a virtual machine running inside the host; the radio and every recorder live here | `<designator>`, e.g. `AC0G-B4` | `ssh -p 2222 sigmond@<host address>` (the host relays port 2222 to the VM; `hamsci@` works too); on a station with the old layout: `ssh sigmond@<VM address>` |

The old layout puts the VM on your own network. The new layout puts it behind
the host, on a small private network that only the two machines share. With the
old layout, you log in to the VM and open its web pages at the VM's own address,
and the host's install set up no forwards on ports 2222, 8081, 8000 and 8082.
[remote-access.md §8](remote-access.md#8-a-station-installed-before-v371) shows
how to tell which layout your station has.

The *designator* is the station name you give the setup wizard, which names the
VM after it and adds `-PM` for the host (source:
`sigmond/scripts/proxmox/sigmond-wizard.sh`, `ask_names()`). The station's
monitor prints the addresses and, on a new station, the station's own
password, which unlocks both machines; to change it, run `passwd` in each ([INSTALL.md §10](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md#10-logins--and-change-the-password)).

⚠ **Write down the host address when the install shows it.** The VM address
beside it (`10.99.0.2` on a station with the private link) works only from the
host; you need not keep it. Everything goes through the host's address: the
Proxmox window, a rerun of the setup wizard, and the login to the VM, where the
switch for remote access runs
([remote-access.md §4](remote-access.md#4-the-switch-off-on-status)). The
console panel on the station's monitor shows the host address as well. If you
have lost it and cannot read the monitor, your fleet admin or your router's
DHCP list can recover it — it is a nuisance, not a dead end.

**Every command here is tagged `[host]` or `[VM]`** — the tag sits on the line
above the command, never inside it, so a whole block is safe to copy. Nearly
all are `[VM]`; the host matters only for the Proxmox GUI and a dead box.

## The weekly check

Five minutes a week; [day-2.md](day-2.md) defines it properly, in four
steps. The two commands to know now — `[VM]`, on the decoder VM:

```bash
smd check
smd status
```

`smd check` prints one line for each thing that should work. `ok` needs
nothing, `wait` needs time, and `FAIL` says what to do ([each line
explained](checks/README.md)). `smd status` lists every service.

Most of its lines should be ticked; a few ✗ and ⚠ are normal, and
[day-2.md](day-2.md) says which.
If a client **you expect to be enabled** has no block at all, or `radiod` is not
active, ask. (`smd status` lists only *[enabled](glossary.md)* clients, so a
client that is *[installed](glossary.md)* and deliberately switched off shows
nothing and that is correct — `smd component list` is the command that shows
both, see [day-2.md §1](day-2.md#installed-enabled-shown).)
Then the web pages, from any computer on your network: `http://<host address>:8081` (live
receiver), `http://<host address>:8000` (the station's own pages, whose front page says
how it is doing) and
`http://<host address>:8082` (magnetometer dashboard, if you have one). The
console panel prints these addresses for your station.

## Getting help — what to send

Ask early. Send these five outputs plus your designator and grid square, and
most questions get answered in one round trip — `[VM]`, on the decoder VM:

```bash
smd check
smd doctor
smd status
smd version
cat /etc/sigmond-appliance/version    # the image, not what you run now
```

That last file is written once at install time and never changes, so it is the
image you installed from, not what you are running now — `smd version` is.

**Where to send it:** your fleet admin (the person who gave you the image) or
the HamSCI DASI2 operators group via <https://hamsci.org/>.

**One thing you will notice when you follow the links:** some explanations of a
⚠ or ✗ line end by pointing at the
[docs-gap ledger](../contributor/docs-gap-ledger.md) — a list of known gaps
between what the software reports and what these pages would like to tell you.
It is marked *Audience: contributor*, and that is deliberate: it names source
files rather than actions. You may read it, and it is the honest answer to "why
does my healthy station print this every week?" — it just is not written for
you, and there is never anything in it for you to do.
