# Plan: live-publisher as a sigmond client

**Status (2026-12-14):** local branch `live-publisher-client`, not pushed.
Done here: the catalog entry, the CPU-affinity entry, the operator's switch
`smd config live-publisher mag --on|--off|--default`, and the magnetometer
exception drafted into `docs/public-data-policy.md` rule 2 for review.  The
client itself lives in HamSCI/live-publisher (its `docs/DESIGN.md`).
Deferred: the items under "Later".

## What it does

live-publisher sends a station's live public feeds to the HamSCI relay.  The
station opens the link; nothing on it listens.  Its first feed carries the
magnetometer's reading once a second, which mag-recorder already offers on
`/run/live-publisher/feeds.sock`.

Michael, 2026-12-14: every station with a magnetometer should publish it
unless its operator says no.  So the `mag` feed starts on where
`/dev/ttyMAG0` exists and off where it does not.  Doppler strips and
waterfalls, when they join, start off.

## Sigmond's part

| Piece | Where | State |
|---|---|---|
| Catalog entry, discretionary (in no profile), `hardware_gated` on the magnetometer | `etc/catalog.toml` `[client.live-publisher]` | done |
| A row in the release list | `lib/sigmond/release_list.py` `ROWS` | done; the next `release/components.toml` needs a pushed commit for it |
| Keep it off radiod's cores | `lib/sigmond/cpu.py` `AFFINITY_UNITS` | done |
| The operator's switch | `smd config live-publisher mag --off` (`lib/sigmond/commands/live_publisher.py`) | done |
| Policy text: the magnetometer opts out | `docs/public-data-policy.md` rule 2 | drafted, for Rob's review |
| Status in `smd status` | the client's `inventory --json` carries `live` (feeds, link) | client side done; sigmond shows it generically |

The switch writes `[feeds.mag] enabled` in
`/etc/live-publisher/live-publisher.toml`.  The client renders that file only
when absent, so updates and aligns keep an operator's `false`.  An operator
may opt out before the client is installed: the file waits.

## Later

1. **A profile.**  To reach every station with a magnetometer, live-publisher
   must install with mag-recorder: in `[profile.dasi2].clients`, or pulled by
   mag-recorder.  That moves the frozen bring-up plans
   (`tests/data/bringup_plan_snapshot_9d77c22.json`), so it waits for a
   decision.
2. **The relay's list of stations.**  The relay reads
   `/etc/live-relay/allowed_signers`.  `live-publisher allowed-signers DIR`
   builds it from the `<station>.pub` files `smd fleet pubkeys` harvests; a
   script beside `server/heartbeat/authorize-stations.sh` could do both steps
   against the roster.  Later still, the relay reads the fleet registry and a
   "live" scope.
3. **Pause.**  The client closes its link while `/run/live-publisher/pause`
   exists.  Nothing in sigmond writes it yet; the satellite-link and
   memory-pressure triggers belong with the capacity work.
