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


def socket_drops(texts: list, uid_to_client: dict) -> dict:
    """Drops summed per client from /proc/net/udp and udp6, by the uid column."""
    out = {}
    for text in texts:
        for line in (text or "").splitlines()[1:]:
            f = line.split()
            if len(f) < 13:
                continue
            try:
                uid, drops = int(f[7]), int(f[-1])
            except ValueError:
                continue
            name = uid_to_client.get(uid, f"uid:{uid}")
            out[name] = out.get(name, 0) + drops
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


def _sum(rows: list, key: str):
    vals = [r[key] for r in rows if isinstance(r.get(key), (int, float))]
    return sum(vals) if vals else None


def _usb(rows: list) -> dict:
    shorts = [r.get(k) for r in rows for k in ("rob_xfers_short", "fork_xfers_short")]
    shorts = [x for x in shorts if isinstance(x, (int, float))]
    lost = [sum(int(s.get("samples") or 0) for s in r.get("steps") or []
                if isinstance(s, dict) and s.get("missing")) for r in rows]
    return {"failed_samples": _sum(rows, "usb_failed_samples"),
            "short_xfers": sum(shorts) if shorts else None,
            "zero_blocks": _sum(rows, "zero_blocks"),
            "stepped_lost_samples": sum(lost) if rows else None}


def _fft(rows: list) -> dict:
    lags = [r["fft_worst_lag"] for r in rows
            if isinstance(r.get("fft_worst_lag"), (int, float))]
    return {"garbled_blocks": _sum(rows, "fft_garbled_blocks"),
            "worst_lag": max(lags) if lags else None}


def stage_counters(texts: dict, prev: dict, now: float, uid_to_client: dict,
                   radiod_rows: list, client_fill: Optional[int]) -> tuple:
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

    drops = socket_drops([texts.get("udp_sockets"), texts.get("udp6_sockets")],
                         uid_to_client or {})
    old_drops = prev.get("drops") if isinstance(prev.get("drops"), dict) else {}
    state["drops"] = drops
    queue = {}
    for name, n in drops.items():
        if not fresh:
            queue[name] = None
        elif name not in old_drops or n < old_drops[name]:
            queue[name] = n          # a new or restarted socket counts from zero
        else:
            queue[name] = n - old_drops[name]
    queue["rcvbuf_errors"] = _delta(fresh, udp["RcvbufErrors"], old_udp.get("RcvbufErrors"))

    stages = {
        "usb": _usb(rows),
        "fft": _fft(rows),
        "sending": {"sndbuf_errors": _delta(fresh, udp["SndbufErrors"],
                                            old_udp.get("SndbufErrors"))},
        "wire": {"reasm_fails": _delta(fresh, reasm[0] if reasm else None, old_reasm[0]),
                 "reasm_timeout": _delta(fresh, reasm[1] if reasm else None, old_reasm[1]),
                 "udp_in_errors": _delta(fresh, udp["InErrors"], old_udp.get("InErrors")),
                 "nic_rx_drops": _delta(fresh, nic, prev.get("nic_rx_drops"))},
        "receive_queue": queue,
    }
    names = sorted({n for n in (uid_to_client or {}).values() if n})
    client, not_counted = {}, []
    for n in names:
        if n == HF_TIMESTD or n.startswith("timestd"):
            if client_fill is None:
                not_counted.append(f"client:{n}")
            else:
                client[n] = client_fill
        else:
            not_counted.append(f"client:{n}")
    stages["client"] = client
    return stages, state, not_counted


def cause_evidence(texts: dict, prev: dict, now: float, busy_max_pct,
                   cpu_freq: Optional[dict]) -> tuple:
    """What the cause rules read: (evidence, state for next run).

    ``cpu_freq`` is {"cur_khz", "max_khz"} or None where a guest hides cpufreq."""
    texts = texts or {}
    prev = prev if isinstance(prev, dict) else {}
    fresh = _fresh(prev, now)
    vm = vmstat(texts.get("vmstat"))
    old = prev.get("vm") if isinstance(prev.get("vm"), dict) else {}
    ev = {k: _delta(fresh, vm[k], old.get(k)) for k in _VMSTAT_KEYS}
    ev["psi_cpu_avg10"] = psi_cpu_avg10(texts.get("pressure_cpu"))
    ev["cpu_busy_max_pct"] = busy_max_pct
    if cpu_freq and cpu_freq.get("max_khz"):
        ev["cpu_at_cap"] = cpu_freq["cur_khz"] >= 0.95 * cpu_freq["max_khz"]
        ev["freq_cap_mhz"] = round(cpu_freq["max_khz"] / 1000.0)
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
