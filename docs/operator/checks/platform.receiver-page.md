# Check: receiver page

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond f3b0c6e on 2026-11-18 — whole page re-read; every message, threshold and check id checked against lib/sigmond/commands/check.py. Earlier: sigmond 783f674 on 2026-10-27 — code (lib/sigmond/commands/check.py)
> **Canonical for:** what the receiver page check in `smd check` means

Check id: `platform.receiver-page`

## What it looks at

The receiver page (`ka9q-web`) shows the radio's spectrum in a browser. The
check asks `http://127.0.0.1:8081/` inside the VM and waits up to 3 seconds
for status 200.

## What healthy looks like

```
ok    receiver page  http://127.0.0.1:8081 answers
```

## What each message means

**FAIL: `http://127.0.0.1:8081 does not answer: <reason>`**
The page server refused or timed out. The reason names the cause, for example
"Connection refused".

**FAIL: `http://127.0.0.1:8081 does not answer: status N`**
The server answered, but with any answer other than 200 OK.

**WAIT: `... waits on dormant radiod`**
The radio receiver was not plugged in, so sigmond has not started the radio.
Plug the RX888 in, run `smd status`, then `smd adopt <name>` for the name it
lists as adoptable.

## What to do

Tell the fleet admin.

## Where to look closer

Run `smd status` in the VM, or open the Overview screen in the TUI
(`smd tui`). Both show the state of the `ka9q-web` service.

## Two further FAIL lines

Any check can print one of two generic FAIL lines. See "When a check cannot
run" in the checks README.
