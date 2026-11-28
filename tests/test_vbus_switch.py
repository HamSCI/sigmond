"""Tests for sigmond.vbus_switch — John's CP2104 RX-888 power switch.

The switch cuts the card's VBUS while RTS and DTR differ.  Every test here
drives a fake tty and checks the line sequence, because the one failure that
needs a human is power left off."""
from __future__ import annotations

import termios
from pathlib import Path

import pytest

from sigmond import vbus_switch as vs

DTR, RTS = termios.TIOCM_DTR, termios.TIOCM_RTS


class FakeTty:
    def __init__(self, fail_open=False, fail_restore=False):
        self.calls = []
        self.lines = 0          # what the CP2104 holds
        self.fail_open, self.fail_restore = fail_open, fail_restore
        self.cut_seen = False

    def open(self, path):
        if self.fail_open:
            raise OSError(13, "Permission denied")
        self.calls.append(("open", path))
        self.lines = DTR | RTS              # Linux raises both on open
        return 7

    def raise_lines(self, fd, mask):
        if self.fail_restore and self.cut_seen:
            raise OSError(5, "Input/output error")
        self.calls.append(("raise", mask))
        self.lines |= mask

    def lower_lines(self, fd, mask):
        self.calls.append(("lower", mask))
        self.lines &= ~mask
        self.cut_seen = True

    def close(self, fd):
        self.calls.append(("close",))
        self.lines = 0      # cp210x disables the UART on close: lines reset (B1, 11-28)

    def power_on(self):
        return bool(self.lines & DTR) == bool(self.lines & RTS)


def test_pulse_cuts_by_lowering_dtr_alone_and_restores_it():
    tty, slept = FakeTty(), []
    vs.pulse("/dev/ttyUSB0", 6, tty=tty, sleep=slept.append)
    assert ("lower", DTR) in tty.calls
    assert ("lower", DTR | RTS) not in tty.calls
    assert tty.calls[-2] == ("raise", DTR)
    assert tty.calls[-1] == ("close",)
    assert sum(slept) == pytest.approx(vs.SETTLE_S + 6)
    assert tty.power_on()


def test_pulse_watch_answers_whether_the_card_left_and_keeps_the_length():
    tty, slept, asked = FakeTty(), [], []

    def watch():
        asked.append(tty.power_on())        # called while power is cut
        return True

    left = vs.pulse("/dev/ttyUSB0", 6, watch=watch, tty=tty, sleep=slept.append)
    assert left is True
    assert asked == [False]
    assert sum(slept) == pytest.approx(vs.SETTLE_S + 6)


def test_pulse_refuses_a_cut_near_the_glitch_filter():
    with pytest.raises(ValueError):
        vs.pulse("/dev/ttyUSB0", 0.3, tty=FakeTty(), sleep=lambda s: None)


def test_pulse_restores_power_when_interrupted():
    tty = FakeTty()

    def boom(s):
        if tty.cut_seen:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        vs.pulse("/dev/ttyUSB0", 6, tty=tty, sleep=boom)
    assert ("raise", DTR) in tty.calls[tty.calls.index(("lower", DTR)):]
    assert tty.power_on()


def test_a_failed_restore_says_power_may_be_left_off():
    with pytest.raises(vs.SwitchError) as e:
        vs.pulse("/dev/ttyUSB0", 6, tty=FakeTty(fail_restore=True),
                 sleep=lambda s: None)
    assert e.value.power_left_off


def test_an_unopenable_port_is_a_switch_error_with_power_untouched():
    with pytest.raises(vs.SwitchError) as e:
        vs.pulse("/dev/ttyUSB0", 6, tty=FakeTty(fail_open=True),
                 sleep=lambda s: None)
    assert not e.value.power_left_off


def test_hold_keeps_power_cut_until_released_and_then_restores_it():
    tty, during = FakeTty(), []
    vs.hold("/dev/ttyUSB0", tty=tty, wait=lambda: during.append(tty.power_on()),
            sleep=lambda s: None)
    assert during == [False]                # cut while the holder waits
    assert tty.calls[-2] == ("raise", DTR)
    assert tty.power_on()


def test_hold_restores_power_when_the_wait_is_interrupted():
    tty = FakeTty()

    def boom():
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        vs.hold("/dev/ttyUSB0", tty=tty, wait=boom, sleep=lambda s: None)
    assert tty.power_on()


