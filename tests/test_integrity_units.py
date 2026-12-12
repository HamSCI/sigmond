"""sigmond-integrity's systemd units and install lines (plan Task 5)."""
import configparser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def unit(name):
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    cp.optionxform = str
    cp.read(ROOT / "systemd" / name)
    return cp


def test_timer_every_minute_not_persistent():
    t = unit("sigmond-integrity.timer")
    assert t["Timer"]["OnCalendar"] == "*:*:30"
    assert t["Timer"]["Persistent"] == "false"
    assert t["Install"]["WantedBy"] == "timers.target"


def test_service_oneshot_root():
    s = unit("sigmond-integrity.service")
    assert s["Service"]["Type"] == "oneshot"
    assert s["Service"]["User"] == "root"
    assert s["Service"]["Nice"] == "10"
    assert s["Service"]["ExecStart"] == "/usr/local/sbin/sigmond-integrity"
    assert s["Unit"]["ConditionPathExistsGlob"] == "/etc/radio/radiod@*.conf"


def test_install_sh_wires_it():
    text = (ROOT / "install.sh").read_text()
    assert 'ln -sf "$REPO_DIR/scripts/sigmond-integrity"' in text
    assert "/usr/local/sbin/sigmond-integrity" in text
    assert "install -d -m 0755 /var/lib/sigmond/integrity" in text
    assert "systemctl enable --now sigmond-integrity.timer" in text
