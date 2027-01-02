# What's new in each Sigmond release

Each section below says what a release changes for the people who run a station,
newest first.  The release's own page on GitHub carries the same text, and each
download folder holds it beside the image as `<image name>.CHANGELOG.md`.  The bless
step refuses a release until its section stands here, finished.

Every section ends with **How it was proven**: what the image builder tested, and
what has run on real hardware.  A release that no station has yet installed says so.

---

## sigmond v4.0 — blessed 2027-01-02

Version 4 marks three changes since v3: a station's own web pages now serve the person who runs it, a
new station has one guided path from first start to first upload, and each station holds its own
password.

### What moves, and why

#### The station's web pages

- **The pages on port 8000 start from the operator's questions.**  *Station* says in one sentence
  whether the station works and what needs doing, and it leads to *Setup*, *Check* and the path of the
  data.  *Science* holds a page for each thing the station measures: timing, WWV/H, WSPR, FT8 and FT4,
  CODAR chirps, HFDL, the magnetometer, GRAPE and others.  *Contesting* and *Docs* complete the menu.
  A page names the terminal command that shows the same thing, where one exists.
- **Each client's page shows its rows as they come in,** the same rows `smd watch` prints, for WSPR,
  FT8/FT4, meteor scatter, CODAR chirps, HFDL and the magnetometer.  `sigmond-watch-feed.service`
  runs only while somebody has such a page open and ends a minute after the last one closes.  Six at
  once took 127 to 141 MB on AC0G-B4.
- **Each client's page shows the path of its data**: received, decoded, stored, sent, arrived.
  `smd path` prints the same.  It counts what each step holds, so a step that loses data stands out.
- **The pages give the station's grid square and never its exact position.**
- The pages can look and ask for a fresh check.  They change nothing on the station.

#### Setting up a new station

- **`smd setup` leads a new station from its first start to its first upload,** in order: who and
  where, the receiver and the other sensors, whether good data reaches the local store, and only then
  whether to send it.  Uploads stay off until the operator turns them on.  The *Setup* page shows the
  same steps and how far the station has come.
- **Ubuntu 26.04 LTS joins Debian 13** as a system you can install on without our image.  Each release
  now passes the install test on both.

#### Security

- **A key login to the station, granted at its console: `sigmond-add-key`.**  Operators added
  their ssh keys with `ssh-copy-id`, which logs in by password, so password ssh could not go
  off.  The console menu now offers *Let someone log in with a key*: keys from a GitHub user
  name, or from `.pub` files on a USB stick, reach the decoder VM's `sigmond` and `hamsci`
  accounts, never the host's root.  The same command runs on the host over ssh
  (`sigmond-add-key github <name>`, `usb`, `file <path>`, `paste`, `--list`, `--remove <n>`).
  - The host checks each key before it writes: no options such as `command=`, a known type,
    and RSA of at least 3072 bits.  It shows each key's fingerprint and asks first.
  - Keys land in root-owned files, `/etc/ssh/operator_keys.d/<user>` in the VM, written through
    the guest agent; nobody logged in to the VM can add one.  Each line records where the key
    came from and when, and `/var/log/sigmond/add-key.log` on the host records each add and
    removal.
  - The wizard's `10-sigmond-operator.conf` lists the new path; on an older VM the command adds
    it, checks with `sshd -t`, and puts the file back if sshd refuses.
  - pm-align carries the command to stations set up before this release.
- **The wizard's summary and the operator docs name the station's own password.**  The
  appliance image no longer ships a shared root password (sigmond-proxmox, same release).
- **Recording the station password takes typing it back, and HamSCI can reset a forgotten one.**
  `sigmond-password-recorded` asks for the password up to three times before the console panel
  stops showing it, so a mistyped note shows up at install.  `--vaulted` skips the check where no
  keyboard reaches the station.  `sigmond-password-reset` sets a new password on the host and
  copies it to the VM's `root`, `hamsci` and `sigmond`; the panel shows it until someone types it
  back.  `station-pw reset` in hamsci-ops drives it over ssh and vaults the result, so the new
  password appears only on the station's screen and in the vault.  Exit 6 means the host took it
  and the VM did not; `sigmond-password-reset --sync-vm` finishes the job.  pm-align carries both
  commands to older stations.

- **ssh can stop taking passwords: `scripts/sigmond-ssh-keys-only`.**  It sits in the
  sigmond checkout; run it as root once a key works.  It undoes itself after ten minutes unless you
  confirm from a new login, so a mistake locks nobody out for long.

- **The image no longer carries the login that built it.**  Each image left a `build` account in
  the decoder VM, with one ssh key that every image shared and `sudo` without a password.  The
  build now removes the account as its last step (sigmond-proxmox `close-build-account.sh`), and
  the nested install test checks that it is gone.  A station installed earlier keeps the account
  until someone removes it.

#### Receivers and science

- **psk-recorder no longer reports stations that were not there.**  jt9 can guess a weak call from
  earlier ones (its "a7" decodes).  Those guesses drew on the wrong band's history, so psk-recorder
  drops them.
- **psk-recorder rotates its spot logs daily** and no longer reads each whole log once a minute.
- **A psk-recorder or wspr-recorder receiver refuses to start on another receiver's settings.**  A
  receiver added without its own configuration used to record under its neighbour's name.
- **One late transmitter no longer resets wspr-recorder's clock.**  The recorder judged its timing by
  the average of a cycle's spots.  It now takes the median, and only when most of the spots agree.
- **hf-timestd records WWVB's arrival times and carrier phase,** and the *WWV/H* page charts both.
  `[wwvb] arrival_rows` turns the arrival times off.
- **hf-timestd no longer reports WWV's tick as WWVH's.**  Both stations share four frequencies, and
  most WWVH rows away from the Pacific were WWV heard twice.  Expect far fewer WWVH rows: on AC0G-B4
  they fell from about 1,800 in 12 hours to 165, while WWV's rose a little.  Older WWVH rows stay as
  they were.
- **hf-timestd's measuring step uses about a quarter less CPU** for the same rows, and hfdl-recorder,
  chirp-recorder and hamsci-dsp each do less work for the same result.
- **GRAPE packages carry the PSWS station and instrument numbers from the station's settings.**
- **`ka9q` works at the command line** (ka9q-python 3.34.1).  `ka9q monitor` plays a channel, and
  every setting asked of radiod is checked against what radiod reports back.
- **ka9q-web moves to 2.97.0**, with new controls and direct WAV recording.  It needs
  zlib's header files (`zlib1g-dev`); the install and the update fetch them where they are missing.

#### Repairs

- **codar-sounder has left the release.**  chirp-recorder replaced it in v3.100.  Align still moves a
  station that runs it to chirp-recorder.  Its old program folder, settings and records stay on the
  station until you remove them: `smd remove codar-sounder --purge`.
- **A machine with two receivers gets its timing back** after a receiver restarts.  The watchdog could
  not tell which of the two radiods the recorder used, so it did nothing (KFS-OMNI-SW, 2026-12-30).
- **Leftover codar-sounder settings no longer fail every align** on a station without the program
  (WW0WWV, 2026-12-30).
- **Align installs the contesting dashboard before it starts it.**  On a station built without our
  image, align could start a dashboard whose files were downloaded but never installed (K9TRV-2,
  2026-12-31).
- **`smd check` reports a failed log rotation.**  One bad settings file fails it every night without
  a word.  A machine upgraded to Ubuntu 26.04 can hold such a leftover, and the new line names the
  repair.
- **`smd validate` no longer prints latitude and longitude.**
- **`smd admin release-list --write` follows the branch the catalog names.**  It read only a
  component's main, which for the contesting dashboard holds another program.

### How it was proven

- **The image builder's five tests passed by 2027-01-02** (sigmond 293dc41f, image builder
  27afc34b).  It built the image and installed it from scratch inside a virtual machine.  It carried
  a v3.103 station forward to v4.0, back, and forward again.  It installed sigmond from the install
  page on a fresh Debian 13 and on a fresh Ubuntu 26.04.  None of those machines had a receiver.
- **An earlier build of v4.0 passed the same tests, then failed on two stations.**  It ran 24 hours
  on AC0G-B4 and SIGMA from 2026-12-31.  Every sample carried a time 0.3 s late, and the timing
  tables almost stopped filling.  No other station received it.  sigmond had dated a reading of the
  radio's clock by when it was handed over, 0.3 s after it arrived.  ka9q-python 3.34.1 and
  hf-timestd bf0e98f7 correct that, and a new check counts the timing rows on each test station.
- **The same two stations ran this build before the bless,** AC0G-B4 and SIGMA,
  each from 2027-01-02 00:55 UTC.  Over the 12 hours from 01:00 to 13:00 UTC no file's time label
  jumped on any of the 12 channels.  Each station wrote a timing solution every minute.  No service
  failed or restarted, and the memory limit stopped nothing.  All 360 WSPR cycles from each station
  reached wsprdaemon.org, and FT8 spots arrived for every minute.  SIGMA's network card dropped about
  354,000 packets, as many as before this release; the cause is not known.
- **The daily GRAPE job did not run in those 12 hours.**  Both stations held it back while the first
  build's late times are dealt with.
- AC0G-B4 ran trial copies of the new pages, the live rows and `smd path` from 12:52 UTC on 2026-12-31.  The
  live rows first ran past their memory limit there; the fix is in this release.
- A fresh install on Debian 13 followed the install page from an empty machine on 2026-12-31.  It
  found four faults, all corrected here.

---

## sigmond v3.103.1 — blessed 2026-12-30

### What moves, and why

One part moves: hf-timestd (2b5ac966 → cebf75ac).  There is no new image.  Stations take it with
`smd align --apply`.

