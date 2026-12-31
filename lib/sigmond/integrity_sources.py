"""I/O for the sample-integrity sampler: one run = one minute.

The pure work lives in ``sigmond.integrity``.  This module reads the station
(radiod's journal and status, hf-timestd's sidecars, systemd, sdr-events,
gpsdo-monitor) and writes one JSON line per radiod per minute to
``/var/lib/sigmond/integrity/YYYYMMDD.jsonl``.

It changes nothing on the station: no config, no restarts.  It runs as root
(sigmond-integrity.service) only so it can read radiod's journal.

Every source sits behind ``Sources`` so tests replace them all.
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from . import integrity, integrity_capacity, integrity_events, integrity_machine

INTEGRITY_DIR = "/var/lib/sigmond/integrity"
RAW_BUFFER = "/var/lib/timestd/raw_buffer"
SDR_EVENTS = "/var/lib/sigmond/sdr-events.jsonl"
RADIO_CONF_DIR = "/etc/radio"
GPSDO_RUN_DIR = "/run/gpsdo"
AUTHORITY_PATH = "/run/hf-timestd/authority.json"
COORDINATION_PATH = "/etc/sigmond/coordination.toml"
AUTHORITY_FRESH_S = 300.0

KEEP_DAYS = 30
#: Seconds to listen for radiod's status reports after asking for all of them.
STATUS_LISTEN_S = 1.5
#: Stop starting work on further radiods after this many seconds, well inside
#: the unit's TimeoutStartSec=50, so a wedged radiod costs only its own row.
RUN_DEADLINE_S = 35.0
#: radiod's "every channel" SSRC: asking for it creates nothing and extends no
#: channel's life (ka9q-radio radio_status.c), unlike a poll naming one SSRC.
ALL_CHANNELS_SSRC = 0xFFFFFFFF
#: The status ruler cannot resolve 0.1 ppm in an hour (USB and thread jitter
#: of a millisecond or two per read), so the measured A-level waits for a
#: multi-hour method and a dry-run calibration (final review, item 7).
MEASURED_A_NOTE = "not measured yet (status ruler too coarse for 0.1 ppm)"
#: Client units that read radiod's streams.
CLIENT_UNIT_PATTERNS = ("timestd-core-recorder.service", "*-recorder@*.service")

_STATUS_KEY = re.compile(r"^\s*status\s*=\s*([^\s#]+)", re.M)
_IFACE_KEY = re.compile(r"^\s*iface\s*=\s*([^\s#]+)", re.M)

#: The /proc files one minute of load reads (each a few kB, read in microseconds).
LOAD_FILES = {"stat": "/proc/stat", "meminfo": "/proc/meminfo",
              "pressure_cpu": "/proc/pressure/cpu",
              "pressure_memory": "/proc/pressure/memory",
              "pressure_io": "/proc/pressure/io",
              "snmp": "/proc/net/snmp", "netdev": "/proc/net/dev",
              "vmstat": "/proc/vmstat", "udp_sockets": "/proc/net/udp",
              "udp6_sockets": "/proc/net/udp6",
              "thp": "/sys/kernel/mm/transparent_hugepage/enabled"}
#: A gap between two load reads longer than this gives no delta: an average
#: over an hour the sampler missed would smear whatever happened in it.
MAX_LOAD_GAP_S = integrity_machine.MAX_GAP_S
CGROUP_ROOT = "/sys/fs/cgroup"


# ---------------------------------------------------------------------------
# parsers (pure, tested)
# ---------------------------------------------------------------------------

def status_address(radiod_id: str, conf_dir: str = RADIO_CONF_DIR) -> str:
    """radiod's status address from its config, as today's polls read it."""
    confs = [os.path.join(conf_dir, f"radiod@{radiod_id}.conf")]
    confs += sorted(glob.glob(os.path.join(conf_dir, f"radiod@{radiod_id}.conf.d", "*.conf")))
    for path in confs:
        try:
            m = _STATUS_KEY.search(Path(path).read_text())
        except OSError:
            continue
        if m:
            return m.group(1)
    return f"{radiod_id}-status.local"


def radiod_iface(radiod_id: str, conf_dir: str = RADIO_CONF_DIR):
    """The interface radiod's config names for its multicast, or None."""
    confs = [os.path.join(conf_dir, f"radiod@{radiod_id}.conf")]
    confs += sorted(glob.glob(os.path.join(conf_dir, f"radiod@{radiod_id}.conf.d", "*.conf")))
    for path in confs:
        try:
            m = _IFACE_KEY.search(Path(path).read_text())
        except OSError:
            continue
        if m:
            return m.group(1)
    return None


def parse_journal_json(text: str):
    """journalctl -o json output -> (parsed lines, last cursor)."""
    parsed, cursor = [], None
    for line in (text or "").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        cursor = rec.get("__CURSOR") or cursor
        msg = rec.get("MESSAGE")
        if isinstance(msg, list):            # non-UTF-8 messages arrive as bytes
            msg = bytes(msg).decode("utf-8", "replace")
        p = integrity.parse_line(msg)
        if p:
            try:        # when radiod logged it: pairs a STEPPED with a stop
                p["t"] = int(rec["__REALTIME_TIMESTAMP"]) / 1e6
            except (KeyError, TypeError, ValueError):
                pass
            parsed.append(p)
    return parsed, cursor


def _show_epoch(value: str) -> Optional[float]:
    value = (value or "").strip()
    if value.startswith("@"):
        try:
            return float(value[1:])
        except ValueError:
            return None
    return None


