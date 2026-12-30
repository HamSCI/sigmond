# Check: WSPR

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond f3b0c6e on 2026-11-18 — whole page re-read; every message, threshold and check id checked against lib/sigmond/commands/check.py. Earlier: sigmond 783f674 on 2026-10-27 — code (lib/sigmond/commands/check.py)
> **Canonical for:** what the WSPR check in `smd check` means

Check id: `decode.wspr`

## What it looks at

WSPR (pronounced "whisper") is a weak-signal mode. Stations send short
beacons, and other stations report hearing them. The `wspr-recorder` service
decodes WSPR from the radio every two minutes. The check adds up the spots
(reports of one heard beacon) its journal logs over the last 10 minutes.

## What healthy looks like

```
ok    WSPR  38 spots in the last 10 min, on 6 bands
```

## What each message means

**`--` not on this station**
`wspr-recorder` is not installed. Nothing to do.

**WAIT: `no spots yet; wspr-recorder started N min ago, wait 12 min`**
The decoder started recently. Wait.

**FAIL: `no WSPR spot in 10 min.  Check the antenna and its cable first; if they are fine, tell the fleet admin.`**
The decoder runs and hears nothing. Check the antenna and cable.

**FAIL: `no WSPR spot in 10 min.  The radio (radiod) is not running; tell the fleet admin.`**
The radio program `radiod` is not running (stopped or failed). Tell the fleet admin.

**FAIL: `wspr-recorder is <state>.  Fix: smd start wspr-recorder`**
The line names the state the service has: `inactive`, `failed` or another word. Run the command the line gives.

**FAIL: `wspr-recorder keeps restarting.  Tell the fleet admin.`** and
**`wspr-recorder is installed but has no service.  Tell the fleet admin.`**
The service crashes or does not exist. Tell the fleet admin.

**WAIT: `wspr-recorder is ...; bring-up has not started it yet`** or
**`...; it starts once the SDR is plugged in`**
See the bring-up check page. Wait, or plug the SDR in.

**`...; decoders: ubersdr held by operator override, parity FAILED; sigmond will not switch it`**
Added to any of the lines above when `/etc/sigmond/coordination.toml` sets
`[decoders] operator_override = true`. Your site chose this decoder build by
hand; sigmond keeps it. The parity part appears only when the build's check
against WSJT-X did not pass. Nothing to do unless that choice was not yours
([day-2.md, "Holding a decoder build by hand"](../day-2.md#holding-a-decoder-build-by-hand)).

**WAIT: `... waits on dormant radiod`**
The radio receiver was not plugged in, so sigmond has not started the radio.
Plug the RX888 in, run `smd status`, then `smd adopt <name>` for the name it
lists as adoptable.

## What to do

Follow the line.

## Where to look closer

Run `smd watch wspr` in the VM. It shows the spots decoded in each
two-minute cycle. For uploads run `smd watch uploads`.

## Two further FAIL lines

Any check can print one of two generic FAIL lines. See "When a check cannot
run" in the checks README.
