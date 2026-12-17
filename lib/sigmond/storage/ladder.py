"""The ladder: decide, from one measurement, what each store's pressure calls for.

Pure.  `decide` reads no clock, no files and no services; the caller hands in
the measured stores, the allotments, the holdings, the trim records and `now`,
and acts on the returned Decision.  Output order is deterministic (stores,
then clients, sorted by name) so tests and alarms stay stable.

Stages climb per store (spec "The ladder"):

- WATCH    warn, naming the biggest holders, and any client holding more
           than client_watch % of its allotment.  A store whose projected time
           to full (from its measured churn) falls under the horizon
           reaches WATCH early, whatever its percentage.
- TIGHTEN  lower targets toward floors; ask managed clients to trim; clean up.
- DEMAND   a managed client that has not answered in time gets a loud alarm.
- FINAL    clients apply their final-stage policy; sigmond stops the service
           of a client that failed to answer, unless the station is hands-off.
"""

import math
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Mapping, Optional, Sequence

from .model import (Allotments, Demand, Holding, Levels, Registration, Stage, Store,
                    allot_days)

DEMAND_DEADLINE_S = 600
HYSTERESIS_PCT = 2.0        # a stage descends only this far below its level
UNMANAGED_FINAL_GRACE_S = 900

_GiB = 1 << 30


class Severity(IntEnum):
    """Alarm severity; the values are syslog priorities."""
    WARNING = 4
    ERROR = 3
    CRITICAL = 2


@dataclass
class TrimRecord:
    """The state of one client's current trim request.

    Contract for whoever keeps these records (`decide` only reads them):

    - `requested_at` holds the FIRST request of the current unanswered streak.
      Repeating the request while the client stays unanswered keeps it, so
      the demand deadline counts from the streak's start.
    - An answer with `ok=True` ends the streak; a later request starts a new
      one with a new `requested_at`.  A refusal below the floor counts as
      an answer (`ok=True`), never as a failure.
    - `answered_at` set with `ok=False` means the client replied but the reply
      failed (unparseable, timed out, error); it counts as a failed answer.
    - `final_since` marks when an unmanaged client first sat over its target
      at FINAL; it starts the unmanaged grace period.
    - The keeper (storage/tick.py) clears a client's record entirely when
      every store it sits on drops below TIGHTEN or the client fits its
      target, so a failure in one episode never counts against the next.
    """
    requested_at: float
    answered_at: Optional[float] = None
    ok: bool = False
    final_since: Optional[float] = None


@dataclass(frozen=True)
class Action:
    kind: str  # "trim" | "final" | "stop" | "cleanup"
    store: str
    client: Optional[str] = None
    fit_bytes: Optional[int] = None
    policy: Optional[str] = None


@dataclass
class Decision:
    stages: dict  # store -> Stage
    actions: list  # [Action]
    alarms: dict  # key -> (Severity, message)
    targets: dict  # store -> {client: bytes}
    # store -> the stage its own fill sets (hysteresis included, before a
    # floors shortfall forces FINAL); the keeper persists it as the next
    # pass's `previous`.
    fill_stages: dict = field(default_factory=dict)


def hours_to_full(store: Store, churn_bytes_per_h: Optional[float]) -> Optional[float]:
    """Hours until the store is full at its measured churn; None when it
    does not grow."""
    if churn_bytes_per_h is None or not churn_bytes_per_h > 0:
        return None
    return max(0, store.capacity - store.used) / churn_bytes_per_h


def _level_of(stage: Stage, levels: Levels) -> float:
    return {Stage.WATCH: levels.watch, Stage.TIGHTEN: levels.tighten,
            Stage.DEMAND: levels.demand, Stage.FINAL: levels.final}[stage]


def store_stage(store: Store, levels: Levels, churn_bytes_per_h: Optional[float] = None,
                horizon_h: float = 24.0, previous: Optional[Stage] = None) -> Stage:
    """The stage a store's fill percentage puts it in, raised to WATCH when
    its projected time to full falls under `horizon_h`.

    Hysteresis: a stage rises the moment the fill crosses its level, but a
    store at `previous` descends from it only once the fill falls
    HYSTERESIS_PCT below the level it crossed, so a store hovering at a
    level holds one stage (and one alarm severity) instead of flapping."""
    pct = store.used_pct
    if pct >= levels.final:
        raw = Stage.FINAL
    elif pct >= levels.demand:
        raw = Stage.DEMAND
    elif pct >= levels.tighten:
        raw = Stage.TIGHTEN
    elif pct >= levels.watch:
        raw = Stage.WATCH
    else:
        h = hours_to_full(store, churn_bytes_per_h)
        raw = Stage.WATCH if h is not None and h < horizon_h else Stage.OK
    if previous is None or previous <= raw:
        return raw
    for s in range(int(previous), int(raw), -1):
        if pct >= _level_of(Stage(s), levels) - HYSTERESIS_PCT:
            return Stage(s)
    return raw