def downtime_from_show(text: str, since: float, now: float) -> dict:
    """Seconds a unit spent down in (since, now], from ``systemctl show
    --timestamp=unix``, and its NRestarts counter."""
    d = dict(l.split("=", 1) for l in (text or "").splitlines() if "=" in l)
    state = d.get("ActiveState")
    inactive = _show_epoch(d.get("InactiveEnterTimestamp", ""))
    active = _show_epoch(d.get("ActiveEnterTimestamp", ""))
    try:
        nrestarts = int(d.get("NRestarts", ""))
    except ValueError:
        nrestarts = None
    if state is None:
        down = None
    elif state not in ("active", "reloading"):
        down = now - max(since, inactive or since)
    elif inactive is not None and active is not None and inactive < active and active > since:
        down = active - max(since, inactive)
    else:
        down = 0.0
    if down is not None:
        down = round(max(0.0, down), 3)
    return {"radiod_down_s": down, "nrestarts": nrestarts}


def unit_identity(text: str) -> dict:
    """ActiveState, ControlGroup and MainPID from ``systemctl show``."""
    d = dict(l.split("=", 1) for l in (text or "").splitlines() if "=" in l)
    try:
        pid = int(d.get("MainPID", "")) or None
    except ValueError:
        pid = None
    return {"active": d.get("ActiveState") in ("active", "reloading"),
            "cgroup": d.get("ControlGroup") or None, "main_pid": pid}


def usec_from_cpu_stat(text: str):
    """usage_usec from a cgroup v2 cpu.stat: every thread of the unit."""
    m = re.search(r"^usage_usec (\d+)$", text or "", re.M)
    return int(m.group(1)) if m else None


def usec_from_proc_stat(text: str, ticks: int):
    """utime + stime from /proc/<pid>/stat (all threads), in microseconds."""
    try:
        fields = (text or "").rsplit(")", 1)[1].split()
        return int(round((int(fields[11]) + int(fields[12])) * 1e6 / ticks))
    except (IndexError, ValueError, ZeroDivisionError):
        return None


def radiod_cpu_pct(prev, reading, now):
    """(radiod's CPU as % of one core since the last run, state to keep).

    ``reading`` is {"usec", "key"} or None.  A new key (cgroup recreated, new
    PID) or a counter that went down gives no figure this minute."""
    if not reading or reading.get("usec") is None:
        return None, None
    st = {"usec": reading["usec"], "key": reading.get("key"), "t": now}
    if not isinstance(prev, dict) or prev.get("key") != st["key"]:
        return None, st
    dt = now - float(prev.get("t") or 0)
    du = st["usec"] - int(prev.get("usec") or 0)
    if dt <= 0 or dt > MAX_LOAD_GAP_S or du < 0:
        return None, st
    return round(100.0 * du / (dt * 1e6), 2), st


def _cpu_counters(text):
    """[(busy, steal, total)] per core from /proc/stat, or None."""
    cores = []
    for line in (text or "").splitlines():
        parts = line.split()
        if not parts or not re.fullmatch(r"cpu\d+", parts[0]):
            continue
        try:
            v = [int(x) for x in parts[1:9]]
        except ValueError:
            return None
        if len(v) < 8:
            return None
        total = sum(v)          # guest time already sits inside user
        idle = v[3] + v[4]
        cores.append((total - idle - v[7], v[7], total))
    return cores or None


def _meminfo_mb(text):
    m = re.search(r"^MemAvailable:\s+(\d+) kB", text or "", re.M)
    return int(m.group(1)) // 1024 if m else None


def _psi(text):
    """(some avg60, some total us) from /proc/pressure/<res>, or (None, None)."""
    m = re.search(r"^some avg10=[\d.]+ avg60=([\d.]+) avg300=[\d.]+ total=(\d+)",
                  text or "", re.M)
    return (float(m.group(1)), int(m.group(2))) if m else (None, None)


def _udp(text):
    """(InErrors, RcvbufErrors, SndbufErrors) from /proc/net/snmp, or None.

    SndbufErrors counts what this host dropped on send, radiod's multicast
    included.  It reads None alone when the kernel does not list it."""
    rows = [l.split() for l in (text or "").splitlines() if l.startswith("Udp:")]
    if len(rows) < 2:
        return None
    d = dict(zip(rows[0][1:], rows[1][1:]))
    try:
        sent = d.get("SndbufErrors")
        return (int(d["InErrors"]), int(d["RcvbufErrors"]),
                int(sent) if sent is not None else None)
    except (KeyError, ValueError):
        return None


def _netdev(text):
    """{iface: (rx bytes, rx drops)} from /proc/net/dev."""
    out = {}
    for line in (text or "").splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        f = rest.split()
        try:
            out[name.strip()] = (int(f[0]), int(f[3]))
        except (IndexError, ValueError):
            continue
    return out


