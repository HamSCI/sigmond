"""The jt9_decode wrapper: psk-recorder's resident FT8/FT4 decoder driver.

psk-recorder vendors its source (vendor/jt9-decode); sigmond builds it into
/usr/local/bin/jt9_decode and writes a marker naming the hash of the source
it built from.  This module holds that hash and the verdict "the installed
wrapper trails its source", so `smd align`, `smd admin native-build` and the
drift report agree.

Why (2026-12-05): sigmond built the wrapper only inside the WSJT-X decoder
build, which rarely runs now that the fleet decodes with UberSDR's jt9.
Seven of fifteen psk stations ran a wrapper from before the 11-16 fixes
while their checkouts held the current source, and nothing reported it.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Optional

SRC = Path('/opt/git/sigmond/psk-recorder/vendor/jt9-decode')
BIN = Path('/usr/local/bin/jt9_decode')
MARKER = Path('/usr/local/bin/.jt9_decode.provenance')

#: The files whose bytes the marker's hash covers, in hashing order.
HASHED = ('jt9_decode.cpp', 'Makefile', 'wsjtx/commons.h')

_SRC_RE = re.compile(r'\bsrc=([0-9a-f]+)')


def source_hash(src: Path = SRC) -> str:
    """The first 16 hex digits of sha256 over HASHED, or '' when a file
    cannot be read."""
    h = hashlib.sha256()
    try:
        for p in HASHED:
            h.update((Path(src) / p).read_bytes())
    except OSError:
        return ''
    return h.hexdigest()[:16]


def installed_hash(marker: Path = MARKER) -> str:
    """The source hash the installed wrapper's marker names, or ''."""
    try:
        m = _SRC_RE.search(Path(marker).read_text())
    except OSError:
        return ''
    return m.group(1) if m else ''


def due(src: Path = SRC, binpath: Path = BIN,
        marker: Path = MARKER) -> Optional[tuple]:
    """(built, want) when the wrapper needs its build, else None.

    Due when psk-recorder's vendored source is here and the installed
    wrapper is missing, has no marker, or names another hash.  ``built`` is
    '' when nothing records a build.  No source (a host without
    psk-recorder) or an unreadable one is never due."""
    if not (Path(src) / 'jt9_decode.cpp').exists():
        return None
    want = source_hash(src)
    if not want:
        return None
    if not Path(binpath).exists():
        return ('', want)
    built = installed_hash(marker)
    if built == want:
        return None
    return (built, want)
