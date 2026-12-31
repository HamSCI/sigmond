# Check: uploads

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond f3b0c6e on 2026-11-18 — whole page re-read; every message, threshold and check id checked against lib/sigmond/commands/check.py. Earlier: sigmond 783f674 on 2026-10-27 — code (lib/sigmond/commands/check.py)
> **Canonical for:** what the uploads check in `smd check` means

Check id: `upload.uploads`

## What it looks at

The `hs-uploader` service sends the station's data to the science networks.
A site-wide switch says whether it sends, holds, or discards. The check reads
that switch, the uploader's backlog, and the time of the last confirmed
delivery. A confirmed delivery, an "ack", means the far end accepted the data.

## What healthy looks like

```
ok    uploads  on; last delivery 4 min ago, no failure in 24 h
```

## What each message means

**WAIT: `off, new station: it stores no spots until you confirm its name and place; run: smd setup confirm`**
A new station decodes but keeps nothing for sending, so no spot goes out later
under a wrong callsign. `smd setup` shows the callsign and grid square it will
use. When they are right, run `smd setup confirm` in the VM. The station then
stores its spots and still sends nothing.

**WAIT: `storing and sending nothing, new station; for the next step, run: smd setup`**
The station stores what it decodes and waits for you. `smd setup` shows each
sensor and what each recorder has stored. When you are satisfied, run
`smd sink upload`.

**FAIL: `off (<reason>).  Ask the fleet admin.`**
Someone turned uploads off, and the reason follows. Ask the fleet admin.

**FAIL: `hold (<reason>).  Ask the fleet admin.`**
Someone holds uploads back. Ask the fleet admin.

**FAIL: `cannot read the upload backlog: <reason>`**
The check cannot open the uploader's database. The reason names the cause. Tell
the fleet admin.

**FAIL: `N uploads failed for good in the last 24 h (<pipelines>).  Tell the fleet admin.`**
The far end refused these uploads, and the uploader gave up on them. Tell the
fleet admin, and name the pipelines.

**WAIT: `on since N min ago; the first delivery comes within 30 min`**
Uploads switched on recently. Wait.

**FAIL: `on, but nothing delivered in 30 min.  Tell the fleet admin.`**
Uploads run in principle, yet the far end confirmed nothing for half an hour.
Tell the fleet admin.

**WAIT: `... waits on dormant radiod`**
The radio receiver was not plugged in, so sigmond has not started the radio.
Plug the RX888 in, run `smd status`, then `smd adopt <name>` for the name it
lists as adoptable.

## What to do

Follow the line.

## Where to look closer

Run `smd watch uploads` in the VM for live upload events.

## Two further FAIL lines

Any check can print one of two generic FAIL lines. See "When a check cannot
run" in the checks README.
