#!/usr/bin/env python3
"""Capacity planner: HOST-CAPACITY-PLANNING.md section 6, as a program.

One model answers every arrangement.  A site lists its pieces:

  machines  each with a card (cards.toml): what the machine supplies, as measured
  radiods   each on a machine, with its sample rate
  clients   each instance on a machine, fed by one radiod; its cost comes from clients.toml
  segments  the networks that join machines: MTU and how they carry multicast

For every machine, every radiod and every segment the planner checks each resource by itself,
demand (plus the reserve of section 5) against supply.  Every number travels as an interval
(lowest, highest).  A check reads "ok" when the whole interval meets its limit, "over" when
none of it does, "uncertain" when the limit falls inside, and "not measured" when an input it
needs has no measurement.  It never fills a gap with a guess.

Four verbs ask the two questions both ways:

  check SITE                       the site as written: does it hold?
  fit   SITE --machine M ...       given this machine, which client sets fit on it?
  place SITE [--machines A,B,...]  given these machines, where should each client run?
  size  WORK [--shapes ...]        given the work, which cards and arrangement suffice, cheapest first?

The arithmetic of streams follows demand.py and ka9q-radio 5766ec5c (section 2).  The limits
follow section 5 and remain proposals.  Stdlib only.
"""
from __future__ import annotations

import argparse
import copy
import itertools
import math
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent

FS_FULL = 129.6e6
BLOCKTIME = 0.020
BYTES_PER_PKT = 1440                     # src/audio.c BYTES_PER_PKT
IP_PACKET = BYTES_PER_PKT + 12 + 8 + 20  # RTP + UDP + IPv4 headers: 1480 bytes
WIRE_PER_PKT = 12 + 8 + 20 + 18 + 20     # headers, Ethernet, preamble and gap
RADIOD_CPUS = 2                          # one physical core, both logical CPUs (section 6)
SYSTEM_CPUS = 2                          # default; a card sets system_cpus (0 on a guest: the host keeps its own)
RADIOD_MEMORY_GB = 0.1                   # section 2.1, plus the sample rings
CHANNEL_REST_CORES = (0.002, 0.009)      # per channel: N100 measurement .. 0.4-0.5 core for B4's 55
CLIENT_GBPS_PER_CORE = (1.0, 1.0)        # section 3: about 1 GB/s of memory traffic per busy client core
RADIOD_TRAFFIC_GBPS = (4.9, 5.2)         # section 2.1, at the full rate

LIMITS = {                               # section 5, proposals
    "fft_p95": 80.0,                     # % of radiod's core
    "fft_burst": 100.0,                  # past 100 % the FFT falls behind; 3.8 blocks garble
    "client_avg": 60.0,                  # % of the CPUs the clients may use
    "client_burst": 100.0,
    "memory": 100.0 * 2 / 3,             # keep a third free
    "link": 50.0,                        # % of the link
    "radiod_rest": 1.0,                  # cores: the FFT core's sibling
}
RANK = {"pass": 0, "uncertain": 1, "not measured": 2, "fail": 3}


# --- intervals --------------------------------------------------------------------------

class Iv(tuple):
    """A closed interval (lo, hi).  Iv(3) is the point 3."""

    def __new__(cls, lo, hi=None):
        hi = lo if hi is None else hi
        lo, hi = float(lo), float(hi)
        return super().__new__(cls, (min(lo, hi), max(lo, hi)))

    lo = property(lambda s: s[0])
    hi = property(lambda s: s[1])

    @staticmethod
    def of(x):
        return x if isinstance(x, Iv) else Iv(x)

    def __add__(self, o):
        o = Iv.of(o)
        return Iv(self.lo + o.lo, self.hi + o.hi)

    __radd__ = __add__

    def __sub__(self, o):
        o = Iv.of(o)
        return Iv(self.lo - o.hi, self.hi - o.lo)

    def __mul__(self, o):
        o = Iv.of(o)
        p = [a * b for a in self for b in o]
        return Iv(min(p), max(p))

    __rmul__ = __mul__

    def __truediv__(self, o):
        o = Iv.of(o)
        if o.lo <= 0:
            raise ZeroDivisionError("divide by an interval that holds zero")
        return self * Iv(1 / o.hi, 1 / o.lo)

    def is_zero(self):
        return self.lo == 0 and self.hi == 0

    def text(self, fmt="{:.0f}"):
        a, b = fmt.format(self.lo), fmt.format(self.hi)
        return a if a == b else f"{a}-{b}"

    def __repr__(self):
        return f"Iv({self.lo:g}, {self.hi:g})"


