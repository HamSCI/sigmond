"""scripts/docs-code-links.py: which pages name what, on small made-up repos."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("docs_code_links", REPO / "scripts" / "docs-code-links.py")
dcl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dcl)


@pytest.fixture(scope="module")
def commands():
    return dcl.Commands(REPO)


class Checkout:
    def __init__(self, root):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t",
                        "-c", "user.email=t@example.org", *args],
                       check=True, capture_output=True)

    def commit(self, **files):
        for name, text in files.pop("files", files).items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "x", "--no-verify")
        return dcl.Repo(self.root)


@pytest.fixture
def co(tmp_path):
    return Checkout(tmp_path / "repo")


def _check(repo, commands, workspace=None):
    return dcl.check(repo, commands, workspace)


# ---- check

@pytest.mark.parametrize("text,wrong", [
    ("Run `smd log psk-recorder`.", "no such command: smd log"),
    ("```bash\nsudo smd remove x\n```", "no such command: smd remove"),
    ("Run `smd restart --nonsense`.", "no such option: smd restart --nonsense"),
    ("Run `smd admin log --files`.", None),
    ("Run `smd restart <name>`.", None),
    ("```text\n$ smd status\n```", None),
    ("smd refuses to run under sudo.", None),              # prose
    ("Run `smd log`. <!-- docs-code: ignore smd log -->", None),
    ("<!-- docs-code: ignore smd log -->\nRun `smd log`.", None),
    ("<!-- docs-code: ignore smd remove -->\nRun `smd log`.", "smd log"),
    ("> **Verified against:** x — `smd log` still worked", None),
])
def test_commands_on_a_page(co, commands, text, wrong):
    bad = _check(co.commit(files={"docs/a.md": text}), commands)
    assert (wrong in bad[0]) if wrong else bad == []


@pytest.mark.parametrize("text,wrong", [
    ("See `lib/gone.py`.", True),
    ("See `lib/here.py`.", False),
    ("See `lib/`.", False),
    ("See `lib/test_*.py` or `lib/<name>.py`.", False),    # names no one file
    ("The lib/database split.", False),                    # two words, not a path
    ("See `hf-timestd/lib/gone.py`.", False),              # another repo's
])
def test_files_on_a_page(co, commands, text, wrong):
    bad = _check(co.commit(files={"docs/a.md": text, "lib/here.py": ""}), commands)
    assert bool(bad) is wrong, bad


def test_history_is_not_checked(co, commands):
    old = "`smd log`"
    repo = co.commit(files={"docs/archive/a.md": old, "docs/superpowers/b.md": old,
                            "CHANGELOG.md": old, "docs/c.md": "fine"})
    assert _check(repo, commands) == []


def test_a_docs_line_must_lead_somewhere(co, commands):
    repo = co.commit(files={
        "docs/a.md": "# A\n\n## What it does\n",
        "lib/ok.py": "# Docs: docs/a.md#what-it-does, docs/a.md\n",
        "lib/ok.sh": "#!/bin/sh\n# Docs: docs/a.md\n",
        "src/ok.c": "/*\n * Docs: docs/a.md#what-it-does\n */\n",
        "lib/heading.py": "# Docs: docs/a.md#gone\n",
        "src/page.c": "// Docs: docs/gone.md\n"})
    bad = _check(repo, commands)
    assert len(bad) == 2
    assert "no such heading: docs/a.md#gone" in bad[0]
    assert "src/page.c:1: Docs: no such page: docs/gone.md" in bad[1]


def test_siblings_settle_units_and_settings(tmp_path, commands):
    ours = Checkout(tmp_path / "ours")
    repo = ours.commit(files={"docs/a.md": "`old-thing.timer` `their@x.service` `THEIR_LEVEL` `OUR_GONE` `lib/theirs.py`",
                              "lib/x.py": ""})
    theirs = Checkout(tmp_path / "theirs")
    theirs.commit(files={"systemd/their@.service": "Environment=THEIR_LEVEL=1\n", "lib/theirs.py": ""})
    # Alone, only a file under one of our own folders can be judged.
    assert [b.split(": ", 1)[1] for b in _check(repo, commands)] == ["no such file: lib/theirs.py"]
    bad = [b.split(": ", 1)[1] for b in _check(repo, commands, tmp_path)]
    assert sorted(bad) == ["no such setting: OUR_GONE", "no such unit: old-thing.timer"]


# ---- affected

def _pages(repo, commands, base="HEAD^"):
    return {p: (why, touched) for p, why, touched in dcl.affected(repo, commands, base)[0]}


def test_a_changed_unit_points_at_the_pages_that_name_it(co, commands):
    co.commit(files={"systemd/tick.timer": "OnCalendar=*:0/2\n",
                     "docs/a.md": "x\n`tick.timer` runs every two minutes",
                     "docs/b.md": "nothing to do with it",
                     "docs/c.md": "`tick.timer`"})
    repo = co.commit(files={"systemd/tick.timer": "OnCalendar=*:0/10\n",
                            "docs/c.md": "`tick.timer`, every ten minutes"})
    pages = _pages(repo, commands)
    assert set(pages) == {"docs/a.md", "docs/c.md"}
    assert pages["docs/a.md"] == (["line 2 names tick.timer, changed in systemd/tick.timer"], False)
    assert pages["docs/c.md"][1] is True                    # changed along with it


def test_a_removed_setting_still_points_at_its_page(co, commands):
    co.commit(files={"lib/x.py": "a = 1\nb = env['KEEP_HOURS']\n", "docs/a.md": "`KEEP_HOURS`"})
    assert set(_pages(co.commit(files={"lib/x.py": "a = 1\n"}), commands)) == {"docs/a.md"}


def test_an_instance_name_matches_its_template(co, commands):
    co.commit(files={"systemd/r@.service": "a\n", "docs/a.md": "`r@AC0G-B4.service` `r@<name>.service`"})
    assert set(_pages(co.commit(files={"systemd/r@.service": "b\n"}), commands)) == {"docs/a.md"}


def test_a_changed_handler_points_at_its_command(co, commands):
    code = "def _cmd_restart_enabled(a):\n    return {}\n\ndef cmd_status(a):\n    return 0\n"
    co.commit(files={"bin/smd": code.format(1), "docs/a.md": "`smd restart all`",
                     "docs/b.md": "`smd status`"})
    pages = _pages(co.commit(files={"bin/smd": code.format(2)}), commands)
    assert set(pages) == {"docs/a.md"}


def test_only_smd_has_handlers_named_after_smd_commands(co, commands):
    code = "def cmd_status(a):\n    return {}\n"
    co.commit(files={"src/cli.py": code.format(1), "docs/a.md": "`smd status`"})
    assert _pages(co.commit(files={"src/cli.py": code.format(2)}), commands) == {}


def test_a_docs_line_points_where_no_name_does(co, commands):
    co.commit(files={"lib/x.py": "# Docs: docs/a.md#b\nv = 1\n", "docs/a.md": "# A\n## B\n"})
    pages = _pages(co.commit(files={"lib/x.py": "# Docs: docs/a.md#b\nv = 2\n"}), commands)
    assert pages["docs/a.md"][0] == ["lib/x.py says `Docs: docs/a.md#b`"]


def test_a_name_on_every_page_points_at_none(co, commands):
    co.commit(files={"install.sh": "a\n", "systemd/t.timer": "a\n",
                     **{f"docs/p{i}.md": "`t.timer`" for i in range(dcl.COMMON + 1)}})
    pages, common = dcl.affected(co.commit(files={"systemd/t.timer": "b\n"}), commands, "HEAD^")
    assert pages == [] and common == [f"t.timer ({dcl.COMMON + 1} pages)"]


def test_a_change_to_tests_alone_points_nowhere(co, commands):
    co.commit(files={"tests/test_x.py": "KEEP_HOURS = 1\n", "docs/a.md": "`KEEP_HOURS`"})
    assert _pages(co.commit(files={"tests/test_x.py": "KEEP_HOURS = 2\n"}), commands) == {}


@pytest.mark.parametrize("record", ["docs/audit/2026-08-12-alignment/x.md", "docs/reviews-2026-12-29/x.md",
                                    "docs/ROOT-CAUSE-2026-08-10.md", "docs/trial-20261230/x.md"])
def test_a_dated_record_is_not_a_page_to_correct(co, commands, record):
    # Rob, 2026-12-29: one dated audit made up 47 of the 102 pages listed in ka9q-python.
    co.commit(files={"systemd/t.timer": "a\n", record: "`t.timer`", "docs/a.md": "`t.timer`"})
    repo = co.commit(files={"systemd/t.timer": "b\n"})
    assert set(_pages(repo, commands)) == {"docs/a.md"}
    assert {d["page"] for d in dcl.links(repo)} == {"docs/a.md"}


# ---- links, and this repo

def test_links_say_which_page_and_which_file(co):
    repo = co.commit(files={"systemd/t.timer": "", "lib/x.py": "# Docs: docs/a.md#b\n",
                            "docs/a.md": "## B\n`t.timer` and `systemd/t.timer`, `lib/x.py`"})
    found = {(d["page"], d["file"], d["how"]) for d in dcl.links(repo)}
    assert found == {("docs/a.md", "systemd/t.timer", "unit"), ("docs/a.md", "lib/x.py", "file"),
                     ("docs/a.md", "lib/x.py", "declared")}


def test_links_reach_a_sibling_repo(tmp_path):
    ours = Checkout(tmp_path / "ours").commit(files={
        "docs/a.md": "`theirs/src/x.py` `their@a.service`\nhttps://github.com/HamSCI/theirs/blob/main/src/y.py `src/x.py`"})
    theirs = Checkout(tmp_path / "theirs").commit(files={
        "src/x.py": "", "src/y.py": "", "systemd/their@.service": ""})
    found = {(d["repo"], d["file"], d["line"]) for d in dcl.links(ours, [theirs])}
    assert found == {("theirs", "src/x.py", 1), ("theirs", "systemd/their@.service", 1),
                     ("theirs", "src/y.py", 2)}
    assert list(dcl.links(ours)) == []


def test_unlinked_lists_programs_no_page_names(co):
    repo = co.commit(files={"bin/named": "", "bin/declared": "# Docs: docs/a.md\n", "bin/alone": "",
                            "systemd/named.service": "", "lib/x.py": "", "docs/a.md": "`bin/named`"})
    assert dcl.unlinked(repo) == ["bin/alone"]


@pytest.mark.parametrize("text", ["`pm-align`", "`sudo pm-align --apply`", "```bash\nsudo pm-align -n\n```", "`pm-align.py`"])
def test_a_program_by_its_installed_name(co, text):
    repo = co.commit(files={"scripts/pm-align.py": "", "docs/a.md": text})
    assert [d["file"] for d in dcl.links(repo)] == ["scripts/pm-align.py"]


def test_this_repos_own_docs_lines_hold(commands):
    repo = dcl.Repo(REPO)
    assert [b for b in dcl.check(repo, None, None) if ": Docs:" in b] == []
    assert sum(d["how"] == "declared" for d in dcl.links(repo)) >= 4


def test_the_command_line(co, capsys):
    co.commit(files={"docs/a.md": "`smd log`", "lib/x.py": ""})
    assert dcl.main(["check", "--repo", str(co.root)]) == 1
    assert "docs/a.md:1: no such command: smd log" in capsys.readouterr().out
    assert dcl.main(["links", "--repo", str(co.root)]) == 0
    assert [json.loads(l) for l in capsys.readouterr().out.splitlines()] == []
