"""Trivial wrong implementations of a task's writable Python files, laid over the pinned tree."""

import ast
import posixpath
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.held_out import HeldOutFiles, held_paths
from relay_controller.verify import checked
from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.identifiers import glob_covers, is_reserved, may_write
from relay_domain.manifest import Task
from relay_domain.proof import Rejects
from relay_store.gitio import GitError

CONSTANTS = (
    ("every function returns None", "None"),
    ("every function returns 0", "0"),
    ("every function returns an empty string", "''"),
    ("every function returns an empty list", "[]"),
    ("every function returns True", "True"),
    ("every function returns False", "False"),
)
EMPTY = "an empty module"
IDENTITY = "every function returns its first argument"
UNIMPLEMENTED = "every function raises NotImplementedError"
FAKES = (EMPTY, *(name for name, _ in CONSTANTS), IDENTITY, UNIMPLEMENTED)
MAX_SOURCE_BYTES = 1 << 20
IMPLICIT = ("self", "cls")

Overlay = Callable[[Path], None]


@dataclass(frozen=True)
class Skipped:
    """Why a task's fakes were not tried."""

    reason: str


def _first_argument(function: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.expr:
    positional = [*function.args.posonlyargs, *function.args.args]
    named = [item.arg for item in positional if item.arg not in IMPLICIT]
    return ast.Name(named[0], ast.Load()) if named else ast.Constant(None)


class _Rewrite(ast.NodeTransformer):
    """Replaces the body of every function with one statement, built by `make`."""

    def __init__(self, make: Callable[[ast.FunctionDef | ast.AsyncFunctionDef], ast.stmt]) -> None:
        self._make = make

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        node.body = [self._make(node)]
        return node

    visit_FunctionDef = _function  # noqa: N815
    visit_AsyncFunctionDef = _function  # noqa: N815


def _body(fake: str) -> Callable[[ast.FunctionDef | ast.AsyncFunctionDef], ast.stmt]:
    if fake == UNIMPLEMENTED:
        return lambda _: ast.Raise(ast.Name("NotImplementedError", ast.Load()), None)
    if fake == IDENTITY:
        return lambda node: ast.Return(_first_argument(node))
    value = ast.parse(dict(CONSTANTS)[fake], mode="eval").body
    return lambda _: ast.Return(value)


def rewritten(source: str, fake: str) -> str:
    """`source` with `fake` applied. Raises SyntaxError, ValueError or RecursionError when the
    source cannot be read as Python."""
    if fake == EMPTY:
        return ""
    tree = _Rewrite(_body(fake)).visit(ast.parse(source))
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


def targets(
    task: Task,
    definitions: Sequence[CheckDefinition],
    tracked: Sequence[str],
    held_out: HeldOutFiles,
) -> list[str]:
    """The files of the pinned commit that the task may write and no check protects or holds out."""
    protected = [pattern for item in definitions for pattern in item.protected_paths]
    return [
        path
        for path in tracked
        if may_write(task.writable_paths, path)
        and not is_reserved(path)
        and not any(glob_covers(pattern, path) for pattern in protected)
        and not held_paths(held_out, path)
    ]


def _suffixes(paths: Sequence[str]) -> str:
    found = sorted({posixpath.splitext(path)[1] or path for path in paths})
    return ", ".join(found)


def sources(
    workspace: Workspace,
    commit: str,
    task: Task,
    definitions: Sequence[CheckDefinition],
    tracked: Sequence[str],
    held_out: HeldOutFiles,
) -> Mapping[str, str] | Skipped:
    """The Python files fakes can replace, by path, or why there are none."""
    writable = targets(task, definitions, tracked, held_out)
    if not writable:
        return Skipped("fakes skipped: no file the task may write exists at the pinned commit")
    python = [path for path in writable if path.endswith(".py")]
    if not python:
        return Skipped(
            f"fakes skipped: only Python files can be rewritten safely, and the task's "
            f"writable files are {_suffixes(writable)}"
        )
    found: dict[str, str] = {}
    for path in python:
        try:
            data = workspace.blob(commit, path, MAX_SOURCE_BYTES)
            text = (data or b"").decode("utf-8")
            rewritten(text, UNIMPLEMENTED)
        except (
            WorkspaceError,
            GitError,
            UnicodeDecodeError,
            SyntaxError,
            ValueError,
            RecursionError,
        ):
            return Skipped(f"fakes skipped: {path} cannot be read as Python")
        found[path] = text
    return found


def overlay(files: Mapping[str, str], fake: str) -> Overlay:
    """A function that writes `fake` over each of `files` in a tree."""

    def lay(tree: Path) -> None:
        for path, text in files.items():
            (tree / path).write_text(rewritten(text, fake), encoding="utf-8")

    return lay


def tried(
    workspace: Workspace,
    commit: str,
    task: Task,
    failing: Sequence[CheckDefinition],
    definitions: Sequence[CheckDefinition],
    tracked: Sequence[str],
    held_out: HeldOutFiles,
    runner: CheckRunner,
    logs: Path,
) -> dict[str, Rejects] | Skipped:
    """For each of `failing`, how many fakes of the task's writable files it failed with, from a
    run of the check in the same runner as the proof's, on a tree with the fake laid over."""
    files = sources(workspace, commit, task, definitions, tracked, held_out)
    if isinstance(files, Skipped) or not failing:
        return files if isinstance(files, Skipped) else {}
    accepted: dict[str, list[str]] = {item.id: [] for item in failing}
    for number, fake in enumerate(FAKES):
        records = checked(
            workspace,
            failing,
            commit,
            f"prove-{task.id}-fake{number}",
            logs,
            f"{task.id}-fakes/{number}",
            runner,
            held_out,
            overlay=overlay(files, fake),
        )
        for record in records:
            if record.outcome is CheckOutcome.PASSED:
                accepted[record.check_id].append(fake)
    return {
        check: Rejects(rejected=len(FAKES) - len(found), total=len(FAKES), accepted=tuple(found))
        for check, found in accepted.items()
    }