def value(x):
    """A data value: a number, [lo, hi], or a string such as "not measured" (None)."""
    if x is None or isinstance(x, str):
        return None
    if isinstance(x, (list, tuple)):
        return Iv(*x)
    return Iv(x)


def total(xs):
    out = Iv(0)
    for x in xs:
        if x is None:
            return None
        out = out + x
    return out


# --- checks -----------------------------------------------------------------------------

@dataclass
class Check:
    where: str
    what: str
    value: Iv | None
    limit: float | None
    unit: str
    missing: list = field(default_factory=list)
    assumed: list = field(default_factory=list)
    note: str = ""
    state: str | None = None          # set for checks with no numeric limit

    @property
    def verdict(self):
        if self.state:
            return self.state
        if self.value is None:
            return "not measured"
        if self.limit is None:
            return "info"
        if self.value.hi <= self.limit:
            return "ok"
        if self.value.lo > self.limit:
            return "over"
        return "uncertain"


def overall(checks):
    verdicts = {c.verdict for c in checks}
    if "over" in verdicts:
        return "fail"
    if "uncertain" in verdicts:
        return "uncertain"
    if "not measured" in verdicts:
        return "not measured"
    return "pass"


# --- data -------------------------------------------------------------------------------

def _load(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def load_cards(path=HERE / "cards.toml"):
    raw = _load(path)["card"]

    def resolve(name, seen=()):
        if name in seen:
            raise ValueError(f"card {name!r}: 'like' loops")
        card = dict(raw[name])
        base = card.pop("like", None)
        if base:
            merged = resolve(base, seen + (name,))
            merged.update(card)
            card = merged
        card["name"] = name
        return card

    return {name: resolve(name) for name in raw}


def load_clients(path=HERE / "clients.toml"):
    out = _load(path)["client"]
    for name, c in out.items():
        c["name"] = name
    return out


@dataclass
class Site:
    name: str
    machines: dict              # name -> card dict
    radiods: dict               # name -> {"machine", "fs"}
    clients: list               # [{"name", "kind", "machine", "radiod", "streams", "cost"}]
    segments: list              # [{"name", "mtu", "multicast", "machines"}]
    cards: dict = field(default_factory=dict)
    costs: dict = field(default_factory=dict)


def load_site(path, cards, costs):
    raw = _load(path)
    return build_site(raw, cards, costs, name=raw.get("name", Path(path).stem))


def build_site(raw, cards, costs, name="site"):
    machines = {}
    for m in raw.get("machine", []):
        if m["card"] not in cards:
            raise ValueError(f"machine {m['name']}: no card {m['card']!r}")
        machines[m["name"]] = cards[m["card"]]
    radiods = {r["name"]: {"machine": r["machine"], "fs": float(r.get("fs", FS_FULL))}
               for r in raw.get("radiod", [])}
    clients = []
    for c in raw.get("client", []):
        if c["kind"] not in costs:
            raise ValueError(f"client {c.get('name', c['kind'])}: no cost entry {c['kind']!r}")
        cost = costs[c["kind"]]
        clients.append({
            "name": c.get("name", f"{c['kind']}@{c['radiod']}" if c.get("radiod") else c["kind"]),
            "kind": c["kind"], "machine": c["machine"], "radiod": c.get("radiod"),
            "streams": c.get("streams", cost.get("streams")), "cost": cost})
    return Site(name, machines, radiods, clients, raw.get("segment", []), cards, costs)


# --- demand -----------------------------------------------------------------------------

def stream_demand(streams):
    """Section 2.3 for a set of equal channels: samples, bytes and packets a second."""
    if not streams:
        return {"channels": 0, "sps": 0.0, "payload": 0.0, "pkts": 0.0, "wire_bps": 0.0}
    n = streams["channels"]
    rate = streams["ksps"] * 1e3 / n
    bps = streams["bytes_per_sample"]
    per_block = math.ceil(rate * BLOCKTIME * bps / BYTES_PER_PKT)
    pkts = n * per_block / BLOCKTIME
    payload = n * rate * bps
    return {"channels": n, "sps": n * rate, "payload": payload, "pkts": pkts,
            "wire_bps": 8 * (payload + pkts * WIRE_PER_PKT)}


def client_load(inst, clock):
    """Average cores, deadline cores and memory of one instance on a machine whose client cores
    run at `clock` GHz.  Deadline cores: a steady client's busy second; a cycle client's work per
    cycle spread over two thirds of the cycle.  Returns (avg, need, mem, missing)."""
    cost, missing = inst["cost"], []
    clock = value(clock)
    if clock is None:
        missing.append("client clock")
    factor = Iv(1)
    default, mine = cost.get("streams"), inst.get("streams")
    if default and mine and cost.get("scale") == "rate":
        factor = Iv(mine["ksps"] / default["ksps"])
    elif default and mine and cost.get("scale") == "channels":
        factor = Iv(mine["channels"] / default["channels"])

    def cores(key):
        if key == "cores_avg" and "gcycles_per_msps" in cost and mine and clock is not None:
            return value(cost["gcycles_per_msps"]) * Iv(mine["ksps"] / 1e3) / clock
        base, ref = value(cost.get(key)), value(cost.get("measured_clock_ghz"))
        if base is None or ref is None or clock is None:
            missing.append(f"{cost['name']} {key}")
            return None
        return base * ref / clock * factor

    avg = cores("cores_avg")
    if cost.get("kind") == "cycle":
        # section 5: each cycle's work done in two thirds of its time
        work, ref = value(cost.get("work_per_cycle")), value(cost.get("measured_clock_ghz"))
        if work is None or ref is None or clock is None:
            missing.append(f"{cost['name']} work_per_cycle")
            need = None
        else:
            need = work * ref / clock * factor / Iv(cost["cycle_s"] * 2 / 3)
    else:
        need = cores("busy_cores")     # a steady client must keep up through its busy second
    mem = value(cost.get("memory_gb"))
    if mem is None:
        missing.append(f"{cost['name']} memory")
    return avg, need, mem, missing


def card_assumed(card, *keys):
    return [f"{card['name']}.{k}" for k in keys if k in card.get("assumed", [])]


# --- evaluation -------------------------------------------------------------------------

def evaluate(site):
    checks = []
    feeds = {r: [c for c in site.clients if c["radiod"] == r] for r in site.radiods}
    for c in site.clients:
        if c["machine"] not in site.machines:
            raise ValueError(f"client {c['name']}: no machine {c['machine']!r}")
        if c["radiod"] and c["radiod"] not in site.radiods:
            raise ValueError(f"client {c['name']}: no radiod {c['radiod']!r}")

    for mname, card in site.machines.items():
        here_r = [r for r, v in site.radiods.items() if v["machine"] == mname]
        here_c = [c for c in site.clients if c["machine"] == mname]
        threads = card["threads"]
        client_cpus = threads - RADIOD_CPUS * len(here_r) - card.get("system_cpus", SYSTEM_CPUS)
        avg_sum, busy_sum, mem_sum, missing = Iv(0), Iv(0), Iv(0), []
        added = Iv(0)          # client cores beyond the card's baseline (sigmond's timers ran in every reading)
        for c in here_c:
            a, b, m, miss = client_load(c, card.get("client_clock_ghz"))
            missing += miss
            if not c["cost"].get("baseline"):
                added = None if (a is None or added is None) else added + a
            avg_sum = None if (a is None or avg_sum is None) else avg_sum + a
            busy_sum = None if (b is None or busy_sum is None) else busy_sum + b
            mem_sum = None if (m is None or mem_sum is None) else mem_sum + m
        clock_assumed = card_assumed(card, "client_clock_ghz")

        if here_c:
            if client_cpus <= 0:
                checks.append(Check(mname, "client CPUs", Iv(client_cpus), None, "CPUs",
                                    state="over", note="radiod and the system take every CPU"))
            else:
                checks.append(Check(mname, "client CPU, average",
                                    None if avg_sum is None else Iv(100) * avg_sum / Iv(client_cpus),
                                    LIMITS["client_avg"], "%", list(missing), clock_assumed,
                                    note=f"{client_cpus} CPUs for clients"))
                checks.append(Check(mname, "client CPU, deadlines",
                                    None if busy_sum is None else Iv(100) * busy_sum / Iv(client_cpus),
                                    LIMITS["client_burst"], "%", list(missing), clock_assumed,
                                    note="steady clients at their busy second, plus each cycle's work "
                                         "in two thirds of the cycle"))
        for c in here_c:
            need = c["cost"].get("needs_local")
            if need and not any(o["kind"] == need for o in here_c):
                checks.append(Check(mname, f"{c['name']} beside {need}", None, None, "", state="over",
                                    note=f"{c['kind']} reads {need}'s files on the same machine"))
        mem = None if mem_sum is None else (Iv(100) * (mem_sum + Iv(RADIOD_MEMORY_GB * len(here_r)))
                                            / Iv(card["memory_gb"]))
        if here_c or here_r:
            checks.append(Check(mname, "memory used", mem, LIMITS["memory"], "%",
                                [m for m in missing if "memory" in m]))

        # radiod's FFT, with whatever shares its machine
        client_traffic = None if added is None else added * Iv(*CLIENT_GBPS_PER_CORE)
        cycle_here = any(c["cost"].get("kind") == "cycle" and not c["cost"].get("baseline") for c in here_c)
        for r in here_r:
            fs_scale = Iv(site.radiods[r]["fs"] / float(card.get("ref_fs", FS_FULL)))
            others = total(Iv(*RADIOD_TRAFFIC_GBPS) * Iv(site.radiods[o]["fs"] / FS_FULL)
                           for o in here_r if o != r)
            ref = value(card.get("ref_client_gbps"))
            miss, dtraffic = [], None
            if client_traffic is None:
                miss.append("client costs")
            elif ref is None:
                miss.append(f"{card['name']}.ref_client_gbps")
            else:
                dtraffic = client_traffic + others - ref
            k = value(card.get("contention_per_gbps"))
            contention = None
            if dtraffic is not None:
                if dtraffic.is_zero():
                    contention = Iv(0)
                elif k is None:
                    miss.append(f"{card['name']}.contention_per_gbps")
                else:
                    contention = k * dtraffic
            p95 = value(card.get("fft_ref_p95"))
            if p95 is None:
                miss.append(f"{card['name']}.fft_ref_p95")
            fft = None if (p95 is None or contention is None) else p95 * fs_scale + contention
            checks.append(Check(mname, f"FFT p95, {r}", fft, LIMITS["fft_p95"], "% of a core", miss,
                                card_assumed(card, "fft_ref_p95", "contention_per_gbps", "ref_client_gbps"),
                                note=card.get("fft_note", "")))
            if cycle_here:
                avg, bf = value(card.get("fft_ref_avg")), value(card.get("burst_factor"))
                miss = ([] if avg is not None else [f"{card['name']}.fft_ref_avg"]) + \
                       ([] if bf is not None else [f"{card['name']}.burst_factor"])
                checks.append(Check(mname, f"FFT minute burst, {r}",
                                    None if miss else avg * fs_scale * bf, LIMITS["fft_burst"],
                                    "% of a core", miss, card_assumed(card, "burst_factor"),
                                    note=card.get("burst_note", "")))
            n_ch = sum(stream_demand(c["streams"])["channels"] for c in feeds[r])
            checks.append(Check(mname, f"radiod channel work, {r}", Iv(*CHANNEL_REST_CORES) * Iv(n_ch),
                                LIMITS["radiod_rest"], "cores", note=f"{n_ch} channels"))

        # the network ports of this machine
        seg_of = [s for s in site.segments if mname in s.get("machines", [])]
        flood = any(s.get("multicast") == "flood" for s in seg_of)
        inbound = [c for c in site.clients if c["machine"] == mname and c["radiod"]
                   and site.radiods[c["radiod"]]["machine"] != mname]
        if flood:
            on_seg = {m for s in seg_of for m in s.get("machines", [])}
            inbound = [c for c in site.clients if c["radiod"]
                       and site.radiods[c["radiod"]]["machine"] in on_seg - {mname}]
        outbound = [c for c in site.clients if c["radiod"] in here_r and c["machine"] != mname]
        nic = float(card.get("nic_mbps", 1000))
        for label, group in (("in", inbound), ("out", outbound)):
            if not group:
                continue
            d = [stream_demand(c["streams"]) for c in group]
            mbps = sum(x["wire_bps"] for x in d) / 1e6
            checks.append(Check(mname, f"link {label}", Iv(100 * mbps / nic), LIMITS["link"], "% of the NIC",
                                note=f"{mbps:.1f} Mb/s of {nic:g}"))
            checks.append(Check(mname, f"packets/s {label}", Iv(sum(x["pkts"] for x in d)), None, "packets/s",
                                note="no limit measured for this machine"))

        # every remote client needs a path to its radiod
        for c in inbound if not flood else [c for c in here_c if c["radiod"]
                                            and site.radiods[c["radiod"]]["machine"] != mname]:
            src = site.radiods[c["radiod"]]["machine"]
            ok = any(src in s.get("machines", []) and mname in s.get("machines", [])
                     and s.get("multicast", "igmp") != "none" for s in site.segments)
            checks.append(Check(mname, f"path to {c['radiod']}", None, None, "",
                                state="ok" if ok else "over",
                                note="" if ok else f"no segment carries multicast from {src}"))

    for s in site.segments:
        members = set(s.get("machines", []))
        crossing = [c for c in site.clients if c["radiod"] and c["machine"] in members
                    and site.radiods[c["radiod"]]["machine"] in members
                    and site.radiods[c["radiod"]]["machine"] != c["machine"]]
        if crossing:
            mtu = s.get("mtu", 1500)
            checks.append(Check(s["name"], "packet fits the MTU", Iv(IP_PACKET), mtu, "bytes",
                                note=("" if IP_PACKET <= mtu else
                                      f"MTU {mtu}: each {IP_PACKET}-byte packet splits in two (KFS, 2026-12-20)")))
    # de-duplicate path checks (one per client machine and radiod)
    seen, out = set(), []
    for c in checks:
        key = (c.where, c.what)
        if c.what.startswith("path to ") and key in seen:
            continue
        seen.add(key)
        out.append(c)
    return out


# --- the searches -----------------------------------------------------------------------

def _with_clients(site, placement):
    s = copy.copy(site)
    s.clients = [dict(c, machine=placement.get(c["name"], c["machine"])) for c in site.clients]
    return s


def place(site, machines=None, movable=None, limit=None):
    """Try every placement of the movable clients on the given machines.  Returns
    [(verdict, {client: machine})], best first: verdict, then fewest checks left in doubt, then
    fewest clients moved from where the site puts them, then the least busy client machine."""
    machines = machines or list(site.machines)
    movable = movable or [c["name"] for c in site.clients]
    home = {c["name"]: c["machine"] for c in site.clients}
    results = []
    for combo in itertools.product(machines, repeat=len(movable)):
        placement = dict(zip(movable, combo))
        checks = evaluate(_with_clients(site, placement))
        moves = sum(placement[n] != home[n] for n in movable)
        doubts = sum(c.verdict in ("uncertain", "not measured") for c in checks)
        worst = max((c.value.hi for c in checks if c.what == "client CPU, average" and c.value), default=0)
        results.append((RANK[overall(checks)], doubts, moves, worst, overall(checks), placement))
    results.sort(key=lambda r: r[:4])
    return [(v, p) for *_, v, p in results[:limit]]


def _bears_on(check, site, machine, radiod):
    """Does this check judge what adding clients to `machine`, fed by `radiod`, changes?  The
    machine itself, the networks, and the feeding radiod's channel work and outbound link."""
    if check.where == machine or check.where in {s["name"] for s in site.segments}:
        return True
    src = site.radiods[radiod]["machine"]
    return check.where == src and (check.what.startswith(f"radiod channel work, {radiod}")
                                   or check.what.startswith(("link out", "packets/s out")))


def fit(site, machine, radiod, candidates):
    """Every set of candidate client kinds placed on `machine`, fed by `radiod`, with its verdict;
    largest sets first within each verdict.  The verdict judges only what the added clients
    bear on (_bears_on), so a doubt elsewhere on the site does not colour it."""
    out = []
    for n in range(len(candidates), 0, -1):
        for subset in itertools.combinations(candidates, n):
            s = copy.copy(site)
            s.clients = site.clients + [
                {"name": f"{k}@{radiod}+", "kind": k, "machine": machine, "radiod": radiod,
                 "streams": site.costs[k].get("streams"), "cost": site.costs[k]} for k in subset]
            out.append((overall([c for c in evaluate(s) if _bears_on(c, site, machine, radiod)]), subset))
    out.sort(key=lambda x: (RANK[x[0]], -len(x[1])))
    return out


def _price(cards):
    p = [value(c.get("price_usd")) for c in cards]
    return None if any(x is None for x in p) else total(p)


SWITCH_USD = (80, 95)   # section 7: an eight-port switch with IGMP snooping and a querier


def size(work, cards, costs, shapes=("one", "split", "shared")):
    """Given the work (radiods and the client kinds each feeds), try each shape with every priced
    card.  Returns option dicts, best verdict first, then cheapest."""
    priced = [c for c in cards.values() if value(c.get("price_usd")) is not None]
    radiods = work["radiods"]
    options = []

    def run(shape, raw, used):
        site = build_site(raw, cards, costs, name=shape)
        checks = evaluate(site)
        price = _price(used)
        if price is not None and len(used) > 1:
            price = price + Iv(*SWITCH_USD)
        options.append({"shape": shape, "cards": [c["name"] for c in used], "price": price,
                        "verdict": overall(checks), "checks": checks})

    def clients_for(r, machine):
        return [{"kind": k, "machine": machine, "radiod": r["name"]} for k in r["clients"]]

    for shape in shapes:
        if shape == "one":
            for card in priced:
                raw = {"machine": [], "radiod": [], "client": []}
                for i, r in enumerate(radiods):
                    m = f"M{i}"
                    raw["machine"].append({"name": m, "card": card["name"]})
                    raw["radiod"].append({"name": r["name"], "machine": m, "fs": r.get("fs", FS_FULL)})
                    raw["client"] += clients_for(r, m)
                if len(radiods) > 1:
                    raw["segment"] = [{"name": "lan", "mtu": 1500, "multicast": "igmp",
                                       "machines": [m["name"] for m in raw["machine"]]}]
                run(shape, raw, [card] * len(radiods))
        elif shape in ("split", "shared"):
            if shape == "shared" and len(radiods) < 2:
                continue
            for rc, cc in itertools.product(priced, priced):
                for n_client in range(1, len(radiods) + 1):
                    raw = {"machine": [], "radiod": [], "client": []}
                    rx = ["R0"] if shape == "shared" else [f"R{i}" for i in range(len(radiods))]
                    for m in rx:
                        raw["machine"].append({"name": m, "card": rc["name"]})
                    cx = [f"C{j}" for j in range(n_client)]
                    for m in cx:
                        raw["machine"].append({"name": m, "card": cc["name"]})
                    for i, r in enumerate(radiods):
                        raw["radiod"].append({"name": r["name"], "machine": rx[0 if shape == "shared" else i],
                                              "fs": r.get("fs", FS_FULL)})
                        raw["client"] += clients_for(r, cx[i % n_client])
                    raw["segment"] = [{"name": "lan", "mtu": 1500, "multicast": "igmp",
                                       "machines": rx + cx}]
                    run(f"{shape}, {n_client} client machine{'s' if n_client > 1 else ''}", raw,
                        [rc] * len(rx) + [cc] * n_client)
                    if options[-1]["verdict"] == "pass":
                        break
    options.sort(key=lambda o: (RANK[o["verdict"]], o["price"].lo if o["price"] else math.inf))
    return options


# --- output -----------------------------------------------------------------------------

MARK = {"ok": "ok", "over": "OVER", "uncertain": "can't tell", "not measured": "not measured", "info": ""}


def report(checks, out=sys.stdout):
    width = max(len(f"{c.where}  {c.what}") for c in checks)
    for c in checks:
        val = "" if c.value is None else c.value.text("{:.1f}" if c.unit in ("cores",) else "{:.0f}")
        lim = "" if c.limit is None else f"<= {c.limit:.0f}"
        star = " *" if c.assumed else ""
        extra = "; ".join(x for x in [c.note, ("needs " + ", ".join(sorted(set(c.missing)))) if c.missing
                                      and c.verdict == "not measured" else ""] if x)
        print(f"{c.where + '  ' + c.what:<{width}}  {val:>10} {c.unit:<13} {lim:>7}  "
              f"{MARK[c.verdict]:<13}{star}  {extra}", file=out)
    print(f"\noverall: {overall(checks)}   (* rests on an assumed value; see the card)", file=out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cards", default=HERE / "cards.toml")
    ap.add_argument("--clients", default=HERE / "clients.toml")
    sub = ap.add_subparsers(dest="verb", required=True)
    p = sub.add_parser("check"); p.add_argument("site")
    p = sub.add_parser("fit"); p.add_argument("site"); p.add_argument("--machine", required=True)
    p.add_argument("--radiod", required=True); p.add_argument("--candidates", required=True)
    p = sub.add_parser("place"); p.add_argument("site"); p.add_argument("--machines")
    p.add_argument("--clients-to-move"); p.add_argument("--top", type=int, default=5)
    p = sub.add_parser("size"); p.add_argument("work"); p.add_argument("--shapes", default="one,split,shared")
    p.add_argument("--top", type=int, default=12)
    a = ap.parse_args(argv)
    cards, costs = load_cards(a.cards), load_clients(a.clients)

    if a.verb == "check":
        s = load_site(a.site, cards, costs)
        print(f"site {s.name}\n")
        report(evaluate(s))
    elif a.verb == "fit":
        s = load_site(a.site, cards, costs)
        cands = a.candidates.split(",")
        best = {}
        for v, subset in fit(s, a.machine, a.radiod, cands):
            if v == "fail":
                continue
            if any(set(subset) < set(b) for b in best.get(v, [])):
                continue
            best.setdefault(v, []).append(subset)
        for v in ("pass", "uncertain", "not measured"):
            for subset in best.get(v, []):
                print(f"{v:<13} {', '.join(subset)}")
        if not best:
            print("no set of these clients fits")
    elif a.verb == "place":
        s = load_site(a.site, cards, costs)
        machines = a.machines.split(",") if a.machines else None
        movable = a.clients_to_move.split(",") if a.clients_to_move else None
        for v, p in place(s, machines, movable, limit=a.top):
            moved = {k: m for k, m in p.items() if m != next(c["machine"] for c in s.clients if c["name"] == k)}
            print(f"{v:<13} moves: {moved or 'none'}")
    elif a.verb == "size":
        work = _load(a.work)
        for o in size(work, cards, costs, a.shapes.split(","))[:a.top]:
            price = "unpriced" if o["price"] is None else "$" + o["price"].text()
            print(f"{o['verdict']:<13} {price:>12}  {o['shape']:<28} {' + '.join(o['cards'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
