#!/usr/bin/env python3
"""docs-code-links — connect pages to the code they describe, by the names both use.

    docs-code-links.py check    [--workspace DIR]     names a page uses that don't exist
    docs-code-links.py affected [--base REF]          pages to reread after a code change
    docs-code-links.py links    [--workspace DIR]     every link found, as JSON lines
    docs-code-links.py unlinked                       programs no page names

A page names commands (`smd restart`), files, systemd units, settings and paths.
The code names the same things.  Matching them needs no language model and works
alike for Python, bash, C and unit files.

Where names can't show the connection, the code says it, in a comment anywhere
in the file (a page, with a heading if you like; several, with commas):

    # Docs: docs/operator/troubleshooting.md#uploads-pending-and-growing

`check` tests that the page and the heading exist.  `affected` lists such a page
whenever that file changes.

What `check` can't see: a sentence that is false though every name in it is
real.  `affected` exists for those; somebody must read the pages it lists.
Dated records (a date in the file or folder name) are left out everywhere.

`check` reports on commands, `Docs:` lines and this repo's own file paths.  With
--workspace (a folder of sibling checkouts) it also reports units and settings
found in none of them, and accepts a file that one of them holds.

A page may name something on purpose that isn't here: a retired command, or an
example.  Say so on the line, or on the line above it, in a comment readers
don't see:

    <!-- docs-code: ignore smd log -->

Exit: check 1 when it found something, affected and links 0; 2 on a bad call.
Standard library only.
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path
from typing import Iterator, NamedTuple

HERE = Path(__file__).resolve().parent
SIGMOND = HERE.parent

_spec = importlib.util.spec_from_file_location("docs_linkcheck", HERE / "docs-linkcheck.py")
linkcheck = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(linkcheck)

SKIP_PARTS = {"archive", "superpowers", "node_modules", "venv", ".venv", "tasks",
              "vendor", "dev-history", "graphify-out"}
# A dated page, or one in a dated folder, records what was true that day.  Nobody
# should correct it to match later code.
DATED_RE = re.compile(r"(?<!\d)20\d\d(-?)[01]\d\1[0-3]\d(?!\d)")
UNIT_RE = re.compile(r"\b([a-z][\w.-]*@?(?:[\w%<>-]*)\.(?:service|timer|socket|target))\b")
SETTING_RE = re.compile(r"(?<![\w/$])([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)(?![\w])")
ABS_RE = re.compile(r"(?<![\w.~])(/(?:etc|var/lib|run|usr/local|opt)/[\w./@-]*[\w@-])")
FLAG_RE = re.compile(r"(?<![\w-])(--[a-z][a-z-]+[a-z])\b")
SMD_RE = re.compile(r"`(?:sudo )?smd ([^`|#;&\n]+)")
SMD_FENCED_RE = re.compile(r"^\s*(?:\$ )?(?:sudo )?smd ([^|#;&\n]+)")
DOCS_RE = re.compile(r"^\s*(?:#|//|\*|--|<!--|\")?\s*Docs:\s+([^\s,]+\.md[^\s,]*(?:,\s*[^\s,]+\.md[^\s,]*)*)")
IGNORE_RE = re.compile(r"<!--\s*docs-code:\s*ignore\s+(.+?)\s*-->")
# A name on more pages than this says nothing about any one of them.
COMMON = 12


class Use(NamedTuple):
    line: int
    kind: str       # command, flag, file, unit, setting, path
    name: str


def git(root: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"docs-code-links: git {args[0]}: {r.stderr.strip()}")
    return r.stdout


def tracked(root: Path) -> list[str]:
    return git(root, "ls-files").splitlines()


def is_page(rel: str) -> bool:
    p = Path(rel)
    return (p.suffix == ".md" and not SKIP_PARTS & set(p.parts)
            and not DATED_RE.search(rel) and p.name != "CHANGELOG.md" and (p.parts[0] == "docs" or len(p.parts) == 1))


def is_code(rel: str) -> bool:
    p = Path(rel)
    return p.suffix != ".md" and p.parts[0] != "tests" and not SKIP_PARTS & set(p.parts)


def read(root: Path, rel: str) -> str:
    try:
        return (root / rel).read_text(errors="replace")
    except (OSError, IsADirectoryError):
        return ""


# ---------------------------------------------------------------- commands

class Commands:
    """smd's own command tree, taken from the parser bin/smd builds."""

    def __init__(self, sigmond: Path = SIGMOND):
        os.environ.setdefault("SIGMOND_NO_VENV_REEXEC", "1")
        sys.path.insert(0, str(sigmond / "lib"))
        from sigmond import cli_reference
        self.parser = cli_reference._smd_parser()

    @staticmethod
    def subs(p) -> dict:
        for a in p._actions:
            if isinstance(a, argparse._SubParsersAction):
                return a.choices
        return {}

    @staticmethod
    def flags(p) -> set:
        return {o for a in p._actions for o in a.option_strings}

    def follow(self, text: str) -> tuple[str, list[str], str | None]:
        """(command path, flags used, first word that doesn't exist)."""
        p, path, flags = self.parser, [], []
        for raw in text.split():
            word = raw.strip(".,;:)(\"'*")
            if word.startswith("--"):
                flag = word.split("=")[0]
                if re.fullmatch(r"--[a-z][a-z-]*[a-z]", flag):
                    flags.append(flag)
                    if flag not in self.flags(p) | self.flags(self.parser):
                        return " ".join(path), flags, flag
                continue
            subs = self.subs(p)
            if not subs:
                continue
            if not re.fullmatch(r"[a-z][a-z0-9-]*", word):
                break
            if word not in subs:
                # Prose after a bare `smd`, or a positional before the verb.
                return " ".join(path), flags, " ".join(path + [word])
            p = subs[word]
            path.append(word)
        return " ".join(path), flags, None

    def verbs(self) -> set[str]:
        top = self.subs(self.parser)
        out = set(top)
        for name, p in top.items():
            out |= {f"{name} {s}" for s in self.subs(p)}
        return out