def tightened_targets(store: Store, levels: Levels, holdings: Mapping[str, int],
                      demands: Sequence[Demand],
                      allotments: Mapping[str, int]) -> dict:
    """Targets that bring the store back to the WATCH level, in equal days.

    The space at WATCH is the clients' holdings less the reduction R (used
    less the WATCH level's bytes, never negative).  `allot_days` divides
    that space, so every client drops to the same days of coverage and
    keeps its floor.  Each target is the smaller of that and the client's
    allotment, never below its floor.
    """
    floor: dict = {}
    for d in demands:
        floor[d.client] = floor.get(d.client, 0) + d.floor_bytes
    clients = sorted(set(holdings) | set(floor) | set(allotments))
    held = {c: holdings.get(c, 0) for c in clients}
    reduction = max(0, math.ceil(store.used - store.capacity * levels.watch / 100.0))
    if reduction == 0:
        return {c: max(floor.get(c, 0), allotments.get(c, held[c])) for c in clients}
    space = max(0, sum(held.values()) - reduction)
    known = {d.client for d in demands}
    at_watch = allot_days(list(demands) + [Demand(c, 0, 0.0) for c in clients
                                           if c not in known], space).per_client
    return {c: max(floor.get(c, 0), min(allotments.get(c, held[c]), at_watch.get(c, 0)))
            for c in clients}


def below_floor_fits(store: Store, levels: Levels, held: Mapping[str, int],
                     targets: Mapping[str, int],
                     registrations: Sequence[Registration]) -> dict:
    """What a full store must ask of clients beneath their floors.

    A floor is a promise only a disk with room can keep.  Returns {client:
    bytes to fit} for what is still missing to reach the DEMAND level once
    every managed client meets its target; empty when the trims suffice.
    Only a managed client that registered a final policy can be asked, the
    largest holder first, because it said what it gives up last.  The caller
    asks this only of a store whose own fill stands at FINAL.
    """
    managed = {r.client for r in registrations if r.managed}
    need = math.ceil(store.used - store.capacity * levels.demand / 100.0)
    need -= sum(max(0, held.get(c, 0) - targets.get(c, 0)) for c in managed)
    kept = {r.client: min(held.get(r.client, 0), targets.get(r.client, 0))
            for r in registrations if r.managed and r.policy}
    fits: dict = {}
    for c in sorted(kept, key=lambda c: (-kept[c], c)):
        if need <= 0:
            break
        give = min(need, kept[c])
        if give > 0:
            fits[c] = kept[c] - give
            need -= give
    return fits


_STORE_SEVERITY = {
    Stage.WATCH: Severity.WARNING,
    Stage.TIGHTEN: Severity.WARNING,
    Stage.DEMAND: Severity.ERROR,
    Stage.FINAL: Severity.CRITICAL,
}


def _fmt_bytes(n: int) -> str:
    return f"{n} B ({n / _GiB:.1f} GiB)"


def _failed_to_answer(rec: Optional[TrimRecord], now: float) -> bool:
    """A managed client's trim request stands unanswered, or answered badly,
    past the demand deadline."""
    return (rec is not None and not rec.ok
            and now - rec.requested_at > DEMAND_DEADLINE_S)


