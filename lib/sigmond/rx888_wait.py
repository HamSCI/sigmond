"""Hold radiod back until its RX888 is on the USB bus, for a bounded time.

AC0G-B4 booted twice on 2026-12-15 (14:50Z, 15:16Z), and each time
radiod@AC0G-B4 started before the RX888 had enumerated.  rx888_usb_init()
found no card, radiod exited 78 (EX_CONFIG: ka9q-radio radio.c exits so when
setup_hardware fails), sigmond-sdr-event logged an RX888-loss episode, and
systemd's restart 10 s later ran cleanly.  So every boot logged a false loss.

radiod's drop-in 20-sigmond-rx888-wait.conf runs sigmond-rx888-wait as
ExecStartPre.  The helper reads the instance's radiod config the way radiod
reads it, and acts only when the [global] hardware section names
``device = rx888``:

* the card is there: it returns at once, silently;
* the card arrives within the timeout: it returns then, with one line;
* the card never arrives: it returns anyway, with one line, so radiod's own
  error path and sigmond-sdr-event still report a card that is truly gone.

It never fails the unit: every path exits 0.

What counts as the card: USB 04b4:00f1, the RX888 running its firmware, the
only id rx888.c opens (Loaded_product_id).  04b4:00f3 is the FX3 bootloader
before the firmware loads; rx888_boot (udev) loads it, the card leaves the
bus and returns as 00f1 about a second later.  radiod started against 00f3
alone fails the same way, so the helper keeps waiting through it.  When the
config names a serial, only a running card with that serial counts.  Both
serials read as hex, as rx888.c reads them (strtoll(..., 16)).
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

RX888_VENDOR = "04b4"
RX888_RUNNING = "00f1"
RX888_BOOTLOADER = "00f3"

# 30 s: the B4 card came up inside the 10 s restart gap both times, and the
# firmware load costs about a second more (sdr_events, K3LR).  Three times the
# observed gap covers a slow hub without stretching the retry cycle much while
# a card is truly gone (10 s RestartSec + 30 s here).  It stays well inside
# systemd's default 90 s TimeoutStartSec, which radiod@.service keeps.
DEFAULT_TIMEOUT_S = 30.0
POLL_S = 0.5

CONF_DIR = Path("/etc/radio")
USB_ROOT = Path("/sys/bus/usb/devices")


@dataclass(frozen=True)
class Want:
    """The card an instance needs: its serial, or None for any RX888."""
    serial: Optional[int] = None


def parse_hex(text) -> int:
    """strtoll(text, NULL, 16): leading space, an optional sign and 0x, then
    hex digits up to the first other character; 0 when there are none."""
    s = str(text or "").strip()
    neg = s[:1] == "-"
    if s[:1] in "+-" and s:
        s = s[1:]
    if s[:2].lower() == "0x":
        s = s[2:]
    digits = ""
    for c in s:
        if c in "0123456789abcdefABCDEF":
            digits += c
        else:
            break
    if not digits:
        return 0
    v = int(digits, 16)
    return -v if neg else v


def _value(raw: str) -> str:
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        q = raw[0]
        end = raw.find(q, 1)
        return raw[1:end] if end > 0 else raw[1:]
    for mark in ("#", ";"):
        i = raw.find(mark)
        if i >= 0:
            raw = raw[:i]
    return raw.strip()


def parse_ini(text: str) -> dict:
    """{section: {key: value}}, lower-cased names, the last value winning --
    the way radiod's iniparser reads its config.  Tolerant: a line it cannot
    read is skipped."""
    out: dict = {}
    sect = None
    for line in text.splitlines():
        s = line.strip()
        if not s or s[0] in "#;":
            continue
        if s.startswith("["):
            end = s.find("]")
            if end > 0:
                sect = s[1:end].strip().lower()
                out.setdefault(sect, {})
            continue
        if sect is None or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[sect][k.strip().lower()] = _value(v)
    return out


def config_text(conf_dir: Path, instance: str) -> Optional[str]:
    """The instance's config as radiod loads it (ka9q-radio radio.c,
    loadconfig): radiod@<id>.conf when it is a file; its files *.conf in
    name order when it is a directory; else radiod@<id>.conf.d/*.conf in
    name order.  None when there is none."""
    base = Path(conf_dir) / f"radiod@{instance}.conf"
    try:
        if base.is_file():
            return base.read_text(errors="replace")
        d = base if base.is_dir() else Path(str(base) + ".d")
        if not d.is_dir():
            return None
        parts = [p.read_text(errors="replace")
                 for p in sorted(d.iterdir(), key=lambda p: p.name)
                 if p.name.endswith(".conf") and p.is_file()]
        return "\n".join(parts) if parts else None
    except OSError:
        return None


def wanted_rx888(conf_dir: Path, instance: str) -> Optional[Want]:
    """The RX888 this instance needs, or None when it needs none (another
    front end, no config, no [global] hardware)."""
    text = config_text(conf_dir, instance)
    if text is None:
        return None
    ini = parse_ini(text)
    hw = ini.get("global", {}).get("hardware", "").strip().lower()
    if not hw:
        return None
    sect = ini.get(hw, {})
    if sect.get("device", hw).strip().lower() != "rx888":
        return None
    serial = parse_hex(sect.get("serial", "")) if sect.get("serial") else 0
    return Want(serial=serial or None)


def _read(p: Path) -> str:
    try:
        return p.read_text().strip().lower()
    except OSError:
        return ""


def usb_states(usb_root: Path) -> list:
    """(product id, serial or "") for each RX888 id on the bus."""
    out = []
    try:
        devs = sorted(Path(usb_root).iterdir())
    except OSError:
        return out
    for d in devs:
        if _read(d / "idVendor") != RX888_VENDOR:
            continue
        pid = _read(d / "idProduct")
        if pid in (RX888_RUNNING, RX888_BOOTLOADER):
            out.append((pid, _read(d / "serial")))
    return out


def rx888_present(want: Want, usb_root: Path) -> bool:
    """True when a running RX888 that matches ``want`` sits on the bus."""
    for pid, serial in usb_states(usb_root):
        if pid != RX888_RUNNING:
            continue
        if want.serial is None or parse_hex(serial) == want.serial:
            return True
    return False


def _label(want: Want) -> str:
    return "any serial" if want.serial is None else f"serial {want.serial:016x}"


def wait_for_rx888(instance: str, *, conf_dir: Path = CONF_DIR,
                   usb_root: Path = USB_ROOT,
                   timeout: float = DEFAULT_TIMEOUT_S,
                   now: Callable[[], float] = time.monotonic,
                   sleep: Callable[[float], None] = time.sleep,
                   say: Callable[[str], None] = print) -> int:
    """Wait up to ``timeout`` seconds for the instance's RX888.  Always 0."""
    want = wanted_rx888(conf_dir, instance)
    if want is None or rx888_present(want, usb_root):
        return 0
    start = now()
    while True:
        left = timeout - (now() - start)
        if left <= 0:
            break
        sleep(min(POLL_S, left))
        if rx888_present(want, usb_root):
            say(f"radiod@{instance}: RX888 ({_label(want)}) appeared after "
                f"{now() - start:.0f} s; starting radiod")
            return 0
    boot = any(pid == RX888_BOOTLOADER for pid, _ in usb_states(usb_root))
    say(f"radiod@{instance}: no RX888 ({_label(want)}) on the USB bus after "
        f"{timeout:.0f} s"
        + ("; one sits in its FX3 bootloader (04b4:00f3)" if boot else "")
        + "; starting radiod anyway")
    return 0