# ---------------------------------------------------------------- pages

def page_uses(text: str, files: set[str], names: dict[str, str]) -> Iterator[Use]:
    """Every checkable name on a page.  `files` holds this repo's paths, `names`
    the programs in it (basename -> path)."""
    tops = {f.split("/")[0] for f in files if "/" in f} - {"docs"}
    # A name cut short by a wildcard or a <placeholder> names no one file.
    path_re = re.compile(r"(?<![\w/.-])((?:%s)/[\w./@-]*[\w@])(?![\w@/-]*[*<{$\[])"
                         % "|".join(map(re.escape, sorted(tops)))) if tops else None
    fenced = False
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip("> ").startswith("```"):
            fenced = not fenced
            continue
        if line.startswith("> **Verified against:**"):
            continue                    # the page's history, not its advice
        for m in (SMD_FENCED_RE if fenced else SMD_RE).finditer(line):
            yield Use(n, "command", m.group(1).strip())
        for m in UNIT_RE.finditer(line):
            yield Use(n, "unit", m.group(1))
        for m in SETTING_RE.finditer(line):
            yield Use(n, "setting", m.group(1))
        for m in ABS_RE.finditer(line):
            yield Use(n, "path", m.group(1))
        for m in path_re.finditer(line) if path_re else ():
            yield Use(n, "file", m.group(1))
        # `pm-align`, `pm-align --apply` and `sudo pm-align` all name the program.
        for m in re.finditer(r"`(?:sudo )?([\w.@-]+)(?=[` ])", line):
            if m.group(1) in names:
                yield Use(n, "file", names[m.group(1)])
        m = re.match(r"\s*(?:\$ )?(?:sudo )?([\w.@-]+)", line) if fenced else None
        if m and m.group(1) in names:
            yield Use(n, "file", names[m.group(1)])


def unit_stem(name: str) -> str:
    """radiod@AC0G-B4.service and radiod@<name>.service are radiod@.service."""
    return re.sub(r"@.*\.(\w+)$", r"@.\1", name)


def ignored(text: str) -> dict[int, set[str]]:
    out: dict[int, set[str]] = defaultdict(set)
    for n, line in enumerate(text.splitlines(), 1):
        for m in IGNORE_RE.finditer(line):
            out[n].add(m.group(1))
            out[n + 1].add(m.group(1))
    return out


def docs_lines(text: str) -> Iterator[tuple[int, str]]:
    for n, line in enumerate(text.splitlines(), 1):
        m = DOCS_RE.match(line)
        if m:
            for target in m.group(1).split(","):
                yield n, target.strip().rstrip("*/->\"")


