# Check: log rotation

> **Audience:** operator
> **Status:** current
> **Verified against:** sigmond fix/check-log-rotation on 2027-01-01 — code (lib/sigmond/commands/check.py), and a run on K9TRV-2
> **Canonical for:** what the log rotation check in `smd check` means

Check id: `platform.log-rotation`

## What it looks at

Once a day the system runs `logrotate`, which starts new log files and removes
old ones. The check reads how the last run ended, from the state of
`logrotate.service` and its journal for the last 48 hours. It also reads whether
`logrotate.timer` will start the next run.

## What healthy looks like

```
ok    log rotation  the last run had no errors
```

`--` with `logrotate is not installed` means this machine has no logrotate.

## What each message means

**wait: `the last run failed: /etc/logrotate.d/X is a leftover copy of Y.  This line clears at the next daily run.  Fix: sudo mv ...`**
A system upgrade moved a log's settings to a new file and left the old one
behind. Logrotate sees the same log twice, skips one of the files and reports a
failure every night. The two files are identical, and the package system lists
the old one as obsolete, so you can move it away. The other logs still rotate.

**wait: `the last run failed: <reason>.  run: sudo journalctl -u logrotate.service`**
Logrotate reported some other error. The line shows the first one. Logs that the
error does not touch usually still rotate.

**wait: `logrotate.timer is <state>, so logs do not rotate.  Fix: sudo systemctl enable --now logrotate.timer`**
Nothing starts the daily run. The logs grow until the disk fills.

## What to do

Type the command after `Fix:`. To see the result without waiting for the next
daily run, type `sudo systemctl start logrotate.service`, then `smd check`. Where
the line offers no `Fix:`, send the line to the fleet admin.

## Where to look closer

`sudo logrotate -d /etc/logrotate.conf` reads every file and prints what it would
do. It changes nothing.

## Two further FAIL lines

Any check can print one of two generic FAIL lines. See "When a check cannot
run" in the checks README.
