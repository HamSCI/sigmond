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
AUTHORITY_FRESH_S = 300.0

KEEP_DAYS = 30
#: Each minute polls one channel; on minutes divisible by this, all of them.
ALL_CHANNELS_EVERY_MIN = 5
#: Rate values kept for the measured A-level.
PPM_HISTORY = 60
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


# ---------------------------------------------------------------------------
# production sources
# ---------------------------------------------------------------------------

def _run(cmd, timeout=20):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


class Sources:
    """The station, read-only.  Tests pass an object with the same methods."""

    def running_radiods(self):
        out = _run(["systemctl", "list-units", "--plain", "--no-legend",
                    "--state=running", "radiod@*"]).stdout
        ids = []
        for word in out.split():
            if word.startswith("radiod@") and word.endswith(".service"):
                ids.append(word[len("radiod@"):-len(".service")])
        return [(rid, status_address(rid)) for rid in sorted(set(ids))]

    def journal_since(self, unit, cursor):
        cmd = ["journalctl", "-u", unit, "-o", "json", "--no-pager"]
        cmd += ["--after-cursor", cursor] if cursor else ["--since", "-70s"]
        return parse_journal_json(_run(cmd, timeout=30).stdout)

    def poll_status(self, addr, ssrcs, all_channels):
        try:
            from ka9q import RadiodControl, discover_channels
        except Exception as exc:                                 # noqa: BLE001
            return None, None, f"ka9q-python not importable: {exc}", ssrcs
        ssrcs = list(ssrcs or [])
        if not ssrcs:
            try:
                ssrcs = sorted(discover_channels(addr, listen_duration=3.0))
            except Exception as exc:                             # noqa: BLE001
                return None, None, f"discover: {exc}", []
            if not ssrcs:
                return None, None, "no channels", []
        ctl = None
        try:
            ctl = RadiodControl(addr)
            st = None
            drops = {} if all_channels else None
            for i, ssrc in enumerate(ssrcs if all_channels else ssrcs[:1]):
                try:
                    r = ctl.poll_status(ssrc, 2.0)
                except Exception:                                # noqa: BLE001
                    continue
                if st is None:
                    fe = getattr(r, "frontend", None)
                    gps = getattr(r, "gps_time", None)
                    n = getattr(fe, "input_samples", None)
                    rate = getattr(fe, "input_samprate", None)
                    if gps is not None and n is not None and rate:
                        st = {"gps_time_ns": int(gps), "input_samples": int(n),
                              "samprate": float(rate)}
                if drops is not None and getattr(r, "filter_drops", None) is not None:
                    drops[ssrc] = int(r.filter_drops)
            if st is None:
                # The cached channel list may be stale; rediscover next minute.
                return None, drops, "status did not answer", []
            return st, drops, None, ssrcs
        except Exception as exc:                                 # noqa: BLE001
            return None, None, f"status: {exc}", []
        finally:
            if ctl is not None:
                try:
                    ctl.close()
                except Exception:                                # noqa: BLE001
                    pass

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
            if isinstance(rec, dict) and (rec.get("opened") or 0) >= since:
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
    directory = Path(paths.get("integrity_dir", INTEGRITY_DIR))
    directory.mkdir(parents=True, exist_ok=True)
    state_path = directory / "state.json"
    state = _load_state(state_path)
    last_run = state.get("_last_run")
    since = float(last_run) if isinstance(last_run, (int, float)) else now - 60.0
    minute = int(now // 60)
    all_channels = minute % ALL_CHANNELS_EVERY_MIN == 0

    auth = sources.authority() or {}
    t_level = auth.get("t_level_active")
    gpsdo = sources.gpsdo_reports()
    radiods = sources.running_radiods()

    sidecar_since = float(state.get("_sidecar_mtime") or (now - 60.0))
    sidecars, sidecar_mtime = sources.closed_sidecars(
        paths.get("raw_buffer", RAW_BUFFER), sidecar_since)
    events = sources.sdr_events_since(paths.get("sdr_events", SDR_EVENTS), since)

    out = []
    for rid, addr in radiods:
        rs = state.get(rid) if isinstance(state.get(rid), dict) else {}
        prev = rs.get("prev")
        if isinstance(prev, dict):
            prev = dict(prev, drops=_int_keys(prev.get("drops")))
        unit = f"radiod@{rid}.service"
        journal, cursor = sources.journal_since(unit, rs.get("cursor"))
        status, drops, error, ssrcs = sources.poll_status(
            addr, rs.get("channels") or [], all_channels)
        dt = sources.unit_downtime(unit, since, now)
        old_n = rs.get("nrestarts")
        new_n = dt.get("nrestarts")
        restarts = (new_n - old_n) if isinstance(old_n, int) and isinstance(new_n, int) else None
        downtime = {"radiod_down_s": dt.get("radiod_down_s"), "restarts": restarts,
                    "causes": list(events)}
        if error:
            downtime["status_error"] = error
        declared = integrity.declared_a_level(gpsdo, rid, now)
        ppm_hist = [p for p in rs.get("ppm") or [] if p is not None]
        measured = integrity.measured_a_level(ppm_hist, t_level)
        # Sidecars carry no radiod id; they belong to a radiod only when the
        # host has exactly one.
        mine = sidecars if len(radiods) == 1 else []
        row, new_prev = integrity.build_row(
            rid, now, prev, status, drops, journal, mine, downtime, t_level,
            declared, measured)
        row["status_addr"] = addr
        row["a_declared_note"] = declared["note"]
        row["a_measured_note"] = measured["note"]
        out.append(row)
        ppm_hist = (ppm_hist + [row["input_ppm"]])[-PPM_HISTORY:]
        state[rid] = {"prev": new_prev, "cursor": cursor or rs.get("cursor"),
                      "channels": ssrcs, "ppm": ppm_hist, "nrestarts": new_n}

    if len(radiods) != 1 and sidecars:
        fill = sum(int(r[1]) - int(r[0]) for sc in sidecars
                   for r in sc.get("fill_runs") or [] if len(r) == 2)
        out.append({"kind": "timestd", "utc": integrity._utc_text(now),
                    "client_fill_samples": fill, "sidecars": len(sidecars)})
    out.extend(sources.client_lines(now, since))
    out.append({"kind": "sampler", "utc": integrity._utc_text(now),
                "radiods": len(radiods),
                "cpu_s": round(time.process_time() - cpu0, 4)})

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
