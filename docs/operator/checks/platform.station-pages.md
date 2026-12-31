# Check: station pages

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond f3b0c6e on 2026-11-18 — whole page re-read; every message, threshold and check id checked against lib/sigmond/commands/check.py. Earlier: sigmond 783f674 on 2026-10-27 — code (lib/sigmond/commands/check.py)
> **Canonical for:** what the station pages check in `smd check` means

Check id: `platform.station-pages`

## What it looks at

The station pages (`station-web`) give the station its own web site: status,
this check list, and the documentation. The check asks
`http://127.0.0.1:8000/` inside the VM and waits up to 3 seconds for status 200.

## What healthy looks like

```
ok    station pages  http://127.0.0.1:8000 answers
```

## What each message means

**FAIL: `http://127.0.0.1:8000 does not answer: <reason>`**
The page server refused or timed out. The reason names the cause.

**FAIL: `http://127.0.0.1:8000 does not answer: status N`**
The server answered with any answer other than 200 OK. `status 502` means the
front server runs and station-web does not: run `smd restart station-web`.

## What to do

Tell the fleet admin. This explanation reaches you only through these pages,
so run `smd check` in the VM to see the line, and send it on.

## Where to look closer

No `smd watch` target covers the station pages. The reason after the colon in
the line says what the check met.

## Two further FAIL lines

Any check can print one of two generic FAIL lines. See "When a check cannot
run" in the checks README.
