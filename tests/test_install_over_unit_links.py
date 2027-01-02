"""install.sh copies its units over the links smd makes into the checkout.

Ubuntu 26.04's `install` (uutils) refuses to copy a file onto a link to
itself, where Debian's replaces the link.  The stand-in below refuses the
same way, so this test fails on Debian too when the loop stops dropping the
link (K9TRV-exp, 2027-01-02).
"""
import os
import re
import subprocess
from pathlib import Path

INSTALL_SH = Path(__file__).resolve().parents[1] / "install.sh"

UUTILS_INSTALL = """#!/bin/bash
src="${@: -2:1}"; dst="${@: -1}"
[[ -d "$dst" ]] && dst="$dst/${src##*/}"
if [[ "$src" -ef "$dst" ]]; then
    echo "install: '$src' and '$dst' are the same file" >&2; exit 1
fi
exec /usr/bin/install "$@"
"""


def test_units_replace_links_into_the_checkout(tmp_path):
    loop = re.search(r'^for _unit in .*?^done$', INSTALL_SH.read_text(), re.M | re.S).group(0)
    units, etc, fake = tmp_path / "repo/systemd", tmp_path / "etc", tmp_path / "bin"
    for d in (units, etc, fake):
        d.mkdir(parents=True)
    for name in ("sigmond-a.service", "sigmond-b.timer", "sigmond-c.service"):
        (units / name).write_text(name)
    (etc / "sigmond-a.service").symlink_to(units / "sigmond-a.service")
    (etc / "sigmond-c.service").write_text("old")
    (fake / "install").write_text(UUTILS_INSTALL)
    (fake / "install").chmod(0o755)
    script = "set -euo pipefail\nSUDO=\n" + loop.replace("/etc/systemd/system", str(etc))
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                       env={**os.environ, "REPO_DIR": str(tmp_path / "repo"),
                            "PATH": f"{fake}:{os.environ['PATH']}"})
    assert r.returncode == 0, r.stderr
    for name in ("sigmond-a.service", "sigmond-b.timer", "sigmond-c.service"):
        assert not (etc / name).is_symlink()
        assert (etc / name).read_text() == name
        assert (units / name).read_text() == name
