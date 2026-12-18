"""Trivial wrong implementations of a task's writable Python files, laid over the pinned tree."""

import ast
import posixpath
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.held_out import HeldOutFiles, held_paths, read_scanned
from relay_controller.prove_classify import Kind, Verdict, classify
from relay_controller.prove_recording import Recording
from relay_controller.verify import checked
from relay_controller.workspace import Workspace, WorkspaceError
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.identifiers import glob_covers, is_reserved, may_write
from relay_domain.manifest import Task
from relay_domain.proof import Rejects
from relay_domain.tasks import CheckRecord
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
OTHER_CODE = frozenset(
    [
        ".go",
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".rb",
        ".php",
        ".swift",
        ".sh",
    ]
)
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


def _other_dunder(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    name = function.name
    return name != "__init__" and name.startswith("__") and name.endswith("__")


def _generates(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(isinstance(item, ast.Yield | ast.YieldFrom) for item in ast.walk(function))


class _Rewrite(ast.NodeTransformer):
    """Replaces the body of every function with one statement, built by `make`."""

    def __init__(self, make: Callable[[ast.FunctionDef | ast.AsyncFunctionDef], ast.stmt]) -> None:
        self._make = make

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.AST:
        if not _generates(node) and not _other_dunder(node):
            node.body = [self._make(node)]
        return node

    visit_FunctionDef = _function  # noqa: N815
    visit_AsyncFunctionDef = _function  # noqa: N815


def _body(fake: str) -> Callable[[ast.FunctionDef | ast.AsyncFunctionDef], ast.stmt]:
    if fake == UNIMPLEMENTED:
        return lambda _: ast.Raise(ast.Name("NotImplementedError", ast.Load()), None)
    if fake == IDENTITY:
        value: Callable[[ast.FunctionDef | ast.AsyncFunctionDef], ast.expr] = _first_argument
    else:
        constant = ast.parse(dict(CONSTANTS)[fake], mode="eval").body
        value = lambda _: constant  # noqa: E731
    return lambda node: ast.Return(ast.Constant(None) if node.name == "__init__" else value(node))


def rewritten(source: str, fake: str) -> str:
    """`source` with `fake` applied. Raises SyntaxError, ValueError or RecursionError when the
    source cannot be read as Python."""
    if fake == EMPTY:
        return ""
    tree = _Rewrite(_body(fake)).visit(ast.parse(source))
    return ast.unparse(ast.fix_missing_locations(tree)) + "\n"


TEST_DIRECTORIES = frozenset({"tests", "test", "testing"})


def _is_test(path: str) -> bool:
    name = posixpath.basename(path)
    return (
        name == "conftest.py"
        or name.startswith("test_")
        or name.endswith("_test.py")
        or any(part in TEST_DIRECTORIES for part in path.split("/")[:-1])
    )


def _named(path: str, argv: Sequence[str]) -> bool:
    """Whether a part of `argv` is `path` or a directory above it."""
    for part in argv:
        found = posixpath.normpath(part)
        if found != "." and (path == found or path.startswith(found + "/")):
            return True
    return False


def targets(
    task: Task,
    definitions: Sequence[CheckDefinition],
    failing: Sequence[CheckDefinition],
    tracked: Sequence[str],
    held_out: HeldOutFiles,
) -> list[str]:
    """The files of the pinned commit that the task may write and that are no test: nothing a
    check protects or holds out, nothing in a tests, test or testing directory, and no file or
    directory a failing check names in its command."""
    protected = [pattern for item in definitions for pattern in item.protected_paths]
    return [
        path
        for path in tracked
        if may_write(task.writable_paths, path)
        and not is_reserved(path)
        and not _is_test(path)
        and not any(_named(path, item.argv) for item in failing)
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
    failing: Sequence[CheckDefinition],
    tracked: Sequence[str],
    held_out: HeldOutFiles,
) -> Mapping[str, str] | Skipped:
    """The Python files fakes can replace, by path, or why there are none."""
    writable = targets(task, definitions, failing, tracked, held_out)
    if not writable:
        return Skipped(
            "fakes skipped: no file the task may write, other than tests, exists at the pinned commit"
        )
    python = [path for path in writable if path.endswith(".py")]
    foreign = [path for path in writable if posixpath.splitext(path)[1] in OTHER_CODE]
    if not python or foreign:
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


def _verdicts(
    items: Sequence[CheckDefinition], records: Sequence[CheckRecord], logs: Path, seen: Recording
) -> dict[str, Verdict]:
    """How each check that ran fared, as the proof itself would sort it. A check whose run was
    not completed or not concluded is left out: the fake was not tried on it."""
    found: dict[str, Verdict] = {}
    for item, record in zip(items, records, strict=True):
        if record.outcome in (CheckOutcome.ENVIRONMENT_ERROR, CheckOutcome.INCONCLUSIVE):
            continue
        ran = seen.seen.get(item.id)
        output = read_scanned(logs / record.output) if record.output else b""
        found[item.id] = classify(
            item, None if ran is None else ran[0], record.detail, output, record.outcome
        )
    return found


def verdict_overlay(
    workspace: Workspace,
    commit: str,
    checks: Sequence[CheckDefinition],
    held_out: HeldOutFiles,
    runner: CheckRunner,
    logs: Path,
    name: str,
    evidence: str,
    lay: Overlay,
    touched: tuple[str, ...] | None = None,
) -> dict[str, Verdict]:
    """How each of `checks` fared on a tree of `commit` with `lay` applied, in `runner`, sorted
    by the proof's own classifier. A check that did not conclude is left out. `touched` is the
    paths the task may write that `lay` changed."""
    recording = Recording(runner)
    records = checked(
        workspace,
        checks,
        commit,
        name,
        logs,
        evidence,
        recording,
        held_out,
        overlay=lay,
        touched=touched,
    )
    return _verdicts(checks, records, logs, recording)


def tally_overlay(
    workspace: Workspace,
    commit: str,
    checks: Sequence[CheckDefinition],
    held_out: HeldOutFiles,
    runner: CheckRunner,
    logs: Path,
    name: str,
    evidence: str,
    lay: Overlay,
) -> dict[str, Kind]:
    """The kind of each verdict `verdict_overlay` gives."""
    found = verdict_overlay(workspace, commit, checks, held_out, runner, logs, name, evidence, lay)
    return {check: verdict.kind for check, verdict in found.items()}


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
    """For each of `failing`, how it fared against each fake of the task's writable files: a run
    in the same runner as the proof's, sorted by the proof's own classifier, on a tree with the
    fake laid over. Only a test failure counts as rejecting a fake."""
    files = sources(workspace, commit, task, definitions, failing, tracked, held_out)
    if isinstance(files, Skipped) or not failing:
        return files if isinstance(files, Skipped) else {}
    tally: dict[str, dict[Kind, list[str]]] = {item.id: {} for item in failing}
    for number, fake in enumerate(FAKES):
        kinds = tally_overlay(
            workspace,
            commit,
            failing,
            held_out,
            runner,
            logs,
            f"prove-{task.id}-fake{number}",
            f"{task.id}-fakes/{number}",
            overlay(files, fake),
        )
        for check, kind in kinds.items():
            tally[check].setdefault(kind, []).append(fake)
    return {
        check: Rejects(
            rejected=len(by.get(Kind.FAILS, ())),
            errored=len(by.get(Kind.WRONG_REASON, ())) + len(by.get(Kind.NOT_EXECUTED, ())),
            not_run=len(FAKES) - sum(len(names) for names in by.values()),
            total=len(FAKES),
            accepted=tuple(by.get(Kind.PASSES, ())),
        )
        for check, by in tally.items()
    }
