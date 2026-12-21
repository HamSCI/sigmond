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


def test_service_oneshot_unprivileged_and_sandboxed():
    # Root would run code from a checkout the sigmond user can write; the
    # sampler needs only the journal (security review, 12-12).
    s = unit("sigmond-integrity.service")
    assert s["Service"]["Type"] == "oneshot"
    assert s["Service"]["User"] == "sigmond"
    assert s["Service"]["SupplementaryGroups"] == "systemd-journal"
    assert s["Service"]["NoNewPrivileges"] == "yes"
    assert s["Service"]["ProtectSystem"] == "strict"
    assert s["Service"]["ReadWritePaths"] == "/var/lib/sigmond/integrity"
    assert s["Service"]["PrivateTmp"] == "yes"
    assert s["Service"]["Nice"] == "10"
    assert s["Service"]["ExecStart"] == "/usr/local/sbin/sigmond-integrity"
    assert "ConditionPathExistsGlob" not in s["Unit"]
    # Doctor and align read these files as the operator (A1).
    assert s["Service"]["UMask"] == "0022"


def test_install_sh_wires_it():
    text = (ROOT / "install.sh").read_text()
    assert 'ln -sf "$REPO_DIR/scripts/sigmond-integrity"' in text
    assert "/usr/local/sbin/sigmond-integrity" in text
    assert "install -d -m 0755 -o sigmond -g sigmond /var/lib/sigmond/integrity" in text
    assert "systemctl enable --now --no-reload sigmond-integrity.timer" in text


def test_service_holds_numpy_to_one_thread():
    # numpy starts a math thread per core on import: 1.48 s CPU per run on B4
    # (14 cores) against 0.25 s with one thread.
    text = (ROOT / "systemd" / "sigmond-integrity.service").read_text()
    for var in ("OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1", "MKL_NUM_THREADS=1"):
        assert f"Environment={var}" in text
    wrapper = (ROOT / "scripts" / "sigmond-integrity").read_text()
    assert '"OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"' in wrapper
    assert 'os.environ.setdefault(_var, "1")' in wrapper


def test_heartbeat_holds_its_children_to_one_math_thread():
    text = (ROOT / "systemd" / "sigmond-heartbeat.service").read_text()
    for var in ("OPENBLAS_NUM_THREADS=1", "OMP_NUM_THREADS=1", "MKL_NUM_THREADS=1"):
        assert f"Environment={var}" in text
