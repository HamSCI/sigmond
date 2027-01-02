# Installing a station on your own Linux machine

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond v4.0 (blessed 2027-01-02): the rig's bare-metal install tests follow this page word for word, on a fresh Debian 13 machine and a fresh Ubuntu 26.04 machine, for every release.
> **Canonical for:** installing sigmond on a machine you already run (no Proxmox)
> **The other way:** to turn a dedicated mini-PC into a station from the Proxmox USB image (Proxmox
> host plus a decoder VM), follow the appliance guide,
> [sigmond-proxmox INSTALL.md](https://github.com/HamSCI/sigmond-proxmox/blob/main/INSTALL.md).

This guide installs sigmond from its repositories onto a Debian or Ubuntu machine you already run: no USB
image, no Proxmox.  You keep the machine and its operating system; sigmond adds a station to it.
[install-step-by-step.md](install-step-by-step.md) holds the same commands with more detail on
each; this page puts them in order and says what each one does to your machine.

## 1. Before you start

- **Debian 13 or Ubuntu 26.04** (Debian 12 and Ubuntu 22.04 or later also work), on x86-64, with
  internet access.  Each release is tested on the first two.
- **An account in the `sudo` group.**  You run every command as yourself; sigmond asks for root
  through sudo when it needs it.  Never type `sudo smd`: smd refuses it.
- **The hardware** on the machine's own USB: the RX888, the GPSDO, and the magnetometer if you
  have one.  You may install without them: bring-up warns about each missing device, installs its
  components dormant (installed, not started), and goes on.  `smd adopt` starts them once the
  device arrives (section 6).  Add `--require-hardware` to make bring-up stop instead.
  The [shopping list](hardware/shopping-list.md) names the models.
- **No public IPv4 address on the machine.**  Bring-up refuses a host it could expose to the
  internet.  If you mean it, `sudo touch /etc/sigmond/allow-public-ip` lifts the refusal.
- **A healthy package system.**  Bring-up stops if `/etc/default/grub` has a syntax error or dpkg
  has packages left half-configured, and prints the command that fixes each.

## 2. Install sigmond

```bash
sudo apt-get update
sudo apt-get install -y git
sudo mkdir -p /opt/git/sigmond
sudo chown $USER /opt/git/sigmond
git clone https://github.com/HamSCI/sigmond /opt/git/sigmond/sigmond
cd /opt/git/sigmond/sigmond
git checkout v4.0
./install.sh
```

`git checkout v4.0` puts the checkout on the blessed version this page was verified against.
A point release that follows it, such as v3.99.1, has no checkout line here: after bring-up,
`smd align --apply` (section 8) takes it.

`install.sh` creates a `sigmond` system user, adds you to its group, builds sigmond's venv and
puts `smd` on your PATH.  Open a new shell afterwards (or `newgrp sigmond`).

## 3. Bring up the station

```bash
smd bringup dasi2 --callsign AC0G --grid EM38ww --reporter AC0G/S \
                  --release-list /opt/git/sigmond/sigmond/release/components.toml \
                  --psws-station-id S000418 \
                  --psws-instrument hf-timestd=367 \
                  --psws-instrument mag-recorder=401
```

Use your own callsign, grid, reporter ID and PSWS ids (section 4 says where they come from).
`--release-list` makes bring-up install the commits of the release you checked out in section 2,
not the newest main of each component.
`--dry-run` shows every step first.
`--non-interactive` accepts radiod's defaults; fine-tune clients afterwards with
`smd config edit`.  The `dasi2` profile gives a local radiod and the core clients: hf-timestd,
wspr-recorder, psk-recorder, mag-recorder, gmag-webui, meteor-scatter, hamsci-physics,
hfdl-recorder, chirp-recorder and station-web.  `--with-optional` adds hf-tec and superdarn-sounder.
The `client` profile decodes from radiods on other machines (section 7).

What bring-up does to your machine:

- **It asks for your sudo password** when it reaches the steps that need root.
- **It can take up to an hour the first time.**  radiod plans its FFTs for your CPU before it
  starts, and bring-up waits for that plan.
- **It places radiod on performance cores**, away from system interrupts, and on a hybrid Intel
  CPU it keeps radiod off the efficiency cores.  If no performance core is free it stops and says
  why.  To choose the cores yourself, set `radiod_cpus` under `[cpu_affinity]` in
  `/etc/sigmond/topology.toml`.
- **It adds CPU isolation to your kernel command line**, as the image does: a GRUB drop-in
  (`/etc/default/grub.d/sigmond-cpu-isolation.cfg`) with `isolcpus`, `nohz_full` and `rcu_nocbs`
  for radiod's cores, then `update-grub`.  It takes effect at the next **reboot**; until then
  `smd apply` warns that it is pending.  To keep GRUB untouched, set
  `write_kernel_isolation = false` under `[cpu_affinity]` in `/etc/sigmond/topology.toml` before
  bring-up; sigmond then prints the line and writes nothing.
- **It keeps the decoders out of radiod's way**: part of the cache is reserved for radiod, the
  decoders' memory traffic is capped, and AMD cores stay out of deep sleep (a few watts more).
  Each is done where the processor can.  `partition = false` under `[cpu_affinity]` turns it off.
- **It sets up remote access** (`sigmond-rac activate`), so the machine can be reached for
  support.  `smd remote status` shows it; `smd remote off` turns it off.  See the README's
  [remote access notes](install-step-by-step.md#2-bring-up-the-station).

## 4. Tell PSWS who you are

The PSWS portal gives your site one **station ID** (`S000418`) and gives each product you send
its own **instrument ID** under that station: one for the RX888 (GRAPE, from hf-timestd) and one
for the magnetometer (mag-recorder).  Sigmond expects that arrangement first.

If you gave the ids to bring-up (section 3), you have nothing more to do here.  Bring-up wrote
them to `/etc/sigmond/site-profile.toml`, created that file if your machine had none, and copied
them into each recorder's own config.

To set them later, or to change them:

```bash
smd config psws --station S000418 \
                --instrument hf-timestd=367 --instrument mag-recorder=401
```

That command writes the `[psws]` block of `site-profile.toml` and runs `smd config render`, which
carries the ids into hf-timestd, hamsci-physics and mag-recorder.  It keeps any id you do not
name, so `--instrument mag-recorder=401` alone adds the magnetometer and leaves the rest.  Add
`--dry-run` to see the block before it lands.

If the portal enrolled an instrument under a station of its own, name that station for that
instrument alone:

```bash
smd config psws --instrument mag-recorder=84 --instrument-station mag-recorder=S000082
```

Then register the machine's upload key with the portal: `smd psws enroll` prints it, and
`smd psws verify` proves the portal accepted it
([registration guide, section 5](operator/registration.md#5-psws--the-one-portal-step)).

## 5. Release uploads

**A first install from the repositories holds every upload** until you release it, so nothing
leaves the machine before you have looked at it.  Only the station heartbeat goes out.  Clients
keep FT8 spots for one hour and WSPR spots for 24 hours, so release within that time or the older
spots never ship.  First look at what the station has:

```bash
smd setup
```

It shows four steps: the station's name and place, its sensors, the data each recorder has stored,
and what would go where.  If the name and grid square are right, record that with `smd setup confirm`.
When the data looks right, send it.  On a terminal, bring-up asks at the end; otherwise:

```bash
smd sink upload
```

Today's and yesterday's (UTC) GRAPE and magnetometer packages ship; older ones made while
uploads were held get set aside, outside the spools, rather than sent.  `smd sink upload` refuses
while GRAPE or the magnetometer is packaging a day's data, and says so; run it again a few minutes
later.

Every WSPR, FT4/FT8 and MSK144 spot goes to wsprdaemon.org alone.  It forwards them to
wsprnet.org and pskreporter.info; your station posts to neither.  GRAPE and magnetometer
packages go to PSWS.

## 6. Check the station

```bash
smd status        # every service, with each client's version, channels and issues
smd check         # the station's own checks
```

If you installed without some hardware, `smd status` lists the device under "adoptable:" once
you plug it in.  Then run `smd adopt <name>` with the name `smd status` printed; it shows its plan
and asks first.  `smd adopt` starts the device's components; nothing else does.

## 7. Use a radiod on another machine

A station can decode from any radiod on its LAN.  The radiod may run on another sigmond station,
or on a plain Linux box where someone installed ka9q-radio from apt and never installed sigmond.
If it behaves as radiod should, it serves as a data source like any other.  Bring up a
decode-only station with `smd bringup client --remote-radiod <status name>`, or bind a radiod to
an existing station:

```bash
smd admin sources bind ac0g-b1-a-status.local --reporter AC0G/B1A [--timing]
```

[Decode-only host](install-step-by-step.md#decode-only-host) section covers the choices.

## 8. Keep the station current

```bash
smd align            # what would change to reach the latest blessed release; changes nothing
smd align --apply    # move to it, rebuild what needs it, restart what is stale
```

`smd align` moves sigmond's components to the latest blessed release ("sigmond vN"), the same
release the Proxmox USB image stations run.  On your machine it reports `host: none — a repo install on this machine; no
Proxmox host to align`; that line is expected.  It may also offer to install
`sigmond-location-check`, a helper script the image carries; take it.  `sigmond-site-timing`
lives in sigmond itself: `/usr/local/sbin/sigmond-site-timing` links to
`/opt/git/sigmond/sigmond/bin/sigmond-site-timing`, so each update of sigmond carries it.  A plain
copy left there by hand is kept once as `sigmond-site-timing.pre-sigmond-link`.

`sigmond-site-timing` wires a LAN stratum-1 NTP server or a LAN GNSS stream (port 9000) only after
you accept it.  When it finds one you have not accepted, it writes nothing and logs an offer with
the command that accepts it (`journalctl -t sigmond-site-timing`):

```bash
sudo sigmond-site-timing --trust-ntp 192.168.8.144   # record the server, then wire it
sudo sigmond-site-timing --trust-gnss 192.168.8.50   # the same for the GNSS stream
sigmond-site-timing --show-trust                     # what is accepted (/etc/sigmond/lan-trust.toml)
```

Servers wired before this record existed stay as they are.  A component you run ahead of the release stays where it is unless you add
`--allow-rollback`.

From v3.99.1, `smd align` also keeps radiod's memory where the kernel cannot move it.  It
lets radiod lock its memory (a systemd drop-in, `55-sigmond-memlock.conf`), and it stops the
kernel compacting memory behind radiod's back: `/etc/sysctl.d/99-sigmond-compaction.conf` sets
`vm.compact_unevictable_allowed = 0` and `vm.compaction_proactiveness = 0`, and
`/etc/tmpfiles.d/sigmond-thp.conf` sets transparent huge pages' defrag to `never`.  `smd doctor`
reports any of these not in force.

**On Ubuntu 26.04, an update can stop with "are the same file".**  The message reads
`install: '…' and '/etc/systemd/system/<name>' are the same file`, and align then moves that part
back and restarts nothing.  Ubuntu 26.04 carries a new `install` command that will not copy a file
over a link to itself; Debian's replaces the link.  Remove the one link the message names, then
align again:

```bash
sudo rm /etc/systemd/system/<name>
smd align --apply
```

Another part may stop the same way; repeat the two commands with the name it gives.  Remove only
the link named: nothing puts the others back.  sigmond v4.1 carries the repair for sigmond itself.

Debian itself stays yours.  Update it as you would any machine you run; sigmond pins none of its
packages.  After a kernel update, reboot as usual; radiod and the clients start on their own.

## 9. Where next

- Disk space: `smd storage status` shows each store's fill and what each client holds.  Sigmond's
  storage ledger (`sigmond-storage.timer`) asks clients to trim when a store fills.  To keep raw IQ
  longer, attach a USB archive drive with `smd archive add` (it erases the drive); hf-timestd's
  archiver then copies raw IQ to it.  `smd archive status` shows the result.
- Day-to-day commands: [the command reference](COMMANDS.md#command-reference).
- Something wrong: `smd admin diag`, and [Debugging](COMMANDS.md#debugging).
- Adding a client later: 
  [Adding a discretionary client later](COMMANDS.md#adding-a-discretionary-client-later).
