"""sigmond.clients.cli: how sigmond runs a client's contract subcommands."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from sigmond.clients import cli  # noqa: E402

NOW = 1_800_000_000.0


class EnvTests(unittest.TestCase):

    def test_math_libraries_get_one_thread(self):
        env = cli.client_env({})
        for var in cli.ONE_THREAD:
            self.assertEqual(env[var], "1", var)

    def test_an_operator_setting_wins(self):
        env = cli.client_env({"OPENBLAS_NUM_THREADS": "4", "PATH": "/bin"})
        self.assertEqual(env["OPENBLAS_NUM_THREADS"], "4")
        self.assertEqual(env["PATH"], "/bin")

    def test_the_caller_environment_is_not_changed(self):
        base = {"PATH": "/bin"}
        cli.client_env(base)
        self.assertEqual(base, {"PATH": "/bin"})


class _Fixture(unittest.TestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cache = root / "cache"
        self.repo = root / "opt" / "client"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        (self.repo / ".git" / "index").write_text("i")
        (self.repo / "venv" / "bin").mkdir(parents=True)
        self.binary = self.repo / "venv" / "bin" / "client"
        self.binary.write_text("#!/bin/sh\n")
        self.config = root / "etc" / "client.toml"
        self.config.parent.mkdir()
        self.config.write_text("a = 1\n")
        self.watched = root / "etc-sigmond"
        self.watched.mkdir()
        self.clock = [NOW]
        self.calls = []
        self.answer = {"inventory": {"config_path": str(self.config)},
                       "validate": {"ok": True, "issues": []},
                       "quality": {"stale_seconds": 1.0}}
        self.rc = 0

    def tearDown(self):
        self._tmp.cleanup()

    def run_fn(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        return subprocess.CompletedProcess(
            args, self.rc, stdout=json.dumps(self.answer[args[1]]), stderr="")

    def ask(self, sub, cached=True):
        return cli.run_client(str(self.binary), [sub, "--json"], timeout=5,
                              run=self.run_fn, now=lambda: self.clock[0],
                              cache_dir=self.cache if cached else None,
                              watch_globs=(str(self.watched / "*.toml"),))

    def bump(self, path):
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))


class RunClientTests(_Fixture):

    def test_runs_with_the_one_thread_environment(self):
        self.ask("quality", cached=False)
        (args, kwargs), = self.calls
        self.assertEqual(args, [str(self.binary), "quality", "--json"])
        self.assertEqual(kwargs["env"]["OPENBLAS_NUM_THREADS"], "1")
        self.assertEqual(kwargs["timeout"], 5)

    def test_without_a_cache_every_call_runs(self):
        self.ask("inventory", cached=False)
        self.ask("inventory", cached=False)
        self.assertEqual(len(self.calls), 2)

    def test_a_second_inventory_comes_from_the_cache(self):
        first = self.ask("inventory")
        second = self.ask("inventory")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(second.returncode, 0)
        self.assertEqual(json.loads(second.stdout), json.loads(first.stdout))

    def test_validate_is_cached_too(self):
        self.ask("validate")
        self.ask("validate")
        self.assertEqual(len(self.calls), 1)

    def test_quality_is_never_cached(self):
        # quality reports the running daemon; it has no static answer.
        self.ask("quality")
        self.ask("quality")
        self.assertEqual(len(self.calls), 2)

    def test_a_failed_answer_is_not_kept(self):
        self.rc = 2
        self.ask("inventory")
        self.ask("inventory")
        self.assertEqual(len(self.calls), 2)

    def test_output_that_is_not_json_is_not_kept(self):
        self.answer["inventory"] = None
        orig = self.run_fn

        def bad(args, **kwargs):
            self.calls.append((list(args), kwargs))
            return subprocess.CompletedProcess(args, 0, stdout="oops", stderr="")
        self.run_fn = bad
        self.ask("inventory")
        self.ask("inventory")
        self.assertEqual(len(self.calls), 2)
        self.run_fn = orig

    def test_the_answer_expires(self):
        self.ask("inventory")
        self.clock[0] += cli.CACHE_TTL_S + 1
        self.ask("inventory")
        self.assertEqual(len(self.calls), 2)

    def test_a_changed_binary_runs_again(self):
        self.ask("inventory")
        self.bump(self.binary)
        self.ask("inventory")
        self.assertEqual(len(self.calls), 2)

    def test_a_git_pull_runs_again(self):
        self.ask("inventory")
        self.bump(self.repo / ".git" / "index")
        self.ask("inventory")
        self.assertEqual(len(self.calls), 2)

    def test_an_edited_client_config_runs_again(self):
        self.ask("inventory")
        self.ask("validate")
        self.bump(self.config)
        self.ask("inventory")
        self.ask("validate")
        self.assertEqual(len(self.calls), 4)

    def test_an_edited_sigmond_config_runs_again(self):
        coord = self.watched / "coordination.toml"
        coord.write_text("x = 1\n")
        self.ask("validate")
        self.bump(coord)
        self.ask("validate")
        self.assertEqual(len(self.calls), 2)

    def test_a_new_sigmond_config_file_runs_again(self):
        self.ask("validate")
        (self.watched / "new.toml").write_text("x = 1\n")
        self.ask("validate")
        self.assertEqual(len(self.calls), 2)

    def test_other_arguments_are_never_cached(self):
        for _ in range(2):
            cli.run_client(str(self.binary), ["validate", "--json", "--instance", "a"],
                           timeout=5, run=self.run_fn, now=lambda: NOW,
                           cache_dir=self.cache, watch_globs=())
        self.assertEqual(len(self.calls), 2)

    def test_a_corrupt_cache_file_runs_again(self):
        self.ask("inventory")
        for f in self.cache.iterdir():
            f.write_text("{not json")
        self.ask("inventory")
        self.assertEqual(len(self.calls), 2)

    def test_the_cache_is_private(self):
        self.ask("inventory")
        self.assertEqual(self.cache.stat().st_mode & 0o777, 0o700)
        for f in self.cache.iterdir():
            self.assertEqual(f.stat().st_mode & 0o777, 0o600)

    def test_an_unwritable_cache_still_answers(self):
        self.cache.write_text("a file, not a directory")
        out = self.ask("inventory")
        self.assertEqual(out.returncode, 0)
        self.assertEqual(len(self.calls), 1)


class CacheSwitchTests(unittest.TestCase):

    def test_off_unless_asked(self):
        self.assertIsNone(cli.default_cache_dir({}, euid=0))

    def test_on_for_root_when_asked(self):
        self.assertEqual(cli.default_cache_dir({"SIGMOND_CLIENT_CACHE": "1"}, euid=0),
                         cli.CACHE_DIR)

    def test_never_for_other_users(self):
        self.assertIsNone(cli.default_cache_dir({"SIGMOND_CLIENT_CACHE": "1"}, euid=1000))


if __name__ == "__main__":
    unittest.main()
