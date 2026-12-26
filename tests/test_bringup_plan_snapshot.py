"""build_plan for every profile WITH clients is unchanged by the radiod-only work.

The radiod-only profile changed lib/sigmond/bringup.py (clientless plans get
their own Stage 1 and Stage 4).  A full station's plan must not move by one
step.  tests/data/bringup_plan_snapshot_9d77c22.json holds, for every
`[profile.*]` in etc/catalog.toml that has clients, across local/remote radiod,
sdr_absent True/False and with_optional True/False, each step's
[label, argv, check].

How the snapshot was made -- from the BASE, not from this code: the tree of
9d77c22 (the origin/main the radiod-only work was rebased onto; first made
at d1a11cc, where that work began) was exported to a temp dir,
`git archive 9d77c22 lib etc | tar -x -C $TMP`, and a short script put
$TMP/lib first on sys.path, read the profiles straight from
$TMP/etc/catalog.toml (no /etc/sigmond overlay) and wrote
`{"<profile>|local=..|sdr_absent=..|with_optional=..": [[label, argv,
check], ...]}` with json.dumps(indent=1, ensure_ascii=False,
sort_keys=True), stdin from /dev/null (so `configure radiod` takes
--non-interactive, as under pytest).  `snapshot_of()` below is that script's
loop; regenerate only with the base's code, never with this tree's.
"""
import dataclasses
import itertools
import json
import sys
import tomllib
from pathlib import Path

import pytest

from sigmond.bringup import build_plan
from sigmond.catalog import Profile

REPO = Path(__file__).resolve().parent.parent
SNAPSHOT = REPO / "tests" / "data" / "bringup_plan_snapshot_9d77c22.json"


def profiles_with_clients(catalog: Path) -> list:
    blocks = tomllib.loads(catalog.read_text()).get("profile") or {}
    out = []
    for name in sorted(blocks):
        b = blocks[name]
        prof = Profile(name=name, description=b.get("description", ""),
                       clients=tuple(b.get("clients", ())),
                       local_radiod_infra=tuple(b.get("local_radiod_infra", ())),
                       optional=tuple(b.get("optional", ())))
        if prof.clients:
            out.append(prof)
    return out


def snapshot_of(profiles) -> dict:
    out = {}
    for prof in profiles:
        for local, absent, opt in itertools.product((True, False), repeat=3):
            plan = build_plan(prof, local_radiod=local, sdr_absent=absent,
                              with_optional=opt)
            key = f"{prof.name}|local={local}|sdr_absent={absent}|with_optional={opt}"
            out[key] = [[s.label, list(s.argv), s.check] for s in plan.steps]
    return out


@pytest.fixture(autouse=True)
def _no_tty(monkeypatch):
    # build_plan reads sys.stdin.isatty() for `configure radiod`.
    class _In:
        def isatty(self):
            return False
    monkeypatch.setattr(sys, "stdin", _In())


# The one deliberate change since the base (2026-12-08 security review): the
# sink step runs bringup.provision_sink (O_NOFOLLOW, one link, fchown/fchmod)
# instead of the shell's chgrp/chmod by path.  Its label and place stay.
_BASE_SINK_ARGV = [
    'bash', '-c',
    'install -d -m 2775 -o root -g sigmond /var/lib/sigmond'
    ' && { [ -f /var/lib/sigmond/sink.db ] || '
    'install -m 664 -o root -g sigmond /dev/null /var/lib/sigmond/sink.db; }'
    ' && chgrp sigmond /var/lib/sigmond/sink.db'
    ' && chmod 664 /var/lib/sigmond/sink.db']


def _as_base(plan_steps):
    from sigmond.bringup import SINK_PROVISION_ARGV
    return [[label, _BASE_SINK_ARGV if argv == SINK_PROVISION_ARGV else argv,
             check] for label, argv, check in plan_steps]


# The second deliberate change (v3.100, Michael 2026-12-21): chirp-recorder
# takes codar-sounder's place in the dasi2 and client profiles.  It has no
# shared config, so bring-up configures it once per reporter instance
# (bringup._CONFIG_PER_RECEIVER); these plans name no reporter, so it gets no
# `configure` step and no `configured:` checkpoint.  Every other step keeps
# codar-sounder's place, under the new name.
def _codar_swapped(base_steps):
    def swap(x):
        if isinstance(x, str):
            return x.replace("codar-sounder", "chirp-recorder")
        if isinstance(x, list):
            return [swap(y) for y in x]
        return x
    return [swap(st) for st in base_steps
            if st[0] not in ("configure codar-sounder",
                             "checkpoint: codar-sounder configured")]


def test_every_profile_with_clients_plans_exactly_as_at_the_base():
    want = {k: _codar_swapped(v) for k, v in
            json.loads(SNAPSHOT.read_text()).items()}
    got = json.loads(json.dumps(snapshot_of(without_frc(
        profiles_with_clients(REPO / "etc" / "catalog.toml")))))
    got = {k: _as_base(v) for k, v in got.items()}
    assert sorted(got) == sorted(want)
    for key in sorted(want):
        assert got[key] == want[key], key


# The third deliberate change (v3.103, Michael 2026-12-26): frc-contesting is
# a client of dasi2 and client.  The base comparison leaves it out;
# the test below holds it to steps of its own.
FRC = "frc-contesting"


def without_frc(profiles):
    return [dataclasses.replace(p, clients=tuple(c for c in p.clients if c != FRC),
                                optional=tuple(c for c in p.optional if c != FRC))
            for p in profiles]


def test_the_frc_dashboard_only_adds_steps_that_name_it():
    profiles = profiles_with_clients(REPO / "etc" / "catalog.toml")
    without, got = snapshot_of(without_frc(profiles)), snapshot_of(profiles)
    added = 0
    for key, steps in got.items():
        rest = [s for s in steps if FRC not in s[0]]
        added += len(steps) - len(rest)
        # A shared step may list it among its names; its label stays.
        assert [s[0] for s in rest] == [s[0] for s in without[key]], key
    assert added


def test_the_snapshot_covers_every_profile_with_clients():
    want = json.loads(SNAPSHOT.read_text())
    names = {k.split("|")[0] for k in want}
    assert names == {p.name for p in profiles_with_clients(REPO / "etc" / "catalog.toml")}
    assert len(want) == 8 * len(names)
    assert "radiod-only" not in names
