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

from . import integrity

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
                    "ActiveState,ActiveEnterTimestamp,InactiveEnterTimestamp,NRestarts",
                    unit]).stdout
        return downtime_from_show(out, since, now)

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
                          "nrestarts": d["nrestarts"]})
        return lines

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
    with os.fdopen(fd, "w") as fh:
        json.dump(state, fh)
    os.replace(tmp, path)


def _int_keys(d):
    return {int(k): v for k, v in (d or {}).items()}


def _prune(directory: Path, now: float) -> None:
    cutoff = (datetime.fromtimestamp(now, tz=timezone.utc)
              - timedelta(days=KEEP_DAYS)).strftime("%Y%m%d")
    for path in directory.glob("*.jsonl"):
        if re.fullmatch(r"\d{8}", path.stem) and path.stem < cutoff:
            path.unlink(missing_ok=True)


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
        try:
            if time.monotonic() - t0 > RUN_DEADLINE_S:
                raise TimeoutError("run deadline passed before this radiod")
            dt = sources.unit_downtime(unit, since, now)
            new_n = dt.get("nrestarts")
            old_n = rs.get("nrestarts")
            downtime["radiod_down_s"] = dt.get("radiod_down_s")
            downtime["restarts"] = ((new_n - old_n) if isinstance(old_n, int)
                                    and isinstance(new_n, int) else None)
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
        out.append(row)
        state[rid] = {"prev": new_prev, "cursor": cursor, "nrestarts": new_n}

    if len(radiods) != 1 and sidecars:
        fill = sum(int(r[1]) - int(r[0]) for sc in sidecars
                   for r in sc.get("fill_runs") or [] if len(r) == 2)
        out.append({"kind": "timestd", "utc": integrity._utc_text(now),
                    "client_fill_samples": fill, "sidecars": len(sidecars)})
    try:
        out.extend(sources.client_lines(now, since))
    except Exception as exc:                                     # noqa: BLE001
        errors.append(f"clients: {exc.__class__.__name__}: {exc}")
    sampler = {"kind": "sampler", "utc": integrity._utc_text(now),
               "radiods": len(radiods),
               "cpu_s": round(time.process_time() - cpu0, 4),
               "wall_s": round(time.monotonic() - t0, 3)}
    if errors:
        sampler["error"] = "; ".join(errors)
    out.append(sampler)

    if write:
        day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d")
        with open(directory / f"{day}.jsonl", "a", encoding="utf-8") as fh:
            for line in out:
                fh.write(json.dumps(line, separators=(",", ":")) + "\n")
        state["_last_run"] = now
        state["_sidecar_mtime"] = sidecar_mtime
        _save_state(state_path, state)
        _prune(directory, now)
    return out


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
            print("no radiod running")
        for line in lines:
            print(json.dumps(line))
    return 0


if __name__ == "__main__":
    sys.exit(main())
