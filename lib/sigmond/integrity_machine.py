"""The per-machine integrity row: which role this machine plays, each minute.

Stdlib only, like the sampler that calls it.
"""
import re
import socket
from typing import Optional

from . import integrity

#: A gap between two reads longer than this gives no delta.
MAX_GAP_S = 600.0
HF_TIMESTD = "hf-timestd"

STAGES_BY_ROLE = {
    "receiver": ("usb", "fft", "sending"),
    "client": ("wire", "receive_queue", "client"),
    "both": ("usb", "fft", "sending", "wire", "receive_queue", "client"),
    "none": (),
}

#: Fields a stage carries that never decide whether it was counted.
#: ``worst_lag`` is a level (how far behind the FFT ran), not a loss counter;
#: ``failed_samples`` comes only from the fork's rate line, so a radiod built
#: without that line (Rob's build) reads it null every minute while its other
#: USB counters still count.  Every other counter that reads null means the
#: stage was not counted that minute.
NOT_DECIDING = frozenset({"worst_lag", "failed_samples"})


def stage_blind(name: str, counters) -> bool:
    """One rule, shared by the heartbeat, ``smd doctor loss`` and ``smd align
    --verify``: a stage reads not counted when its counters are absent or any
    counter outside ``NOT_DECIDING`` reads null.  (The client stage's own gaps
    ride in the row's ``not_counted`` list; see ``blind_stages``.)"""
    if not isinstance(counters, dict):
        return True
    return any(v is None for k, v in counters.items() if k not in NOT_DECIDING)


def blind_stages(row: dict) -> list:
    """The stages a machine row's role plays that read not counted, in role
    order: a stage absent from the row (the sampler's counter step failed),
    one ``stage_blind`` names, or one the row's ``not_counted`` list names.
    Deferred stages are included; the caller decides what they cost."""
    if not isinstance(row, dict):
        return []
    stages = row.get("stages") if isinstance(row.get("stages"), dict) else {}
    named = {str(n).split(":", 1)[0] for n in row.get("not_counted") or []}
    return [s for s in STAGES_BY_ROLE.get(row.get("role"), ())
            if s not in stages or stage_blind(s, stages.get(s)) or s in named]


def is_active(client) -> bool:
    """One definition of an active client: the unit's ``active`` flag, else
    no downtime this minute.  Role, the load line and not_counted share it."""
    if not isinstance(client, dict):
        return False
    return bool(client.get("active") if "active" in client
                else client.get("down_s") == 0)


def role(radiods: list, clients: list) -> str:
    """receiver = any radiod configured; client = any client line active."""
    receiver = bool(radiods)
    client = any(is_active(c) for c in clients)
    if receiver and client:
        return "both"
    if receiver:
        return "receiver"
    if client:
        return "client"
    return "none"


def machine_name(station: str = None) -> str:
    """The station name when coordination names one, else the short hostname."""
    if station:
        return str(station)
    return socket.gethostname().split(".")[0].upper()


def machine_row(now: float, role: str, radiods: list, clients: list,
                stages: dict, not_counted: list, name: str = None,
                cause_evidence: dict = None) -> dict:
    return {"kind": "machine", "utc": integrity._utc_text(now),
            "machine": machine_name(name), "role": role,
            "radiods": [r[0] for r in radiods],
            "clients": [c.get("client") for c in clients if isinstance(c, dict)],
            "stages": stages, "not_counted": not_counted,
            "cause_evidence": cause_evidence or {}}


# ---------------------------------------------------------------------------
# parsers (pure, tested)
# ---------------------------------------------------------------------------

def _snmp_table(text: str, proto: str) -> dict:
    rows = [l.split() for l in (text or "").splitlines() if l.startswith(proto + ":")]
    if len(rows) < 2:
        return {}
    out = {}
    for k, v in zip(rows[0][1:], rows[1][1:]):
        try:
            out[k] = int(v)
        except ValueError:
            continue
    return out


def ip_reasm(snmp_text: str) -> Optional[tuple]:
    """(ReasmFails, ReasmTimeout) from the ``Ip:`` lines of /proc/net/snmp."""
    d = _snmp_table(snmp_text, "Ip")
    if "ReasmFails" in d and "ReasmTimeout" in d:
        return d["ReasmFails"], d["ReasmTimeout"]
    return None


def udp_errors(snmp_text: str) -> dict:
    """InErrors, RcvbufErrors, SndbufErrors from the ``Udp:`` lines (None if absent)."""
    d = _snmp_table(snmp_text, "Udp")
    return {k: d.get(k) for k in ("InErrors", "RcvbufErrors", "SndbufErrors")}


_VMSTAT_KEYS = ("compact_stall", "pgscan_direct", "thp_fault_fallback")


