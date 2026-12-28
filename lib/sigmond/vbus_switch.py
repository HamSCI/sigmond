"""An inline RX-888 power switch driven through a CP2104's modem lines.

Why this exists.  Two consumer hubs that claim per-port power switching kept
5 V on AC0G-B4's RX-888 through every uhubctl "off" (10-14), so a software
port reset there drops only the data link.  John's switch (2026-11-28) sits in
the RX-888's own USB3 cable: USB-B SuperSpeed in from the computer, USB-A out
to the card, and a USB-C control port that enumerates as a Silicon Labs CP2104
(10c4:ea60, /dev/ttyUSB*).  It drops the card's VBUS while RTS and DTR DIFFER
(an XOR), and an RC filter ignores any mismatch shorter than about 200 ms, so
the open and close of the port by Linux (both lines up, then both down) never
cut the card.  Measured on AC0G-B1 card b: a 6 s cut darkened the LED, the
card stayed off the bus for the whole cut and came back FIRST as its FX3
bootloader (04b4:00f3), and radiod streamed again 10.4 s after the cut began.

The recovery ladder (Michael, 11-28): this switch first, then a hub port
uhubctl can switch, then a request for a hand replug.

Pairing.  The switch passes USB straight through, so nothing on the bus ties
a switch to its card.  A pairing comes from one of two places:

* declared, in /etc/sigmond/topology.toml (it always wins)::

      [radiod.vbus_switch]
      "0009002B03C4142E" = "/dev/serial/by-id/usb-Silicon_Labs_CP2104_USB_to_UART_Bridge_Controller_02EBDC4F-if00-port0"

* adopted: a host with exactly one RX-888 and exactly one CP2104 takes that
  CP2104 as a CANDIDATE.  The first cut proves it: a present card must leave
  the bus while the power is off.  If it does not, the caller marks the
  switch as not this card's and falls back to the next rung.  A host with two
  cards never adopts: guessing which radio to cut is not this module's call.

Holding power off (sigmond-sdr-recover --off).  The cut lasts only while a
process holds the port open with DTR low.  ⛔ CLEARING HUPCL DOES NOT HOLD IT:
the cp210x driver disables the CP2104's UART on close, which resets both lines
to the same state.  Measured on AC0G-B1, 2026-11-28 22:38Z: open, cut, HUPCL
cleared, close -- the card never left the bus, because the mismatch lasted
microseconds, far under the 200 ms filter.  So hold() keeps the port open
until SIGTERM, and sdr-recover runs it as a transient systemd unit that --on
stops.  That fails safe: a holder that dies, or a reboot, closes the port and
the card gets its power back.  The holder opens the port exclusively
(TIOCEXCL), and udev/92-sigmond-vbus-switch.rules keeps ModemManager from
probing it.

The switch fails ON (John, 2026-11-29).  The CP2104, the XOR gate and the
74LVC1G06 that drives the FET all run on 3V3 made from the USB-C control
port's VBUS.  The 74LVC1G06 is open-drain and floats when unpowered, and the
pull-up on the FET's input goes to the card side's VBUS (the USB-B input), not
to that 3V3.  So whenever the control side has no power, the FET conducts and
the card has power.  Consequences:

* Pulling the control cable, or the control port losing its 5 V, gives the
  card its power back, even in the middle of a hold.  A hold is a convenience
  for bench work, never a safety lockout: an operator who must keep the card
  dark unplugs it.
* A hold that ends that way leaves sdr-hold.json in place, radiod stopped and
  both watchdogs standing down, with the card powered and idle.  --status
  does not check the holder unit; a lit LED during a hold means the hold was
  lost.  --on clears it as usual.
* How RTS and DTR come up when the CP2104 itself powers up or resets is not
  specified.  The 200 ms filter absorbs any brief mismatch, and in steady
  state the lines match until commanded.

Placement under Proxmox.  The appliance hands the VM whole USB controllers by
PCIe passthrough, so plug the control cable into a port on the SAME controller
as the RX-888; the CP2104 then appears inside the VM.  If that controller
itself locks up, the VM loses the switch too.  The controller normally keeps
its ports' 5 V, so the CP2104 stays powered and holds its last state, which
is normally "on"; the case left uncovered is a lockup during a hold.  Driving
the switch from the Proxmox host would cover it, and is not built.

Naming.  TAPR sells the switch as the TAPR USB Power Switch; its design,
manual and programs are at https://github.com/TAPR/usb_power_switch (checked
against 42da425, 2026-12-26: same lines, same 0.25 s settle, same 0.5 s floor).
Its usbps_setname.py writes the product name "TAPR USB Power Switch" into the
CP2104, once and for good; the serial stays.  So:

* the name marks the switch for certain, and candidates() puts it ahead of a
  CP2104 with the stock name, which may be anything;
* the name is part of the /dev/serial/by-id path, so a rename moves the path a
  pairing was declared with.  current_tty() then finds the switch by the serial
  at the end of the old path.

Sharing the port.  John's usbps_ctl.py locks it with flock (pyserial's
exclusive=True).  TIOCEXCL alone does not stop root, so _Tty takes both locks:
neither program can end the other's cut.  His default cut is 2 s; an RX888
needs FIRMWARE_CLEAR_S.

Standard library only: sdr-recover runs under the system python3.
"""
from __future__ import annotations