- **A minute without a time signal no longer repeats the last one** (hf-timestd PR #66).  When
  hf-timestd heard no signal in a minute, it wrote the results of the last minute that had one, again,
  under the new minute's time.  For instance, on AC0G-B4 and SIGMA on 2026-12-29, 92 to 97 % of the
  detection-attempt rows for 20 and 25 MHz over two hours repeated an earlier minute.  Three tables
  hold such rows: `L2_detection_attempts`, `L2_tick_phase`, and the tone-correlator rows of
  `L1_all_arrivals`.  Now such a minute writes only what it tried and rejected.
- **Rows already written stay as they are.**  In `L2_detection_attempts` you can tell a repeat: its
  `utc_second` lies outside its own minute.
- **The time-signal measurements take less CPU** (hf-timestd PR #67).  The program did some work twice
  each minute.  On two KFS stations it took 20 to 26 % less CPU, measured together with a
  hamsci-dsp change that this release doesn't carry, so expect somewhat less.  The rows come out the
  same.
- **WWVB goes on trial beside the radio-only clock** (hf-timestd PR #65).  Once a minute a station
  that decodes WWVB works out radio-only time twice, with WWVB and without it, and keeps both answers
  in `/var/lib/timestd/t3_shadow/`.  Nothing uses the answer with WWVB.  It comes along because it
  landed before the fix.  `[wwvb] t3_shadow = false` turns it off.

### How it was proven

Two stations ran it, SIGMA from 2026-12-29 18:36 UTC and AC0G-B4 from 2026-12-30 12:23 UTC.  Four
hours after each update, none of the detection-attempt rows from the last two hours repeated an earlier
minute, on any of the six channels.  Before the update, 204 of 238 rows repeated at 15 MHz on AC0G-B4,
and 115 of 119 at 20 MHz.  Only hf-timestd restarted, and WSPR and FT8 spots kept arriving at
wsprdaemon.org.  AC0G-B4's most precise timing source dropped out once, for 29 seconds.  It had done the
same four times in the two days before the update.

hf-timestd's full test suite on cebf75ac plus one later change: 6,203 passed and
49 failed.  The same 49 fail on hf-timestd's main on that machine, which lacks one of the libraries they
need.

---

## sigmond v3.103 — blessed 2026-12-29

### What moves, and why

- **The FRC contesting dashboard comes with every station that shows pages and records FT8
  spots.**  It draws band openings from the station's own spots.  Open it at `/frc/` on the address you
  already use for the station's pages, port 8000.  A new install includes it.  On an existing
  station `smd align --apply` installs it, enables it and starts it.  To keep it off, run
  `smd disable frc-contesting` or `smd component remove frc-contesting`; align then leaves it off.
- **nginx now answers on port 8000** where the dashboard runs, and passes the station's pages
  through from station-web, now on port 8001.  Addresses don't change, and the live viewers work
  as before.  `smd component remove frc-contesting` gives the port back to station-web.
- **AC0G-ND and W2NAF** ran the dashboard from a hand-made install.  Align takes it over, keeps
  its spots and its settings, and keeps port 80 answering there.
- **The magnetometer page has a menu entry.**  Where a station runs one, **Magnetometer** stands
  beside Contesting in the top bar.  Until now only a card on the Station page led there
  (station-web PR #2).
- **station-web now lives at github.com/HamSCI/station-web,** beside hamsci-physics, which moved
  earlier.  `smd align --apply` points each station's copies at the new addresses.  The old ones
  still work.
- **hf-timestd reads WWVB's time from every second of the minute, not one.**  Over six hours on
  AC0G-B4 and SIGMA it named the right minute 271 and 285 times out of 286, where the old decoder
  managed 164 and 197.  Its times scatter by 72 to 79 microseconds.  WWVB still feeds nothing into the
  station's clock (hf-timestd PR #59).
- **`smd watch chirp` works again.**  It looked for a folder that chirp-recorder doesn't write on most
  stations, and stopped with "no data directory".  It now shows the echoes themselves: every 30
  seconds, how many it heard on each sweep and how strong.  Add a number to list that many echoes
  of each sweep, or `-v` for all of them.
- **`smd watch uploads` and `smd watch verifier` show something again.**  Both listened to the
  recorders, which stopped uploading for themselves when hs-uploader took over.  `watch uploads` now
  prints each send as hs-uploader makes it: what, how much, to which server, and any failure.
  `watch verifier` shows what the servers answered when hs-uploader asked, once a day, which files
  they hold.
- **ka9q-python 3.33.0** (7dba4cb → dd8507b) adds `ka9q listen`, which plays a radiod channel from
  the command line, and gives `ka9q tui` the same keys as ka9q-radio's `control`.  Past 3.33.0 it also
  adds `ka9q monitor`, which plays many streams at once, each with its own mute, volume and pan
  (ka9q-python PR #15).
- **hfdl-recorder falls back to F32 when radiod sends no F16** (3bef552 → 7df0a63).  v3.101
  made hfdl-recorder ask radiod for F16 IQ.  radiod has F16 only if its compiler has
  `_Float16`, which x86 gcc gained in version 12, so a radiod built on Ubuntu 22.04 (gcc 11)
  has none.  It accepts the F16 request anyway, never sends the channel, and queues its output
  for ever.  On KJ6MKI on 2026-12-26, radiod grew 8.7 MB/s and the kernel's OOM killer took it
  every 17 minutes, 65 times, and HFDL got no samples.  Now hfdl-recorder notices when no band
  has had a sample 90 s after it asked for F16, says why, and runs itself again with F32.  The
  F16 channels it leaves expire in radiod about 2 minutes later.  **v3.101 and v3.102 ship
  without this**: a gcc 11 station on either needs `HFDL_IQ_ENCODING=f32` in a drop-in for its
  hfdl-recorder unit until it takes v3.103.
- **meteor-scatter keeps recordings only during a Meteor Scatter QSO Party** (64053de → 43e55bb).
  It kept the recording of every decoded slot all year.  Spots still go out all year.  The release
  knows the next party, the Quadrantids, January 3 to 5, 2027 UTC, and none after it: add a later one
  with `parties` in the `[msqp]` settings.  Recordings already kept stay until the 90-day and size
  limits remove them.
- **A radiod restart no longer upsets a station's clock** (hf-timestd PRs #62, #63 and #64,
  hamsci-dsp PR #4).  radiod starts a new sample counter each time it starts.  hf-timestd could
  pair T6's old reference with the new counter: on B2 on 2026-12-28 it published a time 5 h 45 min
  wrong, and two recorders labelled their slots with it.  Now hf-timestd withdraws the reference as
  soon as the counter changes, and the recorders refuse any correction larger than 30 s.  Its core
  recorder also used to hang when radiod restarted, until its watchdog killed it 3 minutes later.
  It now keeps running, and asks radiod again for T6's and WWVB's channels when they fall silent.
- **The text interface no longer reaches out to git.**  `smd tui` offered to pull new sigmond code when
  it started, and its Install screen fetched every component.  Stations take their code from a release:
  `smd align` shows what it holds.  The text interface gets no other changes; a web console will
  replace it (`tasks/plan-station-console.md`, PR #125).

### How it was proven

- The image builder passed the release (sigmond a1cb90ea, sigmond-proxmox a8a9334) on 2026-12-28.
  Its nested test installed v3.103 from scratch, its update test carried a v3.102 station forward
  and back, and a fresh Debian machine installed it from the bare-metal guide.
- sigmond's full test suite passed on 4e4fea29 on 2026-12-28: 11,141 passed and none failed.  The
  release adds four things to that commit: the image builder's fix, and the three radiod-restart
  changes with the hamsci-dsp change they need.
- Two stations ran the release before the bless.  AC0G-SIGMA, on bare metal, aligned at 16:07Z on
  2026-12-28, and AC0G-B4, under Proxmox, at 16:09Z.  Align installed the contesting dashboard on both and
  restarted radiod on neither.  After 24 hours neither had a failed unit, a memory kill, a USB drop or a
  restart of radiod.  B4 lost no samples.  SIGMA's network card kept dropping packets, about 22,000 an
  hour, as it did before v3.103; we don't know why.  Both held T6, apart from one lapse of about 30
  seconds on B4.  The dashboard answered on both.  WSPR, FT8 and FT4 spots from both reached
  wsprdaemon.org to the end of the day.  About one in ten of SIGMA's WSPR cycles did not: a second WSPR
  recorder, switched on there by mistake on 2026-12-25, shares its work folder.
- radiod restarts: on B2 on 2026-12-28 at 11:53Z, B1's radiod restarted.  The same recorder process
  ran on.  T6 and WWVB had samples again within 20 s, and T6 locked again after 48 s.
- hfdl-recorder: on KJ6MKI, whose radiod came from gcc 11, it asked for F16 on 2026-12-26 and got no
  samples.  It fell back after 90 s and had F32 samples 9 s later.  radiod freed 1.8 GB and grew no
  more.  hfdl-recorder's own tests: 682 passed, 8 of them new.

**Known faults:**

- In a minute when hf-timestd hears no time signal, it writes the last heard minute's results again under
  the new minute's time.  Weak channels collect many such rows: on AC0G-B4 and SIGMA, 92 to 97 % of
  the detection-attempt rows for 20 and 25 MHz over two hours.  v3.103.1 fixes it.
- After radiod restarts, psk-recorder can misread some channels until someone restarts it.
- hf-timestd records the first radiod it finds on the network when its own does not answer.  Only a
  site with more than one radiod can meet this.

---

## sigmond v3.102 — blessed 2026-12-28

### What moves, and why

- **radiod moves onto Phil's current main** (HamSCI ka9q-radio 72920d2a → fae43a0e).  The fork
  now carries one patch of ours: the TS-1 pilot detector, PR #268, which Phil has not merged.
  Everything else we sent him he has merged; the RX888 serial fallback arrived as his #367.  The
  move brings 98 upstream commits, among them a CTCSS notch for FM, finer tuning steps (WFM's
  frequency offset), a FOBOS stall watchdog and a new status field for client programs.  Rob's
  six test radiod hosts have run the same code, as 9dc69b18, since 2026-12-24 19:53Z.  fae43a0e adds
  no code: it records v3.101's build as a parent, so that `smd align` sees a step forward.  The
  first update test, on 2026-12-26, refused 9dc69b18 as diverged.
- **ka9q-python follows radiod** (d4b4917 → 7dba4cb).  Upstream added a digital-voice encoding,
  VOCODER_FRAMES = 12, so the unused sentinel after it moved from 12 to 13.  No client of ours
  reads either value.  The sweep-epoch status tags (216, 217) now come from upstream, at the
  same numbers.
- **align's builds give way to radiod.**  While align builds, the old radiod keeps recording.
  On KPH2 on 2026-12-24 the builds cost it 15 FFT blocks.  `smd align --apply` now runs its
  builds at nice 19, at low I/O priority, and on the services' CPUs alone, never radiod's.
  The new line `builds: …` in align's output says which CPUs they use.
- **A station whose radiod was built with gcc older than 12 needs one setting for HFDL.**  Ubuntu
  22.04 has gcc 11, for example.  Since v3.101 hfdl-recorder asks radiod for F16 IQ.  Such a radiod
  accepts the request, never sends the channel, and grows until the kernel's OOM killer stops it.
  Set `HFDL_IQ_ENCODING=f32` in a drop-in for the hfdl-recorder unit.  v3.103 makes hfdl-recorder
  switch to F32 by itself.  The appliance image builds radiod with gcc 14 and needs nothing.
- **sigmond-mdns makes sure before it restarts radiod.**  On KPH2 on 2026-12-25, one failed
  lookup of `KPH2-status.local` restarted a healthy radiod, and 28 s later sigmond-mdns called
  its repair failed while the name resolved again.  Now a name that does not resolve, while
  avahi runs, gets a second look 60 s later, and only a second miss leads to a repair.  After
  restarting avahi it checks the names again before it restarts radiod.  A restarted radiod
  gets 120 s to publish its names before the repair counts as failed.

### How it was proven

- The image builder passed the release (sigmond 8048a0ad, sigmond-proxmox 05792c9) on 2026-12-26.
  Its nested test installed v3.102 from scratch, its update test carried a v3.101 station forward
  and back, and a fresh Debian machine installed it from the bare-metal guide.
- After the step back to v3.101, one new file stayed behind in the ka9q-radio folder:
  `src/ka9q-radio.pc`, which the build writes.  v3.101 doesn't know it, so `smd doctor` reports it as
  untracked.  It does no harm.
- sigmond's full test suite ran on this commit on 2026-12-27: 10,836 passed and 3 failed.  The three
  test the text interface's screens and need a real terminal, which that run lacked.  A second run
  failed on different ones.
- Two stations ran the release before the bless, AC0G-SIGMA on bare metal and AC0G-B4 under
  Proxmox.  Both aligned at 21:21Z on 2026-12-26.  We checked both at 00:47Z on 2026-12-28.  B4 had
  run 27 hours and SIGMA 12 hours since its receiver came back.  Neither showed a failed unit, a
  process killed for memory, a failed USB transfer or a late FFT in that time.  Both held T6, the
  best clock tier, and both sent WSPR and FT8 spots in the last hour.  SIGMA's network port dropped
  271,915 incoming packets in 14 events.  We have not found the cause; it dropped packets before
  v3.102 too, and its own receiver does not use that port.
- SIGMA lost its receiver from 09:08Z to 12:34Z on 2026-12-27.  The USB hub it hangs from dropped off
  the bus more than 9,000 times.  The same hub had dropped five times before v3.102 arrived.  Michael
  replugged it, and every recorder came back by itself.  SIGMA's clean run counts from 12:39Z.
- Rob's six test radiod hosts have run the same radiod code since 2026-12-24.

**Known faults:**

- HFDL on a station whose radiod came from gcc older than 12: see above.  v3.101 has it too.
- After radiod restarts, psk-recorder can misread some channels until someone restarts it.
- hf-timestd records the first radiod it finds on the network when its own does not answer.  Only a
  site with more than one radiod can meet this.

## sigmond v3.101 — blessed 2026-12-26

### What moves, and why

- **jt9 takes about 41 MB less per FST4W decode** (ubersdr_wsprd 3bfa5e8 → 88e8f6a, madpsy
  main).  Rob's fix: madpsy merged it as PR #9 on 2026-12-24.  `jt9 --fst4w` held a 30-minute
  sample buffer for every file; it now sizes the buffer to the file's period.  madpsy main
  also bounds a period under 15 s and changes build.sh, which sigmond's build does not run.
  Rob's 706fe92, live on AI6VN-1 since 2026-12-24 03:01:58Z, peak RSS
  per jt9: 120 s 73 → 32 MB, 300 s 105 → 64 MB, 900 s 175 → 134 MB, 1800 s 337 → 296 MB, with
  no jt9 errors and spots at the usual rate.  The next align rebuilds each station's decoders.
- **Carried from v3.100.2**, for a station that comes from v3.100 or v3.100.1; the v3.100.2
  section below has the details.
  - Client channel fragments go to the radiod that reads them.  A `.conf.d` of fragments alone
    no longer counts as a radiod, and `smd align --apply` retires the phantom radiod such a
    directory made: it stops and disables the unit, and renames the directory
    `.retired-<date>`.  v3.100.2 retired the ones on AC0G-SIGMA and AC0G-ND; KPH2 still
    carries one.
  - Align's CPU step brings an isolation file sigmond already wrote
    (`/etc/default/grub.d/sigmond-cpu-isolation.cfg`) up to date with the current CPU plan,
    and runs update-grub.  It never creates one.
  - Align's installs make the links that `smd install` makes (27ca3479).
- **Align runs its CPU step on every `--apply`.**  In v3.100.2 the CPU step (service CPU
  drop-ins, and the isolation file above) ran only in bring-up, and align skips bring-up when
  it finds nothing else to do.  On AC0G-SIGMA, 2026-12-24, an align that moved sigmond alone
  took that path, so the isolation fix it carried did not run until someone ran
  `smd admin diag cpu-affinity --apply --services` by hand.  The `--apply` that finds nothing to
  do now runs the step too.  It writes only what differs from the plan and restarts nothing.
- **Every station gets the CPU and memory tuning the four test systems proved** (Rob,
  77931d25).  On those systems the full set left zero garbled FFT blocks; single settings did
  not.  Three pieces still lived in hand-made files there:
  - Transparent huge pages go from `always` to `madvise`: only a program that asks for huge
    pages gets them, so the recorders stop driving memory compaction.
  - `vm.swappiness` drops to 10.
  - `smd admin diag cpu-freq --apply` now pins each core's minimum frequency to its maximum,
    where it used to cap the maximum alone.  It writes in an order that never leaves the
    minimum above the maximum, and never goes below the core's own floor.

  The huge-page and swappiness settings take effect at once and again at boot, on guests and
  bare metal; Proxmox hosts stay untouched.  `smd doctor` names each one that is off.
- **The station heartbeat splits into a five-minute tick and an hourly job** (station status,
  PR #123).  The hourly job, `sigmond-status-slow.timer`, gathers the slow parts (versions, the
  manifest, uploads, `smd doctor`) into `/run/sigmond/status-slow.json`.  The tick reads that
  file and starts no subprocess.  Each block says how old it is.  Each tick also queues one
  `sigmondb.station_status` row for upload, kept one day.  `smd align` enables both timers; the
  tick first fires two minutes after boot.  hs-uploader (ca2da9d → bd752cd) carries those rows
  in the wsprdaemon tar, never acknowledges rows of a table its build cannot map, and keeps a
  transiently failed upload queued until it goes through.  Once each station sends these rows,
  the old heartbeat (`hamsci-hb`) retires one station at a time.

- **wspr-recorder needs about 346 MB less on a 17-band station** (048a1a4 → 53a22d5).
  - Each band's ring now holds its longest decode period plus 120 s, or plus 600 s when that
    period is F15, W15 or F30, whose samples wait in the ring for a decode slot shared across
    the host.  The 600 s had applied to every band; on AC0G-B4 and AC1SN 15 of 17 bands never
    wait.  Python's allocation tracer on B4 put the 17 rings at 799 MB before the change.
  - It carries Rob's small-host work (c3f772f): a KiwiSDR band keeps 16-bit samples in its
    ring, half the memory; WAV writing converts one second at a time instead of copying whole
    slices; and four settings for small hosts, all off by default
    (`WSPR_RING_HEADROOM_SECONDS`, which now moves only the 600 s, `WSPR_DEFER_SLICE_MIN_PERIOD`,
    `WSPR_DECODE_LONG_MIN_PERIOD`, `WSPR_JT9_MAX_CONCURRENT`).  A 512 MB Pi Zero ran 18 h
    without running out of memory on it.
- **chirp-recorder's `agree` check stops failing a dechirped channel that agrees**
  (b22d957 → 5534017).  Each arrival row carries the UTC second its echo arrived in.  A
  dechirped interval opens part way into a second, so one interval's rows carry two seconds,
  and `agree` read each interval as two.  It now groups arrivals by capture interval.  AC0G-B4
  dechirped against AC0G-SIGMA raw, 2026-12-23: pass, with arrivals found again one interval
  later 72 % of the time, a median offset of 0.05 and 0.43 µs, and no slips.
- **chirp-recorder stops getting killed while radiod falls behind** (same move).  Its watchdog
  waited for a delivered interval.  On AC0G-SIGMA, 2026-12-22, radiod's FFT ran late for
  minutes, every interval was discarded, and systemd killed a working process three times.  An
  interval the source discards now counts as a sign of life, unless it dropped on a full queue,
  which means a stuck worker.  One warning and a status line report the spell.
- **hfdl-recorder asks radiod for half-precision IQ** (01d3790 → 3bef552).  F16 halves the
  bytes, and so the packets, that the receive thread handles.  On AC0G-B4 it cut that thread
  from 0.46 to 0.31 cores and cost no decodes against AC1SN on F32.  dumphfdl still reads
  32-bit complex samples.  `HFDL_IQ_ENCODING=f32` in a station's environment brings F32 back.
  Each band moves to a new SSRC once, at the first restart.

- **hf-timestd's archive stops dropping samples at its 10-minute seams** (hf-timestd
  0ea3638a → 3266ea52).  The archive laid out each chunk from the timing estimate, and that
  mapping moved a little from one chunk to the next, so a seam dropped samples or left a hole
  at a chunk's start.  On AC0G-B4, in the 24 h before the fix, 446 of 864 chunks had dropped
  samples.  Now seams follow radiod's sample counter, each chunk records `seam_label_offset_ns`,
  and the archive warns when the label drifts past 50 ms and moves the seam to match.  AC0G-B4
  has run it since 2026-12-23 15:53Z, and no chunk has dropped a sample since.
- **Stations keep the global ionosphere maps, and physics uses them as a TEC anchor**
  (hamsci-dsp 22639a2 → 40b677d, 0.21.1; hamsci-physics 0a7826b → e993d39; the same
  hf-timestd move).
  - hf-timestd fetches today's and tomorrow's CODE forecast maps every 3 h, plus the best map
    of the last three days, from the wd30 mirror first.  A failed fetch never fails the unit.
  - hamsci-physics anchors each path's dTEC on calibrated GNSS VTEC where the station has it,
    and otherwise on the map's VTEC at the path's midpoint (`ANCHORED_GIM`).  So a station
    without GNSS now gets an absolute anchor.  A new 10-minute product,
    `L2_iono_tec_check`, sets the delay model's profile TEC beside the map's.
  - hamsci-dsp fixes the IONEX parser: it honours `EXPONENT`, reads 9999 as missing, and no
    longer mirrors latitudes north to south.
  - No timing delay changes.  On wd30, wsprdaemon-server eae4d40 mirrors the CODE maps; it
    deploys by Rob's process, and until then the stations' CODE requests return 404 and skip.

- **The chirp cutover moves a station that declares its one receiver under its own id.**
  KPH2's site profile names one receiver, `KPH2`, and its codar-sounder still ran from the
  shared config.  The cutover first renames such an instance to the receiver's id, and that
  step refused: "one receiver … carries the station's own id: nothing to split".  So
  codar-sounder kept running and chirp-recorder never started.  The cutover's rename now goes
  ahead when the one receiver carries the station's id and the shared config names only that
  receiver's radiod.  A plain `smd admin instance split` still refuses it, and a second radiod
  still stops it.

- **chirp-recorder's golden tests skip while their captures are missing** (4ed6d1a).  The
  night of K3LR and W2NAF captures those tests read was deleted on 2026-12-24, and no copy
  survives.  With no `CHIRP_GOLDEN_DIR` set and the default folder gone, the eight tests now
  skip and give that reason.  A `CHIRP_GOLDEN_DIR` that names a missing folder still fails them.
  A new capture night brings them back.  Stations run no differently.
- **Twelve components move only to add a SECURITY.md:** callhash, codar-sounder,
  gpsdo-monitor, hf-tec, igmp-querier, ka9q-python, live-publisher, mag-recorder,
  meteor-scatter, sigmond-rac, station-web and superdarn-sounder.  It says how to report a
  vulnerability privately.  wspr-recorder 5d30ec1 changes only a test.  sigmond-proxmox
  12da3a5 adds the same file, and its install docs name the v3.100 image.
- **ka9q-web stays at da8a898.**  Wayne's main has moved 47 commits, through releases 2.93 and
  2.94.  They bring a new Makefile install, a changed service unit and Debian packaging.
  v3.101 leaves them out, so the release changes one thing less.  A later version takes them
  after its own canary.
- **install.sh installs libfuse3** (Rob, c78159ad and 1ca91ad4).  wspr-recorder and
  meteor-scatter can later serve their decode WAVs from their rings through a read-only FUSE
  file system, opt-in per unit; neither turns it on in v3.101.  install.sh installs only the
  library, not the fuse3 package, so no station gains the setuid fusermount3.  When no library
  package can be found or installed, install.sh warns and goes on.
- **radiod stays at the HamSCI fork's 72920d2a.**  The next version rebases the fork onto
  ka9q/main plus our open #268 and two of our branches.

### How it was proven

- The image builder passed candidate 2 (sigmond ba3e7d97, sigmond-proxmox 12da3a5) on
  2026-12-24.  Its nested test installed v3.101 from scratch, its update test carried a v3.100
  station forward and back, and a fresh Debian machine installed it from the bare-metal guide.
  sigmond's full test suite passed: 10,826 tests, no failures.
- Two stations ran the release before the bless, AC0G-SIGMA on bare metal and AC0G-B4 under
  Proxmox.  Both aligned between 23:03Z and 23:34Z on 2026-12-24.  Over the next 20 hours no
  service failed, the kernel killed nothing for want of memory, radiod logged no late FFT, and
  T6 kept timing authority.
- **The archive seams hold.**  In the 24 h before the fix, SIGMA dropped samples in 402 of 864
  chunks and left holes in 448.  In 20 h of v3.101, SIGMA and B4 did neither in 720 chunks each.
- A power cut ended the watch at 19:54Z on 2026-12-25.  B4 came back at 01:26Z with nobody
  touching it, and ran clean for the next six hours.  SIGMA's receiver stayed off the USB bus
  until Michael unplugged it and moved it to another hub at 07:30Z.
- The image builder went down in the same cut, in the middle of another test, so the nested test
  ran once more on the same image on 2026-12-26.
- Rob's tuning rests on its own tests and the four test systems.  The work carried from v3.100.2
  was proven there.

**Known faults, none new in v3.101:**

- After radiod restarts, psk-recorder can misread some channels until someone restarts it.  On
  SIGMA, 5 FT8 and FT4 channels broke on every packet for about three minutes.
- hf-timestd records the first radiod it finds on the network when its own does not answer.
  SIGMA archived a neighbouring receiver's signal under its own name for 11 hours.  Only a site
  with more than one radiod can meet this.
- A station that still holds a retired codar-sounder checkout reports itself INVALID.

## sigmond v3.100.2

### What moves, and why

- **Align's installs link what `smd install` links.**  In the v3.100 roll the chirp cutover
  found a chirp-recorder checkout nobody had installed on six stations (AB4EJ, AC1SN, UACNJ,
  KFS-MAIN, WB6CXC, W2NAF) and ran its
  `install.sh`.  That built the venv and nothing more: `/usr/local/bin/chirp-recorder` and the
  `chirp-recorder@.service` unit come from the `[[install.steps]]` links in `deploy.toml`, and
  only `smd install` made them.  The cutover then found no `chirp-recorder`, refused, and left
  codar-sounder running.  Now every install that `smd align` runs (the cutover's, and
  `--install-missing`) makes those links too, and reloads systemd when it links a unit.  A
  failed `install.sh` links nothing.
- **psk-recorder decodes with jt9's speed options** (psk-recorder 61c043e → beb241d).  The
  `jt9_decode` wrapper now passes `--fast-subtract` and `-w 2` to UberSDR's jt9, at depth 3
  as before; madpsy main has carried both since Rob's #3 and #7.  Rob measured 39 % less FT8
  CPU at depth 3 on a Ryzen 5 5560U, for one decode in 7,412.  psk-recorder sends
  `--fast-subtract` only when jt9's `--help` lists it, and sends none of the new options to a
  `jt9_decode` too old to pass them on, so a station whose wrapper has not been rebuilt keeps
  decoding as before.  The next align rebuilds the wrapper.  `decoder_fast_subtract` and
  `decoder_patience` turn them off.
- **The UberSDR decoders stay on madpsy main, 3bfa5e8, in v3.100.2.**  Rob's jt9 memory fix
  (706fe92, about 41 MB less per jt9) rides v3.101.

- **A fragment-only radiod directory no longer counts as a radiod** (ledger
  codar-status-name-radiod).  codar-sounder wrote its radiod fragment under the status name,
  so SIGMA, AC0G-ND and KPH2 each held `/etc/radio/radiod@<NAME>-status.local.conf.d` with one
  fragment and no `.conf`.  v3.100 counted that directory as a radiod instance.  `smd apply`
  and `smd component update` then enabled and started `radiod@<NAME>-status.local`, which
  exits 78 at once.  On SIGMA it restarted 983 times in 3 hours, and each try logged a false
  "RX888 lost" event.  The CPU planner also kept a pair of cores for it.  Now a directory of
  fragments alone counts as no radiod, unless a part cannot be read.  Fragments go where the
  local radiod that serves the id reads them, matching `.local` on both sides.  `smd align
  --apply` retires a phantom: it stops and disables the unit, resets its failed state and
  renames the directory `.retired-<date>`, deleting nothing.
- **chirp-recorder plans its own channels when it takes over from codar-sounder**
  (chirp-recorder 3a358008 → b22d957, Rob's change).  `config init --from-codar` used to copy
  codar-sounder's one channel per block at its single 64 kHz rate.  On AI6VN-1 the 16.15 MHz
  block sweeps 51,468 Hz, wider than 0.8 × 64 kHz, so the cutover refused the whole block and
  left codar-sounder running.  The converter now hands the transmitters to chirp-recorder's
  own planner, which gives that block 96 kHz.
- **Align keeps the kernel CPU isolation current.**  Align's CPU step rewrote the service
  drop-ins but left `/etc/default/grub.d/sigmond-cpu-isolation.cfg` alone.  While the phantom
  radiod above ran on SIGMA, the planner wrote isolcpus=4-7 into that file and into
  `grub.cfg`, though the running kernel kept 6-7; the next reboot would have isolated four
  cores.  Now the CPU step rewrites an isolation file sigmond already wrote, from the same
  plan, and runs update-grub.  It creates none where none exists.  Align runs this step only
  in bring-up, which it skips when no component besides sigmond moves; there,
  `smd admin diag cpu-affinity --apply --services` runs it by hand.

### How it was proven

- sigmond: align's install links tested against a real `deploy.toml`; full suite 10763 passed,
  with the 2 failures main already shows.
- The release branch (eight picks from main plus the list) passes the sigmond suite with the
  same failures as v3.100.1 (TUI argv tests and the COMPONENTS.md check).  chirp-recorder
  b22d957: 803 passed; one failure also fails at 3a358008, and `test_version_json` fails only
  in a detached worktree.
- The isolation fix: a new test brings an existing isolation file current and leaves grub
  untouched when none exists; 485 passed across the isolation, CPU, affinity, align and
  phantom tests on the branch.
- Canary on SIGMA, 2026-12-24.  `smd align --apply` to the candidate list moved sigmond,
  chirp-recorder and psk-recorder, and exited 0.  It retired the phantom
  (`radiod@sigma-status.local` disabled and inactive, its directory renamed
  `.retired-20261224`).  Clients run on CPUs 0-5 and 8-15; radiod@sigma kept its pid and its
  IRQs stayed on CPUs 0-1; `sdr-events.jsonl` stayed empty; jt9 runs with
  `--fast-subtract -w 2`; chirp-recorder b22d957 runs without errors.  A second align moved
  sigmond to the isolation fix but found nothing else to move, so it skipped bring-up.  Its
  CPU step, run by hand, rewrote the isolation file to 6-7 and ran update-grub, which gave
  `grub.cfg` a new timestamp.  `grub.cfg` reads only as root, and no one has yet read its
  isolcpus value.  No unit failed.

## sigmond v3.100.1

### What moves, and why

- **Station VTEC loses its bias** (hamsci-physics ec6dbf55 → 0a7826b).  Against Madrigal's
  world-wide GNSS TEC map, the VTEC from AC0G-B4 and AC0G-ND read 2.5 to 16 TECU high,
  and the error repeated each sidereal day.  Six faults caused it.  No station had the
  satellites' code biases, because the download needed an Earthdata login that none held.
  One sign in the bias chain ran backwards.  The receiver's own bias came from one epoch
  and could only push VTEC up.  The outlier cut removed only low values, the cycle-slip
  test missed single slips, and the phase leveling averaged over 100 s, not the whole arc.
  The service now fetches the satellite biases from the fleet mirror on wd30, estimates the
  receiver bias over a day so that simultaneous satellites agree, and saves it in
  `/var/lib/timestd/data/dcb/rx_dcb.json`.  Until that first estimate settles, about a day
  after the update, each row carries `dcb_corrected = false`.  `processing_version` moves to 2.0.0.
- **The IONEX download keeps only real maps** (hf-timestd d426d762 → 0ea3638a).  When the
  Earthdata login failed, CDDIS answered with its login page and HTTP 200, and the download
  saved that page under the map's name; later runs took it as already fetched.  Now the
  download keeps only gzip data, fetches a saved page again, and keeps the login across
  CDDIS's redirect to the Earthdata server.
- **Both read the fleet mirror first.**  wd30 fetches the IGS maps and the CAS bias files
  with one Earthdata login and serves them at https://wd30.wsprdaemon.org/gnss-products/.
  Stations need no login and no setting.  `IONEX_MIRROR_URL`, `GNSS_BIAS_MIRROR_URL` or
  `[gnss_vtec] bias_mirror_url` can still point elsewhere; set empty, they restore CDDIS alone.

### How it was proven

- hamsci-physics suite 610 passed; hf-timestd IONEX and Earthdata tests 36 passed;
  wsprdaemon-server suite 1838 passed.
- The wd30 mirror's first run (2026-12-23 12:35Z) fetched 13 maps and 10 bias files, all gzip.
  The bias file carries C1C-C2W for 32 GPS satellites and C2W-C2L for the 28 with L2C.
- Canary on SIGMA, 2026-12-23 23:17Z to 12-24 03:33Z (B4 held by the archive-seam bench):
  only hf-timestd and hamsci-physics moved, and radiod@sigma never restarted.
  - The new IONEX download fetched a real IGS rapid map (2026-355, gzip, 13 maps) from the
    wd30 mirror with no netrc.
  - hamsci-physics-vtec loaded the newest CAS bias file on the mirror (2026-353, 6173 entries)
    with no netrc.
  - After 4.0 h of data the service estimated the receiver bias (6.648 m, 22.2 ns) and wrote
    `rx_dcb.json`.  VTEC then read 4.7 to 5.2 TECU at 21:30 local, with `dcb_corrected = 1`.

### Known on update

- **A station loses its first 4 hours of VTEC.**  Until the receiver bias estimate lands, VTEC
  carries the whole receiver bias, and on SIGMA it read -32 to -47 TECU.  The writer refuses
  values below -5 TECU, so it stored one row in those 4 hours.  The saved `rx_dcb.json` keeps
  later restarts from losing rows again.
- The VTEC service logs `ERROR: No usable Earthdata credentials` on a station without a netrc,
  then loads the biases from the mirror anyway.  The line misleads; nothing failed.

## sigmond v3.100 — blessed 2026-12-23

### What moves, and why

- **`smd stop` and `smd start` act on all services at once.**  They used to stop or start one
  service at a time and wait for each, and on AI6VN-1 a stop took minutes because a few
  services take 15 to 40 seconds to exit.  Now one systemctl call covers all the clients, so a
  stop takes about as long as the slowest service.  radiod still stops last and starts first.
  `--serial` gives the old one-at-a-time behaviour.
- **`smd stop` no longer leaves a forgotten instance running.**  On AI6VN-1 and KJ6MKI an old
  HFDL recorder, left over from a November rename, ran beside the configured one, and `smd stop`
  skipped it without a word.  A stop of everything now stops any such instance that is running
  and names the command that removes it for good.  A stop of named components is unchanged.
- **The storage ledger checks every 10 minutes, at second 40, not every 2 minutes.**  At the
  top of each minute the decoders, hf-timestd's metrology and radiod's FFT all peak together
  (W2NAF, 2026-12-20), and the storage pass added its disk walks to that peak.  Disks fill over
  hours, so a 10-minute pace misses nothing.  `sigmond-storage.timer` now fires at `*:0/10:40`
  with at most 10 s of random delay and `AccuracySec=1s`, so it never drifts back onto :00.
- **The UberSDR decoders build from madpsy's main again, at 3bfa5e8.**  Since 2026-11-25 they
  built from Rob's fork (668cfd2), which added the carrier recording wspr-recorder keeps.  madpsy
  has since merged that work, so 3bfa5e8 holds all of it, plus `jt9 -s` honouring `--nn`, the
  JTTY receiver and the browser builds.  The decoders our clients run (WSPR, FST4W, FT8, FT4,
  MSK144) gain no new behaviour.  The next align repoints each checkout to madpsy and rebuilds.
  madpsy holds 668cfd2 on no branch, so when an older release list names it, the build fetches
  it by sha, which GitHub serves from madpsy's URL.
- **chirp-recorder replaces codar-sounder.**  codar-sounder retires (Michael, 2026-12-21), and a
  fresh bring-up installs chirp-recorder in its place.  On a station that runs codar-sounder,
  `smd align --apply` installs chirp-recorder, converts each codar receiver's channels into a
  chirp-recorder config, starts it, and then stops codar-sounder.  A receiver whose channels
  chirp-recorder cannot all take keeps codar-sounder running on every channel, and align exits 1
  there until someone frees capacity or edits the codar config: no receiver loses a channel in
  the switch.  A station whose codar-sounder still runs unsplit, or whose reporter id differs
  from the instance key, stays as it is too, and align names it.  chirp-recorder records the raw
  chirp; radiod's dechirp gets turned on per receiver later.  `smd remove codar-sounder` now
  stops it and deletes nothing, because the cutover reads its config and its record.  Two costs:
  codar rows not yet uploaded when it retires stay in `sink.db` for good, and `smd align` without
  `--apply` shows chirp-recorder's install but not the conversion that follows.
- **A channel tuned above about 85 MHz now switches the RX888 to its VHF tuner.**  This comes
  from upstream radiod (840afc85), not from sigmond.  It drops every HF channel on the station.
  No client tunes there; a person tuning ka9q-web by hand could.  `docs/operator/do-not-touch.md`
  says so.
- **`smd align --verify` checks loss.**  It now fails when the machine lost data since the
  alignment and nobody noted the event, and when the machine keeps no integrity record at all.
  It also fails when some minute went uncounted: the sampler wrote no row for it, or a stage
  the machine plays could not count.  It judges those minutes from the first counted minute
  after the alignment, and no further back than 24 hours.  An event that began before the
  alignment and ran past it counts.  `--loss report` prints the line and leaves the exit
  alone, for a fleet roll.  Note an event with `smd doctor loss --note`.
- **Every machine now counts its own loss, client-only machines included.**  The integrity
  sampler used to run only where a radiod ran.  Its unit no longer carries that condition, so
  it runs each minute on every machine and writes a row naming the machine's role: receiver,
  client, both, or none.  sigmond's `install.sh` copies every sigmond unit to
  `/etc/systemd/system` and reloads systemd.  This release changes `install.sh`, so the
  align to v3.100 runs it, and the new unit takes effect at the sampler's next minute.
- **Loss gets counted stage by stage, each with its likely causes.**  On a receiver the
  sampler counts the USB transfers from the RX888, radiod's FFT and radiod's sending.  On a
  client machine it counts the wire (reassembly failures, UDP and network-card drops) and each
  client's receive queue.  Any counter that moves makes an event.  No floor lets a small loss
  pass.  Each event names the causes whose evidence moved in the same minute, such as memory
  compaction or busy client CPUs at their clock cap.  A cause appears only on the stages it
  can explain, and "unknown" stays visible when nothing fits.  Nothing corrects anything; the
  record only reports.  The client stage waits for v3.101: until each client writes its own
  gap count, the rows list it as "not counted", and the verdicts let it pass.
- **Integrity now joins the fleet headline.**  Any loss event in the hour turns the
  heartbeat's integrity block INVALID, and the headline with it.  A stage the machine plays
  that could not count turns the block INDETERMINATE.  The block judges only the stages the
  machine's role plays.  A machine whose role reads "none" shows n/a, unless the hour holds an
  event; then the block judges it.
- **Expect one uncounted minute after a reboot or a long outage.**  The counters count
  change from one minute to the next.  After a reboot, or a gap over 10 minutes, the first
  minute has nothing to compare against, so its stages read "not counted".  The heartbeat
  reads INDETERMINATE for that minute.  `smd doctor` exits 1 until its 24-hour window has
  passed the uncounted minute, and a note cannot clear it.  `smd align --verify` judges
  coverage from the first counted minute after the alignment, at most 24 hours back: a reboot
  at the align costs nothing, and one later fails the verify for the next 24 hours.
- **`smd doctor loss` shows the machine's loss.**  It lists the last 24 hours by stage, with
  amounts, causes and notes; `--hours N` or `--since 2026-12-19T21:30Z` picks another window.
  It exits 1 on an event without a note, on a minute the sampler did not count, and on a
  sampler whose newest row has gone stale.  `smd doctor loss --note <id> "<text>"` records
  what you learned about an event.  A note documents the loss.  It never excuses it: the
  event still counts in every verdict.  `smd` refuses a blank note.
- **The full `smd doctor` run now exits 1 on loss nobody noted.**  The loss section follows
  the deploy findings, and `smd fleet doctor` shows a `loss:` line for each station with
  events that lack a note.
- **Each hour the sampler records what the machine gets asked to carry and what it has.**  A
  `demand` row lists the streams in and out and each client's measured cost; a `supply` row
  lists CPUs, clock cap, memory, links and the hour's headroom.  `smd doctor loss` prints both,
  with the reserve limits from `docs/HOST-CAPACITY-PLANNING.md`.
- **The fleet board can join a stream's two ends.**  When a receiving machine loses packets
  while the machine sending that stream logged send-buffer drops, the board marks the
  receiver's event `sender_buffer (joined)`.  The board shows this once Rob deploys the board
  change to wd30.

### How it was proven

- The test suite covers the sampler's counters, events and causes, the hourly demand and
  supply rows, the heartbeat block, `smd doctor loss`, `smd align --verify` and the board's
  join, each against recorded `/proc` text and hand-built rows.
- The image builder passed candidate 7 (sigmond f4921792, sigmond-proxmox f024f1e) on
  2026-12-22.  Its nested test installed v3.100 from scratch.  Its update test carried a v3.99
  station forward and back; adopt named live-publisher as new and ubersdr_wsprd as moved.  A
  fresh Debian machine installed it from the bare-metal guide.  Six earlier candidates each
  stopped on a fault the ladder found, and each fault got fixed before the next.
- AC0G-ND aligned to the candidate at 19:37-19:43Z on 2026-12-22.  Align split the station's
  codar-sounder, converted it to chirp-recorder and stopped codar-sounder.  Over the next 24 h
  ND's chirp-recorder never restarted, and `smd align --verify` passed: no gaps, no upload
  backlog, no loss since the alignment.
- SIGMA ran the release from 2026-12-21 22:38Z, re-aligned to candidate 7 at 19:47Z on
  2026-12-22.  Its `smd align --verify` failed on loss.  radiod overwrote 50,642 FFT blocks in
  11 minutes, all between 22:30Z on 12-22 and 02:07Z on 12-23; three of those stalls ran past
  600 blocks, several seconds each.  In the same hours the watchdog killed SIGMA's
  chirp-recorder three times (22:42Z, 22:45Z, 02:07Z).  The kernel also dropped 475
  bursts of packets for Michael's desktop session.  SIGMA serves as Michael's desktop too, and
  it runs THP `always` (v3.101 moves it to `madvise`).  We read the stalls as the whole host
  stalling under the desktop's load, not as a fault in v3.100, but have not proven it.  Each of
  SIGMA's 531 loss events carries that note.  radiod overwrote nothing in the 16 h after 02:07Z.
- **A known fault ships:** chirp-recorder can hang with its main thread waiting on a lock.
  Its watchdog restarts it within 3 minutes, so the raw chirp record loses those minutes.  The
  hang may come from the host stalls above.  The fix rides v3.101.

---

## sigmond v3.99.1 — blessed 2026-12-20

### What moves, and why

- **radiod's memory can no longer be moved out from under it.**  To build huge pages for the
  Python clients, the kernel migrates memory, and now and then it migrated the buffer radiod
  was receiving RX888 samples into.  radiod's reader then waited, and its FFT input stalled for
  20 to 125 ms, about once an hour on KJ6MKI and also on AI6VN-1.  radiod now locks its memory
  (ka9q-radio `radiod-mlock`); a new drop-in, `55-sigmond-memlock.conf`, lifts the memory-lock
  limit it needs; and `99-sigmond-compaction.conf` plus `sigmond-thp.conf` stop the kernel
  moving locked memory and compacting in the background.  `smd align` installs all three and
  restarts radiod with the new build; `smd doctor` reports any setting not in force and any
  radiod running unlocked.  Proxmox hosts are left alone: their guests' memory is already locked.
- **ka9q-python names the new radiod** (8aad914): its compatibility pin moves to 7f469ed3.
  radiod's headers did not change, so the Python clients decode exactly as before.  Without
  the move, `smd doctor` would warn on every radiod station, and an install without a named
  version would build the old radiod.
- **The storage trim never deletes held GRAPE data** (hf-timestd 6e551f7f).  The trim treated
  any directory it did not know as data it could rebuild.  On KC4AAA-2 on 12-18 it deleted ten
  packaged GRAPE days set aside by hand, whose raw data was already gone.  The same fate awaited
  the packages `smd sink upload` parks in `upload-held/`; five stations hold 20 such days now.
  A file in a `GRAPE@` package directory, or under a directory holding a `.hold` file, now
  stays until a person removes it.
- **An exception to the point-release rules.**  A point release may not move ka9q-radio or
  change sigmond's own code; this one does both, by Michael's decision, because radiod lost
  samples.  `bless-point.sh --exception "<reason>"` allows it for this release alone and
  writes the reason into the Release notes.

### How it was proven

- Test shim with the same lock and settings on KJ6MKI, AI6VN-1, KPH1 and KPH2, 12 h
  (2026-12-19 00:18-12:46Z): zero reader stalls, zero sample loss.  Before, KJ6MKI stalled
  19 times in 19.5 h.
- The release build on AC0G-B4 and SIGMA, 24 h (aligned 2026-12-19 20:22-20:23Z, checked
  2026-12-20 20:27Z).  On both: `smd align --verify` passed; no failed units; radiod never
  restarted; radiod held its memory locked (5.2 GB on SIGMA, 4.5 GB on B4) and the kernel
  settings stayed in force, with `smd doctor` reporting nothing about them.  radiod's
  per-minute FFT check overwrote 0 blocks in 1,440 minutes on each, worst lag 0.80 of 3.8
  blocks; no USB failures, no zero-filled samples.  The hourly gap count read 0 in every hour
  after the align on both.  At the align on B4, a file in an `upload-held/` GRAPE
  package listed as pinned for the trim.

---

## sigmond v3.99 — blessed 2026-12-19

### What moves, and why

- **Background jobs no longer crowd out the recorders.**  The snapshot, heartbeat and
  storage jobs now run only on CPU that nothing else wants, and the HFDL recorder gets five
  times the normal share.  At equal shares, AC0G-B4 lost packets when these jobs met a burst of
  decoding.  Set by hand there on 2026-12-16, these priorities brought the loss to zero.
  `smd align` installs them; nothing restarts.
- **A disk too small for two days of raw no longer fills.**  At 95% full, with nothing older
  left, the storage ledger asks hf-timestd for yesterday's oldest hours, only as many as
  needed, and raises a critical alarm.  Today's data stays.
- **ka9q-web 2.91** (nginx and socket activation, libonion dropped; source
  `wa2n-code/ka9q-web`).  nginx serves the page and a systemd socket per radiod starts one
  worker per browser.
- **nginx is a new dependency.**  `smd install ka9q-web` installs it when it is missing.  The
  default nginx site is removed only when smd installed nginx.  Uninstall removes the package
  only in that case too.
- **The pages stay on the same ports** (8081 first).  Each page keeps the port its env file
  holds; only a new radiod's page gets a new one.  At most 5 browsers per page; a sixth sees
  the page's "server not accepting new connections" popup.
- **The upstream nginx blacklist include is not used.**  Its list is specific to the upstream
  site; sigmond writes its own nginx site without it.
- **A radiod-only host never gets nginx.**  It builds the ka9q-web binary, but installs no
  nginx, no sockets and no page, unless it already serves one.
- **`smd align` migrates existing stations** from the old resident ka9q-web, and retries on every
  run until it succeeds.  Old unit files stay on disk, disabled, until uninstall.
- **`smd stop ka9q-web` never stops nginx**; it acts on the sockets.
- **A leftover onion checkout shows as a stray.**
- **radiod counts the input blocks it overwrites before reading them** ("garbled" blocks).
  Each one corrupts about 20 ms on every channel, and until now nothing reported it.
  `smd status` shows the last 24 hours, and the hourly integrity check calls an hour with any
  garbled block invalid.  A radiod without the counter reads "does not report" or "?", never 0.
- **New hosts cap the decoders' memory traffic** on AMD CPUs that sigmond has no measured
  entry for, so decoding cannot starve radiod.  `pm-align` adds the cap to existing Proxmox
  hosts; create `/etc/sigmond-appliance/no-decoder-cap` to keep a host without one.
- **Bare-OS installs now add CPU isolation to the kernel boot line** (reboot to take effect).
  Set `write_kernel_isolation = false` under `[cpu_affinity]` to opt out.
- **A Zen 3 laptop CPU with any radiod at 129.6 Msps runs at 3200/1400 MHz,** no longer
  2000/1600.  At 2000 MHz, KJ6MKI's radiod fell behind once and never caught up.  A
  station's own `[cpu_freq]` values still win.
- **The spot database no longer locks its writers out during the 15-minute trim.**  The trim
  finds its rows first, then deletes them 500 at a time.
- **Each clock pair carries its own receive time** (ka9q-python 3.32.0, hamsci-dsp 0.20.0),
  and each radiod gets its own multicast group.  A station with two radiods, such as KFS-NW
  and KFS-OMNI, no longer mixes their clocks.  hf-timestd reads the pair's age and its wrap.
- **Recorders follow a radiod restart.**  psk-recorder, wspr-recorder and meteor-scatter take
  the new radiod's clock when it comes back.  Before, a recorder that outlived a restart kept
  the old clock: KJ6MKI stamped 218 spots 4 h 13 m ahead.
- **hf-timestd carries T3 automatic admission** and reports chain delay in its snapshot.
- **hf-tec arrives as code only.**  No station installs it until Michael says so.

### How it was proven

The rig built the release from sigmond c652764 (image repo 1f982c2,
`sigmond-v3.99-20261218-release.img`, sha256 c5037e70).  Three faults stopped earlier
candidates.  The update test from v3.98 tripped twice over onion, which v3.99 retires: first
the drift check, then the manifest adopt and restore.  The bare-metal test then failed to
build ka9q-web 2.91 on a fresh host without an RX888, for lack of its build libraries.
Each fix went onto main, and the ladder started again.  Its final run passed every step by
11:49Z on 12-18: the golden VM, the image, the nested test, the update test from v3.98 and
the bare-metal test.  The sigmond suite passed 10,507 tests.

Two stations ran the release before the bless.  AC0G-SIGMA (bare metal) finished its align
at 12:10Z on 12-18 and ran for 27 hours.  AC0G-B4 (Proxmox, host included) finished at
19:35Z and ran for 20 hours; Michael chose to bless then, four hours short of the planned
day.  On each, align moved 17 components, installed one, rebuilt three, refused none and
restarted radiod once.  Since then neither radiod restarted, no unit failed, and uploads
left no backlog.  B4 lost no process to the out-of-memory killer.  The hourly gap count
on B4 fell from 237 events in the 187 hours before the align to 8 in the 20 hours after.

**Faults that remain:**
- The storage trim can delete GRAPE packages held outside `upload/`, including those
  `smd sink upload` parks in `upload-held/`.  It did so on KC4AAA-2 on 12-18.  The fix
  (hf-timestd 6e551f7f) ships in v3.99.1.
- Memory compaction can stall radiod's RX888 reader and lose samples.  The fix (radiod
  locks its memory, ka9q-radio 7f469ed3, with host settings from sigmond) ships in v3.99.1.
- `smd align` exits 1 when a unit from an earlier restart stays stopped on purpose.  Fixed on
  main (5d87cc7); it waits for v3.100.
- `smd align` can leave a component off its pin after a reconfigure.  Seen on DASI-014; the
  cause remains open.

---

## sigmond v3.98 — blessed 2026-12-17

### What moves, and why

- **radiod counts the RX888's own losses** (ka9q-radio c2495311, HamSCI fork; ka9q-python
  04295e6 pins it).  Each minute's rate line now ends with `; FX3 PIB errors +N`, the FX3
  firmware's overflow count, and `; FX3 DMA <ppm> ppm`, the FX3's own sample rate.  When our
  rate runs low while the FX3's holds, samples went missing on the host; when both run low,
  inside the RX888.  The line takes fixed-width fields.  Only `rx888.c` changed.  sigmond must
  reach a station before this radiod does, or the integrity sampler stops matching the line.
- **radiod's fleet build continues v3.97's line** (ka9q-radio c2495311).  Each fleet build
  starts again from upstream, so v3.98's shared no history with v3.97's, and
  `smd align` refused it as "diverged from the pin" and restarted nothing.  One commit now
  joins the two.  It changes no code.
- **The queue trim never deletes a spot that has not been uploaded** (sigmond 57d62e4).  It
  deleted by age alone, and KC4AAA-2 lost five hours of FT spots in a satellite gap on 10
  December.  Now a row goes only after every upload that needs it has sent it.  The queue is
  held to 2 GB (`SINK_MAX_MB`), about a day of outage on a busy station.  Past that, sent rows
  go first, then the oldest unsent, and `smd doctor` reports it for seven days.
- **The heartbeat starts its Python with one math thread** (sigmond 1c51956), which saves about
  a tenth of its CPU time on B4.
- **The offset judge ages each radiod time reading** (hf-timestd e74bed92).  The judge took a
  status pair as fresh however long ago it arrived.  On a radiod with no static channels,
  pairs arrive only with the client's 30 s keepalive, so the judge saw a 0-30 s sawtooth and
  called it an error in radiod's clock (Firebat, +19.97 s).  Every pair now carries the age
  measured when it was received, and a pair older than 45 s is skipped.  The same fault had
  come back about eight times since August.
- **Clients use the A0 coast** (hamsci-dsp 0.19.0, hf-timestd, and coast labels in hfdl,
  codar and wspr recorders).  A station that loses its timing reference keeps labelling on
  the last measured rate, with an uncertainty U that grows at twice that rate, and says
  "coast".  hf-timestd also falls back to the fleet copy of the IRI indices, and its core
  recorder now stops within its timeout.
- **Align and apply restore the 64 MiB socket-buffer ceiling** (sigmond).  Older hf-timestd
  installs wrote `/etc/sysctl.d/99-timestd.conf` at 16 MiB.  It sorts after sigmond's
  `99-sigmond-multicast.conf`, so it won, and seven stations still capped every UDP receive
  buffer at 16 MiB (W0WWV: 4.6M receive-buffer errors).  hf-timestd f6872a80 renamed the file
  `60-timestd.conf`, but only its installer made the move, and updates never rerun it.  Now
  `smd align --apply` and `smd apply` move the file as that installer does, rewrite sigmond's
  own file when it differs, run `sysctl --system`, and log rmem_max before and after.  They
  restart nothing.  The dry run says what it would do.  sigmond's file now also sets
  rmem_default to 8 MiB.  Without that, ka9q-radio's `98-sockbuf.conf` (5 MiB) won
  rmem_default once the hf-timestd file moved (AC0G-B4).  Another file that lowers either
  value after sigmond's draws a warning and stays as it stands.  `smd doctor` reports
  `rmem-low` or `rmem-default-low` and names the file that wins.
- **The integrity monitor weighs its rulers and records load** (sigmond).  The radiod-side
  check decides alone only where the FX3 counts; each hour carries per-core busy, steal,
  memory, pressure, UDP receive errors, radiod CPU, channels and clients.
- **Clients follow a moved or re-wizarded station** (`smd config reconcile`, and
  sigmond-proxmox 42c2dc9's location check).  Each client declares its identity fields, and
  the wizard renames a preloaded radiod.
- **radiod waits for its RX888 at boot.**  radiod started before the card enumerated, failed
  once, and logged a false "RX888 lost" episode on every boot.  A new drop-in,
  `20-sigmond-rx888-wait.conf`, has radiod wait up to 30 s for the card its config names
  (by serial when set).  An instance with another front end does not wait, and radiod
  starts anyway on a timeout.  `smd align --apply` and `smd apply` now install radiod's
  drop-ins and their helpers on existing stations.  sdr-event also counts radiod's
  exit 78 just after boot as the firmware race, not a loss.
- **chirp-recorder** (c41b407): admission waits instead of respawning every 5 s and ignores
  idle jobs; one BLAS thread per process (B4: 2.06 to 1.09 cores); FFTs through FFTW in
  single precision with the sweep FFT computed once per interval (detector about 4.8x less
  CPU; on B4 the dropped intervals, 623 on 12-15, went to none).  A transmitter without a
  measured TDMA offset runs no physics.
- **sdr-recover** cycles the card's own hub port, both halves, and clears a stuck
  port-disable (uhubctl sets it on power-off).  **align** refuses to start a client whose
  installer never ran.  **mag-recorder** exits cleanly on a second upload run.
  **hfdl-recorder** ships squitter rows, and hs-uploader 0d11919 carries them.

### How it was proven

The rig built four candidates.  Candidate 1 stopped when the socket-buffer fault came to
light.  Candidate 2 failed the nested test: a station with no RX888 kept the template
callsign and grid.  Candidate 3 failed the update test: `smd align` refused the radiod pin
as diverged and restarted nothing.  Candidate 4 (sigmond 00106c5, image repo 42c2dc9,
`sigmond-v3.98-20261216-release.img`) passed the whole ladder by 06:55Z on 12-16: the
golden VM, the image, the nested test, the update test from v3.97 and the bare-metal test.
The sigmond suite passed 10,219 tests.

Two stations ran candidate 4 before the bless.  AC0G-SIGMA (bare metal) finished its align
at 07:36Z on 12-16 and ran for 28 hours.  AC0G-B4 (Proxmox) finished at 15:56Z and ran for
20 hours; Michael chose to bless then, four hours short of the planned day.  On both, align
moved 16 components, installed one, refused none and restarted radiod once.  Since then
neither radiod restarted, the RX888s lost no USB transfer, and no process ran out of
memory.  FT8, FT4, WSPR and FST4W spots from both kept arriving at the server.

SIGMA's align took 38 minutes and made the station hard to reach.  v3.98 did not cause
that: 10,415 dead desktop crash-helper units slowed every systemd reload, and align asks
for more than fifty.

**Faults that remain:**

- When a recorder has held one clock pair for 24 h 51 m, its labels fall 49.7 hours back
  for up to a minute, until it takes a new pair.  The fix waits for v3.99.
- B4's decoders still find the spot database locked, about 76 times in 20 hours.  They did
  before v3.98 too.  The fix waits for v3.99.
- `timestd-iri-update` fails while its upstream servers do not answer, as it did before.
- The offset judge still reports radiod's clock about 15 ms behind on both stations, as it
  did under v3.97.  It corrects the labels.
- chirp-recorder's watchdog restarted it once on SIGMA, as it had once under v3.97.

---

## sigmond v3.97 — blessed 2026-12-14

### What moves, and why

- **ka9q-radio builds from the HamSCI fork** (`[client.ka9q-radio]` repo HamSCI/ka9q-radio,
  `replaces` ka9q/ka9q-radio, so `smd align` repoints old clones).  The pin, 3eb5c76b, holds
  Phil's main at d6fde79d, his linear AGC rewrite included, plus our open PRs #267 (input count
  in step with the A/D, losses reported), #268 (TS-1 pilot detector, anchor pair), #303 (sweep
  dechirp channels), #304 (a lagging channel keeps its RTP time) and #318 (spectrum threads
  below the demods).  Every station rebuilds and restarts radiod.  We return to Phil's repo
  once he merges them.
- **ka9q-python 6aa9fec:** pilot decode, a fix that kept later status fields from being read
  after a pilot battery, and the compat pin resolved against the fork.
- **Standard timing fields** (hf-timestd 98aa9ff3, hamsci-dsp 0.18.0): authority.json
  publishes U, the expanded uncertainty at k = 2, with the time source, clock state, method,
  frequency source and provenance, and where the floor comes from (`chain-delay`,
  `chain-model`, `placeholder`, `method`).  The heartbeat's timing label and the fleet board's
  timing cell show U.  A T6 station without a chain record carries a 100 ns placeholder.
- **The station report v2 and sample integrity** (sigmond): the drift report's schema 2, the
  station designator, a per-minute integrity sampler, and the heartbeat's `integrity` block,
  which names the counter behind any INVALID hour.  `integrity` stays out of the rollup.
- **Uploads:** hs-uploader 726514a ships psk rows from a window with no WSPR rows.
- **Recorders:** chirp-recorder a0b8d9d (scout step 1, 192 kS/s cost row), hfdl-recorder
  481191b (fine-timing fit, library and replay tools; the live path unchanged),
  wspr-recorder 4ea7983, meteor-scatter 4b72103, gpsdo-monitor 49a787c (a lone GPSDO governs
  the host's only radiod), sigmond-proxmox 299efa4.


### Stations on a point release

- **The `smd align` dry run says what the apply will do with a point release.**  v3.96's
  apply moves a station forward when the sigmond commits it carries past the pin change
  `release/components.toml` alone, but the dry run still printed `diverged (a/b)` from
  GitHub's commit counts.  The dry run now asks GitHub which files those commits changed.
  When the release list stands alone, it prints `behind by <n>` with the note that the
  move folds in the point release, and the drift report counts the move as forward.
  Any other change, or no answer from GitHub, still reads `diverged`.
- **The dry run counts the commits of a big move.**  GitHub's compare reply carries every
  changed file's patch, and sigmond reads at most 1 MiB of a reply.  For a big move the
  reply ran past that, and the dry run printed `distance unknown`.  The counts come first
  in the reply, so the dry run now reads them from what arrived and prints `files ?` for
  the file count the cut lost.  A v3.95.7 station looking at v3.96 met this: 148 files
  made a 1.13 MB reply.


### What the canary caught

- **`smd align` reaches a pin on a branch an old clone never fetched.**  AC0G-B4's
  ka9q-radio checkout came from a `--depth 1` clone, which git makes single-branch.
  Unshallowing it left the clone fetching `main` alone, and the v3.97 pin lives on the
  fork's `fleet-v397` branch, so align refused ka9q-radio "ancestry unknown".  Any
  station installed that way would have refused v3.97.  When git cannot answer the
  ancestry after the fetch, align now sets the clone to fetch every branch of origin and
  fetches once more (sigmond 1276da6).  The rig's images clone in full, so its update
  test could not see this.
- **U reaches the fleet board.**  authority.json published U, but the heartbeat's reader
  copied a fixed list of keys and dropped the five new timing fields, so every timing
  cell read "T6 · A1" with no U.  The reader now carries them (sigmond 505a757).
- **COMPONENTS.md names the v3.97 pins.**  Writing the release list left that table on
  the v3.96 pins, and its docs test failed in candidate 1.
- **A heartbeat survives a NaN uncertainty.**  A non-finite U crashed the heartbeat's
  label, and 999.6 ns printed as "1000 ns".  The label now picks its unit after rounding
  and leaves out a U that is not a number (sigmond c637c65).
- **`smd admin chirp convert` fences chirp-recorder and prices it honestly.**  On B4 it
  started chirp-recorder with no CPU drop-in, so it ran on radiod's fenced cores, and its
  capacity check ran outside the unit's memory limit, so it admitted a channel the unit
  then refused.  Convert now pins the unit before it starts it and checks capacity under
  the unit's own `MemoryMax` (sigmond bd5f2ba, 89cb62c).
- **Bring-up fences the services it brings in.**  `smd align` now writes the CPU drop-ins
  for services it adds, so none lands on radiod's cores (sigmond 0c4bd30).

### How it was proven

The rig built four candidates.  Candidate 1 (sigmond f0a225b) passed the whole ladder on
2026-12-13: the golden VM, the image, the nested test, the update test from v3.96 and the
bare-metal test.  The canary then found the faults above; candidates 2 and 3 carried the
first fixes, and candidate 4 (sigmond 0c4bd30) the last four.  Candidate 4
(`sigmond-v3.97-20261214-release.img`, image repo 299efa4) passed the whole ladder again
by 13:23Z on 12-14.  The sigmond suite passed 9,969 tests.

AC0G-B4 (Proxmox) and AC0G-SIGMA (bare metal) aligned to candidate 1 at about 20:05Z and
20:25Z on 12-13.  Both dropped the 12-07 fleet-spectrum test build first, so align rebuilt
radiod from the fork and restarted it once.  B4 needed the two refusals above cleared by
hand; SIGMA moved in one pass.  Both moved to candidate 3 at about 00:45Z and to
candidate 4 at about 13:30Z on 12-14; only sigmond changed each time.  The board showed U
from candidate 3 on: B4 "T6 · A1 · U 7.2 µs".

The watch was not clean at first, and v3.97 did not cause it.  From 22:15Z on 12-13, B4's
RX888 stream stopped every 1 to 10 minutes, and SIGMA stalled with it in bursts.  The
shared bursts came from the site: B4's SDR recovery power-cycled a USB hub that also
carried the TS-1 reference generator, so every RX888 locked to the TS-1 lost its clock.
Michael moved the TS-1 and the GPSDO to an externally powered hub and put B4's RX888
behind a switch that cuts only its own power, at 10:45Z on 12-14.  In the three hours from
then to the bless, neither station's radiod stopped once.  Michael chose to bless on that
window rather than wait out a full day.  Units stayed stable, the timing
authority stayed fresh, heartbeats arrived, and no OOM kill occurred on either station.

---

## sigmond v3.96.1 — a point release of v3.96

Follows v3.96: its pins stay, and two move.  No new image; a station takes it
with `smd align`.

### WSPR keeps the first cycle after a start

- **wspr-recorder cf9cfaa → 045a73f.**  When wspr-recorder starts, or lines a
  band up again after a stream break, it picks the first two-minute cycle to
  record from the band's anchor sample.  It rounded that time up to the next
  even minute.  radiod's mapping reads the anchor a few milliseconds either
  side of the minute it was meant to start, so on about half the bands the
  anchor read 1 ms or more past the minute and the band skipped that cycle,
  with no log line.  Every start and every re-sync lost it.  On WB7ABP
  (2026-12-08) all 17 bands lined up at 01:46:00Z, and only 2 wrote the 01:46
  cycle.
- Now a cycle that began up to `WSPR_FIRST_SLOT_TOL_SEC` (1.0 s) before the
  anchor counts, and its window starts at the anchor.  A cycle further back is
  still skipped.
- The move also brings d25d01e, which can decode WSPR-15 (W15) on 2200 m for
  G3ZIL (sigmond#118).  No station runs W15 until its config names the mode.

### hs-uploader knows WSPR-15

- **hs-uploader 4f9c23e → f33ff05.**  hs-uploader learns the W15 mode (900 s,
  code 15 on wsprnet and wsprdaemon), so a W15 spot from wspr-recorder uploads.
  It changes nothing for any other mode.

### How it was proven

wspr-recorder at 045a73f, with callhash, hamsci-dsp and ka9q-python at their
v3.96 pins: 922 passed, 1 failed.  The failure,
`test_contract.py::TimingAuthorityAppliedFromRuntimeState::test_fresh_state_file_is_reported_verbatim`,
fails the same way at cf9cfaa, the v3.96 pin, on the devbox.  The new
`tests/test_first_slot_jitter.py` holds anchors from 3 ms early to 0.2 s late
to the first even minute; the three late ones failed before the fix.
hs-uploader at f33ff05: 1310 passed, 5 skipped.  sigmond's own commit does not
change.  No station has run this candidate yet.  The canary line on the
Release page will record the stations.

---

## sigmond v3.96 — blessed 2026-12-06

### Units that change owners

- **`smd align` moves a unit from one component to another.**  A component now
  declares a unit it took over, under `[[systemd.moves]]` in its `deploy.toml`
  (CLIENT-CONTRACT §5.6).  v3.96 carries three moves.  `timestd-vtec.service` becomes
  `hamsci-physics-vtec.service`.  `hamsci-physics-ionex-download.timer` becomes
  `timestd-ionex-download.timer`, and `hamsci-physics-iri-update.timer` becomes
  `timestd-iri-update.timer`.  Align runs the new owner's adoption command, stops
  and disables the old unit, then enables the new one and starts it if the old one
  ran.  Two copies never run.  When topology disables the new owner, align leaves
  the old unit running, and the drift report faults it with the fix
  `smd enable <owner>`.  A move that fails holds the restarts back.
- **`sigmond-site-timing` wires a trusted GNSS stream into hamsci-physics.**  It writes
  `/etc/hamsci-physics/gnss-vtec.toml` and restarts `hamsci-physics-vtec`.  A station
  counts as wired when that file enables VTEC with a real host or a real `device`, so a
  USB receiver (N8UR) is never scanned for or rewritten.  The three new units
  (`hamsci-physics-vtec`, `timestd-ionex-download`, `timestd-iri-update`) stay off
  radiod's cores.
- **`smd align` starts a new service hf-timestd's profile runs.**  v3.96 gives the
  authority manager its own unit, `timestd-authority-manager.service`.  On AC0G-B4,
  align linked it and left it stopped, and the authority went stale for about 7
  minutes until `hf-timestd profile set full`.  Align now enables such a service, one
  the profile runs and nothing ever enabled (`systemctl is-enabled` reads `linked`),
  and starts it after the restarts, once fusion runs the code that no longer hosts the
  authority.  A service the profile leaves off, or one an operator disabled, stays as
  it is.  The dry run names it: `would enable and start <unit> (hf-timestd)`.
- **`smd admin instance add` orders the new instance after `lan.target`.**  The
  installer writes `10-smd-lan-order.conf` only for the units that exist at install
  time, so an instance added later, such as the Geminids F32 variants, could start
  before a LAN that carries multicast and record nothing while it looked healthy.
  The add, with or without `--variant`, now writes the drop-in for a client that
  talks to radiod.
- **`smd align` retires a sigmond unit the release no longer ships.**  v3.96 replaced
  `sigmond-t6-stuck-watchdog` with `sigmond-recorder-watchdog`.  Align stops and
  disables the old timer and service, moves both unit files to
  `/var/lib/sigmond/unit-moves/`, removes the `/usr/local/sbin` link and reloads
  systemd.  The dry run names it: `would retire sigmond-t6-stuck-watchdog.timer,
  sigmond-t6-stuck-watchdog.service (sigmond)`.  A test now fails when a commit
  deletes a unit from `systemd/` without adding it to the retire list.
- **The drift report faults an enabled sigmond unit whose program is missing.**  On
  AC0G-B2, v3.95's align copied `sigmond-t6-stuck-watchdog`'s units back and enabled
  the timer, but only install.sh links the program.  The service then failed every
  five minutes (203/EXEC), and the report said nothing.  The fault now names the fix:
  the `ln -sf` install.sh would run, `bash install.sh` when the checkout has no such
  program, or `systemctl disable --now <unit>` for a unit this sigmond no longer ships.
- **The storage trim keeps three days of the HFDL probe rows.**  The three `sigmondb`
  tables `hfdl_frame`, `hfdl_heard` and `hfdl_listen` take about 300,000 rows a day on
  a station, and the trim now bounds them at 3 days (`HFDL_PROBE_RETENTION_MIN` sets it).  The trim keys on queue time, so a pipeline
  that has not shipped its rows within three days loses them.

### Timing and decoders

- **hf-timestd tunes the TS-1 pilot from radiod's own sample rate.**  Before, it read a
  stored `frequency_hz`, so a radiod moved from 129.6 to 64.8 Msps listened on the wrong
  alias and T6 never locked.  The recorder now derives the pilot's alias from radiod's
  `INPUT_SAMPRATE`, logs the frequency it chose, and sets aside a chain-delay record
  learned at another rate.  On AC0G-B4 it relocked at 64.8 Msps on 12-02 and again at
  129.6 Msps on 12-04, and relearned the chain delay each time.
- **`smd align` rebuilds a stale `jt9_decode` wrapper.**  sigmond built the wrapper only
  inside the WSJT-X decoder build, which a station on the UberSDR decoders rarely runs,
  so seven psk stations kept a wrapper from before 11-16 and no report noticed.  Align
  now compares the installed wrapper's source hash with psk-recorder's vendored source,
  rebuilds it when they differ, and restarts psk-recorder once.  The drift report names
  the fault and the fix, `smd align --apply`.
- **psk-recorder no longer respawns its decoders while it stops.**  systemd's stop signal
  reaches the decoders and the recorder together; each decoder group took its dead
  decoder for a crash and started another, which left a 48 MB shared-memory segment
  behind each time.  The recorder now tells its groups at the signal that it is
  stopping.

### Stations on a v3.95 point release

- **A station on v3.95.1 through v3.95.7 moves to v3.96.**  A point release puts
  sigmond on the branch `release/v3.95`, off main.  The station's own smd judged the
  move to v3.96 "diverged from the pin" and refused the whole align, so it restarted
  nothing.  The v3.96 canary on AC0G-SIGMA, then at v3.95.7, met this on 12-05.
  v3.96 merges `release/v3.95` into its history without changing a file, and an old
  smd now sees a forward move.  SIGMA's v3.95.7 smd then moved sigmond, re-ran
  itself on the new code, and moved the rest: units stable, authority fresh.
- **`smd align` from v3.96 on folds a point release by itself.**  When the commits a
  station carries past the pin change `release/components.toml` and nothing else,
  align treats the move as forward.  The dry run still prints `diverged (a/b)` for
  such a move, from GitHub's commit counts; the apply moves it.
- RELEASE.md now has the merge as part of step 1 for any full release that follows
  point releases.

### Proxmox hosts: pm-align finishes with its own new code

- **`pm-align --apply` hands off to the pm-align it installs.**  Before, it replaced
  itself and then finished the run with the old code.  On AC0G-B4 that first apply
  missed the `vm-carrier` relay socket and its tunnel channel, which only the new code
  knows, and still marked the host as v3.96; a second apply added both.  Now, when the
  release carries a different pm-align, the apply writes that file alone (backed up as
  usual), runs it with the same arguments, and returns its exit.  The new code plans
  and applies everything else.  `PM_ALIGN_HANDOFF` marks the second run, so it never
  hands off twice.
- **The move to v3.96 still takes two applies.**  The handoff lives in v3.96's
  pm-align, and a host on v3.95 runs v3.95's.  After the first apply, run the dry run
  (`pm-align --manifest ... --release-tag v3.96`, or `pm-align` for the blessed
  release).  When it lists anything other than `current`, apply again.  From v3.96 on,
  one apply does it.

### Disk space the guest frees goes back to the host

- **New stations attach the VM disk with `discard=on,ssd=1`.**  Before, QEMU
  dropped every trim the guest sent, so space the guest freed stayed allocated in
  the host's thin pool.  On AC0G-B4 the pool held 246 GiB for a guest that used
  195 GiB, and the pool crossed the 70 % line above which no snapshot may be taken.
  Every appliance host but KFS-OMNI ran this way.
- **`pm-storage.py` alarms a VM disk without `discard=on`**, in the host journal
  and in the guest's pool report, and **`pm-storage.py discard <vmid> --apply`**
  sets it on an existing station.  The change waits for the VM's next stop and
  start (`qm reboot <vmid>`; a reboot inside the guest does not apply it), and
  that restarts radiod.  Then `fstrim -av` in the guest hands the freed space back.

### Rolling back to v3.95

An align back to v3.95 works, but it leaves two v3.96 timers enabled, and both then
fail.  `sigmond-recorder-watchdog.timer` runs a helper that v3.95's checkout lacks.
`sigmond-storage-expire.timer` runs `smd storage expire`, a verb v3.95's smd lacks.
Neither restarts or deletes anything.  After the align, switch both off on the station:

```
systemctl disable --now sigmond-recorder-watchdog.timer sigmond-storage-expire.timer
```

- v3.96 retired `timestd-prune` and `sigmond-t6-stuck-watchdog`.  v3.95's `smd align`
  copies the two `sigmond-t6-stuck-watchdog` unit files back and enables the timer, but
  only v3.95's install.sh links the program.  Without the link the service fails every
  five minutes (AC0G-B2, 2026-12-01).  After the align, restore the link:
  `ln -sf /opt/git/sigmond/sigmond/bin/sigmond-t6-stuck-watchdog /usr/local/sbin/`.
  v3.95's `smd align` also re-enables the timers its deploy.toml declares, so it
  re-enables `timestd-prune.timer`.  After the align, run
  `systemctl is-enabled timestd-prune.timer`, and enable it if it says otherwise
  (`systemctl enable --now timestd-prune.timer`).  Under v3.95 nothing else trims old
  rows from `timestd.db`.
- The rollback loses one partial raw chunk per channel.  v3.95's recorder writes the
  open chunk to `/dev/shm` again.  About 21 minutes after it starts, its mover moves
  that chunk onto the disk, where it replaces the partial chunk v3.96 wrote.
- v3.96 moved the timing authority out of fusion into `timestd-authority-manager.service`.
  Stop that unit BEFORE the align back to v3.95, every time.  The unit file is a symlink
  into the hf-timestd checkout.  After the rollback the symlink dangles, but systemd
  keeps the process running, and v3.95's fusion hosts the authority again.  Two writers
  then share `authority.json`, the snapshot store and the T3 shadow JSONL.  First
  `systemctl stop timestd-authority-manager.service`, then
  `systemctl disable timestd-authority-manager.service`, and only then run the align.
  If the align already ran, run the same two commands, then remove the dangling link
  in `/etc/systemd/system/`.

### How it was proven

Most of v3.96 ran on AC0G-B4 before any image existed.  B4 took each piece in its own
window from 11-26 on, and AC0G-ND joined as a second test station for the hf-timestd
work.  The authority manager ran 24 hours on each with no gap longer than 90 seconds.
Its memory peaked at 102 MB against a 150 MB limit.  The TS-1 pilot change relocked
T6 on B4 at both sample rates.

The rig then built six candidates on 2026-12-05, and the ladder caught four faults on
the way:

- Candidate 1 (sigmond 915d02b) passed the golden VM and the image build, but the
  nested test stopped on a stale count: the image now declares seven remote-access
  channels, and the test still expected six.  The test now counts seven and checks
  the `vm-carrier` relay.
- The candidate 1 canary on AC0G-SIGMA, then on v3.95.7, refused sigmond as
  "diverged".  Candidates 3 and 4 carry the fix described under "Stations on a v3.95
  point release".  SIGMA's own v3.95.7 smd then moved forward and refused nothing.
- Candidate 4 (sigmond 38fed5c) passed the nested test.  The update test then failed
  at its starting point: an image from v3.95 declares six channels, and the nested
  test demanded seven of every image.  The test now takes the count from the image's
  own setup wizard.
- On B4's host, the move to candidate 1 took two pm-align applies.  Candidate 6
  carries the handoff described under "Proxmox hosts".

Candidate 6 (`sigmond-v3.96-20261205-release.img`, sigmond ab7beeb, image repo
47b1d2d) passed the whole ladder.  It passed the golden VM and the nested image test.
The update test then took a station installed from v3.95 forward to ab7beeb (15
components moved, none refused), back to the blessed v3.95, and forward again.  The
bare-metal install test passed last, at 12:10Z.  The sigmond suite passed 9,646 tests.
One failure stayed: `test_docs_links`, which already failed on main from two missing
INDEX.md files in other repos and one dead anchor.

B4 and SIGMA aligned to candidate 6 at 10:55Z and 10:57Z; both aligns exited 0.  B4's
host needed one pm-align apply this time, since pm-align was the only file that
changed.

---

## sigmond v3.95.7 — a point release of v3.95

Follows v3.95.6: its pins stay, and meteor-scatter moves.  No new image; a
station takes it with `smd align`.

### The meteor-scatter package tells clipping from an ADC overload

- **meteor-scatter 77d84f7 → 4fd9469.**  `msqp package` used to call a slot
  "clipped or overloaded" whenever radiod's `ad_over` counter rose by one.  That
  counter counts RX888 samples at the converter's rail anywhere from 0 to
  64.8 MHz, for every channel at once.  On AC0G-ND about half the 6 m slots
  carried the label, yet flagged and clean slots matched to 0.2 dB.
- Now the package reports the count, and the fraction of A/D samples it
  represents, as a front-end event.  Clipping in the channel's own WAV
  (`clipped_samples`) stays a separate, per-channel fact.
- A status reading more than five seconds older than the slot no longer opens
  the count, so a slot no longer inherits clips from before it began.
- **`exclude_calls`** in an instance's `[msqp]` block leaves named callsigns
  out of a package.  A recording that holds only those calls drops out, and
  ALL.TXT and classification.csv omit their decodes.  `exclude_reason` says why
  in the description.  AC0G-ND will use it for KE0OP, a neighbour in its own
  grid square whose ground wave filled 902 of its 919 recordings.
- A malformed `exclude_calls` makes the daemon refuse its `[msqp]` block, as any
  bad key there does.  Run `meteor-scatter validate --config ...` before a restart.

### How it was proven

meteor-scatter at 4fd9469: 765 passed, 1 failed.  The failure,
`test_per_instance_env_file_overrides_coordination_env`, fails the same way at
77d84f7: the test writes `env/AC0G=B4.env`, and the code has read
`env/AC0G-B4.env` since fa96137.  Each new test failed under a mutation of the
code it covers (20 mutations).  sigmond's own commit does not change.
No station has run this candidate yet.  The canary line on the Release page
will record the stations.

---

## sigmond v3.95.6 — a point release of v3.95

Follows v3.95.5: its pins stay, and one more moves.  No new image; a station
takes it with `smd align`.

### A radiod restart no longer silences HFDL

- **ka9q-python 591700e (3.30.0) → eeac662 (3.31.1).**  Every client that
  receives through ka9q-python's `MultiStream` (hfdl-recorder does) could stop
  receiving for good when its radiod restarted.  On 2026-12-01 radiod@ac0g-b1-a
  restarted.  Its channels began their RTP sequence again at 0.  At that moment
  two threads in hfdl-recorder disagreed about which resequencer held the
  stream: the health monitor had swapped in a fresh one while the receive
  thread still worked on the old.  The receive thread read a label the fresh
  one did not have yet, raised `TypeError` and died.  From then on nothing read
  the socket.  The monitor saw silence and "restored" each of the seven HFDL
  bands every 2.5 seconds, while radiod sent packets nobody read, until the
  client restarted.
- In 3.31 the monitor only posts a restore, and the receive thread applies it
  between packets, so one thread owns the resequencer.  One bad packet also no
  longer ends the receive thread: it logs the error and goes on.
- 3.31 also brings the stream-break contract the clients already read since
  v3.95.3 and v3.95.4: a delivery that does not continue the last one says so
  (`epoch_start`), and a restore that keeps radiod's clock keeps the line.
  wspr-recorder, psk-recorder and meteor-scatter at their pinned commits work
  on 3.30 and 3.31 alike.
- radiod does not move: 3.30.0 and 3.31.1 both pin ka9q-radio aa52698c.

### How it was proven

ka9q-python's suite passed (806, with 52 skipped) at eeac662 plus a test that
replays this restart and fails with the old monitor-thread swap put back.
Against 3.31.1, at their pinned commits: hfdl-recorder passed (464),
codar-sounder passed (364), and chirp-recorder failed the same two tests it
fails on 3.30.0 (`test_version_json` and one gap-batch test), no more.
hf-timestd passed in full (5,221, with 20 skipped).
The canary ran from 2026-12-01 22:19 UTC to 02:26 UTC on 12-02.  AC0G/S (SIGMA)
and AC0G-B2 took this candidate by `smd align`; AC0G-B4, which runs a v3.96
trial, moved ka9q-python alone.  In those four hours no client's receive thread
died and no `MultiStream` channel dropped, and PSK Reporter spots kept flowing
(161,000 at SIGMA, 207,000 at B2, 183,000 at B4).  Two tracebacks came from
services stopping during a restart, not from this release: B4's metrology
service wrote a minute after its database closed (fixed in hf-timestd 85553a81,
for v3.96), and a wspr-recorder on B2 sent a command after its socket closed.

---

## sigmond v3.95.5 — a point release of v3.95

Follows v3.95.4: its pins stay, and two more move.  No new image; a station
takes it with `smd align`.

### HFDL aircraft as propagation probes

- **hfdl-recorder f2c2ba4 → 25b16ce.**  hfdl-recorder can now record every
  HFDL frame it decodes as a propagation path: aircraft to station, ground
  station to aircraft, ground station to station, with the aircraft's
  reported position, the band, the frequency and the SNR.  It also records
  which bands it listened to each hour, so a band heard empty counts too.
  The rows go to sigmondb as `hfdl_frame`, `hfdl_heard` and `hfdl_listen`.
  The probe is **off by default**.  A station turns it on with
  `[propagation_probe] enabled = true` in
  `/etc/hfdl-recorder/hfdl-recorder-config.toml`, then a restart of
  hfdl-recorder.
- The same move brings two window-keeper fixes.  The keeper judges the
  timing anchor per ground station, so one ground station off UTC (Santa
  Cruz, 7 frames ahead) no longer counts against the rest, and it ties
  station agreement to the current anchor and fresh squitters.
- **hs-uploader 95addc4 → 4f9c23e.**  The uploader ships the three probe
  tables and advertises the `sigmondb-hfdl-probe` feature.  A station with
  the probe off sends nothing new.
- The probe's local files are trimmed only from v3.96 on.  Until then a
  station with the probe on keeps them; they stay small.

### How it was proven

hfdl-recorder's suite passed (464) and hs-uploader's (1305), at the pinned
commits.  AC0G/S (SIGMA) ran the probe code and this uploader from
2026-11-30 19:40Z, and this candidate from 2026-12-01 01:10Z: its rows reach
sigmondb on wd30 and its sink stayed small.  The canary line on the Release
page records the stations.

---

## sigmond v3.95.4 — a point release of v3.95

Follows v3.95.3: its pins stay, and two more move.  No new image; a station
takes it with `smd align`.

### MSK144 slots that stalled after a stream break

- **meteor-scatter b8c718f → 77d84f7.**  A backward jump in the RTP clock left
  the slot clock's high mark ahead of the new stream, so meteor-scatter
  harvested nothing until the new stream caught up.  The slot clock now
  re-anchors on the first delivery of the new stream, the same fix v3.95.3
  gave psk-recorder.  It reads the break from ka9q-python 3.31's stream epoch
  or from 3.30's stream-interruption gap.

### A warning when HFDL timing stops

- **hfdl-recorder 42c1a24 → f2c2ba4.**  When live ground stations go 10
  minutes without a saved squitter window, the window keeper logs one warning
  with its counters, and a second line when saving resumes.  AC0G-B2 lost 15
  hours of HFDL timing on 11-28 with nothing in the log to say so.

### How it was proven

meteor-scatter's suite passed (745), with new tests that fail on the old
code; its one failure, msqp_cli, fails on origin/main too.  hfdl-recorder's
passed (423), with two new tests.  The canary line on the Release page
records the stations.

---

## sigmond v3.95.3 — blessed 2026-11-30, a point release of v3.95

Follows v3.95.2: its pins stay, and two more move.  No new image; a station
takes it with `smd align`.

### FT8, FT4 and WSPR slots that slid or stopped after a stream break

ka9q-python hands a client a new stream when radiod's sequence or RTP clock
restarts, or after a gap too long to fill.  Neither recorder noticed.  Both now
read the break, from the stream's epoch on ka9q-python 3.31 or from its
stream-interruption gap on 3.30, so neither pin waits on ka9q-python.

- **psk-recorder 61c07e6 → 36230ab.**  After a backward jump in the RTP clock,
  the slot clock kept its old high mark, and nothing was harvested until the
  new stream passed it: up to 24.8 hours at 12 kHz.  The recovery ladder saw
  samples arrive and called the channel healthy.  The slot clock now
  re-anchors on the first delivery of the new stream.  Batches also take their
  label from their first delivered sample, not from the last packet received.
- **wspr-recorder 1289e38 → cf9cfaa.**  After a break with no drop, the ring ran
  short by the missing span, and every later slot landed that much late.  The
  band recorder now resets and syncs again at the next clean minute.
  - The same update brings Rob's carrier browser and archive work: the
    WW0WWV-against-WWV page, and an archive that keeps only WW0WWV's carriers
    unless `[carrier_archive] calls` says otherwise.

### How it was proven

psk-recorder's suite passed (378), with new tests that fail on the old code;
the one failure, test_contract, fails on origin/main too.  wspr-recorder's
passed (906), with six new tests; its two failures, test_contract and a
carrier-archive test, fail without this change.  The canary line on the
Release page records the stations.

---

## sigmond v3.95.2 — blessed 2026-11-30, a point release of v3.95

Follows v3.95.1: its two pins stay, and two more move.  No new image; a station
takes it with `smd align`.

### Spots that never reached wsprdaemon.org

- **hs-uploader b579b78 → 95addc4.**  The WSPR tar carries each cycle's FT8, FT4
  and MSK144 spots, and two faults left some of them out.
  - The tar chose a cycle's spots by comparing times as text.  The station stores
    a spot's time as `…T10:06:00+00:00` while the cycle reads `…T10:06:00Z`, and
    `+` sorts before `Z`.  So a spot timed exactly on its cycle's start fell into
    the previous cycle, which had already shipped.  Every station lost every FT8
    and FT4 slot that starts on an even minute, one slot in eight: on AC0G-B4,
    no such FT8 spot reached wsprdaemon.org in 12 hours, against 39,519 from the
    odd minutes.  The times are now compared as instants.
  - A cycle shipped a few seconds after it ended, but meteor-scatter writes a
    15-second MSK144 cycle 10 seconds after its first spot, so the last slot of a
    cycle never rode.  About half of all MSK144 spots went missing.  A cycle that
    carries these spots now waits 60 seconds past its end; a cycle without them
    ships as before.
  - The same update brings two earlier commits that ship the chirp scout's rows.
    A station without a scout sends nothing new.

### HFDL timing that stopped for good

- **hfdl-recorder 3de4a6d → 42c1a24.**  After one long gap in the stream, which
  ka9q-python fills with zeros and hands over as a single block, the squitter
  window keeper treated that block's size as normal for good.  Every later
  window then read as too late, and nothing was saved until the recorder
  restarted: AC0G-B2 lost 15 hours of HFDL timing on both receivers on 11-28.
  The keeper now sizes its guard from recent blocks only.

### How it was proven

hs-uploader's suite passed (1,306), with three new tests that fail on the old
code; hfdl-recorder's passed (421), with one.  AC0G-B4 ran hs-uploader 95addc4
from 2026-11-29 20:18 UTC: in its first minutes wsprdaemon.org received 424 FT8
spots from even-minute slots against 417 from odd ones, where it had received
none.  AC0G-B2 ran hfdl-recorder 42c1a24 from 19:59 UTC.  The canary line on the
Release page records the rest.

---

## sigmond v3.95.1 — blessed 2026-11-29, a point release of v3.95

The first point release: the v3.95 list with two pins moved, and nothing else.  No new
image; a station takes it with `smd align`.

### MSK144 side-by-side instances stay off the uploads

- **meteor-scatter 907c7b2 → b8c718f.**  A meteor-scatter config can mark its instance
  `variant = "f32"` under `[instance]`.  A variant records the same radiod as the
  station's own instance, under the same reporter ID, and captures I/Q into an archive
  of its own (`archive-f32`, 20 GB cap).  It never sends a spot anywhere: it starts no
  PSKReporter sender, and the rows it writes to `psk.spots` carry `local = 1`, which
  every upload source skips.  Before this, a side-by-side copy with delivery set to
  `off` still reached wsprdaemon.org inside the WSPR upload, so each spot counted twice.
  Five stations run F32 variants for the Geminids comparison.

### Fewer dropped packets

- **ka9q-python def52d8 (3.28.0) → 591700e (3.30.0).**  Each client's multicast socket
  received every group on the host, not just the one it joined, and filtered the rest
  in Python.  On a busy host that cost every client its own packets: B2 dropped 1.6
  million datagrams a minute, and psk-recorder and wspr-recorder logged hundreds of
  gaps an hour.  A socket now receives only its own group (`IP_MULTICAST_ALL = 0`).
  3.29.0 rides along: SpectrumStream refreshes its channel's lifetime on every poll, so
  radiod reaps the channel of a client that died.  The ka9q-radio pin stays.

### How it was proven

meteor-scatter's suite passed (740, plus one failure that the old pin shares).
AC0G-ND, B2 (AC0G-B1A), W2NAF, AB4EJ-RX888 and WB6CXC-7 have run b8c718f with an F32
variant since 2026-11-29 15:00 UTC.  ka9q-python's suite passed for 3.30.0, and B2 has
run the multicast fix since 2026-11-28 23:20 UTC.  The canary line on the Release page records the
canary run on B4 and SIGMA.

---

## sigmond v3.95 — blessed 2026-11-25

A release of fixes.  Sensed bring-up and run-with-purpose wait for the package pilot.

### Audio in ka9q-web

- **ka9q-web plays audio again.**  radiod stopped giving a new channel a data
  destination when the station's `[global]` section names none.  ka9q-web now sends the
  destination itself, when it opens the channel and with every mode change.  An older
  radiod ignores the field, so the change costs nothing there.  sigmond installs it from
  a fork until the fix merges upstream (wa2n-code/ka9q-web#12).

### Recording and timing

- **The raw archive places each batch by its first sample.**  It used to label a batch
  by its tenth packet, which put samples 60 ms late, and a chunk's seam lost the tail of
  a batch.  hf-timestd now carries a straddling batch into the next chunk and holds a
  broken label line until radiod's next time pair.
- **A recorder restart no longer hides data.**  A chunk reopened after a restart gets
  segments of its own (`<chunk>.seg1`, `.seg2`, ...).  Every reader now joins them:
  hf-timestd's archive readers, its storage tiering and F32 export, and GRAPE's daily
  processing.
- **Storage housekeeping leaves GRAPE's upload spool alone.**  hf-timestd's storage pass
  used to delete the packaged GRAPE datasets hours after packaging, and the uploader then
  shipped empty folders.  It now skips hamsci-physics's `upload/` folder and writes each
  deletion to the journal (tag `hf-timestd-storage`).
- **T3 admits itself.**  Each station decides each minute whether its WWV/WWVH timing
  (T3) beats T2 against its reference, and every hf-timestd process follows that one
  published decision.  `[timing.t3] admission = auto` (the default), `off` or `on`.
- **ka9q-python 3.28.0.**  Its resequencer counts each sample once, fills a gap with the
  true number of samples, and re-syncs after radiod restarts its sequence.
- A zero position in a GNSS receiver's RTCM message no longer crashes `timestd-vtec`.
- **chrony loses the GNSS server an older hf-timestd install wrote.**  That installer
  added `# GNSS Timeserver (ZED-F9P)` and `server <host> iburst prefer` to
  `/etc/chrony/chrony.conf` on AC0G-ND, AC0G-B4, SIGMA and N8UR; on N8UR the host was
  the unresolvable `<YOUR_GNSS_HOST>`.  `sigmond-time-sync --apply`, which sigmond's
  install runs on each align, now removes exactly that pair, logs the host and restarts
  chrony.  chrony keeps its other sources.

### WSPR

- **Spot frequencies keep their sub-hertz digits.**  wspr-recorder stores the frequency
  the decoder printed, and hs-uploader sends it to wsprdaemon.org with nine decimals.
  Before, every spot reached the server rounded to the hertz.  The FST4W spread now
  comes from the right column (w50, in Hz).
- **wspr-recorder can take audio from a KiwiSDR** (`[[source]] kiwisdr = "host:port"`,
  fixed bands).  It stays off unless a station's config names a Kiwi.  See the
  recorder's `docs/KIWISDR.md`.
- **An optional carrier archive** files each WSPR and FST4W spot's carrier as a short
  WAV, with a read-only browser on localhost.  It ships off (`[carrier_archive]
  enabled = false`).

### Align and bring-up

- **`smd align` waits for a busy station.**  It now waits up to five minutes for the
  lifecycle lock, from a terminal too.  On v3.94 it gave up at once when the storage pass
  or the location check held the lock, and left a half-run align (AC1SN, N8UR).
- **Meteor-scatter's site-timing file carries the right name.**  `sigmond-site-timing`
  wrote it as `AC0G=B4.toml`, while the live instance reads `AC0G-B4.toml`.  The stray
  name made align fail its uploader step.  The script now writes the instance key and
  moves its own stray file aside.
- align skips the uploader step on a host that runs no client, such as a radiod-only
  host.
- The UberSDR decoders build against the system FFTW, never a copy in `/usr/local`.
- Ubuntu 22.04: the helper scripts fall back to `tomli`, and the recorders require
  hamsci-dsp (PR #110).
- systemd 249: the journal reads fall back to `--timestamp=utc` (PR #113).
- The CPU-frequency step takes radiod's cores from the affinity plan, even before
  radiod's drop-ins exist (PR #112).
- New admin verbs for the move from codar-sounder to chirp-recorder:
  `smd admin chirp convert`, `check` and `retire`.

- **A rollback past a linked unit completes.**  wspr-recorder links
  `wspr-carrier-browser.service` into `/etc/systemd/system`, and `systemctl disable`
  removes such a link itself.  `smd admin manifest restore` then found the file gone and
  exited 1; now it counts the unit as retired.  The rig's update test found it rolling
  v3.95 back to v3.94.
- The release list names chirp-recorder, and a test requires a row for every catalog
  repo: the golden VM refuses a checkout the list does not name.

### Known issues

- **A fresh v3.95 install shows `sigmond-location-check` as drift.**  The setup
  wizard writes an older pair of location-check units over the pair sigmond
  installs, so the drift report flags both.  The units still run.  One
  `smd align --apply` clears it; v3.96 fixes the wizard.
- **grape-daily can run a 9.6 GB station out of memory.**  On B4 it did so on
  2026-11-24 and 11-25, and the kernel stopped the timing recorder first, for about
  seven minutes.  v3.94 did the same; v3.95 did not cause it.  hamsci-physics
  00301b5 decodes each raw chunk once and runs each day in its own process; it
  ships in v3.96.

### How it was proven

Candidate 3 (`sigmond-v3.95-20261124-release.img`, sigmond 1c5d5d0) passed the
whole rig ladder on 2026-11-24: the golden VM, the nested image test, the update
test from v3.94 forward and back on the align path, and the bare-metal install
test.  The rollback fix above came from the update test.

On 2026-11-24 B4 (Proxmox) and SIGMA (bare metal) aligned to candidate 3 as
canaries; both aligns exited 0.  A day later both passed `smd align --verify`.
SIGMA's first verify failed on recording gaps.  A live-view prototype running
outside the release caused them: its band-waterfall channels on radiod cost the
timing recorder samples.  With those channels stopped, SIGMA's next hour showed
no gaps and its verify passed.

---

## sigmond v3.94 — blessed 2026-11-21

### A release now lives in sigmond

- **sigmond holds the version.**  `release/components.toml` in sigmond lists the commit
  of every component a release ships.  The Proxmox image builds from that list, and a
  bare-metal install checks out the same release and installs the same commits.  The
  tag `v3.94` on HamSCI/sigmond marks it, and the bless step cuts that tag.
- **The image repo has a new name: sigmond-proxmox.**  It builds the Proxmox image,
  the host's first boot and networking, and the test rig.  GitHub forwards the old name,
  so old links and old clones keep working.  Image files now read
  `sigmond-<version>-<date>-release.img`.
- **`smd align` and `pm-align` look for releases on HamSCI/sigmond first.**  They turn
  to the image repo only when HamSCI/sigmond holds no such release, as for v3.93 and
  older.  A network fault stops them rather than send a station back to an older
  release.  Until every station runs v3.94, each release appears in both places.
- **Every release passes a bare-metal install test.**  A fresh Debian VM on the rig
  follows `docs/install-bare-metal.md` word for word.  With no SDR attached, the radio
  clients wait for one, and `smd check` says so.  The bless step refuses a release
  without that test's pass.

### Bring-up and checks

- A bring-up with no SDR leaves stopped and disabled whatever it installs but leaves
  off, igmp-querier included.  It never touches what the station already ran.  When
  the SDR arrives, first-run bring-up finishes the job.
- gpsdo-monitor stays off only where the probe finds no GPSDO and none ever reported
  here.  A GPSDO that comes loose still raises its fault.
- With radiod waiting for its SDR, `smd check` reads hf-timestd's missing config and a
  new station's held uploads as waiting, not failed.
- A bring-up whose steps failed now reports INCOMPLETE, even with no SDR attached.
- `docs/install-bare-metal.md` now runs `apt-get update` and installs git first, and
  checks out the release it names.

### Timing and science

- hf-timestd's HPPS watchdog now runs only where T6 runs.  Elsewhere it guarded
  nothing, and align would have started it on every station.
- GRAPE's daily processing (hamsci-physics `grape-daily`) runs at idle CPU and I/O
  priority, so it no longer crowds the recorders.


### Each station reports how it differs from its release

- **The drift report.**  `smd align` (without `--apply`) now lists every way a station
  differs from its blessed release: its source checkouts, its builds, its systemd units,
  the settings an operator changed, files nothing installed, and the host itself.  Each
  item says whether it changes behaviour (a fault) or not (drift), and names the one
  command that puts it right.  Nothing repairs itself; `smd align --apply` still does
  the repair when the operator asks.
- `smd check` adds one line: no drift, or the count and the first fault.
- A daily timer, `sigmond-drift.timer`, writes the report to
  `/var/lib/sigmond/drift.json` and sends one row to sigmondb.  The row names the
  station's receivers and their grid squares.  It carries no precise position.
- `smd align --accept KEY` records an exception, with `--test` and `--until` for a
  temporary one; the report reminds the operator a day before a test ends.
- `smd fleet update` names the stations with open faults, and those it cannot judge,
  without stopping the roll.  `smd fleet status` shows each station's release and fault
  count.
- The fleet board raises an alarm for each fault.  Its public view shows only the
  station, the kind of item and a fixed phrase; the detail stays private.
- `smd version` now shows what `smd component list` showed.  `smd component list`
  still works for this release and points to `smd version`.

### Location

- **Bare-metal stations now read their GPSDO.**  Until now only the Proxmox image ran
  `sigmond-location-check`.  Every install now runs it every 10 minutes wherever sigmond
  sees a GPSDO, and it waits while `smd` holds its lifecycle lock.  The station's
  location comes from the GPSDO wherever one exists, as it already did on the image.
- sigmond records where each location came from, `gpsdo` or `operator`, whether the
  location check, `smd config location --from-gps` or `smd config identity --lat --lon`
  wrote it.

### Upgrading from v3.93

- The release needs hs-uploader f9698fd or later; an older one sends no drift row.
- `smd align --apply` installs and starts the two new timers after its bring-up
  finishes.  It backs up any sigmond unit it replaces (`*.bak-drift-<time>`), and it
  leaves alone a unit an operator excepted with `--accept`.

Read these before the roll.  The first `smd align --apply` on each station does more
than it did before.

- **The v3.93 dry run does not show this.**  A station at v3.93 runs its own smd for
  `smd align`, and that smd knows none of v3.94's new steps, so its dry run lists none of
  them.  `smd align --apply` moves sigmond first, re-runs itself from v3.94's smd, and
  then does them.  To preview them, run v3.94's smd from a temporary checkout, dry run
  only, as the operator without sudo.  `smd align --release v3.94` names the sigmond
  commit on its `sigmond` line:

  ```bash
  git clone -q https://github.com/HamSCI/sigmond ~/smd-preview
  git -C ~/smd-preview checkout -q <sigmond commit>
  ~/smd-preview/bin/smd align --release v3.94
  rm -rf ~/smd-preview
  ```

  sigmond's docs/admin/README.md describes this.  `smd update --apply` runs none of
  these steps; only `smd align --apply` does.
- **Rebuilds.**  The first align rebuilds ka9q-web, and onion with it, on every station,
  and restarts ka9q-web.  A ka9q-web build that fails leaves the old one running; align
  finishes the rest and exits 1.  On B4, on 2026-11-19, the ka9q-radio checkout had
  moved and the radiod binary had not.  Where radiod's binary trails its checkout that
  way, align rebuilds radiod once.
  Each radiod restart leaves a recording gap of about 60 seconds.  The dry run says
  `REBUILDS and RESTARTS radiod`.  A radiod that the site profile marks
  `locally_managed` never rebuilds.
- **Pins.**  SIGMA, KFS-MAIN and AC1SN keep a station pin file that held the decoders
  back.  Align retires that file, and their decoders and onion rebuild to the release.
  Every pin now comes from the release.
- **Timers you disabled by hand.**  Align enables the declared timers of running
  components and the timers sigmond's install enables, and starts them after its
  restarts.  It enables no service, and no hf-timestd timer that hf-timestd's service
  profile leaves off.  Before a station with
  hand-disabled timers runs align, record `smd align --accept unit:<timer>` for each
  one.  Otherwise align enables them again.
- **Magnetometers.**  A station without a magnetometer sees its magnetometer clients
  switched off.  A magnetometer that is missing but recorded before raises a fault in
  `smd check`, and align leaves the client alone.
- **Deploy order.**  wd30 must apply the `station_drift` `sender` column before the
  fleet board export runs.  The export selects that column and fails without it.
- **hf-timestd hotfix builds.**  B4 and SIGMA ran a hotfix build of the judge fix
  (branches `hotfix/*-judge-age`).  The same fix now sits on main in this release.  A
  station on such a build shows hf-timestd as diverged, and align leaves it.  Move its
  checkout to the release commit as the checkout's owner, then restart the timestd units.
- **Known: align may exit 1 on one step.**  Where `sigmond-site-timing` wrote a
  meteor-scatter instance file named `<CALL>=<SUFFIX>.toml` beside the live
  `<CALL>-<SUFFIX>` instance, the uploader routing step fails on that phantom instance.
  Everything else completes, and no data goes missing.  v3.95 fixes the naming.  Until
  then, align leaves `sigmond-location-check.timer` stopped on such a station; start it
  with `systemctl start sigmond-location-check.timer`.

### How it was proven

The sigmond suite (8,926 tests on the merged main), hs-uploader's suite and the
image repo's rig tests pass.  Reviews ran after every task and over the whole branch;
they caught, among others, four ways root could run another account's git or follow
its links, and the image-repo name that would have broken every station before the
rename.  On 2026-11-19 wd30 took the server half; on 2026-11-20 it added the drift
row's `sender` column.

On the rig, candidate 2 (`sigmond-v3.94-20261121-release.img`) passed the nested
image test, the update test from v3.93 forward and back, and the first bare-metal
install test.  Candidate 1 had passed the image and update tests; the bare-metal test
then found the bring-up and check faults listed above, and candidate 2 carries their
fixes.  On 2026-11-21 B4 (Proxmox) and SIGMA (bare metal) ran candidate 2 as
canaries: both aligned, their units stayed up and their timing authority stayed
fresh.  Both aligns exited 1 on the known meteor-scatter routing step above.

---

## sigmond-appliance v3.93

### Timing

- **CODAR timing holds.**  codar-sounder dropped samples while it processed each
  60-second block, and it stamped each block by counting blocks rather than samples.
  Every drop pushed all later timestamps early, by about 9 minutes an hour.  On
  2026-11-18 four stations ran 6 to 8 hours behind.  codar-sounder now gathers each
  block as the samples arrive and stamps it by its own position in the stream.  It also
  checks every batch of samples against radiod's RTP clock.  A mismatch (a long outage,
  a late packet, a radiod restart) discards the partial block, logs an error and
  re-anchors.  A new anchor that disagrees with the computer's clock by more than
  2 seconds never reaches a published label.
- On the server, sigmondb sets aside the CODAR data recorded before the fix, so no
  transmitter offset and no ionospheric product draws on it.  `python -m sigmondb
  set-aside list` shows each window and its reason.

### Uploads and storage

- **An upload store that stalls recovers by itself.**  When the station's upload store
  stayed locked for a while, psk-recorder's buffer filled and never tried to write
  again, so its FT8 spots stopped until a restart.  The buffer now tries to write before
  it gives up.
- **The storage trim keeps CODAR's local spot copy for 7 days.**  codar-sounder writes
  a local copy of each detection that nothing uploads; it grew without limit (31,000
  rows in five days at AB4EJ).  `CODAR_RETENTION_MIN` changes the 7 days.
- wspr-recorder writes 16-bit WAV files when a station's decoders cannot read float
  ones (Rob).

### Install and the Proxmox host

- **Give the station its full memory.**  Most station computers reserve 3 to 4 GB of
  RAM for built-in graphics that a station never uses.  The install guide now asks you
  to set UMA Frame Buffer Size to 64M in BIOS setup, and first boot warns when the
  reservation stays large.
- **`pm-memory`** on the Proxmox host reports that reservation and the station VM's
  memory.  `pm-memory --apply` grows the VM to the host's memory less 2 GB; the change
  takes effect at the VM's next restart.  pm-align installs it and prints its finding.

### Station software (sigmond)

- A station role, `full` or `radiod-only`, for a computer that runs only radiod and
  sends its streams to decoders elsewhere (Rob).
- An old full copy of the catalog in `/etc/sigmond/catalog.toml` can no longer pin a
  repository the catalog has replaced; `smd align` fetches ka9q-web from the right place.
- Smaller fixes: the remote-access install guard, the Zen 3 CPU-frequency default, no
  service enabled before its user exists, and FFT plans kept for a locally managed
  radiod (Rob).

### How it was proven

The rig built the v3.93 image (tag 2763b24) and passed the whole ladder on
2026-11-18: the golden VM, the release image, the nested test (13:17Z) and the update
test from v3.92 (14:21Z).  Two stations then ran the unblessed candidate as canaries:
B4 (Proxmox; the VM from 14:33Z and the host from 14:44Z) and SIGMA (bare metal, from
14:39Z).  After 27 hours, B4's `smd check` reads clean and its uploads deliver.  SIGMA
uploads and records too.  Its magnetometer has failed since 2026-11-17, before the
canary began: the sensor stopped answering, so the fault lies with the sensor or its
USB link, not this release.  On both stations `smd align` reported one failure, an old
meteor-scatter instance left over from a reporter rename (ledger:
reporter-rename-duplicates); it ran nothing.

---

## sigmond-appliance v3.92 — blessed 2026-11-18

### Decoding and uploads

- **psk-recorder runs one FT8 decoder per group of bands** instead of one per band, and
  each decoder's shared memory holds about 2 MB instead of 46.  Across nine stations
  that gave back about 3.5 GB of memory, with no lost decodes.
- hs-uploader waits 30 seconds for a busy upload store instead of 5, and its FTP
  fallback names the right sender.

### Station software

- `smd align` now runs the storage guard.
- hf-timestd's `config apply` keeps empty settings tables and the file's owner.
- The time-server check moved into sigmond.  It waits for chrony to choose the local
  server before it judges it, and it arms T6 from a TS-1 the operator has declared.
- Every host gets the satellite guard (off until the station turns it on) and
  smartmontools.

### How it was proven

The rig built v3.92 from tag commit c7a71f1.  Its nested test installed v3.92 from
scratch, and its update test carried a v3.91 station forward and back.  The new FT8
decoding ran on nine stations from 2026-11-16 with no OOM kills and no FT8 drop traced
to it.  AC0G-B4 updated to v3.92 in place on 2026-11-18.  No station has yet installed
v3.92 from scratch on hardware.

---

## sigmond-appliance v3.91 — blessed 2026-11-13

- **An archive drive for the raw time-station recordings.**  `smd archive add` reads a
  USB drive's health and runs its short self-test before it erases the drive, refuses a
  failing one, and mounts it so it returns by itself after a replug.  hf-timestd's
  archiver copies the recordings in half precision, checks every sample, and drops the
  oldest day when the drive passes 90 %.  `smd archive status` shows the days held and
  the days that still fit.
- HFDL and CODAR run on every station.
- `smd storage guard` makes every program that writes to a data disk wait for it, and
  pm-storage refuses a whole-VM snapshot while a data disk is attached.
- `sigmond-flash-latest.sh` names its version on every run and gains `--about`.

### How it was proven

The rig built v3.91 from tag commit eb925c1.  Its nested test installed v3.91 from
scratch, and its update test carried a v3.90 station forward; a test-harness memory cap
stopped the update test's later phases, rollback included.  Rob installed v3.91 from
scratch on hardware on 2026-11-13.

---

## sigmond-appliance v3.90

- On a host with two RX888s, sigmond gives the full 129.6 Msps rate to the receiver
  hf-timestd uses, or to one the operator names with `smd config init radiod
  --full-rate`; the others run at 64.8 Msps, and sigmond says which card got which rate
  (Rob).
- The wizard offers a time server on the local network only when it finds a GPS
  (stratum-1) server; otherwise it keeps the public pool.
- Re-running the wizard's remote-access step refreshes each radiod's web page without
  changing the station's remote-access number or ports.
- `sigmond-flash-latest.sh` downloads the newest image and writes it only to a whole,
  removable USB disk, asks its questions before the download, and reads the stick back.
- radionet, which links one site's receivers to another's, stays off unless a station
  asks for it, and accepts traffic only from the peers its configuration lists.

v3.89 was built but never blessed: v3.90 replaced it the same morning.

### How it was proven

The rig built v3.90 from tag commit 62f1611; its nested test installed it from scratch,
and its update test carried a v3.88 station forward and back.  No station installed
v3.90 from scratch on hardware.

---

## sigmond-appliance v3.88

- sigmond lays out radiod's CPUs on a host that runs one thread per core, where it used
  to refuse; radiod's other threads go to the worker CPUs.
- First boot says why the station VM did not start when VT-x is off in the BIOS, warns
  when VT-d (the IOMMU) is off, and says plainly when a station has no CPU layout, so
  none of these looks like a hung install.

### How it was proven

The rig built v3.88 from tag commit 1d274b8; its nested test installed it from scratch,
and its update test carried a v3.87 station forward and back.

---

## sigmond-appliance v3.87

Three fixes found when AC0G-B4 updated to v3.86:

- The 15-minute storage trim runs again; v3.86's storage ledger had taken over its
  command name, so every v3.86 station stopped trimming its spot tables.
- `pm-align` fetches `pm-storage`, so each station's Proxmox host reports its storage
  pool to the ledger.
- The FFT plan maker keeps radiod stopped until it finishes, and restarts a radiod that
  started early, so radiod always runs on the new plans.

### How it was proven

The rig built v3.87 from tag commit 29e0739; its nested test installed it from scratch,
and its update test carried a v3.86 station forward and back.

---

## sigmond-appliance v3.86

- sigmond keeps a ledger of what each client stores and how much room it has left; its
  stop lever ships switched off.
- A station lists its receivers in the site profile, and bring-up and the upload
  manifest read that list.
- sigmond installs on a bare-metal machine with no Proxmox host, and remote access comes
  up there too.
- `smd update` rebuilds a native decoder whose source sits off sigmond's pin; the
  UberSDR decoders move to 8719788 (faster MSK144, F32 I/Q).
- The installer no longer loses the guest-agent drop-in to a race in its own checks.

### How it was proven

The rig built v3.86 from tag commit 1286757; its nested test installed it from scratch,
and its update test carried a v3.85 station forward and back.

---

## sigmond-appliance v3.85

- A station without a T5 reference can place T6 with a GPS time server on its LAN, and
  the timing judge checks internet time before it refuses T6 on internet time's word.
- Every new station decodes WWVB, without feeding WWVB into its timing.
- ka9q-python 3.26.2 waits until radiod confirms the sample format a client asked for.
- A time server named in the wizard becomes a T4 source.
- First boot waits for a slow USB stick instead of giving up, and its closing summary no
  longer prints an empty address.

### How it was proven

The rig's nested test installed v3.85 from scratch, and its update test carried a v3.84
station forward and back.

---

## sigmond-appliance v3.84

- `smd align` builds the UberSDR decoders when a station lacks their source.
- `smd admin cli-reference` records every station command, and the station pages show it
  under Commands.
- hs-uploader finds its store by one rule, and the clients take their sink writer from
  hs-uploader.
- Rob's wizard changes: no question about status heartbeats (both heartbeat timers
  stay off); a question about a local NTP server, with a public pool capped at four
  servers otherwise; the grid taken from the GPS clock's position.

### How it was proven

The rig's nested test installed v3.84 from scratch, and its update test carried a v3.83
station forward and back.

---

## Older releases (v3.76 to v3.83)

These notes moved here from INSTALL.md unchanged.

sigmond-appliance v3.83: v3.82 plus three fixes and Rob's boot fixes.  `smd update` and `smd align` now run a component's deploy.toml build when it has no `install.sh`, so station-web and hamsci-physics get their new dependencies; each v3.82 station rebuilds those two once on its first update.  Install probes the magnetometer's I2C addresses every time and writes what answers, and the recorder refuses all-zero samples.  `smd psws save-keys` and `smd psws restore-keys` carry a station's upload keys across a reflash (§4).  Turning remote access off now also stops the old single-gateway tunnel service on a two-gateway station, so off survives a reboot.  Rob's fixes cover DNS and dhclient at boot, the power key, the console panel, wspr-recorder and psk-recorder.  The rig's nested test installed v3.83 from scratch, and its update test carried a v3.82 station forward to this code and back; station-web rebuilt and answered after the update.  ⚠ **No station has yet installed v3.83 from scratch on hardware**, and no station has yet run `smd update` then `smd align` from v3.82 on hardware.  The v3.82 note follows.

sigmond-appliance v3.82: v3.81 plus a menu at the console, colour on the console panel, and five fixes.  A root login at the station's own screen and keyboard now opens a menu (§8).  The panel shows addresses in cyan, logins in green and the starting password in yellow.  Bring-up no longer pulls any repository, so a station installs the commits its image carries.  `smd update` now passes `--yes` to each installer, so hf-timestd's setup wizard waits instead of stopping the update.  A rollback puts back any `uv.lock` an installer rewrote.  psk-recorder gets a private, writable `/tmp`.  The wspr-uploader warning about a stale links record now names the one file to delete.  The rig's nested test installed v3.82 from scratch, and its update test carried a v3.81 station forward to this code and back with no exception.  ⚠ **No station has yet installed v3.82 from scratch on hardware**, and no one has yet seen the menu or the colours on a real monitor.  The v3.81 note follows.

sigmond-appliance v3.81: v3.78 plus sink-control step 2b part 2 (sigmond writes each client's upload switch into `pipelines.d/` and `site.toml` together, and `smd sink off` stops a linked wspr-uploader rather than disabling it), Rob's UberSDR builds of wsprd and jt9 as the default decoders, `smd watch usb`, and two install fixes: hf-timestd's chrony script now carries its execute bit, and superdarn-sounder's install no longer rewrites its own `uv.lock`.  The rig's nested test installed v3.81 from scratch, and its update test carried a v3.78 station forward to this code and back.  ⚠ **No station has yet installed v3.81 from scratch on hardware.**  ⚠ Rolling a station back to v3.78 leaves superdarn-sounder's `uv.lock` modified; v3.82 fixes this.  The v3.78 note follows.

sigmond-appliance v3.78: v3.77 plus sink-control step 2b part 1 (hs-uploader reads `pipelines.d/`, its store moves to version 3, and nothing a station sends changes), the pairing fix for sudo-rs hosts, and Rob's RX888 recovery changes.  v3.77 added the `smd restart <client>` fix to v3.76.  Michael installed v3.78 from scratch on AC0G-B4 on 2026-10-22: bring-up finished `ok` with every service running (one RX888 replug behind a new hub).  ⚠ **No IPv6-only site has yet installed v3.78 from scratch**; the IPv6 fix it carries was proven by hand on a live IPv6-only station.  The v3.76 note follows.

sigmond-appliance v3.76 (built from 4b7ce17): v3.75 was installed on hardware by AI6VN (2026-10-21) at a WIRED IPv6-ONLY site and came up **unreachable** — a forwarding Proxmox host drops every router advertisement unless `accept_ra` is 2, so the station lost its IPv6 default route and never learned the RA's DNS64 resolver, and remote access could not resolve its own server name.  v3.76 is v3.75 plus that fix, which was proven on the live station by hand (the default route and the RDNSS server returned within seconds).  ⚠ **v3.76 has not yet been installed from scratch**; the nested rig test does not exercise this path, because it runs dual-stack with working DNS.  ⛔ Do not install v3.74 or v3.75 at a site with no IPv4.