def load_minute(texts, prev, now, iface=None, clients=None):
    """One minute of host load -> (the ``load`` line, counters for next run).

    Levels (MemAvailable, PSI avg60) read every minute; rates and counters
    (CPU, PSI stall, UDP errors, rx bytes) need the previous run's counters
    and read null on the first run, after a gap, or when a counter fell."""
    texts = texts or {}
    prev = prev if isinstance(prev, dict) else {}
    dt = now - float(prev.get("t") or 0) if prev.get("t") else None
    fresh = dt is not None and 0 < dt <= MAX_LOAD_GAP_S

    def delta(new, old):
        if not fresh or new is None or old is None or new < old:
            return None
        return new - old

    line = {"kind": "load", "utc": integrity._utc_text(now)}
    state = {"t": now}

    cores = _cpu_counters(texts.get("stat"))
    line["cores"] = len(cores) if cores else None
    busy = steal_pct = None
    old = prev.get("cpu")
    if cores and fresh and isinstance(old, list) and len(old) == len(cores):
        busy, st, tt = [], 0, 0
        for (b, s_, t), (ob, os_, ot) in zip(cores, old):
            if t <= ot or b < ob:
                busy = None
                break
            busy.append(round(100.0 * (b - ob) / (t - ot), 1))
            st, tt = st + s_ - os_, tt + t - ot
        if busy is not None and tt > 0:
            steal_pct = round(100.0 * st / tt, 2)
    line["cpu_core_busy_pct"] = busy
    line["cpu_busy_mean_pct"] = round(sum(busy) / len(busy), 1) if busy else None
    line["cpu_busy_max_pct"] = max(busy) if busy else None
    line["cpu_busiest_core"] = busy.index(max(busy)) if busy else None
    line["cpu_steal_pct"] = steal_pct
    state["cpu"] = [list(c) for c in cores] if cores else None

    line["mem_available_mb"] = _meminfo_mb(texts.get("meminfo"))

    state["psi"] = {}
    for res in ("cpu", "memory", "io"):
        avg60, total = _psi(texts.get(f"pressure_{res}"))
        d = delta(total, (prev.get("psi") or {}).get(res))
        line[f"psi_{res}_some_avg60"] = avg60
        line[f"psi_{res}_some_stall_ms"] = round(d / 1000.0, 1) if d is not None else None
        state["psi"][res] = total

    udp = _udp(texts.get("snmp"))
    old = prev.get("udp") if isinstance(prev.get("udp"), list) else []
    old = (old + [None] * 3)[:3]    # a state saved before SndbufErrors holds two
    line["udp_in_errors"] = delta(udp[0], old[0]) if udp else None
    line["udp_rcvbuf_errors"] = delta(udp[1], old[1]) if udp else None
    line["udp_sndbuf_errors"] = delta(udp[2], old[2]) if udp else None
    state["udp"] = list(udp) if udp else None

    nd = _netdev(texts.get("netdev"))
    if iface and iface in nd:
        name, rx = iface, nd[iface]
    elif nd:
        name = "total"
        rx = (sum(v[0] for k, v in nd.items() if k != "lo"),
              sum(v[1] for k, v in nd.items() if k != "lo"))
    else:
        name, rx = None, None
    old = prev.get("net") if isinstance(prev.get("net"), dict) else {}
    same = old.get("iface") == name
    d_bytes = delta(rx[0], old.get("rx")) if rx and same else None
    line["net_iface"] = name
    line["net_rx_Bps"] = round(d_bytes / dt, 1) if d_bytes is not None else None
    line["net_rx_drops"] = delta(rx[1], old.get("drops")) if rx and same else None
    state["net"] = {"iface": name, "rx": rx[0], "drops": rx[1]} if rx else {}

    line["clients"] = sorted(clients or [])
    return line, state


def status_from_packets(packets):
    """Decoded status reports -> (input status from the lowest SSRC that
    carries one, {ssrc: FILTER_DROPS} for every channel heard)."""
    status, drops = None, {}
    for p in sorted((p for p in packets or [] if p.get("ssrc") is not None),
                    key=lambda p: p["ssrc"]):
        if p.get("filter_drops") is not None:
            drops[int(p["ssrc"])] = int(p["filter_drops"])
        if (status is None and p.get("gps_time") is not None
                and p.get("input_samples") is not None and p.get("input_samprate")):
            status = {"gps_time_ns": int(p["gps_time"]),
                      "input_samples": int(p["input_samples"]),
                      "samprate": float(p["input_samprate"]),
                      "ssrc": int(p["ssrc"])}
    if status is None and not drops:
        return None, None
    return status, drops


# ---------------------------------------------------------------------------
# production sources
# ---------------------------------------------------------------------------

def _run(cmd, timeout=20):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


