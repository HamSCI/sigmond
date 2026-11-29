# Getting fixes to every station

29 November 2026.  Michael Hauan and Claude.  Status: draft for Michael and Rob to settle.  Michael:
"this drives us both crazy and needs a better method."  Ops ledger item: fix-delivery.

## The problem

A fix lands on main, often on the machine where the trouble showed, and stops there.  The other
stations keep the fault we already know how to cure, or someone fixes it a second time.  Three
cases from one weekend:

- **ka9q-python 58c909e.**  Rob's session fixed MultiStream's multicast filter on 11-28 after
  KFS-MAIN's wspr-recorder overflowed.  It sat on main, unreleased.  B2 meanwhile dropped 1.6 M
  datagrams a minute, and psk and wspr there logged hundreds of gaps an hour.  I almost wrote the
  same fix again before finding it.
- **B2's jt9.**  B2 never received the UberSDR build that decodes MSK144.  It had no source
  checkout, so the rebuild check skipped it and called everything current (fixed in sigmond 86813a9).
- **The RTP wrap.**  The recorder's wrap fault has been known since 09-09.  On 11-28 it cost B4
  302 s on all six channels.

Four habits let this happen.

1. **A fix leaves only on a full release.**  The release ladder (`release/RELEASE.md`) builds images
   and runs nested, update and bare-metal tests before the canaries.  That fits a release.  It is
   far too heavy for one changed pin, and nothing marks a fix as urgent.
2. **A trial on one station is invisible, or undone.**  Testing 58c909e on B2 meant moving its
   checkout by hand.  The next `smd align` would put it back without a word, and nothing records
   that B2 runs ahead.
3. **No one sees what waits.**  The drift report compares a station with its release.  Nothing
   lists the fixes on main that no release carries yet.
4. **No one looks first.**  Nothing makes "has this been fixed already?" a step.

## Proposal

### 1. A fix lane beside the release train

A point release, vN.M, moves one or two component pins from the blessed release and nothing else.
It needs no new image: stations take it through `smd align` against the release home, and the next
full release folds it in.  Its ladder is short:

1. write the point list (the blessed list plus the changed pins), commit, bus, push;
2. canary on B4 and SIGMA, a few hours, with the check the fix names;
3. bless vN.M; stations align.

Rule: a fix to active data loss or a station fault goes out this way within days.  Features wait
for the train.

### 2. Pending fixes, in plain sight

For each component, list the commits on main past the blessed pin, and mark the ones tied to a
ledger problem.  Show it beside the drift report and on the fleet board: "hf-timestd: 3 commits
past v3.96, 1 fix (rtp-wrap)".  A waiting fix then reads like a fault.

### 3. Trials go through a recorded pin

A station that tests a fix gets a station-level pin override that sigmond records: `smd align`
honours it, the drift report shows it, and the bless knows which canary ran it.  No more
`git checkout` by hand.

### 4. The ledger closes the loop

Every fix already gets a ledger item, and the rules keep it open until its check passes on its
target stations.  Enforce that: a fix item whose targets include the fleet stays `pushed` until the
point or full release that carries it reaches those stations.  The ledger digest then lists every
fix still on its way.

### 5. Libraries publish when they push

ka9q-python, callhash and hamsci-dsp live on PyPI.  A tested fix there also gets its version, tag
and upload in the same step (Michael, 11-29; done for hamsci-dsp 0.11.0 the same day).

### 6. Look before building

Before writing a fix: read each repo's main past its release pin, the ledger, and the bus.  The
shared code graph, rebuilt nightly from pushed code, answers "where else did this change".

## What it costs

Point releases need a small `smd admin release-list --point` mode and a bless path that skips the
image rungs.  The pending-fixes view reads git and the ledger, both already on the devbox.  The pin
override touches align and drift.  Items 4-6 are rules, not code.

## Open

1. How short may a point release's canary be?  A few hours, or one full day?
2. Who may cut one: either of us alone, or both?
3. Does a point release go to every station at once, or follow the usual ladder?
