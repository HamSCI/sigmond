# Principles we learned the hard way

> **Audience:** all
> **Status:** current
> **Verified against:** sigmond 717b586 on 2026-12-17 — the project's lessons record
> **Canonical for:** the working principles behind Sigmond and its clients, and how they change

We built Sigmond and its clients while learning digital signal processing, precise timing and fleet operations as we went. Much of what follows we got wrong first. Each principle names the mistake that taught it, so a new developer can see why it holds.

This page changes as we learn. [How this page changes](#how-this-page-changes) says when, and how to propose a change.

## Measuring time

1. **One measurand, one ruler.** Decide what quantity you measure, and measure it with one ruler you can name. Our early timing mixed the host's clock, the radio's sample count and arrival times, and every mix hid an error. *Learned:* labels that came out 20 ms off, and checks that agreed because they shared a path with what they checked.
2. **Measure the quantity you mean.** A spread in *when samples reached the host* is not the precision of a GPS pulse's edge. A check that judged the wrong spread kept stations off their best timing source for up to 66 hours at a time.
3. **Know each reading's age.** A time reading that arrived 30 s ago, used as if it arrived now, makes a 30 s error. This one came back about eight times, each time patched where it showed, before we built one fix for all of them.
4. **Expose timing faults; correct only what the data have earned.** Publish each label's uncertainty honestly. Apply a correction only once its own record shows it accurate enough.
5. **The data decide which source to trust.** Rank time sources by their measured accuracy, not by their tier's name. The fallback for GPS loss must be judged with GPS gone. Measure it that way before you trust it.

## Moving data

6. **Count loss at every stage, with rulers you have calibrated.** A loss you cannot place, you cannot fix. Counting only at the radio missed losses in our own network plumbing. Counting only at the client missed losses in the radio's own firmware.
7. **Data is not delivered until the destination holds it.** "The upload exited cleanly" is not delivery. Check the receiving end, every day, by machine.
8. **Run with purpose.** A process runs because its input exists: a USB device present, a signal on the air. A service that starts before its device appears logs a false failure on every boot.

## Building and testing

9. **A test you never saw fail proves nothing.** Write the test first, watch it fail for the right reason, then fix. Mutation-check a fix: break the code on purpose and confirm the test notices.
10. **A recurring fault wants a structural fix.** When a mechanism comes back, find every place it can still live. Twice is a pattern.
11. **Small machines have budgets.** CPU, memory, memory bandwidth and disk run out together, and the operating system kills the wrong process first. Budget the whole station, not each service alone.
12. **Precision is a choice, made per step.** We moved the CODAR detector's FFTs to single precision and stopped repeating them. Its work on three test recordings fell from 17.7 s of CPU to 3.7 s, and its delays agreed within 4 ns. One mixing step still needed double precision, and only a test showed it.

## Working together

13. **Write state where the next person will find it.** A decision announced in a message and never recorded went unbuilt. A shared ledger, a message bus and dated notes keep two people, and their AI assistants, from undoing each other's work.
14. **Judge a program by its own goal.** A review that judges a program against a goal it never had produces confident, wrong advice. State the goal first.
15. **Prove it on real hardware before you call it done.** A fix reaches the field through seven steps, from commit to doing its job on a station. Report which step it has reached.

## How this page changes

These principles record what we know so far. We expect to sharpen some, add others, and drop any that later evidence contradicts.

- **At every release,** we compare this page with the lessons recorded since the last one, and revise it where they call for it.
- **A new principle** needs a mistake or a measurement behind it, and names it.
- **A principle that proves wrong** gets corrected here, and the log below says what changed our minds.
- **To propose a change,** open an issue on this repository and describe what taught you.

| Date | Release | What changed |
|---|---|---|
| 2026-12-17 | v3.99 | First version: fifteen principles |
