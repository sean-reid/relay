"""What a check runs or reads in the tree, and whether the worker may rewrite any of it.

The tests are the verifier's: a path is the worker's to change when the task may write it, it is
not reserved, no check protects it, and no check holds it out.
"""

import os
import posixpath
import shlex
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass

from relay_controller.candidate_scan import printable
from relay_controller.held_out import HeldOutFiles, held_paths
from relay_controller.runners import PYTHONS, SHELLS, is_pytest
from relay_controller.verify import tree_path
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.identifiers import glob_covers, is_reserved, may_write
from relay_domain.manifest import Task

RUNNERS = frozenset(
    {"make", "gmake", "npm", "npx", "yarn", "pnpm", "cargo", "go", "gradle", "mvn", "just"}
    | {"tox", "nox", "rake", "ctest", "cmake", "bundle", "dotnet", "swift", "bazel"}
)
INLINE = {"node": "-e", "ruby": "-e", "perl": "-e"}
PYTEST_CONFIG = ("conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini")
PROBES = ("conftest.py", "new.py")
HIDING = frozenset("$`(){}*?[]<>~\\\n")
MOVING = frozenset({"cd", "pushd", "export", "source", ".", "eval", "exec", "env", "set"})


@dataclass(frozen=True)
class Exposure:
    """`exposed` and `unknown` say why a check is weak; `covered` is true when it names tree
    paths and protected patterns cover every one."""

    exposed: str | None = None
    unknown: str | None = None
    covered: bool = False


def _script_words(script: str) -> tuple[list[str], str | None]:
    if HIDING & set(script):
        return [], "its shell script uses syntax that hides what runs"
    lexer = shlex.shlex(script, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    try:
        words = list(lexer)
    except ValueError:
        return [], "its shell script does not parse"
    if MOVING & set(words):
        return [], "its shell script changes directory or environment"
    return words, None


def _words(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """The words a check's command is made of, and why they may not be all that runs."""
    program = os.path.basename(argv[0])
    rest = list(argv[1:])
    if program in SHELLS and "-c" in rest:
        at = rest.index("-c") + 1
        return _script_words(rest[at] if at < len(rest) else "")
    if program in RUNNERS:
        return list(argv), f"{program} reads files its arguments do not name"
    if PYTHONS.fullmatch(program) and "-c" in rest:
        return list(argv), "python runs inline code"
    if program in INLINE and INLINE[program] in rest:
        return list(argv), f"{program} runs inline code"
    return list(argv), None


def _paths(words: Sequence[str]) -> Iterator[str]:
    for index, raw in enumerate(words):
        word = raw
        if word.startswith("-"):
            if "=" not in word:
                continue
            word = word.partition("=")[2]
        word = word.partition("::")[0]
        if not word or word.startswith("/") or (index == 0 and "/" not in raw):
            continue
        found = tree_path(word) if "/" in word else posixpath.normpath(word)
        if found is not None:
            yield found


def _module_path(words: Sequence[str], tracked: Collection[str]) -> list[str]:
    """The file of `python -m NAME` when the tree holds one."""
    found = []
    for at, word in enumerate(words[:-1]):
        if word == "-m":
            base = words[at + 1].replace(".", "/")
            found += [p for p in (f"{base}.py", f"{base}/__main__.py") if p in tracked]
    return found


def _under(path: str, tracked: Collection[str]) -> list[str] | None:
    """The files under `path` and the files a new one could take its name from, for a directory;
    `[path]` for a file; None when the tree has neither."""
    if path in tracked:
        return [path]
    prefix = "" if path == "." else f"{path}/"
    inside = sorted(name for name in tracked if name.startswith(prefix))
    if not inside:
        return None
    return inside + [f"{prefix}{probe}" for probe in PROBES]


def _snapshot_paths(item: CheckDefinition) -> list[str]:
    """The files a snapshot check is judged against: its snapshot files, and its expected diff
    unless the diff is held out."""
    if item.adapter is not CheckAdapter.SNAPSHOT:
        return []
    return [
        *([item.expected_diff] if item.held_out is None and item.expected_diff else []),
        *item.snapshot_files,
    ]


def exposure(
    task: Task,
    item: CheckDefinition,
    protecting: Sequence[CheckDefinition],
    held_out: HeldOutFiles,
    tracked: Collection[str],
) -> Exposure:
    """Whether anything the check runs or reads in the tree is the worker's to rewrite."""
    if not item.argv:
        return Exposure()
    words, unknown = _words(item.argv)
    named = list(_paths(words))
    if is_pytest(item.argv):
        named += [name for name in PYTEST_CONFIG if name in tracked]
    named += _module_path(words, tracked)
    protected = [pattern for other in protecting for pattern in other.protected_paths]
    seen = False
    covered = True
    for path in _snapshot_paths(item):
        if held_paths(held_out, path):
            continue
        seen = True
        pinned = any(glob_covers(pattern, path) for pattern in protected)
        covered = covered and pinned
        if not pinned and may_write(task.writable_paths, path) and not is_reserved(path):
            reason = f"it compares {printable(path)}, which the worker may write"
            return Exposure(reason, unknown, False)
    for path in dict.fromkeys(named):
        if held_paths(held_out, path):
            continue
        files = _under(path, tracked)
        if files is None:
            continue
        seen = True
        for name in files:
            pinned = any(glob_covers(pattern, name) for pattern in protected)
            covered = covered and pinned
            if (
                not pinned
                and may_write(task.writable_paths, name)
                and not is_reserved(name)
                and not held_paths(held_out, name)
            ):
                reason = f"it runs or reads {printable(path)}, which the worker may write"
                return Exposure(reason, unknown, False)
    return Exposure(None, unknown, seen and covered)
