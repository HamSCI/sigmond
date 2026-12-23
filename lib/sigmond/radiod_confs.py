"""Which radiod instances are configured, in either of radiod's layouts.

radiod reads ``/etc/radio/radiod@<id>.conf`` or, in Phil's split layout, the
``*.conf`` files of ``/etc/radio/radiod@<id>.conf.d/`` (global.conf,
rx888.conf, ...).  Every place that asks "which radiods exist?" must see both:
code that globbed only ``radiod@*.conf`` marked a split-layout radiod orphaned
and stripped its CPU pinning (KFS-OMNI, 2026-11-13 to 11-28).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, Union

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
    ``[global]``) is no radiod: radiod exits 78 on it."""
    for p in _conf_d_parts(d):
        try:
            if has_global_section(p.read_text(errors="replace")):
                return True
        except OSError:
            continue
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
