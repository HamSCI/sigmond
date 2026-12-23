"""Which radiod instances are configured, in either of radiod's layouts.

radiod reads ``/etc/radio/radiod@<id>.conf`` or, in Phil's split layout, the
``*.conf`` files of ``/etc/radio/radiod@<id>.conf.d/`` (global.conf,
rx888.conf, ...).  Every place that asks "which radiods exist?" must see both:
code that globbed only ``radiod@*.conf`` marked a split-layout radiod orphaned
and stripped its CPU pinning (KFS-OMNI, 2026-11-13 to 11-28).
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Callable, Dict, Union

CONF_SUFFIX = ".conf"
CONF_D_SUFFIX = ".conf.d"

# A `[global]` section header, as radiod's iniparser reads one: any case,
# optional blanks, an optional trailing comment.
_GLOBAL_HEADER = re.compile(r"^\s*\[\s*global\s*\]\s*(?:[#;].*)?$",
                            re.IGNORECASE | re.MULTILINE)


def has_global_section(text: str) -> bool:
    """True when ``text`` holds a ``[global]`` section header."""
    return bool(_GLOBAL_HEADER.search(text or ""))


def _conf_d_is_radiod(d: Path) -> bool:
    """True when one of the .conf.d's ``*.conf`` holds ``[global]``: radiod
    can run from it.  A directory of client channel fragments alone (no
    ``[global]``) is no radiod: radiod exits 78 on it.  A part sigmond
    cannot read counts as a radiod: failing safe keeps a real split-layout
    radiod (KFS-OMNI) from being taken for a phantom by a non-root run."""
    for p in _conf_d_parts(d):
        try:
            if has_global_section(p.read_text(errors="replace")):
                return True
        except OSError:
            return True
    return False


def _conf_d_parts(d: Path) -> list:
    """The files radiod reads from a .conf.d: its regular *.conf, by name."""
    try:
        return sorted(p for p in d.glob("*" + CONF_SUFFIX)
                      if p.is_file() and not p.is_symlink())
    except OSError:
        return []


def radiod_conf_instances(conf_dir: Union[str, Path],
                          base: str = "radiod") -> Dict[str, Path]:
    """{instance: path} for every configured ``<base>@<instance>``.

    The path is the ``.conf`` file, or the ``.conf.d`` directory when there
    is no file.  A ``.conf.d`` counts only when one of its ``*.conf`` files
    (radiod reads nothing else from it) holds a ``[global]`` section: a
    directory of client fragments alone is no radiod.  apply_fragments once
    wrote such a directory under the coordination id
    (``radiod@<NAME>-status.local.conf.d``), lifecycle counted it, and a
    bring-up started that phantom on KV0S-B4, where it crash-looped with
    exit 78 (2026-12-23).  Symlinks and editor
    backups (``.conf~``, ``.conf.bak-*``) are not instances.  Unreadable or
    missing ``conf_dir`` -> {}.
    """
    conf_dir = Path(conf_dir)
    prefix = base + "@"
    found: Dict[str, Path] = {}
    try:
        entries = list(conf_dir.iterdir())
    except OSError:
        return found
    for p in entries:
        name = p.name
        if not name.startswith(prefix) or p.is_symlink():
            continue
        if name.endswith(CONF_D_SUFFIX):
            inst = name[len(prefix):-len(CONF_D_SUFFIX)]
            if inst and p.is_dir() and _conf_d_is_radiod(p):
                found.setdefault(inst, p)
        elif name.endswith(CONF_SUFFIX):
            inst = name[len(prefix):-len(CONF_SUFFIX)]
            if inst and p.is_file():
                found[inst] = p          # a .conf file wins over a .conf.d
    return found


def read_radiod_conf(path: Union[str, Path]) -> str:
    """The configuration text radiod reads at ``path``: the file itself, or a
    .conf.d's ``*.conf`` files joined in name order.  OSError propagates for
    an unreadable file, as Path.read_text would."""
    path = Path(path)
    if path.is_dir():
        return "\n".join(p.read_text() for p in _conf_d_parts(path))
    return path.read_text()


# ---------------------------------------------------------------------------
# phantom radiods: a .conf.d of client fragments that no radiod owns
# ---------------------------------------------------------------------------

#: is-active states in which a unit runs, starts or stops (a crash-looping
#: unit reads `activating` between restarts).
_RUNNING_STATES = ("active", "activating", "reloading", "deactivating")
#: is-enabled states that start a unit at boot.
_ENABLED_STATES = ("enabled", "enabled-runtime", "linked", "linked-runtime", "alias")


def phantom_conf_dirs(conf_dir: Union[str, Path],
                      base: str = "radiod") -> Dict[str, Path]:
    """{instance: dir} for each ``<base>@<x>.conf.d`` that holds ``*.conf``
    files, none of them with a ``[global]`` section, and has no
    ``<base>@<x>.conf`` file beside it: client fragments no radiod reads.
    A symlink, an empty directory and a retired copy are none.  Neither is
    one with anything at ``<base>@<x>.conf`` (ka9q-radio reads a directory
    of that name too), nor one whose name, escaped or unescaped the systemd
    way (``AC0G\\x2dND`` = ``AC0G-ND``), names a configured instance."""
    from .instance import systemd_escape, unescape_systemd_instance
    conf_dir = Path(conf_dir)
    prefix = base + "@"
    found: Dict[str, Path] = {}
    try:
        entries = sorted(conf_dir.iterdir())
    except OSError:
        return found

    def _forms(name: str) -> set:
        plain = unescape_systemd_instance(name)
        return {name, plain, systemd_escape(plain)}

    real = set()
    for inst in radiod_conf_instances(conf_dir, base):
        real |= _forms(inst)
    for p in entries:
        name = p.name
        if (not name.startswith(prefix) or not name.endswith(CONF_D_SUFFIX)
                or p.is_symlink() or not p.is_dir()):
            continue
        inst = name[len(prefix):-len(CONF_D_SUFFIX)]
        if not inst or os.path.lexists(conf_dir / f"{prefix}{inst}{CONF_SUFFIX}"):
            continue
        if _forms(inst) & real:
            continue
        if _conf_d_parts(p) and not _conf_d_is_radiod(p):
            found[inst] = p
    return found


def _first_word(r) -> str:
    out = (getattr(r, "stdout", "") or "").strip().split()
    return out[0] if out else ""


def _free_name(parent: Path, name: str) -> str:
    """``name``, or ``name.1``, ``name.2``, ... : the first not taken."""
    n, dest = 0, name
    while os.path.lexists(parent / dest):
        n += 1
        dest = f"{name}.{n}"
    return dest


def retire_phantoms(conf_dir: Union[str, Path], *, apply: bool, run: Callable,
                    stamp: str, say: Callable[[str], None] = print,
                    no_restart: bool = False) -> int:
    """Retire each phantom radiod under ``conf_dir`` (phantom_conf_dirs).

    For each one, ``sigmond-radiod-park@<x>.timer`` and then
    ``radiod@<x>.service`` are stopped when they run and disabled when
    enabled, and the directory is renamed
    ``radiod@<x>.conf.d.retired-<stamp>`` (never deleted, never over an
    older copy), after a best-effort ``systemctl reset-failed``.  A stop or
    disable that fails keeps the directory, so the next run tries again.
    With ``no_restart`` a phantom whose units would need stopping or
    disabling is left, one line naming them, and the result is 1, so align
    does not read as clean.  With ``apply`` False only
    the lines are said.  ``run(argv)`` runs systemctl and returns a
    CompletedProcess.  Idempotent: once retired, nothing is found.

    Returns 1 when the dry run finds a phantom, a step fails or
    ``no_restart`` leaves one, else 0."""
    from .instance import systemd_escape, unescape_systemd_instance
    rc = 0
    for inst, d in phantom_conf_dirs(conf_dir).items():
        esc = systemd_escape(unescape_systemd_instance(inst))
        units = (f"sigmond-radiod-park@{esc}.timer", f"radiod@{esc}.service")
        todo = []                       # (verb, unit) in order
        for unit in units:
            active = _first_word(run(["systemctl", "is-active", unit]))
            enabled = _first_word(run(["systemctl", "is-enabled", unit]))
            if active in _RUNNING_STATES:
                todo.append(("stop", unit))
            if enabled in _ENABLED_STATES:
                todo.append(("disable", unit))
        dest = _free_name(d.parent, f"{d.name}.retired-{stamp}")
        why = (f"{d.name} holds client fragments only (no [global], no "
               f"radiod@{inst}.conf), so no radiod reads it")
        if not apply:
            acts = "; ".join(f"{v} {u}" for v, u in todo)
            say(f"  phantom radiod@{inst}: {why}; --apply would "
                f"{acts + ', then ' if acts else ''}rename it {dest}")
            rc = 1
            continue
        if todo and no_restart:
            acts = "; ".join(f"{v} {u}" for v, u in todo)
            say(f"  phantom radiod@{inst} left: --no-restart, and it needs "
                f"{acts}; re-run smd align --apply without --no-restart")
            rc = 1
            continue
        failed = False
        for verb, unit in todo:
            r = run(["systemctl", verb, unit])
            if getattr(r, "returncode", 1) != 0:
                err = ((getattr(r, "stderr", "") or "").strip()
                       or f"exit {getattr(r, 'returncode', '?')}")
                say(f"  phantom radiod@{inst}: systemctl {verb} {unit} "
                    f"failed ({err}); {d.name} kept")
                failed = True
                break
            say(f"  phantom radiod@{inst}: {'stopped' if verb == 'stop' else 'disabled'} {unit}")
        if failed:
            rc = 1
            continue
        if todo:
            # Best effort: clears the crash loop's failed record, so
            # `systemctl --failed` stops naming the phantom.
            for unit in dict.fromkeys(u for _v, u in todo):
                try:
                    run(["systemctl", "reset-failed", unit])
                except Exception:                              # noqa: BLE001
                    pass
        try:
            os.rename(d, d.parent / dest)
        except OSError as exc:
            say(f"  phantom radiod@{inst}: could not rename {d}: {exc}")
            rc = 1
            continue
        say(f"  phantom radiod@{inst}: retired {d} as {dest}: {why}")
    return rc