class Repo:
    def __init__(self, root: Path):
        self.root = root
        everything = tracked(root)
        self.files = set(everything)
        self.dirs = {str(d) for f in everything for d in Path(f).parents} - {"."}
        self.code = [f for f in everything if is_code(f)]
        self.pages = [f for f in everything if is_page(f)]
        self.programs = {Path(f).name: f for f in self.code
                         if Path(f).suffix in ("", ".py", ".sh", ".service", ".timer", ".socket")
                         and (f.split("/")[0] in ("bin", "scripts", "systemd")
                              or Path(f).suffix in (".sh", ".service", ".timer", ".socket"))}
        # Pages say `pm-align` for pm-align.py: an installed program has no ending.
        # `smd restart` is a command, matched as one; it doesn't point at all of bin/smd.
        self.spoken = {n: f for n, f in self.programs.items() if n != "smd"}
        for name, f in self.programs.items():
            if "-" in name and Path(f).suffix in (".py", ".sh"):
                self.spoken.setdefault(Path(f).stem, f)

    def uses(self, page: str) -> list[Use]:
        return list(page_uses(read(self.root, page), self.files, self.spoken))


# ---------------------------------------------------------------- check

def check(repo: Repo, commands: Commands | None, workspace: Path | None) -> list[str]:
    bad = []
    known, elsewhere = None, set()
    if workspace:
        known = set()
        for root in {repo.root, *(p.parent for p in workspace.glob("*/.git"))}:
            for f in tracked(root):
                elsewhere.add(f)
                if not f.endswith((".md", ".json", ".csv", ".lock")):
                    text = read(root, f)
                    known.update(SETTING_RE.findall(text))
                    known.update(unit_stem(u) for u in UNIT_RE.findall(text))
                    if UNIT_RE.fullmatch(Path(f).name):
                        known.add(unit_stem(Path(f).name))
    for page in repo.pages:
        text = read(repo.root, page)
        excused = ignored(text)
        for u in dict.fromkeys(repo.uses(page)):
            missing = None
            if u.kind == "command" and commands:
                path, _, wrong = commands.follow(u.name)
                if wrong:
                    missing = f"smd {wrong}" if not wrong.startswith("-") else f"smd {path} {wrong}"
            elif u.kind == "file":
                name = u.name
                # `server/database` in prose is two words; a file has an
                # extension, or lives in bin/.
                if (name not in repo.files and name not in repo.dirs
                        and name not in elsewhere and ("." in Path(name).name or name.startswith("bin/"))):
                    missing = name
            elif u.kind == "unit" and known is not None and unit_stem(u.name) not in known:
                missing = u.name
            elif u.kind == "setting" and known is not None and u.name not in known:
                missing = u.name
            if missing and missing not in excused.get(u.line, ()):
                what = "option" if missing.split()[-1].startswith("--") else u.kind
                bad.append(f"{page}:{u.line}: no such {what}: {missing}")
    for f in repo.code:
        for n, target in docs_lines(read(repo.root, f)):
            rel, _, anchor = target.partition("#")
            page = repo.root / rel
            if not page.is_file():
                bad.append(f"{f}:{n}: Docs: no such page: {rel}")
            elif anchor and anchor not in linkcheck.anchors_of(page):
                bad.append(f"{f}:{n}: Docs: no such heading: {target}")
    return bad


# ---------------------------------------------------------------- affected

def changed_lines(repo: Repo, base: str) -> dict[str, tuple[set[int], str]]:
    """file -> (new-side line numbers touched, text of all added and removed lines)."""
    out: dict[str, tuple[set[int], list[str]]] = {}
    old = new = None
    at = 0
    diff = git(repo.root, "diff", "--unified=0", "--no-color", "--no-renames",
               "--no-ext-diff", f"{base}...HEAD")
    for line in diff.splitlines():
        if line.startswith("--- "):
            old = line[6:] if line[4:6] == "a/" else None
        elif line.startswith("+++ "):
            new = line[6:] if line[4:6] == "b/" else old
            out[new] = (set(), [])
        elif line.startswith("@@"):
            m = re.search(r"\+(\d+)(?:,(\d+))?", line)
            at, count = int(m.group(1)), int(m.group(2) or 1)
            out[new][0].update(range(at, at + max(count, 1)))
        elif new and line[:1] in "+-" and line[1:]:
            out[new][1].append(line[1:])
    return {f: (lines, "\n".join(text)) for f, (lines, text) in out.items()}


