"""Let the operator's accounts read settings that only a service may read.

chirp-recorder's settings can hold the station's precise position, so the file
is 0640 root:chirprec.  `smd status` runs as the operator, who is in the wsprrec,
pskrec and timestd groups and was never in chirprec.  So it printed a red
"Permission denied" for a client in good health (KE9AEY, 2026-12-28; every
station with chirp-recorder).

Only chirprec is granted here.  The host wizard grants the older groups when it
builds a station, and a station built another way keeps what its owner chose.
"""
from __future__ import annotations

import grp
import pwd
from typing import Callable, Optional

GROUPS = ("chirprec",)
#: The two accounts the wizard makes.  `sigmond` is a system account (uid 999).
WIZARD_ACCOUNTS = ("hamsci", "sigmond")
FIRST_PERSON_UID = 1000


def operator_accounts() -> list[str]:
    """The wizard's accounts, and each person in the sigmond group.  A service
    in that group (timestd) has a system uid and is left out."""
    try:
        members = grp.getgrnam("sigmond").gr_mem
    except KeyError:
        members = []
    out = []
    for name in sorted({*WIZARD_ACCOUNTS, *members}):
        try:
            uid = pwd.getpwnam(name).pw_uid
        except KeyError:
            continue
        if name in WIZARD_ACCOUNTS or FIRST_PERSON_UID <= uid < 65534:
            out.append(name)
    return out


def missing() -> list[tuple[str, str]]:
    """(account, group) pairs still to grant; a group not on this machine is
    skipped."""
    out = []
    for group in GROUPS:
        try:
            g = grp.getgrnam(group)
        except KeyError:
            continue
        for name in operator_accounts():
            if name not in g.gr_mem and pwd.getpwnam(name).pw_gid != g.gr_gid:
                out.append((name, group))
    return out


def grant(run: Callable) -> list[tuple[str, str, bool]]:
    """Grant what is missing.  `run(argv)` returns a CompletedProcess."""
    return [(name, group, run(["usermod", "-aG", group, name]).returncode == 0)
            for name, group in missing()]


def unreadable_note(message: str, euid: int) -> Optional[str]:
    """What to say instead of a fault when a client's report failed only because
    this account may not read its settings.  None for any other message, and
    for root, whom permissions never stop."""
    if euid == 0 or "Permission denied" not in message:
        return None
    path = message.split(":", 1)[0].strip()
    what = path if path.startswith("/") else "its settings"
    return (f"{what}: not readable from this account, so not checked "
            f"(log out and in after an align, or use: sudo smd status)")
