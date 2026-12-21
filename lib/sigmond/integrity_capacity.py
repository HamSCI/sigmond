"""What the machine is asked to do (demand) and what it has (supply), hourly.

Pure functions; the readers live in ``integrity_sources.Sources``.  The stream
arithmetic copies the constants and formulas of ``docs/capacity/demand.py``
(radiod's own sizing rules); a test pins the two equal, so nothing here imports
from docs/.  A client nobody has measured reads "cost unmeasured", never a
default guess.
"""
from __future__ import annotations

import math
import re
from typing import Optional

from . import capacity, integrity, integrity_machine

# Copied from docs/capacity/demand.py (ka9q-radio 5766ec5c); tests pin them equal.
FS, BLOCKTIME, OVERLAP = 129.6e6, 0.020, 5
BYTES_PER_PKT = 1440
BLOCKS = 1 / BLOCKTIME
UNMEASURED = "cost unmeasured"
DUE_EVERY_S = 3600.0


def fft_size(fs: float = FS) -> int:
    """radiod's forward FFT size N = L + M - 1 for input rate ``fs``."""
    length = round(fs * BLOCKTIME)
    return length + (length // (OVERLAP - 1) + 1) - 1


def bytes_per_frame(preset: str) -> int:
    return 8 if preset == "iq" else 4          # every stream we run sends F32


def _group(addr) -> str:
    return str(addr or "").rsplit(":", 1)[0] if str(addr or "").count(":") == 1 else str(addr or "")


def _channel_stats(chs: list) -> dict:
    return {"channels": len(chs),
            "samples_per_s": sum(c["rate"] for c in chs),
            "bytes_per_s": sum(c["rate"] * bytes_per_frame(c["preset"]) for c in chs),
            "packets_per_s": sum(
                math.ceil(c["rate"] * BLOCKTIME * bytes_per_frame(c["preset"]) / BYTES_PER_PKT)
                * BLOCKS for c in chs)}


def by_group(channels: list) -> dict:
    """{destination group: channels, samples/s, bytes/s, packets/s}."""
    groups = {}
    for c in channels:
        groups.setdefault(_group(c.get("dest")), []).append(c)
    return {g: _channel_stats(chs) for g, chs in groups.items()}


def _split(entry):
    """A radiod's (input rate | None, channels): a bare list, or
    {"samprate", "channels"}.  An unknown rate stays None; it is never
    replaced by the constant."""
    if isinstance(entry, dict):
        return entry.get("samprate") or None, list(entry.get("channels") or [])
    return None, list(entry or [])


def _version_key(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[.\-+]", str(v)))


def instance_cost(table, rate, channels):
    """Cores for one instance from a client's costs.toml (per-channel rows by
    version and rate): the current rate's row in the newest version, or that
    version's only row; times the channel count.  None where it cannot be told."""
    versions = (table or {}).get("versions") if isinstance(table, dict) else None
    if not isinstance(versions, dict) or not versions or not channels:
        return None
    rates = (versions[max(versions, key=_version_key)] or {}).get("rates") or {}
    rows = {k: r for k, r in rates.items()
            if isinstance(r, dict) and isinstance(r.get("cores"), (int, float)) and r["cores"] > 0}
    row = rows.get(str(int(rate))) if rate else None
    if row is None and len(rows) == 1:
        row = next(iter(rows.values()))
    return round(row["cores"] * channels, 3) if row else None


def _group_rate(chs):
    rates = {c["rate"] for c in chs}
    return rates.pop() if len(rates) == 1 else None


def _instances(client: str, inv: dict) -> list:
    rows = inv.get("instances") if isinstance(inv, dict) else None
    return [r for r in (rows or []) if isinstance(r, dict)]


def demand_map(inventories: dict) -> dict:
    """The shape ``integrity_events.minute_events`` reads from state["_demand"]:
    per client, the first instance's status address as ``status`` and every
    instance's, each once, in ``statuses``."""
    clients = {}
    for client, (inv, _reason) in inventories.items():
        seen = []
        for inst in _instances(client, inv):
            dns = inst.get("radiod_status_dns")
            if dns and dns not in seen:
                seen.append(dns)
        if seen:
            clients[client] = {"status": seen[0], "statuses": sorted(seen)}
    return {"clients": clients}


def demand_row(now: float, radiod_channels: dict, inventories: dict, costs: dict) -> dict:
    """The hour's demand.  ``inventories`` maps client -> (inventory|None, reason)."""
    row = {"kind": "demand", "utc": integrity._utc_text(now),
           "streams_out": {}, "streams_in": {}, "work": {}, "fft": {}, "unknown": {}}
    allchs = []
    for rid, entry in sorted(radiod_channels.items()):
        fs, chs = _split(entry)
        allchs.extend(chs)
        stats = _channel_stats(chs)
        row["streams_out"][rid] = {k: stats[k] for k in
                                   ("channels", "samples_per_s", "bytes_per_s", "packets_per_s")}
        row["fft"][rid] = {"input_rate": fs, "fft_size": fft_size(fs) if fs else None}
    groups = by_group(allchs)
    for client, (inv, reason) in sorted(inventories.items()):
        if inv is None:
            row["unknown"][client] = reason or "inventory failed"
            continue
        for inst in _instances(client, inv):
            key = f"{client}@{inst.get('instance', 'default')}"
            group = inst.get("data_destination")
            g = groups.get(_group(group)) if group else None
            row["streams_in"][key] = {
                "status": inst.get("radiod_status_dns"), "group": group,
                "channels": g["channels"] if g else inst.get("ka9q_channels"),
                "bytes_per_s": g["bytes_per_s"] if g else None,
                "packets_per_s": g["packets_per_s"] if g else None}
            cores = capacity.INSTANCE_COST_CORES.get(client)
            if cores is None:
                mine = [c for c in allchs if _group(c.get("dest")) == _group(group)] if group else []
                n = len(mine) or inst.get("ka9q_channels")
                cores = instance_cost((costs or {}).get(client), _group_rate(mine) if mine else None, n)
            row["work"][key] = cores if cores is not None else UNMEASURED
    return row


def due(state: dict, now: float, config_mtimes: dict) -> bool:
    """An hour since the last demand row, or a watched file changed."""
    last = state.get("_demand_at")
    if not isinstance(last, (int, float)) or now - last >= DUE_EVERY_S:
        return True
    return (state.get("_demand_mtimes") or {}) != (config_mtimes or {})


# -- supply ----------------------------------------------------------------

def _int(text) -> Optional[int]:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def parse_cpus(text) -> list:
    """``CPUAffinity=2-3 6`` (or bare ``2-3,6``) -> [2, 3, 6]."""
    body = str(text or "").strip().partition("=")[2] if "=" in str(text or "") else str(text or "")
    cpus = set()
    for tok in re.split(r"[\s,]+", body.strip()):
        m = re.fullmatch(r"(\d+)(?:-(\d+))?", tok)
        if m:
            cpus.update(range(int(m.group(1)), int(m.group(2) or m.group(1)) + 1))
    return sorted(cpus)


def _meminfo_mb(text, key):
    m = re.search(rf"^{key}:\s+(\d+)\s*kB", text or "", re.M)
    return int(m.group(1)) // 1024 if m else None


def _col(loads, key) -> list:
    return [l[key] for l in loads if isinstance(l.get(key), (int, float))]


def _p95(vals):
    if not vals:
        return None
    s = sorted(vals)
    return s[max(0, math.ceil(0.95 * len(s)) - 1)]


def supply_row(now: float, texts: dict, load_lines: list) -> dict:
    texts = texts or {}
    loads = [l for l in (load_lines or []) if isinstance(l, dict)]
    ncpu = len(re.findall(r"^cpu\d+\s", texts.get("stat") or "", re.M)) or None
    khz = _int(texts.get("freq_cap_khz"))
    client = _col(loads, "client_cpu_pct")
    mem = _col(loads, "mem_available_mb")
    psi = _col(loads, "psi_cpu_some_avg60")
    ifaces = {}
    for name, v in sorted((texts.get("ifaces") or {}).items()):
        ifaces[name] = {"speed_mbps": _int((v or {}).get("speed")),
                        "mtu": _int((v or {}).get("mtu"))}
    return {
        "kind": "supply", "utc": integrity._utc_text(now),
        "cpus": ncpu,
        "freq_cap_mhz": round(khz / 1000.0) if khz else None,
        # None when the read stopped at the run deadline: unknown, not "none".
        "radiod_cpus": (None if "radiod_affinity" in texts and texts["radiod_affinity"] is None
                        else {rid: parse_cpus(t) for rid, t in
                              sorted((texts.get("radiod_affinity") or {}).items())}),
        "mem_total_mb": _meminfo_mb(texts.get("meminfo"), "MemTotal"),
        "mem_available_low_mb": min(mem) if mem else None,
        "thp": integrity_machine.thp_mode(texts.get("thp")),
        "swap_mb": _meminfo_mb(texts.get("meminfo"), "SwapTotal"),
        "interfaces": ifaces,
        "rmem_max": _int(texts.get("rmem_max")), "wmem_max": _int(texts.get("wmem_max")),
        "client_cpu_avg": round(sum(client) / len(client), 1) if client else None,
        "client_cpu_p95": _p95(client),
        "fft_busy_p95": _p95(_col(loads, "fft_busy_pct")),
        "psi_cpu_avg60_max": max(psi) if psi else None,
    }


def hour_sample(load: dict) -> dict:
    """The load fields supply_row aggregates, kept each minute for the hour."""
    keys = ("mem_available_mb", "psi_cpu_some_avg60", "client_cpu_pct", "fft_busy_pct")
    return {k: load.get(k) for k in keys}