def vmstat(text: str) -> dict:
    out = {k: None for k in _VMSTAT_KEYS}
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] in out:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def client_name(unit: str) -> str:
    """Unit name -> client name; any timestd unit reads "hf-timestd"."""
    name = unit.split("@")[0]
    if name.endswith(".service"):
        name = name[:-len(".service")]
    return HF_TIMESTD if name.startswith("timestd") or name == HF_TIMESTD else name


def uid_names(pairs: list) -> dict:
    """[(uid, client)] -> {uid: "a+b"}: a uid shared by clients names them all."""
    by = {}
    for uid, name in pairs:
        by.setdefault(uid, set()).add(name)
    return {uid: "+".join(sorted(n)) for uid, n in by.items()}


def socket_table(texts: list) -> dict:
    """{socket key: (uid, drops)} for every socket in udp and udp6 (key = local
    address + inode, so a reused inode on another address stays distinct)."""
    out = {}
    for text in texts:
        for line in (text or "").splitlines()[1:]:
            f = line.split()
            if len(f) < 13:
                continue
            try:
                out[f"{f[1]}:{f[9]}"] = (int(f[7]), int(f[-1]))
            except ValueError:
                continue
    return out


def _net_rx_drops(text: str) -> Optional[int]:
    total, seen = 0, False
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        f = rest.split()
        if name.strip() == "lo":
            continue
        try:
            total += int(f[3])
            seen = True
        except (IndexError, ValueError):
            continue
    return total if seen else None


def psi_cpu_avg10(text: str) -> Optional[float]:
    m = re.search(r"^some avg10=([\d.]+)", text or "", re.M)
    return float(m.group(1)) if m else None


def thp_mode(text: str) -> Optional[str]:
    m = re.search(r"\[(\w+)\]", text or "")
    return m.group(1) if m else None


# ---------------------------------------------------------------------------
# the counters
# ---------------------------------------------------------------------------

def _fresh(prev: dict, now: float) -> bool:
    t = prev.get("t") if isinstance(prev, dict) else None
    return bool(t) and 0 < now - float(t) <= MAX_GAP_S


def _delta(fresh: bool, new, old):
    """None on the first run, after a gap, or when a counter fell."""
    if not fresh or new is None or old is None or new < old:
        return None
    return new - old


def _wire_in_errors(fresh: bool, udp: dict, old_udp: dict):
    """Udp InErrors less RcvbufErrors.  Linux bumps InErrors together with
    RcvbufErrors, and the receive-queue stage already counts the latter; the
    wire keeps only what is left.  Null when either delta is null."""
    d_in = _delta(fresh, udp.get("InErrors"), old_udp.get("InErrors"))
    d_rb = _delta(fresh, udp.get("RcvbufErrors"), old_udp.get("RcvbufErrors"))
    if d_in is None or d_rb is None:
        return None
    return max(0, d_in - d_rb)


def _sum(rows: list, key: str):
    vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
    return sum(vals) if vals else None


def _usb(rows: list) -> dict:
    shorts = [r.get(k) for r in rows for k in ("rob_xfers_short", "fork_xfers_short")]
    shorts = [x for x in shorts if isinstance(x, (int, float))]
    lost = [sum(int(s.get("samples") or 0) for s in r["steps"]
                if isinstance(s, dict) and s.get("missing"))
            for r in rows if isinstance(r.get("steps"), list)]
    return {"failed_samples": _sum(rows, "usb_failed_samples"),
            "short_xfers": sum(shorts) if shorts else None,
            "zero_blocks": _sum(rows, "zero_blocks"),
            "stepped_lost_samples": sum(lost) if lost else None}


def _fft(rows: list) -> dict:
    lags = [r["fft_worst_lag"] for r in rows
            if isinstance(r.get("fft_worst_lag"), (int, float))]
    return {"garbled_blocks": _sum(rows, "fft_garbled_blocks"),
            "worst_lag": max(lags) if lags else None}