def decide(*, stores: Mapping[str, Store], allotments: Mapping[str, Allotments],
           holdings: Mapping[tuple, Holding], registrations: Sequence[Registration],
           levels: Levels, trims: Mapping[str, TrimRecord],
           directives: Mapping[str, str], hands_off: bool,
           host_fault: Optional[str], now: float,
           demands: Optional[Mapping[str, Sequence[Demand]]] = None,
           churn: Optional[Mapping[str, Optional[float]]] = None,
           horizon_h: float = 24.0,
           previous: Optional[Mapping[str, Stage]] = None) -> Decision:
    """`demands` gives, for each store with allotments, its clients' rates
    for the days division under pressure; it is required, because a missing
    rate would quietly drop every target to its floor.  `churn` gives each
    store's growth in bytes per hour.  `previous` gives each store's fill
    stage from the last pass, for hysteresis (store_stage)."""
    if demands is None:
        raise ValueError("decide needs demands: each allotted store's client rates")
    churn = churn or {}
    previous = previous or {}
    fill_stages: dict = {}
    stages: dict = {}
    actions: list = []
    alarms: dict = {}
    targets: dict = {}
    client_watch: dict = {}  # client -> [message parts], one alarm per client
    stopped: set = set()

    for name in sorted(stores):
        store = stores[name]
        allot = allotments.get(name)
        growth = churn.get(name)
        stage = store_stage(store, levels, growth, horizon_h, previous.get(name))
        fill_stages[name] = stage
        h_full = hours_to_full(store, growth)
        early = (stage == Stage.WATCH and store.used_pct < levels.watch
                 and h_full is not None and h_full < horizon_h)
        if allot is not None and not allot.floors_fit:
            if allot.pool_caused:
                # Ruling: the pool limit, not this store, ran short.  Alarm;
                # only the store's own fill sets its stage.
                alarms[f"floors:{name}"] = (
                    Severity.CRITICAL,
                    f"store {name}: the registered floors no longer fit the "
                    f"{_fmt_bytes(allot.allottable)} the host pool leaves this guest; "
                    f"the store itself sits at {store.used_pct:.1f}% ({stage.name})")
            else:
                stage = Stage.FINAL
                alarms[f"floors:{name}"] = (
                    Severity.CRITICAL,
                    f"store {name}: the registered floors no longer fit "
                    f"({_fmt_bytes(allot.allottable)} allottable); stage FINAL")
        stages[name] = stage

        regs = [r for r in registrations if r.store == name]
        floors: dict = {}
        managed: dict = {}
        for r in regs:
            floors[r.client] = floors.get(r.client, 0) + r.floor_bytes
            # The contract belongs to the client: any managed registration
            # means the client answers trim calls.
            managed[r.client] = managed.get(r.client, False) or r.managed
        held = {c: h.total for (c, s), h in holdings.items() if s == name}

        if stage >= Stage.WATCH:
            top = sorted(held.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
            who = ", ".join(f"{c} {_fmt_bytes(b)}" for c, b in top) or "no registered holders"
            alarms[f"store:{name}"] = (
                _STORE_SEVERITY[stage],
                f"store {name} at {store.used_pct:.1f}% ({stage.name}); "
                f"largest holders: {who}"
                + (f"; full in {hours_to_full(store, growth):.1f} h at "
                   f"{growth / _GiB:.1f} GiB/h, under the {horizon_h:g} h horizon"
                   if early else ""))

        if allot is None:
            continue
        clients = sorted(set(floors) | set(allot.per_client))
        per_client = {c: allot.per_client.get(c, floors.get(c, 0)) for c in clients}
        hold = {c: held.get(c, 0) for c in clients}
        if stage >= Stage.TIGHTEN:
            dem = demands.get(name)
            if dem is None:
                raise ValueError(f"decide: no demands for store {name}, which has allotments")
            tgt = tightened_targets(store, levels, hold, dem, per_client)
        else:
            tgt = dict(per_client)
        targets[name] = tgt

        if store.kind == "pool":
            # The pool's clients are the guest's; the pool limit already
            # shrank their allotments.  Stages and alarms only.
            continue

        # A client near its allotment is news only while the store itself
        # is under pressure (ruling): a low-rate, long-retention client
        # fills its allotment by design.
        for c in (clients if stage >= Stage.WATCH else ()):
            if hold[c] > per_client[c] * levels.client_watch / 100.0:
                client_watch.setdefault(c, []).append(
                    f"{c} holds {_fmt_bytes(hold[c])} of its "
                    f"{_fmt_bytes(per_client[c])} allotment on {name}")

        if stage < Stage.TIGHTEN:
            continue
        actions.append(Action("cleanup", name))
        below = (below_floor_fits(store, levels, hold, tgt, regs)
                 if fill_stages[name] == Stage.FINAL else {})
        for c in sorted(below):
            alarms[f"below-floor:{c}"] = (
                Severity.CRITICAL,
                f"store {name} at {store.used_pct:.1f}%: {c}'s floor of "
                f"{_fmt_bytes(floors.get(c, 0))} does not fit this disk; asking it "
                f"to give up data it meant to keep, down to {_fmt_bytes(below[c])}")
        for c in clients:
            is_managed = managed.get(c, False)
            over = hold[c] > tgt[c]
            rec = trims.get(c)
            if is_managed and over:
                actions.append(Action("trim", name, c, fit_bytes=tgt[c]))
            if stage >= Stage.DEMAND and is_managed and _failed_to_answer(rec, now):
                alarms[f"demand-overdue:{c}"] = (
                    Severity.ERROR,
                    f"{c} has not answered a trim request on {name} within "
                    f"{DEMAND_DEADLINE_S} s (asked {now - rec.requested_at:.0f} s ago)")
            if stage < Stage.FINAL:
                continue
            if is_managed and (over or c in below):
                actions.append(Action("final", name, c, fit_bytes=below.get(c, tgt[c]),
                                      policy=directives.get(c)))
            # A stop needs the client over its target now, whatever its
            # trim record says: a client within target is not the cause.
            if is_managed:
                fails = over and _failed_to_answer(rec, now)
                why = f"failed to answer a trim request within {DEMAND_DEADLINE_S} s"
            else:
                fails = (over and rec is not None and rec.final_since is not None
                         and now - rec.final_since > UNMANAGED_FINAL_GRACE_S)
                why = (f"unmanaged and over its target at FINAL for more than "
                       f"{UNMANAGED_FINAL_GRACE_S} s")
            if not fails or c in stopped:
                continue
            stopped.add(c)
            if hands_off:
                alarms[f"hands-off-held:{c}"] = (
                    Severity.CRITICAL,
                    f"{c} on {name} {why}; station is hands-off, so its "
                    f"service was NOT stopped")
            else:
                actions.append(Action("stop", name, c))

    for c in sorted(client_watch):
        alarms[f"client-watch:{c}"] = (Severity.WARNING, "; ".join(client_watch[c]))
    if host_fault:
        alarms[f"host-report:{host_fault}"] = (
            Severity.ERROR, f"host pool report: {host_fault}")
    return Decision(stages, actions, alarms, targets, fill_stages)