def functions_at(text: str, lines: set[int]) -> set[str]:
    """Names of the Python functions that hold the changed lines."""
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return set()
    return {n.name for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
            and lines & set(range(n.lineno, (n.end_lineno or n.lineno) + 1))}


def verbs_of(function: str, verbs: set[str]) -> set[str]:
    """The commands a handler's name points at: _cmd_restart_enabled -> restart."""
    m = re.match(r"_*cmd_(\w+)$", function)
    if not m:
        return set()
    words = m.group(1).split("_")
    found = set()
    for size in (3, 2, 1):
        name = "-".join(words[:size])
        for verb in verbs:
            if verb.replace(" ", "-") in (name, f"admin-{name}"):
                found.add(verb)
        if found:
            break
    return found


def affected(repo: Repo, commands: Commands | None, base: str):
    """page -> reasons, most telling first; plus the pages the change touched."""
    changes = changed_lines(repo, base)
    # Only smd's own handlers are named after smd's commands.
    verbs = commands.verbs() if commands and "bin/smd" in repo.files else set()
    changed: dict[tuple[str, str], str] = {}        # (kind, name) -> the file that changed
    declared: dict[str, set[str]] = defaultdict(set)
    for f, (lines, text) in changes.items():
        if not is_code(f):
            continue
        changed[("file", f)] = f
        whole = read(repo.root, f)
        for _, target in docs_lines(whole):
            declared[target.partition("#")[0]].add(f"{f} says `Docs: {target}`")
        if UNIT_RE.fullmatch(Path(f).name):     # the unit and its file: one reason
            changed[("unit", unit_stem(Path(f).name))] = f
            del changed[("file", f)]
        for u in UNIT_RE.findall(text):
            changed.setdefault(("unit", unit_stem(u)), f)
        for s in SETTING_RE.findall(text):
            changed.setdefault(("setting", s), f)
        for p in ABS_RE.findall(text):
            changed.setdefault(("path", p), f)
        m = re.fullmatch(r"lib/sigmond/commands/(\w+)\.py", f)
        if m and m.group(1).replace("_", "-") in verbs:
            changed.setdefault(("command", m.group(1).replace("_", "-")), f)
        for fn in functions_at(whole, lines) if verbs else ():
            for v in verbs_of(fn, verbs):
                changed.setdefault(("command", v), f)

    on: dict[tuple[str, str], dict[str, int]] = defaultdict(dict)   # name -> page -> line
    for page in repo.pages:
        for u in repo.uses(page):
            name = u.name
            if u.kind == "unit":
                name = unit_stem(name)
            elif u.kind == "command":
                if not commands:
                    continue
                path = commands.follow(name)[0]
                for part in {path, " ".join(path.split()[:2]), path.split(" ")[0]}:
                    if part:
                        on[("command", part)].setdefault(page, u.line)
                continue
            elif u.kind == "file" and UNIT_RE.fullmatch(Path(name).name):
                on[("unit", unit_stem(Path(name).name))].setdefault(page, u.line)
            on[(u.kind, name)].setdefault(page, u.line)

    found: dict[str, list[tuple[float, str]]] = defaultdict(list)
    common = []
    for key, f in changed.items():
        pages = on.get(key, {})
        # A command's own pages matter however many they are; a file such as
        # bin/smd or a path such as /etc/sigmond appears everywhere.
        if len(pages) > COMMON and key[0] != "command":
            common.append(f"{key[1]} ({len(pages)} pages)")
            continue
        label = f"smd {key[1]}" if key[0] == "command" else key[1]
        for page, line in pages.items():
            found[page].append((1 / len(pages), f"line {line} names {label}, changed in {f}"))
    for page, reasons in declared.items():
        found[page] += [(2.0, r) for r in sorted(reasons)]
    touched = {f for f in changes if is_page(f)}
    order = sorted(found, key=lambda p: (-sum(w for w, _ in found[p]), p))
    return [(p, [r for _, r in sorted(found[p], key=lambda x: (-x[0], x[1]))],
             p in touched) for p in order], common


