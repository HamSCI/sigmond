"""`smd watch <client> --json`: the watch's rows as data.

Each watch loop hands the same values to this module that it prints as text,
in the same pass, so the terminal and station-web's page can't drift apart.
One line of JSON for each block the text view prints:

    {"v": 1, "watch": "psk", "at": 1798415329.1, "time": "23:48:45",
     "receiver": "AC0G-ND", "summary": {"FT8": 20, "FT4": 4},
     "bands": {"60m": 2, "20m": 18},
     "rows": [{"mode": "FT8", "band": "20m", "mhz": 14.074511, ...}],
     "more": 0}

``summary`` and the keys of ``rows`` are in reading order.  A reader draws
them as they come and needs no knowledge of the client, so a new client's
watch shows on the page without a change there.  ``bands`` appears where the
command takes ``--band``.  ``more`` counts the rows a cap left out.
``alert`` carries a line the text view prints loudly.

With --json nothing else reaches stdout: begin() turns the text away.
Errors still go to stderr, and the exit code stays the text view's.
"""
from __future__ import annotations

import json
import os
import sys
import time
from typing import Any, Dict, List, Optional

VERSION = 1
_out = None                 # the real stdout while --json is on


def begin() -> None:
    """Send every later print to nowhere and keep stdout for emit()."""
    global _out
    if _out is None:
        _out = sys.stdout
        sys.stdout = open(os.devnull, "w")


def end() -> None:
    global _out
    if _out is not None:
        sys.stdout.close()
        sys.stdout, _out = _out, None


def active() -> bool:
    return _out is not None


def emit(watch: str, when: str, summary: Dict[str, Any], *,
         receiver: str = "", bands: Optional[Dict[str, int]] = None,
         rows: Optional[List[dict]] = None, more: int = 0,
         alert: Optional[str] = None) -> None:
    """One block.  Does nothing unless --json is on."""
    if _out is None:
        return
    doc: Dict[str, Any] = {"v": VERSION, "watch": watch,
                           "at": round(time.time(), 1), "time": when,
                           "receiver": receiver, "summary": summary}
    if bands is not None:
        doc["bands"] = bands
    doc["rows"] = rows or []
    doc["more"] = max(0, more)
    if alert:
        doc["alert"] = alert
    _out.write(json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n")
    _out.flush()


def cap_rows(rows: list, cap: Optional[int]) -> list:
    """The text views' rule: None = all, 0 = counts only, N = the first N."""
    return rows if cap is None else rows[:cap]