class Sources:
    """The station, read-only.  Tests pass an object with the same methods."""

    def configured_radiods(self):
        """Every radiod instance this host is configured for, running or not,
        so a stopped radiod reports its downtime instead of vanishing."""
        ids = set()
        for path in glob.glob(os.path.join(RADIO_CONF_DIR, "radiod@*.conf")):
            ids.add(os.path.basename(path)[len("radiod@"):-len(".conf")])
        out = _run(["systemctl", "list-units", "--plain", "--no-legend",
                    "--all", "radiod@*"]).stdout
        for word in out.split():
            if word.startswith("radiod@") and word.endswith(".service"):
                ids.add(word[len("radiod@"):-len(".service")])
        result = []
        for rid in sorted(ids):
            active = _run(["systemctl", "is-active", f"radiod@{rid}.service"]
                          ).stdout.strip() == "active"
            result.append((rid, status_address(rid), active))
        return result

    def journal_since(self, unit, cursor):
        cmd = ["journalctl", "-u", unit, "-o", "json", "--no-pager"]
        cmd += ["--after-cursor", cursor] if cursor else ["--since", "-70s"]
        return parse_journal_json(_run(cmd, timeout=10).stdout)

    def snapshot(self, addr, listen_s):
        """Ask radiod for every channel's status and listen passively.

        Never names a channel: a command naming an SSRC makes radiod create
        that channel from its template if it is gone, with no expiry."""
        import select
        import socket
        try:
            from ka9q.discovery import _create_status_listener_socket
            from ka9q.status import decode_status_packet
            from ka9q.utils import resolve_multicast_address
        except Exception as exc:                                 # noqa: BLE001
            return None, None, f"ka9q-python not importable: {exc}"
        sock = None
        try:
            group = resolve_multicast_address(addr, timeout=2.0)
            sock = _create_status_listener_socket(group)
            try:    # only this group's reports, not every radiod's on the host
                sock.setsockopt(socket.IPPROTO_IP, getattr(socket, "IP_MULTICAST_ALL", 49), 0)
            except OSError:
                pass
            cmd = bytearray([1, 1, 4]) + os.urandom(4)            # CMD, COMMAND_TAG
            cmd += bytes([18, 4]) + ALL_CHANNELS_SSRC.to_bytes(4, "big")
            cmd += bytes([0, 0])
            sock.sendto(bytes(cmd), (group, 5006))
            packets, end = [], time.monotonic() + listen_s
            while (left := end - time.monotonic()) > 0:
                ready, _, _ = select.select([sock], [], [], min(left, 0.25))
                if not ready:
                    continue
                try:
                    buf, _ = sock.recvfrom(8192)
                except OSError:
                    continue
                if not buf or buf[0] != 0:
                    continue
                try:
                    st = decode_status_packet(buf)
                except Exception:                                # noqa: BLE001
                    continue
                if st is None:
                    continue
                fe = getattr(st, "frontend", None)
                packets.append({"ssrc": getattr(st, "ssrc", None),
                                "gps_time": getattr(st, "gps_time", None),
                                "input_samples": getattr(fe, "input_samples", None),
                                "input_samprate": getattr(fe, "input_samprate", None),
                                "filter_drops": getattr(st, "filter_drops", None)})
            status, drops = status_from_packets(packets)
            if status is None:
                return None, drops, "no status report heard"
            return status, drops, None
        except Exception as exc:                                 # noqa: BLE001
            return None, None, f"status: {exc}"
        finally:
            if sock is not None:
                sock.close()

    def closed_sidecars(self, base, since_mtime):
        found, newest = [], since_mtime
        for path in glob.glob(os.path.join(base, "*", "*", "*.json")):
            try:
                mtime = os.path.getmtime(path)
            except OSError:
                continue
            if mtime <= since_mtime:
                continue
            try:
                found.append(json.loads(Path(path).read_text()))
            except (OSError, ValueError):
                continue
            newest = max(newest, mtime)
        return found, newest

    def unit_downtime(self, unit, since, now):
        out = _run(["systemctl", "show", "--timestamp=unix", "-p",
                    "ActiveState,ActiveEnterTimestamp,InactiveEnterTimestamp,NRestarts,"
                    "ControlGroup,MainPID", unit]).stdout
        return {**downtime_from_show(out, since, now), **unit_identity(out)}

    def cpu_usec(self, cgroup, pid):
        """The unit's CPU time: its cgroup's usage_usec (every process and
        thread), else its main PID's utime + stime."""
        if cgroup:
            try:
                usec = usec_from_cpu_stat(
                    Path(CGROUP_ROOT + cgroup, "cpu.stat").read_text())
                if usec is not None:
                    return {"usec": usec, "key": cgroup}
            except OSError:
                pass
        if pid:
            try:
                usec = usec_from_proc_stat(Path(f"/proc/{pid}/stat").read_text(),
                                           os.sysconf("SC_CLK_TCK"))
                if usec is not None:
                    return {"usec": usec, "key": f"pid:{pid}"}
            except (OSError, ValueError):
                pass
        return None

    def load_texts(self):
        out = {}
        for key, path in LOAD_FILES.items():
            try:
                out[key] = Path(path).read_text()
            except OSError:
                out[key] = None
        return out

    def radiod_iface(self, rid):
        return radiod_iface(rid)

    def sdr_events_since(self, path, since):
        kinds = []
        try:
            text = Path(path).read_text()
        except OSError:
            return kinds
        for line in text.splitlines()[-200:]:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            opened = rec.get("opened")
            if isinstance(opened, str):                 # sdr_events writes ISO UTC
                opened = integrity._utc_epoch(opened)
            if isinstance(opened, (int, float)) and opened >= since:
                kinds.extend(str(k) for k in rec.get("kinds") or [])
        return kinds

    def client_lines(self, now, since):
        out = _run(["systemctl", "list-units", "--plain", "--no-legend",
                    "--all", *CLIENT_UNIT_PATTERNS]).stdout
        units = sorted({w for w in out.split() if w.endswith(".service")})
        lines = []
        for unit in units:
            d = self.unit_downtime(unit, since, now)
            lines.append({"kind": "client", "utc": integrity._utc_text(now),
                          "client": unit, "down_s": d["radiod_down_s"],
                          "nrestarts": d["nrestarts"], "active": d.get("active")})
        return lines

    def timestd_quality(self):
        """hf-timestd's own sample counts, or None."""
        try:
            return json.loads(Path("/run/hf-timestd/quality.json").read_text())
        except (OSError, ValueError):
            return None

    def client_uids(self):
        """{uid: client name} for each active client unit, from its User=."""
        import pwd
        out = _run(["systemctl", "list-units", "--plain", "--no-legend",
                    *CLIENT_UNIT_PATTERNS]).stdout
        units = sorted({w for w in out.split() if w.endswith(".service")})
        if not units:
            return {}
        shown = _run(["systemctl", "show", "-p", "User", "--", *units]).stdout
        users = [b.strip().partition("=")[2] for b in shown.strip().split("\n\n")]
        pairs = []
        for unit, user in zip(units, users):
            try:
                uid = pwd.getpwnam(user).pw_uid
            except (KeyError, ValueError):
                continue                  # root or DynamicUser: no socket attribution
            pairs.append((uid, integrity_machine.client_name(unit)))
        return integrity_machine.uid_names(pairs)

    def cpu_freq(self):
        """{cpu: {"cur_khz", "max_khz"}} per core, or None in a guest."""
        base = Path("/sys/devices/system/cpu")
        out = {}
        for d in sorted(base.glob("cpu[0-9]*/cpufreq")):
            try:
                out[int(d.parent.name[3:])] = {
                    "cur_khz": int((d / "scaling_cur_freq").read_text()),
                    "max_khz": int((d / "scaling_max_freq").read_text())}
            except (OSError, ValueError):
                continue
        return out or None

    def radiod_cpus(self, rids):
        """{rid: [CPUs radiod@rid holds]} from systemd: the FFT marker in its
        Environment where sigmond set one (a non-SMT radiod's CPUAffinity
        also spans the shared worker CPUs; sigmond.cpu reads it the same
        way), else its CPUAffinity.  Empty where the unit is not pinned."""
        from .cpu import radiod_fft_cpus_from_env
        out = {}
        for rid in rids:
            text = _run(["systemctl", "show", "-p", "CPUAffinity", "-p", "Environment",
                         f"radiod@{rid}.service"], timeout=10).stdout
            props = dict(l.split("=", 1) for l in text.splitlines() if "=" in l)
            own = radiod_fft_cpus_from_env(props.get("Environment", ""))
            out[rid] = sorted(own) if own else integrity_capacity.parse_cpus(
                props.get("CPUAffinity", ""))
        return out

    # -- demand and supply (hourly) ------------------------------------

    def radiod_channels(self, addr):
        """{"samprate", "channels": [{ssrc, preset, rate, freq, dest, enc}]} from
        a passive listen on radiod's status group (no channel is named)."""
        from ka9q.discovery import discover_channels
        found = discover_channels(addr, listen_duration=2.0)
        return {"samprate": None, "channels": [
            {"ssrc": c.ssrc, "preset": c.preset, "rate": c.sample_rate,
             "freq": c.frequency, "dest": c.multicast_address, "enc": c.encoding}
            for c in found.values()]}

    def client_inventory(self, name):
        """(inventory dict | None, reason): ``<name> inventory --json``, 10 s."""
        import shutil
        binary = shutil.which(name)
        if not binary:
            return None, "not found on PATH"
        try:
            try:
                from .inventory_cache import run_inventory
            except ImportError:
                run_inventory = None
            if run_inventory is not None:
                proc = run_inventory(binary, name, 10)
            else:
                proc = subprocess.run([binary, "inventory", "--json"], capture_output=True,
                                      text=True, timeout=10)
        except subprocess.TimeoutExpired:
            return None, "timed out after 10s"
        except OSError as exc:
            return None, f"{exc.__class__.__name__}: {exc}"
        if proc.returncode != 0:
            return None, f"inventory exit {proc.returncode}"
        try:
            data = json.loads(proc.stdout)
        except ValueError as exc:
            return None, f"malformed JSON: {exc}"
        return (data, None) if isinstance(data, dict) else (None, "inventory is not an object")

    def client_costs(self, name):
        """The client's parsed data/costs.toml (per-channel rows), or None."""
        import tomllib
        try:
            with open(Path("/opt/git/sigmond") / name / "data" / "costs.toml", "rb") as fh:
                return tomllib.load(fh)
        except (OSError, ValueError):
            return None

    def radiod_samprate(self, rid):
        """The ADC rate in Hz from radiod's own conf, or None."""
        from .sdr_map import conf_adc_samprate_hz
        try:
            text = Path(RADIO_CONF_DIR, f"radiod@{rid}.conf").read_text()
            return conf_adc_samprate_hz(text)
        except (OSError, ValueError):
            return None

    def config_mtimes(self, extra):
        out = {}
        for path in [*glob.glob(os.path.join(RADIO_CONF_DIR, "*")), *extra]:
            try:
                out[path] = os.path.getmtime(path)
            except OSError:
                continue
        return out

    def supply_texts(self, deadline=None):
        """The hour's supply reads.  ``deadline`` (time.monotonic) stops the
        per-radiod systemd reads; any skipped leaves ``radiod_affinity`` None."""
        def read(path):
            try:
                return Path(path).read_text()
            except OSError:
                return None
        texts = {"stat": read("/proc/stat"), "meminfo": read("/proc/meminfo"),
                 "thp": read("/sys/kernel/mm/transparent_hugepage/enabled"),
                 "rmem_max": read("/proc/sys/net/core/rmem_max"),
                 "wmem_max": read("/proc/sys/net/core/wmem_max"),
                 "freq_cap_khz": read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq")}
        aff = {}
        for rid in [r[0] for r in self.configured_radiods()]:
            if deadline is not None and time.monotonic() > deadline:
                aff = None
                break
            for got, cpus in self.radiod_cpus([rid]).items():
                aff[got] = ",".join(map(str, cpus))
        texts["radiod_affinity"] = aff
        ifaces = {}
        for d in sorted(Path("/sys/class/net").glob("*")):
            if d.name != "lo":
                ifaces[d.name] = {"speed": read(d / "speed"), "mtu": read(d / "mtu")}
        texts["ifaces"] = ifaces
        return texts

    def station_name(self):
        """[station] name from coordination.toml, or None."""
        import tomllib
        try:
            with open(COORDINATION_PATH, "rb") as fh:
                raw = tomllib.load(fh)
        except (OSError, ValueError):
            return None
        return str((raw.get("station") or {}).get("name") or "") or None

    def authority(self):
        # A stale snapshot says nothing about the T-level now; treat it as
        # absent rather than let it claim a floor the station may have lost.
        try:
            if time.time() - os.path.getmtime(AUTHORITY_PATH) > AUTHORITY_FRESH_S:
                return None
            return json.loads(Path(AUTHORITY_PATH).read_text())
        except (OSError, ValueError):
            return None

    def radiod_references(self):
        """{coordination key: {"reference", "radio_conf"}} from
        /etc/sigmond/coordination.toml (stdlib TOML; no sigmond import)."""
        import tomllib
        with open(COORDINATION_PATH, "rb") as fh:
            raw = tomllib.load(fh)
        return {k: {"reference": str((v or {}).get("reference", "") or ""),
                    "radio_conf": str((v or {}).get("radio_conf", "") or "")}
                for k, v in (raw.get("radiod") or {}).items()}

    def gpsdo_reports(self):
        reports = []
        for path in glob.glob(os.path.join(GPSDO_RUN_DIR, "*.json")):
            if os.path.basename(path) == "index.json":
                continue
            try:
                reports.append(json.loads(Path(path).read_text()))
            except (OSError, ValueError):
                continue
        return reports


# ---------------------------------------------------------------------------
# one minute
# ---------------------------------------------------------------------------

def _load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text())
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_state(path: Path, state: dict) -> None:
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".state.")
    # mkstemp makes 0600; doctor and align read the open events here as the
    # operator, so the state must stay readable (A1).
    os.fchmod(fd, integrity_events.SHARED_MODE)
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def _int_keys(d):
    return {int(k): v for k, v in (d or {}).items()}


