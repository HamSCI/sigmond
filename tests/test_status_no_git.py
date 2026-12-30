"""`smd status` on a client whose folder is not a git checkout.

W3USR-06, 2026-12-29: such a client reports "git": null.  cmd_status asked the
null for its short id and died with an AttributeError, so the operator saw no
status at all.
"""
import argparse
import contextlib
import importlib.util
import io
import os
import types
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
_loader = SourceFileLoader("smd_status_no_git", str(Path(__file__).parents[1] / "bin" / "smd"))
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
smd = importlib.util.module_from_spec(_spec)
_loader.exec_module(smd)


class StatusWithoutGit(unittest.TestCase):
    def status(self, inventory):
        entry = types.SimpleNamespace(name="demo", kind="client")
        unit = types.SimpleNamespace(component="demo", unit="demo.service", orphaned=False)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(smd, "resolve_units", lambda *a, **k: [unit]), \
                mock.patch.object(smd, "_run", lambda *a, **k: types.SimpleNamespace(
                    stdout="active\n", stderr="", returncode=0)), \
                mock.patch("sigmond.catalog.load_catalog", lambda *a, **k: {"demo": entry}), \
                mock.patch.object(smd, "get_entry", lambda n, c: c.get(n)), \
                mock.patch.object(smd, "_get_client_inventory", lambda n: inventory):
            smd.cmd_status(argparse.Namespace(topology="/nonexistent", components=None,
                                              component=None, only=None))
        return out.getvalue()

    def test_a_null_git_block_still_gets_a_status_line(self):
        self.assertIn("demo  v1.2", self.status({"version": "1.2", "git": None}))

    def test_null_lists_still_get_a_status_line(self):
        self.assertIn("demo  v1.2", self.status(
            {"version": "1.2", "git": None, "instances": None, "issues": None}))

    def test_the_short_id_shows_when_there_is_one(self):
        self.assertIn("(abc1234)", self.status({"version": "1.2", "git": {"short": "abc1234"}}))


if __name__ == "__main__":
    unittest.main()
