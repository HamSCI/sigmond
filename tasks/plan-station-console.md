# Plan: one web console for the station

**Status:** design, 2026-12-26, for review.  No code yet.  Michael settled the five questions
behind it the same day (last section).  The clickable mock-up of 2026-12-23 shows the look.

## What we want, and why

Suppose a decoder stops at three in the morning.  Today the operator opens the station's web
page and may see that something stopped, but the page can't restart it.  For that they open a terminal, log in
over ssh, and either know the right `smd` command or start the text interface, `smd tui`.

We want them to do it on the page: see that the decoder stopped, read its last log lines, press
Restart, and watch it come back.  The same page should let them add a recorder, change a
setting, or find out why data stopped arriving.

So station-web, which today only shows things, becomes the place where an operator also acts.
The text interface retires once the page can do everything it did.

Three things stay as they are:

- `smd` remains the one way to change a station.  The console runs `smd` commands; it never
  edits a config file or calls systemd by itself.
- Anyone who can open the pages today can still look without signing in.
- The fleet view stays on wd30.  A station's console shows that station alone.

## What the operator sees

Every page carries the same header: the station's name, its release, the timing tier (which
clock the station trusts now), and the number of open problems.  Below it sit eight areas.

| Area | What it answers or does |
|---|---|
| Station | Does it work?  Each problem stands beside the action that clears it |
| Clients | Each recorder's state, last data, CPU and memory; restart, stop, add, remove, configure |
| Science | Today's timing, propagation, ionosphere, GRAPE and test-signal pages |
| Radio | Each radiod, its channels and USB health; opens ka9q-web |
| Diagnose | Logs, the verifier's report, network tests, resources |
| System | Release and updates, backup, CPU placement, remote access |
| Lab | Later: try a new client for a set time, then remove it |
| Docs | Today's documentation and command reference |

ka9q-web, the magnetometer page and the FRC dashboard appear inside this frame as they stand.
Their authors keep their code and their look.  We can offer them our stylesheet later.

ka9q-web opens only when someone asks for it, because each viewer makes radiod create a
spectrum channel and an audio channel.  One caution about it: ka9q-web can retune radiod, and
it asks for no login today.  Framing it changes neither fact.  Whether it should need a sign-in
remains open, for Michael and Rob.

## How a change happens

Take the restart again.

1. The operator presses Restart beside `psk-recorder`.
2. The page shows the command, `smd restart psk-recorder`, and what it will touch.
3. The operator confirms.
4. The command's output appears line by line as it runs.
5. The page shows the result, and the station keeps a record: who, what, when, and how it ended.

Every change follows these five steps.  Where `smd` offers a dry run, step 2 shows the dry run's
own words.  `smd restart`, `start`, `stop` and `disable` have none today, so they gain a
`--dry-run` first.

## The parts

```mermaid
flowchart LR
  B[Browser] -->|port 8000| N[nginx]
  N --> W[station-web<br/>no root rights]
  N --> F[FRC dashboard, ka9q-web,<br/>magnetometer page]
  W -->|unix socket: action,<br/>arguments, session| J[sigmond-jobs<br/>root, fixed list]
  J -->|one systemd unit per job| S[smd command]
  S --> L[job log and record]
  L --> J
```

### station-web stays without root rights

station-web runs today as its own user in a tight sandbox.  It reads files, starts no other
program, and writes one thing: an empty request file that asks sigmond for a fresh check.  It
keeps that sandbox.  It gains one permission, to talk to the job service.

### sigmond-jobs carries out the changes

A new small service runs as root and listens on `/run/sigmond/jobs.sock`.  It holds a fixed list
of actions.  Each action names one `smd` command and says what its arguments may look like: a
client name must name an installed client, an instance must exist, a number must fall in a range.
The service refuses anything else, and it never passes text to a shell.

Three rules matter more than the rest.

**The job service checks the sign-in itself.**  station-web passes along the browser's session,
and sigmond-jobs decides whether it holds and what role it carries.  If station-web only said
"this user may," then a fault in station-web would open every action.  This way, a fault there
exposes the sessions that pass through it, and nothing more.

**Only station-web's account may open the socket.**  Every recorder belongs to the `sigmond`
group, so that group won't do.  The socket gets a group of its own, and the service also asks the
kernel which account called.

**A job outlives the page.**  An align can restart station-web, and nothing stops it from
restarting sigmond-jobs too.  So each job runs as its own systemd unit and writes its output to
`/var/lib/sigmond/jobs/<number>/`.  When the page comes back, it reads the same log and carries on.

One job runs at a time, since `smd` already takes a lock for every change.  A command that
systemd starts will wait up to 15 minutes for that lock; the service turns the wait off, so a
second person learns at once that the station is busy, and with what.  Jobs run at low priority and off
radiod's CPU cores, so that no button costs samples through CPU load.