def test_a_closed_port_restores_power_so_a_dead_holder_fails_safe():
    tty = FakeTty()
    fd = tty.open("/dev/ttyUSB0")
    tty.lower_lines(fd, DTR)
    assert not tty.power_on()
    tty.close(fd)                           # the cp210x driver resets the lines
    assert tty.power_on()


def test_release_leaves_both_lines_matched():
    tty = FakeTty()
    vs.release("/dev/ttyUSB0", tty=tty)
    assert ("raise", DTR | RTS) in tty.calls
    assert tty.power_on()


def test_the_holder_runs_from_its_file_alone():
    assert vs.main(["bogus"]) == 2


# ── pairing ──────────────────────────────────────────────────────────────────

def _cp2104(root: Path, name: str, serial: str, tty: str,
            product="CP2104 USB to UART Bridge Controller"):
    d = root / name
    (d / f"{name}:1.0" / tty).mkdir(parents=True)
    for k, v in (("idVendor", "10c4"), ("idProduct", "ea60"),
                 ("product", product), ("serial", serial)):
        (d / k).write_text(v + "\n")


def test_candidates_finds_a_cp2104_and_its_tty(tmp_path):
    _cp2104(tmp_path, "3-1", "02EBDC4F", "ttyUSB0")
    (tmp_path / "2-1").mkdir()
    (tmp_path / "2-1" / "idVendor").write_text("04b4\n")
    found = vs.candidates(tmp_path, by_id=tmp_path / "none")
    assert found == [vs.Candidate("/dev/ttyUSB0", "02EBDC4F", "3-1")]


def test_a_renamed_switch_is_still_a_candidate(tmp_path):
    _cp2104(tmp_path, "3-1", "S1", "ttyUSB0", product="RX888 Power Switch")
    assert len(vs.candidates(tmp_path, by_id=tmp_path / "none")) == 1


def test_a_declared_pairing_wins_over_any_candidate():
    cfg = {"vbus_switch": {"0009002b03c4142e": "/dev/serial/by-id/sw"}}
    p = vs.pairing_for(cfg, "0009002B03C4142E", n_cards=2,
                       found=[vs.Candidate("/dev/ttyUSB1", "X", "3-2")])
    assert p == vs.Pairing("/dev/serial/by-id/sw", "declared")


def test_one_card_and_one_cp2104_adopts_it():
    p = vs.pairing_for({}, "CARD", n_cards=1,
                       found=[vs.Candidate("/dev/ttyUSB0", "X", "3-1")])
    assert p == vs.Pairing("/dev/ttyUSB0", "adopted")


def test_two_cards_never_adopt():
    assert vs.pairing_for({}, "CARD", n_cards=2,
                          found=[vs.Candidate("/dev/ttyUSB0", "X", "3-1")]) is None


def test_two_cp2104s_are_not_guessed_between():
    found = [vs.Candidate("/dev/ttyUSB0", "X", "3-1"),
             vs.Candidate("/dev/ttyUSB1", "Y", "3-2")]
    assert vs.pairing_for({}, "CARD", n_cards=1, found=found) is None


def test_a_switch_a_cut_proved_elsewhere_is_not_adopted_again():
    found = [vs.Candidate("/dev/ttyUSB0", "X", "3-1")]
    assert vs.pairing_for({}, "CARD", n_cards=1, found=found,
                          rejected=["/dev/ttyUSB0"]) is None


def test_an_absent_card_with_one_declared_switch_uses_it():
    cfg = {"vbus_switch": {"CARD": "/dev/ttyUSB0"}}
    assert vs.pairing_for(cfg, None, n_cards=0, found=[]) == \
        vs.Pairing("/dev/ttyUSB0", "declared")


def test_install_keeps_modemmanager_off_the_switch():
    repo = Path(__file__).resolve().parent.parent
    rule = (repo / "udev" / "92-sigmond-vbus-switch.rules").read_text()
    assert 'ENV{ID_MM_DEVICE_IGNORE}="1"' in rule and "ea60" in rule
    sh = (repo / "install.sh").read_text()
    assert "/etc/udev/rules.d/92-sigmond-vbus-switch.rules" in sh