import fcntl
import os
import re
import signal
import struct
import sys
import termios
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional

CONFIG_KEY = "vbus_switch"
CP2104_ID = ("10c4", "ea60")
GLITCH_S = 0.2          # the switch ignores a mismatch shorter than this
MIN_PULSE_S = 0.5       # John's own floor: well clear of the filter
FIRMWARE_CLEAR_S = 5.0  # a cut under ~5 s can leave the FX3 firmware resident
SETTLE_S = 0.25         # both lines held matched before a cut
WATCH_AFTER_S = 2.0     # when a pulse asks whether the card has left the bus

SYSFS_USB = Path("/sys/bus/usb/devices")
BY_ID = Path("/dev/serial/by-id")


class SwitchError(RuntimeError):
    """The switch could not be driven.  ``power_left_off`` says whether the
    card may now sit dark, which needs a human."""

    def __init__(self, msg: str, power_left_off: bool = False):
        super().__init__(msg)
        self.power_left_off = power_left_off


@dataclass(frozen=True)
class Candidate:
    tty: str            # /dev/ttyUSB0, or its /dev/serial/by-id link
    serial: str         # the CP2104's own USB serial
    devpath: str        # where the CP2104 sits on the bus ("3-1")
    named: bool = False # its maker's name says "power switch"


# ─── pairing ─────────────────────────────────────────────────────────────────

def declared(cfg: dict) -> Dict[str, str]:
    """{RX-888 serial (upper case): control tty} from [radiod.vbus_switch]."""
    table = cfg.get(CONFIG_KEY) or {}
    if not isinstance(table, dict):
        return {}
    return {str(k).strip().upper(): str(v) for k, v in table.items() if v}


def _read(p: Path) -> str:
    try:
        return p.read_text().strip()
    except OSError:
        return ""


def _tty_of(dev: Path) -> Optional[str]:
    for tty in sorted(dev.glob("*:1.0/ttyUSB*")):
        return f"/dev/{tty.name}"
    return None


def _by_id_link(tty: str, by_id: Path = BY_ID) -> str:
    try:
        for link in sorted(by_id.iterdir()):
            if os.path.realpath(link) == os.path.realpath(tty):
                return str(link)
    except OSError:
        pass
    return tty


def _looks_like_switch(product: str) -> bool:
    """A CP2104 by its stock name, or a switch whose maker renamed it.  The
    CP2102 shares 10c4:ea60, so the ID alone is not enough."""
    p = product.lower()
    return "cp2104" in p or "rx888" in p or "rx-888" in p or "power switch" in p


def _named_switch(product: str) -> bool:
    return "power switch" in product.lower()


def candidates(root: Path = SYSFS_USB, by_id: Path = BY_ID) -> List[Candidate]:
    """Every CP2104 on the bus with a tty bound to it."""
    out = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return out
    for dev in entries:
        if ":" in dev.name:
            continue
        if (_read(dev / "idVendor"), _read(dev / "idProduct")) != CP2104_ID:
            continue
        product = _read(dev / "product")
        if not _looks_like_switch(product):
            continue
        tty = _tty_of(dev)
        if tty:
            out.append(Candidate(_by_id_link(tty, by_id), _read(dev / "serial"),
                                 dev.name, _named_switch(product)))
    return out


def current_tty(path: str, found: Optional[List[Candidate]] = None) -> str:
    """The declared switch's path now.  A rename moves its by-id link from
    ..._CP2104_USB_to_UART_Bridge_Controller_<serial>-if00-port0 to
    ..._TAPR_USB_Power_Switch_<serial>-if00-port0.  The serial stays, so a
    missing path is matched by it.  Unmatched, the path comes back as it was,
    and opening it reports the fault."""
    if os.path.exists(path):
        return path
    m = re.search(r"_([^_/]+)-if\d+-port\d+$", path)
    if not m:
        return path
    same = [c for c in (candidates() if found is None else found)
            if c.serial and c.serial == m.group(1)]
    return same[0].tty if len(same) == 1 else path


@dataclass(frozen=True)
class Pairing:
    tty: str
    how: str            # "declared" or "adopted"


def pairing_for(cfg: dict, card_serial: Optional[str], n_cards: int,
                found: Optional[List[Candidate]] = None,
                rejected: Optional[List[str]] = None) -> Optional[Pairing]:
    """The switch that powers this card, or None.  A declared pairing wins; a
    lone CP2104 beside a lone card is adopted unless a cut already proved it
    belongs elsewhere (``rejected`` holds those ttys).  Among several, a lone
    one named as a power switch is adopted; the first cut still proves it."""
    table = declared(cfg)
    if card_serial and card_serial.strip().upper() in table:
        return Pairing(current_tty(table[card_serial.strip().upper()], found),
                       "declared")
    if table and not card_serial and len(table) == 1 and n_cards <= 1:
        return Pairing(current_tty(next(iter(table.values())), found), "declared")
    if n_cards > 1:
        return None
    found = candidates() if found is None else found
    claimed = {os.path.realpath(current_tty(t, found)) for t in table.values()}
    free = [c for c in found
            if os.path.realpath(c.tty) not in claimed
            and c.tty not in (rejected or [])]
    if len(free) > 1:
        free = [c for c in free if c.named]
    if len(free) == 1:
        return Pairing(free[0].tty, "adopted")
    return None