Idle, the service should need 20 to 40 MB.  That number comes from reading, not measurement;
the first step measures it.

## Signing in

Looking needs no sign-in.  Changing does.

A browser can't use an ssh key.  But anyone who holds a key to the station can already run
commands on it, and one of those commands can vouch for a browser:

```text
$ smd console login --role operator --for "Nathaniel's laptop"
Open this once, within 10 minutes:
  http://<station>:8000/signin#<one-time code>
```

Opening the link trades the code for a session, kept in a cookie that scripts on the page can't
read.  The code works once.  It sits after the `#`, which browsers don't send, so it reaches no
server log.  The station stores only a fingerprint of the code and of the session, never the
values themselves.

| | Operator | Project |
|---|---|---|
| Who | the person who looks after this station | Michael, Rob, and those they name |
| May do | restart, start, stop, add, remove and configure clients; ask for a fresh check; update the station to the newest blessed release | all of that, and test versions, going back to an older one, CPU placement, radiod, backup and restore, remote access |
| Session lasts | 30 days | 1 hour |

`smd console sessions` lists who has signed in, and `smd console revoke` ends one session or all.

The cost: an operator without an ssh key needs someone who has one to send the first link, and a
new one each month.  Someone who owns the station and holds root already may make a project link
for themselves.  The two roles guard against mistakes and stolen sessions.  They don't limit a
person who has root.

### What plain HTTP leaves exposed

The pages travel unencrypted on the station's own network.  Someone who can listen there could
copy a session and use it until it ends.  Remote access has less of this trouble, because its
tunnel carries encryption wherever the gateway offers it.

HTTPS would close the gap, but a browser trusts a certificate for a public name, and a station
at home has none.  A certificate the station makes for itself brings up a warning on every
new browser, and teaches people to click past warnings.  I don't know the best answer yet.

For the first release I propose three limits: project sessions last one hour, every change must
come from the console's own page (the browser states where a request came from, and a request
that doesn't say gets refused), and public sites offer no changes on the local network at all.

### Schools, libraries and museums

A site profile marks these stations as public.  There nginx serves two doors.  The one that faces the local
network carries the viewing pages alone: no sign-in, no actions, and no ka9q-web until we decide
otherwise.  The second carries the full console, listens on another port, and only remote access
reaches it.  The gateway's port numbers don't change; on a public station the "station pages"
channel points at the second door.

nginx enforces this, and sigmond-jobs doesn't rely on it: a session still has to hold.

## Actions, and what each one needs

| Action | Command | Role | Ready today? |
|---|---|---|---|
| Check now | request file, as today | none | yes |
| Restart, start, stop, disable | `smd restart` and the others | operator | needs `--dry-run` |
| Add or remove an instance | `smd admin instance add`, `remove` | operator | yes, both have `--dry-run` |
| Add a client | `smd install <client>` | operator | yes, catalog clients at the release's commit only |
| Remove a client | `smd component remove` | operator | needs a plan view without `--purge`; the console never purges |
| Change a setting | `smd config set` | operator | new, see below |
| Uploads on or off | `smd config upload`, `smd sink` | operator | yes |
| Update to the newest blessed release | `smd align`, then `--apply` | operator | yes |
| Install a test version, or go back to an older one | `smd align --manifest`, `--release`, `--allow-rollback` | project | yes |
| CPU placement | `smd admin diag cpu-affinity` | project | yes |
| Backup, restore | `smd config backup`, `restore` | project | yes |
| Remote access | `smd remote on`, `off` | project | yes; the page warns before `off` cuts its own branch |
| radiod tuning, SDR labels | none | project | new commands |

The text interface has six actions with no `smd` command behind them: live radiod tuning, SDR
labels and RX888 settings, version policy, its general settings form, activating remote access,
and a git pull when it starts.  Tuning, SDR settings and the settings form become `smd` commands
before the console offers them.  `smd align` has replaced version policy, and `smd remote` covers
remote access.  The git pull goes away, because stations take their code from a release.

### An operator may update the station

When a new release appears, the Station page says so and offers it.  The operator sees the dry run
first: what moves, which recorders restart, and whether radiod restarts, which stops all recording for
about a minute.  Then they confirm.

The console gives an operator one version to choose, the newest release the project has blessed.
They can't name another version or go back to an older one.  So a stolen operator session
could, at worst, install a tested release at a bad moment.

An update takes 10 to 30 minutes on a busy station.  If it stops partway, the page says what moved,
what didn't, and which programs still run the old code, and it tells the operator to call us.  `smd align`
prints all of that today.

### Settings need the client's help

Each client owns its config file, and sigmond has promised not to write inside it.  Today
`smd config edit` opens a text editor, which a web page can't use.

I propose that a client describe its settings: the name, what it means in a sentence, the kind of
value, the allowed range, and whether a change needs a restart.  The console draws a form from
that description.  `smd config set` hands the new values to the client, which checks them, writes
its own file and keeps the old one.  A client that offers no description shows its settings
read-only.

