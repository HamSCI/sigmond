# Plan: sigmond installs and updates the FRC contesting dashboard

**Status:** built 2026-12-26 on branch `frc-contesting`, for v3.103; no station has run it.
HamSCI/frc_contesting PR #79 merged into `dashboard-integration` on 2026-12-26; PR #80 the same day, with the
component's root `deploy.toml` and `scripts/install.sh`. The list pins the merged commit and the
station-web commit that adds the menu link. Left: the v3.103 rig ladder, then AC0G-ND and W2NAF as
the takeover test.

frc_contesting's `main` stays the standalone dashboard, without the sigmond files. The catalog names
`branch = "dashboard-integration"`, so `smd install` without a release list and `smd update --latest`
follow that branch. It must not be deleted or force-pushed: align accepts a pin only while an origin
branch contains it.

Michael decided (2026-12-26): standard on every station, nginx on port 8000, the menu link always
shown. Built as:

- `standard_with = ["station-web", "psk-recorder"]` in the catalog. Where topology enables both and
  does not name `frc-contesting`, `smd align --apply` installs, enables and starts it. Topology
  `enabled = false` keeps it off.
- `clients` of the `dasi2` and `client` profiles, so bring-up installs it. `wd` and `base` leave it out;
  align adds it there only if the station runs both parents.
- `lib/sigmond/web_front.py` writes the nginx site, and takes over the hand-made one on AC0G-ND and
  W2NAF, which it knows by its hash. An edited copy counts as the operator's own and stays.

## Why

Nathaniel Frissell approved the lean dashboard after seeing it on W2NAF, and wants sigmond to be the
main way stations get it (relayed by Michael, 2026-12-26). AC0G-ND and W2NAF run it today from
hand-made installs that no release lists and `smd align` does not know.

## What sigmond needs, and what stands in the way

sigmond treats `/opt/git/sigmond/<name>` as one git checkout, with `deploy.toml` and `install.sh` at its
root. HamSCI/frc_contesting holds two clients (`frc-spot-store`, `frc-dashboard`) in subfolders, joined
to `/opt/git/sigmond/` by hand-made symlinks. A symlinked folder has no `.git`, so the release list
cannot pin it and align cannot tell when it moved.

## Recommended: one component, `frc-contesting`

Add a root `deploy.toml` and `scripts/install.sh` to frc_contesting. The installer calls the two that
exist; `deploy.toml` lists both services.

From reading the code (not yet run):

- `_align_run_install` runs a checkout's `scripts/install.sh` after a move, so an update builds both venvs.
- `lifecycle.resolve_units` reads units from the component's `deploy.toml`, so start, stop, status and
  align's restarts cover both services.
- The release list pins one commit for both halves, so writer and reader never drift apart.

Rejected: a new catalog field for "this client lives inside that checkout". It would touch clone, pin,
staleness and restart code that every other component depends on, for one user.

### Work in frc_contesting (after PR #79)

1. Root `scripts/install.sh` (accepts `--yes`), root `deploy.toml`, and a small `frc-contesting` command
   for `version`, `inventory` and `validate`, which reports both services.
2. Keep the subfolder installers working. Decide whether the two symlinks stay: while they exist,
   discovery also lists `frc-spot-store` and `frc-dashboard` as separate clients.
3. Pass `smd admin diag drop-in frc-contesting`.

### Work in sigmond (this branch)

1. `etc/catalog.toml`: `[client.frc-contesting]`, requiring ka9q-python and psk-recorder/wspr-recorder's
   sink; placed in a profile per decision 1.
2. `release_list.ROWS` and `release/components.toml`: one row, at a commit on HamSCI/frc_contesting.
3. `cpu.AFFINITY_UNITS`: `frc-spot-store@.service` and `frc-dashboard@.service` as `other`, so neither
   runs on radiod's cores.
4. nginx per decision 2; uninstall removes the frc snippets.
5. Adopt ND and W2NAF: replace the hand-made install without losing their spots.
6. Docs: COMPONENTS.md, ports.md, CHANGELOG. Tests first for each step.

## Decisions for Michael

1. **Default or optional?** Recommended: optional first (`smd install frc-contesting`), then the dasi2
   core list one release later. It adds about 125 MB on W2NAF and about 206 MB on ND, and only two
   stations have run it, for days.
2. **How do visitors reach `/frc/`?** They use station-web's port 8000, which station-web holds itself, so
   `/frc/` there returns 404 until nginx takes the port. ND and W2NAF were changed by hand: nginx on 8000
   and 80, station-web on 127.0.0.1:8001. Recommended: sigmond makes that same change, but only on
   stations that install the dashboard. That delivers part of the ledger item `nginx-standard-web-front`
   and leaves the fleet-wide move to its own release.
3. **The station-web menu link (station-web PR #1) shows on every station.** Under "optional", it leads to
   a 404 wherever the dashboard is absent. Recommended: show it only where the dashboard is installed.
   This changes Michael's 2026-12-24 choice ("Always show the link").

## Release

Not v3.101 (in canary) and not v3.102 (candidate list cut 2026-12-25), unless Michael says otherwise.
Then: rig ladder (fresh image, bare metal, update), canary on SIGMA, and ND and W2NAF as the adoption test.

**Check:** on a canary, `smd install frc-contesting` alone leaves both services running and `/frc/`
answering 200 on port 8000; the next `smd align --apply` moves both to a new pin and restarts them;
`smd remove frc-contesting` puts station-web back on 8000; radiod logs no FFT LATE in 24 hours.
