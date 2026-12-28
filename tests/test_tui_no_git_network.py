"""The text interface runs no git command that talks to a remote.

Stations take their code from a release (`smd align`).  `smd tui` once offered
`git pull` at start-up, and its Install screen fetched every component.
ka9q_watch keeps its fetch: a button an operator presses, on a dev tool."""
import re
from pathlib import Path

TUI = Path(__file__).resolve().parent.parent / 'lib' / 'sigmond' / 'tui'
ALLOWED = {'ka9q_watch.py'}


def test_no_tui_module_pulls_or_fetches():
    pat = re.compile(r"""['"](?:pull|fetch)['"]|ls-remote""")
    hits = [p.name for p in TUI.rglob('*.py')
            if p.name not in ALLOWED and pat.search(p.read_text())]
    assert hits == []