This adds a section to the client contract, so it deserves its own review.  psk-recorder makes a
good first case, since most stations run it.

## Clients bring their own pages

Today a new science client needs a change inside station-web before anyone can see its data.
Instead a client will declare its pages in `deploy.toml`, beside the services it already declares
there.  sigmond writes the nginx part and adds the link to the menu.  The FRC dashboard already
works this way by hand: sigmond v3.103 writes its nginx part and turns it on.  This makes the same path open to
every client.

```toml
[[web.panels]]
name = "GRAPE"
area = "science"
kind = "files"          # or "socket", for a page with its own server
path = "/var/lib/timestd/products/web"
```

The catalog, not the client, decides whether a page may appear, so a stray checkout can't add
itself to the station's menu.

## Order of work

Each step ships alone and leaves the station better than it found it.

1. **Freeze the text interface.**  Remove its git pull and fetch.  Fix nothing else in it.
2. **The frame.**  The shared header and eight areas, with today's pages inside.  station-web moves
   to a unix socket behind nginx on every station, as decided on 2026-12-18.  v3.103 already
   puts nginx in front wherever the FRC dashboard runs.
3. **Sign-in and the job service,** with four actions: restart, start, stop, and the align dry run.
   Read-only pages for logs, the verifier and resources.
4. **Clients.**  Add, remove, upload switches, and settings for psk-recorder first.
5. **System and Radio.**  Updates with `--apply`, for operators too, CPU placement, backup, then the new radiod commands.
6. **Pages that clients declare.**
7. **First install in the browser,** on our image only.  Bare metal keeps the command line.
8. **Retire the text interface.**  `smd tui` prints the console's address.  Two commands borrow
   its formatting code (`bin/smd` and `commands/timing_show.py`), so that moves out first.

Step 1 can join v3.103.  Step 3 waits for the security work's trial on AC0G-B4, because it opens
the first path from a web page to root.  The Lab needs its own design.

## Where each text screen goes

| Text screens | Console area |
|---|---|
| Overview, Activity | Station |
| Lifecycle, Components, Install, Configuration, PSWS | Clients |
| Timing, Timing authority, Authority, Annotation quality, GPSDO | Science |
| Radiod, Receiver channels, SDR inventory, ka9q-watch | Radio |
| Logs, Verifier, Validate, Network, Environment, Resources | Diagnose |
| Apply, Backup, Restore, CPU affinity, CPU frequency, Remote access | System |
| Guided bring-up, Setup wizard | the browser install, step 7 |

`tests/test_tui_parity.py` already fails when a text screen loses its `smd` command.  A matching
test will list these screens and fail while any lacks its page.  The text interface retires when
that list empties.

## How we'll know it works

On a canary, an operator signs in with a link, restarts a client, adds an instance and runs an
align dry run, all from the browser.  Each shows its command and its output.  Then we try to
break it:

- An expired, reused or altered link signs nobody in.
- An operator's session can update to the newest blessed release, and can't install a test version,
  name a version or go back, even with a hand-made request to station-web.
- An update that stops partway leaves a page that says what happened and what to do.
- A recorder's account can't open the job socket.
- A client name such as `x; reboot` gets refused before any command runs.
- Another web site can't start an action in a signed-in browser.
- station-web restarts in the middle of a job; the job finishes and the page shows its end.
- On a public site, the local network finds no sign-in page and no action.
- radiod loses no samples while an align runs from the console.

We also measure the memory and CPU cost on AC0G-B4, before and after.

## Draft for Nathaniel: what must an operator be able to do?

This list comes from us, not from operators.  We would like him to strike, add and reorder.

1. After an install, see whether the station works, and if not, what to do next.
2. Once a day, see in under a minute whether anything needs attention.
3. Restart a recorder that stopped.
4. Read why it stopped, and send that to someone who can help.
5. Add a recorder or a magnetometer, and remove one.
6. Change a recorder's frequencies.
7. Correct the callsign, grid or antenna description.
8. See that the station's data arrived, and when.
9. Turn uploads off and on.
10. Know how much disk remains, in days.
11. Take the update when a new release appears.

## What Michael decided, 2026-12-26

1. Two roles, operator and project.  Someone with an ssh key makes a one-time link; the browser
   then stays signed in.  Public sites show viewing pages on their own network and take changes
   only through remote access.
2. An operator may update the station to the newest blessed release.
3. First install runs in the browser on our image, later.  Bare metal keeps the command line.
4. The text interface gets no more fixes, apart from removing its git pull.
5. ka9q-web, the magnetometer page and the FRC dashboard appear as they stand.
6. We draft the operator's list, and Nathaniel corrects it.

## Still open

- HTTPS on a home network.
- Whether ka9q-web should need a sign-in to retune (Michael and Rob).
- Rob's view of the nginx layout and of the job service.