# ---------------------------------------------------------------- links

def links(repo: Repo, siblings: list[Repo] = ()) -> Iterator[dict]:
    """Page-to-file links.  With siblings, a page may also reach their units, and
    their files when it writes the repo's name first (hf-timestd/src/...)."""
    ours = repo.root.name
    by_unit, by_path = {}, {}
    for r in [*siblings, repo]:                 # our own unit wins a shared name
        for f in r.code:
            if UNIT_RE.fullmatch(Path(f).name):
                by_unit[unit_stem(Path(f).name)] = (r.root.name, f)
            if r is not repo:
                by_path[f"{r.root.name}/{f}"] = (r.root.name, f)
    names = "|".join(re.escape(r.root.name) for r in siblings)
    other_re = re.compile(r"(?<![\w-])((?:%s)/)(?:blob/[^/\s]+/)?([\w./@-]*[\w@])" % names) if names else None
    for page in repo.pages:
        seen = set()

        def link(target, line, how):
            if target and target not in seen:
                seen.add(target)
                yield {"page": page, "line": line, "repo": target[0], "file": target[1], "how": how}

        for u in repo.uses(page):
            if u.kind == "file" and u.name in repo.files:
                yield from link((ours, u.name), u.line, "file")
            elif u.kind == "unit":
                yield from link(by_unit.get(unit_stem(u.name)), u.line, "unit")
        if other_re:
            for n, line in enumerate(read(repo.root, page).splitlines(), 1):
                for m in other_re.finditer(line):
                    yield from link(by_path.get(m.group(1) + m.group(2)), n, "file")
    for f in repo.code:
        for n, target in docs_lines(read(repo.root, f)):
            page, _, anchor = target.partition("#")
            if page in repo.files:
                yield {"page": page, "anchor": anchor, "repo": ours, "file": f, "line": n,
                       "how": "declared"}


def unlinked(repo: Repo) -> list[str]:
    """Programs that no page names and that name no page: where a `Docs:` line,
    or a page, may be missing."""
    linked = {d["file"] for d in links(repo)}
    named = {Path(f).stem for f in linked}
    return [f for f in sorted(repo.programs.values())
            if f not in linked and Path(f).stem not in named]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="docs-code-links.py", description=__doc__.split("\n")[0])
    ap.add_argument("what", choices=["check", "affected", "links", "unlinked"])
    ap.add_argument("--repo", type=Path, default=Path.cwd(), help="the checkout (default: here)")
    ap.add_argument("--workspace", type=Path, help="folder of sibling checkouts (check, links)")
    ap.add_argument("--base", default="origin/main", help="compare with this commit (affected)")
    ap.add_argument("--limit", type=int, default=15, help="pages to list (affected; default 15)")
    a = ap.parse_args(argv)
    repo = Repo(a.repo.resolve())
    if a.what == "links":
        roots = [p.parent for p in sorted(a.workspace.glob("*/.git"))] if a.workspace else []
        siblings = [Repo(r.resolve()) for r in roots if r.resolve() != repo.root]
        for link in links(repo, siblings):
            print(json.dumps(link, sort_keys=True))
        return 0
    if a.what == "unlinked":
        print("\n".join(unlinked(repo)))
        return 0
    commands = Commands()
    if a.what == "check":
        bad = check(repo, commands, a.workspace)
        print("\n".join(bad))
        print(f"docs-code-links: {len(bad)} name(s) not found, {len(repo.pages)} pages read")
        return 1 if bad else 0
    pages, common = affected(repo, commands, a.base)
    unread = [p for p in pages if not p[2]]
    print(f"docs-code-links: {len(pages)} page(s) name what changed since {a.base}; "
          f"{len(pages) - len(unread)} of them changed too")
    for page, reasons, _ in unread[:a.limit]:
        print(f"\n{page}")
        for r in reasons[:3]:
            print(f"  {r}")
        if len(reasons) > 3:
            print(f"  and {len(reasons) - 3} more")
    if len(unread) > a.limit:
        print(f"\nand {len(unread) - a.limit} more pages, less likely: "
              + ", ".join(p for p, _, _ in unread[a.limit:]))
    if common:
        print("\nNamed on too many pages to point at one: " + ", ".join(sorted(common)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