def stage_counters(texts: dict, prev: dict, now: float, uid_to_client: dict,
                   radiod_rows: list, client_fill: Optional[int],
                   active_clients: list = None) -> tuple:
    """One minute of loss counters -> (stages, state for next run, not_counted).

    Every stage is computed; the caller keeps those its role plays."""
    texts = texts or {}
    prev = prev if isinstance(prev, dict) else {}
    fresh = _fresh(prev, now)
    rows = [r for r in radiod_rows or [] if isinstance(r, dict)]
    state = {"t": now}

    udp = udp_errors(texts.get("snmp"))
    old_udp = prev.get("udp") if isinstance(prev.get("udp"), dict) else {}
    state["udp"] = udp
    reasm = ip_reasm(texts.get("snmp"))
    old_reasm = prev.get("reasm") if isinstance(prev.get("reasm"), list) else [None, None]
    state["reasm"] = list(reasm) if reasm else None
    nic = _net_rx_drops(texts.get("netdev"))
    state["nic_rx_drops"] = nic

    # Per-socket state for EVERY socket, mapped or not, so a unit that becomes
    # active books only the new minute's delta.  A socket absent from the last
    # run (within the gap limit) opened this minute: its whole count is this
    # minute's loss.  A count that fell is a reused inode: count its value.
    socks = socket_table([texts.get("udp_sockets"), texts.get("udp6_sockets")])
    old_socks = prev.get("socks") if isinstance(prev.get("socks"), dict) else {}
    state["socks"] = {k: v[1] for k, v in socks.items()}
    queue = {}
    for key, (uid, n) in socks.items():
        name = (uid_to_client or {}).get(uid, f"uid:{uid}")
        if not fresh:
            queue[name] = None
            continue
        old = old_socks.get(key)
        d = n if old is None or n < old else n - old
        queue[name] = (queue.get(name) or 0) + d
    queue["rcvbuf_errors"] = _delta(fresh, udp["RcvbufErrors"], old_udp.get("RcvbufErrors"))

    stages = {
        "usb": _usb(rows),
        "fft": _fft(rows),
        "sending": {"sndbuf_errors": _delta(fresh, udp["SndbufErrors"],
                                            old_udp.get("SndbufErrors"))},
        "wire": {"reasm_fails": _delta(fresh, reasm[0] if reasm else None, old_reasm[0]),
                 "reasm_timeout": _delta(fresh, reasm[1] if reasm else None, old_reasm[1]),
                 "udp_in_errors": _wire_in_errors(fresh, udp, old_udp),
                 "nic_rx_drops": _delta(fresh, nic, prev.get("nic_rx_drops"))},
        "receive_queue": queue,
    }
    # The active clients the sampler holds name the client stage; the uid map
    # only attributes socket drops.  Without them, fall back to the map's names.
    if active_clients is None:
        names = {n for v in (uid_to_client or {}).values() for n in v.split("+") if n}
    else:
        names = {client_name(u) for u in active_clients}
    client, not_counted = {}, []
    for n in sorted(names):
        if n == HF_TIMESTD and client_fill is not None:
            client[n] = client_fill
        else:
            not_counted.append(f"client:{n}")
    stages["client"] = client
    return stages, state, not_counted


def cause_evidence(texts: dict, prev: dict, now: float, core_busy,
                   cpu_freq: Optional[dict], radiod_cpus=()) -> tuple:
    """What the cause rules read: (evidence, state for next run).

    ``core_busy`` is the load line's per-core busy list.  ``cpu_at_cap``
    judges the client (worker) cores only: radiod's fenced CPUs
    (``radiod_cpus``) leave the busy test and the clock test alike, so
    radiod's own core at 100 % never names the clients' cause.
    ``cpu_freq`` is {cpu: {"cur_khz", "max_khz"}}, or None where a guest hides
    cpufreq (Ruling 9: busy or PSI on the worker cores alone suffices).  On
    bare metal the worker cores count as at the cap when their median clock
    reaches 95 % of their own cap."""
    texts = texts or {}
    prev = prev if isinstance(prev, dict) else {}
    fresh = _fresh(prev, now)
    vm = vmstat(texts.get("vmstat"))
    old = prev.get("vm") if isinstance(prev.get("vm"), dict) else {}
    ev = {k: _delta(fresh, vm[k], old.get(k)) for k in _VMSTAT_KEYS}
    ev["psi_cpu_avg10"] = psi_cpu_avg10(texts.get("pressure_cpu"))
    fenced = {int(c) for c in radiod_cpus or ()}
    busy = core_busy if isinstance(core_busy, list) else []
    workers = [b for i, b in enumerate(busy)
               if i not in fenced and isinstance(b, (int, float))]
    ev["cpu_busy_max_pct"] = max(workers) if workers else None
    ev["radiod_cpus"] = sorted(fenced)
    clocks = [v for i, v in (cpu_freq or {}).items()
              if int(i) not in fenced and isinstance(v, dict)
              and v.get("max_khz") and v.get("cur_khz") is not None]
    if clocks:
        ratios = sorted(v["cur_khz"] / v["max_khz"] for v in clocks)
        ev["cpu_at_cap"] = ratios[len(ratios) // 2] >= 0.95
        ev["freq_cap_mhz"] = round(max(v["max_khz"] for v in clocks) / 1000.0)
    else:
        ev["cpu_at_cap"] = None
        ev["freq_cap_mhz"] = None
        ev["clock"] = "not visible in a guest"
    ev["thp"] = thp_mode(texts.get("thp"))
    return ev, {"t": now, "vm": vm}


def for_role(role_name: str, stages: dict, not_counted: list) -> tuple:
    """Keep the stages this role plays, and the client entries only if it plays client."""
    keep = STAGES_BY_ROLE.get(role_name, ())
    return ({k: v for k, v in stages.items() if k in keep},
            [n for n in not_counted if "client" in keep])
