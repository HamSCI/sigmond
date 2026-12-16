"""`systemctl enable` reloads systemd by itself, even for a unit already
enabled.  install.sh, which align reruns, made about 39 of the 58 reloads of
SIGMA's v3.98 update (2026-12-16); at 20-33 s each they held logins and timers
for 25 minutes.  Every enable in install.sh passes --no-reload, and one reload
follows the last of them."""
import re
from pathlib import Path

INSTALL_SH = Path(__file__).resolve().parent.parent / "install.sh"


def code_lines():
    return [(n, line) for n, line in enumerate(INSTALL_SH.read_text().splitlines(), 1)
            if not line.lstrip().startswith("#")]


def enables():
    return [(n, line) for n, line in code_lines()
            if re.search(r"\$SUDO systemctl enable\b", line)]


def test_every_enable_skips_the_implicit_reload():
    assert len(enables()) > 15
    bad = [f"{n}: {line.strip()}" for n, line in enables() if "--no-reload" not in line]
    assert not bad, "each of these reloads systemd once more:\n" + "\n".join(bad)


def test_a_reload_follows_the_last_enable():
    last = enables()[-1][0]
    assert any(n > last and re.search(r"\$SUDO systemctl daemon-reload", line)
               for n, line in code_lines())
