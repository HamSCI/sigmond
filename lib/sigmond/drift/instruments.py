"""The instruments a station has attached, for its own report (schema 2).

One reader per type: rx888, gpsdo, magnetometer, ts1, kiwisdr.  Each
returns a list of contract entries::

    {"type": ..., "model": str, "state": ..., "serial": str, "detail": {}}

with state one of ok, absent, fault, unknown, bootloader, unlocked.

Every reader reads only cheap local things: sysfs, files under /run and
/var/lib, configuration.  None opens a device, probes the network or starts
a subprocess, so the daily report costs a station nothing.  Each takes its
inputs as arguments, so the tests hand it a fake sysfs tree.  ``read_all``
runs them; a reader that raises becomes one entry of its type in state
``unknown``, and the rest still report.

Position never enters an entry: a GPSDO report carries latitude, longitude
and grid, and none of them is copied.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

TYPES = ("rx888", "gpsdo", "magnetometer", "ts1", "kiwisdr")
STATES = ("ok", "absent", "fault", "unknown", "bootloader", "unlocked")

SYSFS_USB = Path("/sys/bus/usb/devices")
GPSDO_RUN_DIR = Path("/run/gpsdo")
MAG_DEV = Path("/dev/ttyMAG0")
MAG_SPOOL = Path("/var/lib/mag-recorder")
AUTHORITY_JSON = Path("/run/hf-timestd/authority.json")
TIMESTD_STATUS = Path("/var/lib/timestd/status/core-recorder-status.json")

_RX888_VID = "04b4"
_RX888_PROGRAMMED = "00f1"
_RX888_BOOTLOADER = "00f3"
_RX888_MIN_MBPS = 5000
_LEO_BODNAR_VID = "1dd2"
_POLOLU_VID = "1ffb"
_POLOLU_PIDS = ("2502", "2503")
# A report older than this reads unknown: gpsdo-monitor rewrites it often.
GPSDO_STALE_S = 600
# A magnetometer with no sample for this long is a fault.
MAG_STALE_S = 600


def entry(type_: str, model: str, state: str, serial: str = "",
          detail: Optional[dict] = None) -> dict:
    """One contract entry."""
    if state not in STATES:
        state = "unknown"
    return {"type": type_, "model": str(model or ""), "state": state,
            "serial": str(serial or ""), "detail": dict(detail or {})}


def _read(path: Path) -> str:
    try:
        return Path(path).read_text().strip()
    except (OSError, ValueError):
        return ""


def _usb_devices(root: Path) -> list:
    """(name, read) for each device directory under the sysfs USB tree."""
    try:
        entries = sorted(Path(root).iterdir())
    except OSError:
        return []
    out = []
    for dev in entries:
        out.append((dev.name, lambda n, d=dev: _read(d / n)))
    return out


# ---- rx888 -----------------------------------------------------------------

def rx888_entries(*, sysfs_root: Path = SYSFS_USB,
                  radiod_serials: Optional[dict] = None) -> list:
    """Each RX888 on the bus, plus each serial a radiod conf names that is
    not on the bus (absent).  A card in the FX3 bootloader (00f3) has no
    serial yet; one below USB 3 speed is a fault.  firmware = bcdDevice."""
    serials = {str(k): str(v or "").strip().upper()
               for k, v in (radiod_serials or {}).items()}
    by_serial = {s: inst for inst, s in serials.items() if s}
    out, seen, boot = [], set(), []
    for _name, rd in _usb_devices(sysfs_root):
        if rd("idVendor").lower() != _RX888_VID or not rd("busnum"):
            continue
        pid = rd("idProduct").lower()
        if pid not in (_RX888_PROGRAMMED, _RX888_BOOTLOADER):
            continue
        model = rd("product") or "RX888"
        speed = rd("speed")
        detail = {"speed": speed}
        fw = rd("bcdDevice")
        if fw:
            detail["firmware"] = fw
        if pid == _RX888_BOOTLOADER:
            e = entry("rx888", model, "bootloader", "", detail)
            out.append(e)
            boot.append(e)
            continue
        serial = rd("serial").upper()
        seen.add(serial)
        if serial in by_serial:
            detail["radiod"] = by_serial[serial]
        try:
            slow = int(float(speed)) < _RX888_MIN_MBPS
        except ValueError:
            slow = False
        out.append(entry("rx888", model, "fault" if slow else "ok", serial,
                         detail))
    # A card in the bootloader shows no serial, so the conf serial it holds
    # reads as off the bus: let each bootloader card stand for one such
    # serial rather than count one card twice.
    for inst, serial in sorted(serials.items()):
        if serial and serial not in seen:
            if boot:
                boot.pop(0)["detail"]["radiod"] = inst
                continue
            out.append(entry("rx888", "RX888", "absent", serial,
                             {"radiod": inst}))
    return out


# ---- gpsdo -----------------------------------------------------------------

def gpsdo_entries(*, run_dir: Path = GPSDO_RUN_DIR,
                  sysfs_root: Path = SYSFS_USB,
                  now: Callable[[], float] = time.time) -> list:
    """One entry per gpsdo-monitor report in ``run_dir`` (``<serial>.json``),
    then each Leo Bodnar on the bus that no report covers (state unknown:
    the monitor is not publishing it)."""
    out, seen = [], set()
    try:
        files = sorted(p for p in Path(run_dir).glob("*.json")
                       if p.name != "index.json")
    except OSError:
        files = []
    t = now()
    for f in files:
        try:
            data = json.loads(f.read_text())
            age = t - f.stat().st_mtime
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        dev = data.get("device") if isinstance(data.get("device"), dict) else {}
        h = data.get("health") if isinstance(data.get("health"), dict) else {}
        serial = str(dev.get("serial") or f.stem)
        seen.add(serial.upper())
        detail = {"fix": h.get("gps_fix") or h.get("gps_fix_type"),
                  "pll_locked": h.get("pll_locked")}
        if dev.get("firmware"):
            detail["firmware"] = dev.get("firmware")
        pll = h.get("pll_locked")
        if age > GPSDO_STALE_S:
            state = "unknown"
            detail["stale_s"] = int(age)
        elif pll is True:
            state = "ok"
        elif pll is False:
            state = "unlocked"
        else:
            state = "unknown"
        out.append(entry("gpsdo", dev.get("model") or "GPSDO", state, serial,
                         detail))
    for _name, rd in _usb_devices(sysfs_root):
        if rd("idVendor").lower() != _LEO_BODNAR_VID or not rd("busnum"):
            continue
        serial = rd("serial")
        if serial.upper() in seen:
            continue
        out.append(entry("gpsdo", rd("product") or "Leo Bodnar GPSDO",
                         "unknown", serial,
                         {"note": "no gpsdo-monitor report"}))
    return out


# ---- magnetometer ----------------------------------------------------------

def _newest_sample_age(spool: Path, t: float) -> Optional[float]:
    try:
        mtimes = [p.stat().st_mtime for p in Path(spool).glob("samples-*.jsonl")]
    except OSError:
        return None
    return (t - max(mtimes)) if mtimes else None


def magnetometer_entries(*, dev_path: Path = MAG_DEV,
                         sysfs_root: Path = SYSFS_USB,
                         spool: Path = MAG_SPOOL, declared: bool = False,
                         seen_before: Callable[[], bool] = lambda: False,
                         now: Callable[[], float] = time.time) -> list:
    """The RM3100 (its Pololu USB adapter, or the udev link): ok while
    samples arrive, fault when they stopped, unknown with none yet, absent
    when the station runs mag-recorder (``declared``) but has no sensor.
    An absent one says in ``detail`` whether it has recorded here before: the
    fleet board alarms for a lost sensor, not for one never fitted."""
    serial, present = "", Path(dev_path).exists()
    for _name, rd in _usb_devices(sysfs_root):
        if (rd("idVendor").lower() == _POLOLU_VID
                and rd("idProduct").lower() in _POLOLU_PIDS and rd("busnum")):
            present, serial = True, rd("serial")
            break
    if not present:
        return ([entry("magnetometer", "RM3100", "absent", "",
                       {"seen_before": bool(seen_before())})]
                if declared else [])
    age = _newest_sample_age(spool, now())
    if age is None:
        return [entry("magnetometer", "RM3100", "unknown", serial,
                      {"note": "no samples"})]
    state = "ok" if age <= MAG_STALE_S else "fault"
    return [entry("magnetometer", "RM3100", state, serial,
                  {"last_sample_age_s": int(age)})]


# ---- ts1 -------------------------------------------------------------------

def _json(path: Path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def ts1_entries(*, authority_path: Path = AUTHORITY_JSON,
                status_path: Path = TIMESTD_STATUS) -> list:
    """TS-1 is a transmission, not a USB device: hf-timestd's authority
    snapshot says whether it is witnessed (T6 among the available tiers).
    The recorder's status file writes ``t6_pps`` as null on a station
    without one, so a non-null section means a TS-1 is expected here."""
    auth = _json(authority_path)
    status = _json(status_path)
    t6 = status.get("t6_pps") if isinstance(status, dict) else None
    expected = isinstance(t6, dict)
    if not isinstance(auth, dict):
        return ([entry("ts1", "TS-1", "unknown", "",
                       {"note": "no authority snapshot"})]
                if expected else [])
    available = list(auth.get("t_level_available") or [])
    active = auth.get("t_level_active")
    if "T6" in available:
        return [entry("ts1", "TS-1", "ok", "",
                      {"pilot_seen": True, "t6_active": active == "T6"})]
    if expected:
        return [entry("ts1", "TS-1", "unlocked", "",
                      {"pilot_seen": False,
                       "costas_locked": t6.get("costas_locked")})]
    return []


# ---- kiwisdr ---------------------------------------------------------------

def kiwisdr_entries(receivers: Iterable = ()) -> list:
    """Each receiver configured on a KiwiSDR.  Configuration only: no
    network probe, so the state stays unknown, and the Kiwi's address stays
    off the report."""
    out = []
    for r in receivers or ():
        if (getattr(r, "kiwisdr", "") or "").strip():
            out.append(entry("kiwisdr", "KiwiSDR", "unknown", "",
                             {"reporter_id": getattr(r, "reporter_id", "")}))
    return out


# ---- all of them -----------------------------------------------------------

def read_all(*, readers: dict) -> list:
    """Run each ``{type: reader}`` (a zero-argument call), in TYPES order.
    A reader that raises yields one ``unknown`` entry of its type."""
    out = []
    for t in sorted(readers, key=lambda k: TYPES.index(k) if k in TYPES
                    else len(TYPES)):
        try:
            out.extend(readers[t]())
        except Exception as exc:  # noqa: BLE001 - one reader never sinks the rest
            out.append(entry(t, "", "unknown", "",
                             {"error": str(exc)[:200]}))
    return out


def _mag_declared() -> bool:
    from sigmond.topology import load_topology
    comp = load_topology().components.get("mag-recorder")
    return bool(comp and comp.enabled)


def station_readers(*, coord=None, receivers=None) -> dict:
    """The live station's readers, each a zero-argument call."""
    def radiod_serials():
        from sigmond import sdr_map
        return sdr_map.instance_serials(coord=coord)

    from .devices import seen_before

    def declared():
        try:
            return _mag_declared()
        except Exception:  # noqa: BLE001
            return False

    return {
        "rx888": lambda: rx888_entries(radiod_serials=radiod_serials()),
        "gpsdo": lambda: gpsdo_entries(),
        "magnetometer": lambda: magnetometer_entries(
            declared=declared(), seen_before=lambda: seen_before("mag-recorder")),
        "ts1": lambda: ts1_entries(),
        "kiwisdr": lambda: kiwisdr_entries(receivers or ()),
    }


def read_station(*, coord=None, receivers=None) -> list:
    """Every instrument on this station; never raises."""
    return read_all(readers=station_readers(coord=coord, receivers=receivers))
