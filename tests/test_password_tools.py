"""The station password's two host commands, written by the wizard and carried
by pm-align: sigmond-password-recorded (the type-back) and
sigmond-password-reset (spec:
docs/superpowers/specs/2026-12-24-station-password-recorded-and-reset-design.md).
Every outside effect comes through an argument the test fills."""
import importlib.util
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
PROXMOX = REPO / "scripts" / "proxmox"
WIZARD_TEXT = (PROXMOX / "sigmond-wizard.sh").read_text()
FIRSTBOOT = REPO.parent / "sigmond-appliance" / "firstboot-v3.sh"
_pa_spec = importlib.util.spec_from_file_location("pm_align_for_pw", PROXMOX / "pm-align.py")
pm_align = importlib.util.module_from_spec(_pa_spec)
sys.modules[_pa_spec.name] = pm_align
_pa_spec.loader.exec_module(pm_align)
DOCS = pm_align.extract_heredocs(WIZARD_TEXT)
RECORDED = "/usr/local/sbin/sigmond-password-recorded"
RESET = "/usr/local/sbin/sigmond-password-reset"


@pytest.mark.skipif(not FIRSTBOOT.exists(), reason="no sigmond-appliance checkout beside this one")
def test_the_two_copies_of_password_recorded_match():
    fb = pm_align.extract_heredocs(FIRSTBOOT.read_text())
    assert RECORDED in DOCS, "the wizard writes no sigmond-password-recorded"
    assert DOCS[RECORDED] == fb[RECORDED], "firstboot's and the wizard's copies differ"