def _prune(directory: Path, now: float) -> None:
    cutoff = (datetime.fromtimestamp(now, tz=timezone.utc)
              - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
    for path in directory.glob("*.jsonl"):
        m = re.fullmatch(r"(?:events-)?(\d{8})", path.stem)       # never events-notes
        if m and m.group(1) < cutoff:
            path.unlink(missing_ok=True)


#: A round of hourly reads that has not finished within this long starts over.
DEMAND_ROUND_MAX_S = 3600.0


def _demand_supply(now, t0, state, sources, clients, radiods, out, errors):
    """The hourly demand and supply rows.  Each part fails alone: the machine
    row is already in ``out``, and an error lands in the sampler line.

    One round reads every active client's inventory, every running radiod's
    channels, then supply.  The run deadline guards every loop, so a round can
    span several minutes: ``state["_demand_round"]`` keeps what it has read,
    a resumed pass reads only what remains, and a round older than
    ``DEMAND_ROUND_MAX_S`` starts over.  Only a complete round writes the
    demand and supply rows, sets ``_demand_at`` and resets ``_hour_load``.
    Each fresh read updates ``state["_demand"]`` at once (merged: a client
    not yet read keeps its last entry; one no longer active drops out)."""
    if not (hasattr(sources, "client_inventory") and hasattr(sources, "supply_texts")):
        return
    try:
        cfg = state.get("_demand_cfg") if isinstance(state.get("_demand_cfg"), list) else []
        mtimes = sources.config_mtimes(cfg) if hasattr(sources, "config_mtimes") else {}
        if not integrity_capacity.due(state, now, mtimes):
            return
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"demand: {exc.__class__.__name__}: {exc}")
        return

    def left():
        return t0 + RUN_DEADLINE_S - time.monotonic()

    rnd = state.get("_demand_round")
    if not (isinstance(rnd, dict) and isinstance(rnd.get("started"), (int, float))
            and 0 <= now - rnd["started"] <= DEMAND_ROUND_MAX_S):
        rnd = {"started": now, "invs": {}, "chans": {}}
    rnd.setdefault("invs", {})
    rnd.setdefault("chans", {})
    state["_demand_round"] = rnd
    pending = False
    try:
        names = sorted({integrity_machine.client_name(c["client"]) for c in clients
                        if integrity_machine.is_active(c)})
        for name in names:
            if name in rnd["invs"]:
                continue                          # read earlier in this round
            if left() < 12.0:                     # an inventory may take 10 s
                pending = True
                continue
            try:
                got = sources.client_inventory(name)
            except Exception as exc:                             # noqa: BLE001
                got = (None, f"{exc.__class__.__name__}: {exc}")
            rnd["invs"][name] = list(got)
        invs = {n: tuple(rnd["invs"][n]) for n in names if n in rnd["invs"]}
        live = [(rid, addr) for rid, addr, active in radiods if active]
        for rid, addr in live:
            if rid in rnd["chans"]:
                continue
            if left() < 5.0:                      # a status listen takes 2 s
                errors.append(f"channels {rid}: run deadline")
                pending = True
                continue
            try:
                got = sources.radiod_channels(addr)
                rate = getattr(sources, "radiod_samprate", lambda r: None)(rid)
                rnd["chans"][rid] = dict(got, samprate=rate) if isinstance(got, dict) else got
            except Exception as exc:                             # noqa: BLE001
                errors.append(f"channels {rid}: {exc.__class__.__name__}: {exc}")
                rnd["chans"][rid] = None          # read and failed: the round goes on
        chans = {rid: rnd["chans"][rid] for rid, _ in live
                 if rnd["chans"].get(rid) is not None}
        old = (state.get("_demand") or {}).get("clients") \
            if isinstance(state.get("_demand"), dict) else {}
        old = old if isinstance(old, dict) else {}
        new = integrity_capacity.demand_map(invs)["clients"]
        state["_demand"] = {"clients": {n: new.get(n) or old[n] for n in names
                                        if new.get(n) or old.get(n)}}
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"demand: {exc.__class__.__name__}: {exc}")
        return
    if pending:
        return                                    # the next minute resumes the round
    if left() < 5.0:
        errors.append("supply: run deadline")
        return
    try:
        texts = sources.supply_texts(deadline=t0 + RUN_DEADLINE_S - 5.0)
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"supply: {exc.__class__.__name__}: {exc}")
        texts = None
    try:
        costs = {}
        for name in names:
            got = getattr(sources, "client_costs", lambda n: None)(name)
            if got is not None:
                costs[name] = got
        out.append(integrity_capacity.demand_row(now, chans, invs, costs))
        cfg = [inv["config_path"] for inv, _ in invs.values()
               if isinstance(inv, dict) and inv.get("config_path")]
        state["_demand_cfg"] = cfg
        state["_demand_mtimes"] = (sources.config_mtimes(cfg)
                                   if hasattr(sources, "config_mtimes") else {})
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"demand: {exc.__class__.__name__}: {exc}")
    if texts is not None:
        try:
            out.append(integrity_capacity.supply_row(now, texts,
                                                     state.get("_hour_load") or []))
        except Exception as exc:                                 # noqa: BLE001
            errors.append(f"supply: {exc.__class__.__name__}: {exc}")
    state["_hour_load"] = []
    state["_demand_at"] = now
    state.pop("_demand_round", None)
    state.pop("_demand_rot", None)