# ─── driving the lines ───────────────────────────────────────────────────────

class _Tty:
    """The four operations the switch needs, on a real tty."""

    def open(self, path: str) -> int:
        fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.ioctl(fd, termios.TIOCEXCL)
        except OSError:
            os.close(fd)
            raise
        return fd

    def raise_lines(self, fd: int, mask: int) -> None:
        fcntl.ioctl(fd, termios.TIOCMBIS, struct.pack("I", mask))

    def lower_lines(self, fd: int, mask: int) -> None:
        fcntl.ioctl(fd, termios.TIOCMBIC, struct.pack("I", mask))

    def close(self, fd: int) -> None:
        os.close(fd)


BOTH = termios.TIOCM_DTR | termios.TIOCM_RTS
CUT = termios.TIOCM_DTR          # lowering DTR alone makes the lines differ


def _open(path: str, tty: _Tty) -> int:
    try:
        return tty.open(path)
    except OSError as exc:
        raise SwitchError(f"cannot open the switch at {path}: {exc}") from exc


def pulse(path: str, seconds: float, watch: Optional[Callable[[], bool]] = None,
          tty: Optional[_Tty] = None, sleep: Callable[[float], None] = time.sleep
          ) -> Optional[bool]:
    """Cut the card's power for ``seconds``, then restore it.

    ``watch``, when given, is called WATCH_AFTER_S into the cut and should
    say whether the card has left the bus; its answer is returned (None when
    not asked).  That is how an adopted pairing is proved.  Power is restored
    on every path out, Ctrl-C included; if it cannot be, SwitchError says so
    with power_left_off=True."""
    if seconds < MIN_PULSE_S:
        raise ValueError(f"a cut under {MIN_PULSE_S} s sits too near the "
                         f"switch's {GLITCH_S} s filter")
    tty = tty or _Tty()
    fd = _open(path, tty)
    left = None
    try:
        tty.raise_lines(fd, BOTH)
        sleep(SETTLE_S)
        tty.lower_lines(fd, CUT)
        if watch is not None and seconds > WATCH_AFTER_S:
            sleep(WATCH_AFTER_S)
            left = bool(watch())
            sleep(seconds - WATCH_AFTER_S)
        else:
            sleep(seconds)
    finally:
        try:
            tty.raise_lines(fd, CUT)
        except OSError as exc:
            raise SwitchError(f"could not restore power through {path}: {exc} "
                              f"— the card may be dark", power_left_off=True) from exc
        finally:
            try:
                tty.close(fd)
            except OSError:
                pass
    return left


def hold(path: str, tty: Optional[_Tty] = None,
         wait: Optional[Callable[[], None]] = None,
         sleep: Callable[[float], None] = time.sleep) -> None:
    """Cut the card's power and keep it cut until ``wait`` returns; by
    default, until this process gets SIGTERM or SIGINT.  Power comes back on
    every way out, a signal included."""
    tty = tty or _Tty()
    if wait is None:
        signals = {signal.SIGTERM, signal.SIGINT}
        signal.pthread_sigmask(signal.SIG_BLOCK, signals)
        wait = lambda: signal.sigwait(signals)  # noqa: E731
    fd = _open(path, tty)
    try:
        tty.raise_lines(fd, BOTH)
        sleep(SETTLE_S)
        tty.lower_lines(fd, CUT)
        wait()
    finally:
        try:
            tty.raise_lines(fd, CUT)
        except OSError as exc:
            raise SwitchError(f"could not restore power through {path}: {exc}",
                              power_left_off=True) from exc
        finally:
            try:
                tty.close(fd)
            except OSError:
                pass


def release(path: str, tty: Optional[_Tty] = None) -> None:
    """Make sure the card has power: open (Linux raises both lines), raise
    both again, close.  --on runs it after stopping the holder, in case the
    holder died before it could restore the lines."""
    tty = tty or _Tty()
    fd = _open(path, tty)
    try:
        tty.raise_lines(fd, BOTH)
    except OSError as exc:
        raise SwitchError(f"could not restore power through {path}: {exc}",
                          power_left_off=True) from exc
    finally:
        try:
            tty.close(fd)
        except OSError:
            pass


def main(argv: Optional[List[str]] = None) -> int:
    """`python3 vbus_switch.py hold <tty>`: the holder sdr-recover --off runs
    as a transient systemd unit.  Standalone on purpose: it imports nothing
    from sigmond, so it runs from the file alone."""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] != "hold":
        print("usage: vbus_switch.py hold <tty>", file=sys.stderr)
        return 2
    try:
        hold(argv[1])
    except SwitchError as exc:
        print(f"vbus switch: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
