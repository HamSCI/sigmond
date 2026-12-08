"""Station facts for the schema-2 report row: component versions and client
states.

Both take what they read as arguments (a git reader, a unit-state reader),
so the tests pass fakes.  The live readers are cheap: one ``git rev-parse``
per checkout and one ``systemctl is-active`` for every unit at once.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Callable, Iterable, Optional

SHA_LEN = 9


def git_head(path) -> Optional[str]:
    """The checkout's full HEAD, or None.  --no-optional-locks, as
    provenance does: as root, a plain git command leaves .git/index
    root-owned."""
    try:
        r = subprocess.run(
            ['git', '--no-optional-locks', '-c', f'safe.directory={path}',
             '-C', str(path), 'rev-parse', 'HEAD'],
            capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return (r.stdout.strip() or None) if r.returncode == 0 else None


def _pin(path: Path) -> str:
    try:
        return (Path(path) / '.pin').read_text().strip()[:SHA_LEN]
    except (OSError, ValueError):
        return ''


def versions(checkouts: Iterable, *, want: Optional[dict] = None,
             git: Callable = git_head) -> dict:
    """``{component: {"sha", "pin", "want"}}``, each nine hex digits or ''.
    ``sha`` is the checkout's HEAD, ``pin`` its ``.pin`` (what align last
    set), ``want`` the followed release's commit for it.  A checkout git
    cannot read is left out."""
    want = want or {}
    out = {}
    for path in checkouts:
        name = Path(path).name
        try:
            head = git(path)
        except OSError:
            head = None
        if not head:
            continue
        out[name] = {"sha": head[:SHA_LEN], "pin": _pin(Path(path)),
                     "want": str(want.get(name) or '')[:SHA_LEN]}
    return out


_ACTIVE = ("active", "reloading", "activating", "deactivating")


def unit_states(units: list, *, run: Callable = subprocess.run) -> dict:
    """``{unit: "active"|"failed"|"inactive"}`` from one ``systemctl
    is-active`` call (it prints one state per unit, in order, and exits
    non-zero when any is not active)."""
    units = list(units)
    if not units:
        return {}
    try:
        r = run(['systemctl', 'is-active', *units], capture_output=True,
                text=True, timeout=15)
        lines = (r.stdout or '').splitlines()
    except (OSError, subprocess.SubprocessError):
        lines = []
    out = {}
    for i, u in enumerate(units):
        s = lines[i].strip() if i < len(lines) else ''
        out[u] = ('active' if s in _ACTIVE
                  else 'failed' if s == 'failed' else 'inactive')
    return out


def clients(units_by_client: dict, *, states: Callable = unit_states) -> dict:
    """``{client: "active"|"inactive"|"failed"}``: failed when any of its
    units failed, else active when any runs, else inactive."""
    every = [u for us in units_by_client.values() for u in us]
    st = states(every) if every else {}
    out = {}
    for name, us in units_by_client.items():
        vals = [st.get(u, 'inactive') for u in us]
        out[name] = ('failed' if 'failed' in vals
                     else 'active' if 'active' in vals else 'inactive')
    return out


def live_units_by_client() -> dict:
    """Each enabled topology component's service units (lifecycle's
    resolution, the one smd start/stop uses)."""
    from sigmond.lifecycle import resolve_units
    from sigmond.topology import load_topology
    topo = load_topology()
    names = sorted(n for n, c in topo.components.items() if c.enabled)
    out: dict = {n: [] for n in names}
    for ref in resolve_units(names, names):
        if (ref.kind == 'service' and not ref.orphaned
                and '@.' not in ref.unit):
            out.setdefault(ref.component, []).append(ref.unit)
    return out


def live_versions(want: Optional[dict] = None,
                  base: Path = Path('/opt/git/sigmond')) -> dict:
    from sigmond.doctor import component_checkouts
    return versions(component_checkouts(base), want=want)
