# Check: wsprnet

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond c652764d + the commit that adds this page, on 2026-12-18 — every message, threshold and check id checked against lib/sigmond/commands/check.py
> **Canonical for:** what the wsprnet check in `smd check` means

Check id: `upload.wsprnet`

## What it looks at

This station never posts WSPR spots to wsprnet.org itself. It uploads them to
wsprdaemon.org, and a server there (wd30) posts them on to wsprnet. So the
uploads line only proves that wsprdaemon.org's gateway took the data. This
check asks wsprdaemon.org's public database two questions for each of the
station's WSPR reporter ids: what is the newest spot wsprdaemon.org stored,
and what is the newest spot wsprnet holds?

It asks wd30 first, then wd20, then wd10.

## What healthy looks like

```
ok    wsprnet  spots reach wsprnet via wd30, under 60 min behind
```

## What each message means

**WAIT: `wsprdaemon.org has the spots, but wsprnet is N h behind for <reporter>: its newest spot there is from HH:MM UTC; the delay is at wsprdaemon.org, not on this station; nothing to fix here`**
Your spots arrived, and wsprdaemon.org has them, but they have not reached
wsprnet yet. Nothing is lost: the server posts the backlog when it recovers.
Rebooting this station does not help. The fleet admin's board raises an
alarm for this by itself.

**WAIT: `wsprdaemon.org has stored no spot from <reporter> since HH:MM UTC.  If WSPR and uploads above are ok, the delay is at wsprdaemon.org, ...`**
wsprdaemon.org has stored nothing from this station for over an hour. Read
the WSPR and uploads lines above. If both are ok, the station decodes and the
gateway accepts its uploads, so the hold-up is on the server side (in
December 2026 a full disk on wd30 did exactly this for 16 hours). If either
is failing, fix that first.

**WAIT: `cannot ask wsprdaemon.org whether spots reach wsprnet (<reasons>); the internet path may be down`**
None of the three servers answered. Check this station's internet connection;
if it is fine, tell the fleet admin.

**--: `not judged: wsprnet shows no spot under <reporter> in 7 days (a merged site posts under its site name)`**
Some sites combine several receivers and post to wsprnet under one site name,
so wsprnet never shows the receiver's own name. Nothing to do.

## What to do

Follow the line. None of these messages asks you to change the station.

## Two further FAIL lines

Any check can print one of two generic FAIL lines. See "When a check cannot
run" in the checks README.