def sample_once(now: float, paths: dict, sources, write: bool = True) -> list:
    """Sample every running radiod once.  Returns the lines it wrote."""
    cpu0 = time.process_time()
    t0 = time.monotonic()
    directory = Path(paths.get("integrity_dir", INTEGRITY_DIR))
    directory.mkdir(parents=True, exist_ok=True)
    state_path = directory / "state.json"
    state = _load_state(state_path)
    last_run = state.get("_last_run")
    since = float(last_run) if isinstance(last_run, (int, float)) else now - 60.0

    auth = sources.authority() or {}
    t_level = auth.get("t_level_active")
    errors = []
    gpsdo = sources.gpsdo_reports()
    try:
        refs = sources.radiod_references()
    except Exception as exc:                                     # noqa: BLE001
        refs = {}
        errors.append(f"coordination: {exc.__class__.__name__}: {exc}")
    try:
        radiods = sources.configured_radiods()
    except Exception as exc:                                     # noqa: BLE001
        radiods = []
        errors.append(f"radiods: {exc.__class__.__name__}: {exc}")

    sidecar_since = float(state.get("_sidecar_mtime") or (now - 60.0))
    try:
        sidecars, sidecar_mtime = sources.closed_sidecars(
            paths.get("raw_buffer", RAW_BUFFER), sidecar_since)
    except Exception:                                            # noqa: BLE001
        sidecars, sidecar_mtime = [], sidecar_since
    try:
        events = sources.sdr_events_since(paths.get("sdr_events", SDR_EVENTS), since)
    except Exception as exc:                                     # noqa: BLE001
        events = []
        errors.append(f"sdr-events: {exc.__class__.__name__}: {exc}")
    measured = {"a_level": None, "median_ppm": None, "note": MEASURED_A_NOTE}

    out = []
    for rid, addr, active in radiods:
        rs = state.get(rid) if isinstance(state.get(rid), dict) else {}
        prev = rs.get("prev")
        if isinstance(prev, dict):
            prev = dict(prev, drops=_int_keys(prev.get("drops")))
        unit = f"radiod@{rid}.service"
        declared = integrity.combine_declared(
            integrity.declared_a_level(gpsdo, rid, now),
            integrity.config_a_level(integrity.reference_for(refs, rid, addr)))
        mine = sidecars if len(radiods) == 1 else []
        cursor, new_n = rs.get("cursor"), rs.get("nrestarts")
        journal, status, drops = [], None, None
        downtime = {"radiod_down_s": None, "restarts": None, "causes": list(events)}
        cpu_pct, cpu_state = None, rs.get("cpu")
        try:
            if time.monotonic() - t0 > RUN_DEADLINE_S:
                raise TimeoutError("run deadline passed before this radiod")
            dt = sources.unit_downtime(unit, since, now)
            new_n = dt.get("nrestarts")
            old_n = rs.get("nrestarts")
            downtime["radiod_down_s"] = dt.get("radiod_down_s")
            downtime["restarts"] = ((new_n - old_n) if isinstance(old_n, int)
                                    and isinstance(new_n, int) else None)
            reader = getattr(sources, "cpu_usec", None)
            if reader is not None and (dt.get("cgroup") or dt.get("main_pid")):
                try:
                    cpu_pct, cpu_state = radiod_cpu_pct(
                        rs.get("cpu"), reader(dt.get("cgroup"), dt.get("main_pid")), now)
                except Exception:                                # noqa: BLE001
                    cpu_pct, cpu_state = None, None
            journal, cursor = sources.journal_since(unit, rs.get("cursor"))
            cursor = cursor or rs.get("cursor")
            if active:
                status, drops, error = sources.snapshot(addr, STATUS_LISTEN_S)
                if error:
                    downtime["status_error"] = error
            else:
                downtime["status_error"] = "radiod not running"
        except Exception as exc:                                 # noqa: BLE001
            downtime["status_error"] = f"{exc.__class__.__name__}: {exc}"
        row, new_prev = integrity.build_row(
            rid, now, prev, status, drops, journal, mine, downtime, t_level,
            declared, measured)
        if not active:
            row["ruler_state"] = "down"
        row["status_addr"] = addr
        row["a_declared_note"] = declared["note"]
        row["a_config_disagrees"] = declared.get("config_disagrees")
        row["a_measured_note"] = measured["note"]
        row["radiod_cpu_pct"] = cpu_pct
        row["channels"] = len(drops) if drops else None
        out.append(row)
        state[rid] = {"prev": new_prev, "cursor": cursor, "nrestarts": new_n,
                      "cpu": cpu_state}

    if len(radiods) != 1 and sidecars:
        fill = sum(int(r[1]) - int(r[0]) for sc in sidecars
                   for r in sc.get("fill_runs") or [] if len(r) == 2)
        out.append({"kind": "timestd", "utc": integrity._utc_text(now),
                    "client_fill_samples": fill, "sidecars": len(sidecars)})
    clients = []
    try:
        clients = sources.client_lines(now, since)
        out.extend(clients)
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"clients: {exc.__class__.__name__}: {exc}")
    # Load beside the minute: never fails the run; absent sources read null.
    texts = {}
    try:
        reader = getattr(sources, "load_texts", None)
        texts = reader() if reader is not None else {}
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"load: {exc.__class__.__name__}: {exc}")
    iface = None
    try:
        find = getattr(sources, "radiod_iface", None)
        if find is not None:
            iface = next((i for i in (find(r[0]) for r in radiods) if i), None)
    except Exception:                                            # noqa: BLE001
        iface = None
    active = [c["client"] for c in clients if integrity_machine.is_active(c)]
    load, state["_load"] = load_minute(texts, state.get("_load"), now, iface, active)
    out.append(load)
    try:
        station = getattr(sources, "station_name", lambda: None)()
    except Exception:                                            # noqa: BLE001
        station = None
    mrole = integrity_machine.role(radiods, clients)
    stages, not_counted, evidence = {}, [], {}
    try:
        uids = getattr(sources, "client_uids", lambda: {})() or {}
        radiod_rows = [r for r in out if r.get("kind") == "radiod"]
        fills = [r["client_fill_samples"] for r in radiod_rows
                 if isinstance(r.get("client_fill_samples"), int)]
        fills += [r["client_fill_samples"] for r in out if r.get("kind") == "timestd"]
        if not fills:
            # A station whose chunks carry no fill record: hf-timestd's own
            # count of the samples it filled in (/run/hf-timestd/quality.json).
            reader = getattr(sources, "timestd_quality", None)
            filled, state["_quality"] = quality_fill(
                reader() if reader is not None else None, state.get("_quality"), now)
            fills = [] if filled is None else [filled]
        counters, mstate, not_counted = integrity_machine.stage_counters(
            texts, state.get("_machine"), now, uids, radiod_rows,
            sum(fills) if fills else None,
            [c["client"] for c in clients if integrity_machine.is_active(c)])
        stages, not_counted = integrity_machine.for_role(mrole, counters, not_counted)
        freq = getattr(sources, "cpu_freq", lambda: None)()
        # One systemd read per radiod (10 s timeout each), under the run
        # deadline like every other read.  A fence left unread means the busy
        # list cannot be split, so no busy figure feeds cpu_at_cap.
        fenced, fence_known = set(), True
        reader = getattr(sources, "radiod_cpus", lambda rids: {})
        for rid in [r[0] for r in radiods]:
            if t0 + RUN_DEADLINE_S - time.monotonic() < 12.0:
                errors.append("radiod-cpus: run deadline")
                fence_known = False
                break
            try:
                got = reader([rid])
                fenced |= {c for cs in (got or {}).values() for c in cs}
            except Exception as exc:                             # noqa: BLE001
                errors.append(f"radiod-cpus: {exc.__class__.__name__}: {exc}")
                fence_known = False
        evidence, vstate = integrity_machine.cause_evidence(
            texts, state.get("_machine"), now,
            load.get("cpu_core_busy_pct") if fence_known else None, freq,
            radiod_cpus=fenced)
        mstate["vm"] = vstate["vm"]
        state["_machine"] = mstate
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"machine: {exc.__class__.__name__}: {exc}")
    mrow = integrity_machine.machine_row(
        now, mrole, radiods, clients, stages, not_counted, name=station,
        cause_evidence=evidence)
    out.append(mrow)
    try:
        hour = state.get("_hour_load") if isinstance(state.get("_hour_load"), list) else []
        state["_hour_load"] = (hour + [integrity_capacity.hour_sample(load)])[-70:]
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"hour-load: {exc.__class__.__name__}: {exc}")
    _demand_supply(now, t0, state, sources, clients, radiods, out, errors)
    closed = []
    try:
        radiod_rows = [r for r in out if r.get("kind") == "radiod"]
        seen = state.get("_client_n") if isinstance(state.get("_client_n"), dict) else {}
        cl = []
        for c in clients:
            n, old = c.get("nrestarts"), seen.get(c.get("client"))
            rose = (n - old) if isinstance(n, int) and isinstance(old, int) and n > old else 0
            cl.append(dict(c, restarts=rose))
        state["_client_n"] = {c.get("client"): c["nrestarts"] for c in clients
                              if isinstance(c.get("nrestarts"), int)}
        demand = state.get("_demand")     # Task 5 keeps the newest demand map here
        new = integrity_events.minute_events(mrow, radiod_rows, cl, 1, demand=demand)
        opened = state.get("_open_events")
        state["_open_events"], closed = integrity_events.merge(
            opened if isinstance(opened, list) else [], new, now)
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"events: {exc.__class__.__name__}: {exc}")
    sampler = {"kind": "sampler", "utc": integrity._utc_text(now),
               "radiods": len(radiods),
               "cpu_s": round(time.process_time() - cpu0, 4),
               "wall_s": round(time.monotonic() - t0, 3)}
    if errors:
        sampler["error"] = "; ".join(errors)
    out.append(sampler)

    if write:
        day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d")
        integrity_events.append_shared(
            directory / f"{day}.jsonl",
            "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in out))
        integrity_events.append_closed(directory, closed)
        state["_last_run"] = now
        state["_sidecar_mtime"] = sidecar_mtime
        _save_state(state_path, state)
        _prune(directory, now)
    return out


QUALITY_FRESH_S = 180.0


def quality_fill(doc, prev, now: float) -> tuple:
    """(samples hf-timestd filled in since the last run, state for the next).

    None on the first run, when the file is absent or old, and after a gap in
    this record: a count nobody took must not read as zero."""
    try:
        at = float(doc["captured_at"])
        new = {str(r["description"]): [int(r["gaps_filled_total"]), float(r["uptime_seconds"])]
               for r in doc["recorders"] if not r.get("no_data")}
    except (KeyError, TypeError, ValueError):
        return None, None
    if not new or not 0 <= now - at + 5 <= QUALITY_FRESH_S:
        return None, None
    state = {"at": at, "filled": new}
    old = prev.get("filled") if isinstance(prev, dict) else None
    if not isinstance(old, dict) or not 0 < at - float(prev.get("at") or 0) <= integrity_machine.MAX_GAP_S:
        # The same file twice: nothing new to count, and the old state stands.
        if isinstance(old, dict) and at == prev.get("at"):
            return 0, prev
        return None, state
    total = 0
    for name, (n, up) in new.items():
        was = old.get(name)
        # A recorder that started since counts from zero.
        total += n if was is None or n < was[0] or up < was[1] else n - was[0]
    return total, state


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="sigmond-integrity",
        description="Record one minute of sample integrity for each radiod.")
    ap.add_argument("--dry-run", action="store_true",
                    help="print the lines instead of writing them")
    ap.add_argument("--integrity-dir", default=INTEGRITY_DIR)
    args = ap.parse_args(argv)
    paths = {"integrity_dir": args.integrity_dir, "raw_buffer": RAW_BUFFER,
             "sdr_events": SDR_EVENTS}
    lines = sample_once(time.time(), paths, Sources(), write=not args.dry_run)
    if args.dry_run:
        if not any(l.get("kind") == "radiod" for l in lines):
            role_ = next((l.get("role") for l in lines
                          if l.get("kind") == "machine"), "none")
            print(f"no radiod here; machine role: {role_}")
        for line in lines:
            print(json.dumps(line))
    return 0


if __name__ == "__main__":
    sys.exit(main())
