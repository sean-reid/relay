"""Grade the tests a change adds: run them over the base code, then at head, and compare."""

import os
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.deps_source import CommitSource
from relay_controller.deps_types import Prepare
from relay_controller.grade_judge import Seen, judge
from relay_controller.grade_report import Finding, Grade, Grading, RunLine, log_tail
from relay_controller.grade_select import Selection, select
from relay_controller.held_out import read_scanned
from relay_controller.prove_classify import Kind, classify
from relay_controller.prove_recording import Recording
from relay_controller.ran_tests import read_log
from relay_controller.runners import recognise, reporting
from relay_controller.verify import checked
from relay_controller.vet_diffs import Files, lay_files
from relay_controller.workspace import Change, Workspace, WorkspaceError
from relay_domain.acceptance import CheckAdapter, CheckDefinition
from relay_domain.testfiles import (
    ENVIRONMENTS,
    Language,
    Role,
    config_changes,
    has_inline_rust_tests,
    languages_of,
    role,
)

MakeRunner = Callable[[list[str]], CheckRunner]
TAIL_BYTES = 64 << 10
MAX_SOURCE_BYTES = 1 << 20
MODULE = re.compile(r"^module\s+(\S+)", re.MULTILINE)


class GradeError(Exception):
    """The request cannot be graded: a revision that is not there, or tests in several languages."""


@dataclass(frozen=True)
class Changed:
    """What the head changes that the base tree takes: its test files and their support files."""

    tests: list[str]
    files: Files
    findings: list[Finding]
    support: list[str]


def _renames(changes: list[Change], language: Language) -> dict[str, str]:
    """Deleted test files whose exact content is added as a test file elsewhere, by old path."""
    added = {
        c.after: c.path for c in changes if not c.deleted and role(c.path, language) is Role.TEST
    }
    return {
        c.path: added[c.before]
        for c in changes
        if c.deleted and role(c.path, language) is Role.TEST and c.before in added
    }


def _changed(workspace: Workspace, head: str, changes: list[Change], language: Language) -> Changed:
    renamed = _renames(changes, language)
    moved = set(renamed.values())
    found = Changed([], {}, [], [])
    for change in changes:
        parts = {part.lower() for part in PurePosixPath(change.path).parts}
        kind = role(change.path, language)
        if ".." in parts or ".git" in parts:
            if kind is Role.TEST:
                reason = "its path has a .. or .git part, so it is not a path a tree may hold"
                found.findings.append(Finding(change.path, None, Grade.NOT_JUDGED, reason))
            continue
        if change.deleted:
            if change.path in renamed:
                reason = f"renamed to {renamed[change.path]}"
            else:
                reason = "deleted at head"
            if kind is Role.TEST:
                found.findings.append(Finding(change.path, None, Grade.NOT_JUDGED, reason))
            continue
        if kind is None:
            for other in Language:
                if other is not language and role(change.path, other) is Role.TEST:
                    reason = f"a {other.value} test file, and this run grades {language.value}"
                    found.findings.append(Finding(change.path, None, Grade.NOT_JUDGED, reason))
            if change.path.endswith(".rs") and language is Language.RUST:
                text = _text(workspace, head, change.path)
                if text is not None and has_inline_rust_tests(change.path, text):
                    reason = (
                        "its tests are inline in a source file, which the base tree cannot split"
                    )
                    found.findings.append(Finding(change.path, None, Grade.NOT_JUDGED, reason))
            continue
        if change.path in moved:
            found.findings.append(
                Finding(change.path, None, Grade.NOT_JUDGED, "renamed with no change")
            )
            continue
        try:
            data = workspace.blob(head, change.path)
        except WorkspaceError as error:
            if kind is Role.TEST:
                found.findings.append(Finding(change.path, None, Grade.NOT_JUDGED, str(error)))
            continue
        if data is None:
            continue
        found.files[change.path] = (data, change.mode)
        if kind is Role.TEST:
            found.tests.append(change.path)
        else:
            found.support.append(change.path)
    return found


def _text(workspace: Workspace, commit: str, path: str) -> str | None:
    try:
        data = workspace.blob(commit, path, MAX_SOURCE_BYTES)
    except WorkspaceError:
        return None
    return None if data is None else data.decode("utf-8", errors="replace")


def _language(changes: list[Change], asked: Language | None) -> Language | None:
    found = sorted(languages_of([change.path for change in changes]))
    if asked is not None:
        return asked
    if len(found) > 1:
        names = ", ".join(language.value for language in found)
        raise GradeError(f"the head changes tests in {names}; pass --language to choose one")
    return found[0] if found else None


def _last(path: Path) -> bytes:
    """The last TAIL_BYTES of a log too long to read whole."""
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - TAIL_BYTES))
        return handle.read()


class Observer:
    """Runs one check over a commit, with the lock that commit holds installed, and sorts it."""

    def __init__(
        self,
        workspace: Workspace,
        definition: CheckDefinition,
        runner: CheckRunner,
        dependencies: Prepare | None,
        logs: Path,
    ) -> None:
        self._workspace = workspace
        self._definition = definition
        self._runner = runner
        self._dependencies = dependencies
        self._logs = logs

    def observe(self, commit: str, where: str, files: Files | None = None) -> tuple[Seen, RunLine]:
        names = [self._definition.environment]
        if self._dependencies is None:
            return self._run(self._runner, commit, where, files)
        source = CommitSource(self._workspace, commit)
        with self._dependencies(source, names) as installed:
            bound = getattr(self._runner, "bound", None)
            runner = bound(installed) if installed and bound else self._runner
            return self._run(runner, commit, where, files)

    def _run(
        self, runner: CheckRunner, commit: str, where: str, files: Files | None
    ) -> tuple[Seen, RunLine]:
        recording = Recording(runner)
        records = checked(
            self._workspace,
            [self._definition],
            commit,
            f"grade-{where}",
            self._logs,
            where,
            recording,
            overlay=None if files is None else lay_files(files),
        )
        record = records[0]
        seen = recording.seen.get(self._definition.id)
        path = self._logs / record.output if record.output else None
        output = read_scanned(path) if path else b""
        verdict = classify(
            self._definition,
            None if seen is None else seen[0],
            record.detail,
            output,
            record.outcome,
        )
        said = "passed" if verdict.kind is Kind.PASSES else verdict.reason
        line = RunLine(
            where,
            verdict.kind,
            verdict.status,
            said,
            0.0 if seen is None else round(seen[1], 2),
        )
        whole = read_log(path) if path else None
        log = whole or b""
        if verdict.kind is Kind.WRONG_REASON and path:
            line = replace(
                line, log_tail=log_tail(log if whole is not None else _last(path)) or None
            )
        return Seen(verdict, log), line


def grade(
    repository: Path,
    base: str,
    head: str,
    argv: tuple[str, ...],
    scratch: Path,
    make_runner: MakeRunner | None = None,
    cache: Path | None = None,
    language: Language | None = None,
    timeout_seconds: int = 900,
    say: Callable[[str], None] = lambda text: None,
    environment: str | None = None,
) -> Grading:
    """Grade the test files `head` adds or changes since its merge base with `base`.

    Everything is built under `scratch`; nothing is written to `repository`. `make_runner` is
    asked for the runner of the sandbox environments the runs need, and only when a run is. With
    `cache`, the lock each commit holds is installed first, as a worker does, and a lock that
    cannot be used raises DependencyError."""
    workspace = Workspace(scratch / "work", datetime.now(UTC))
    try:
        workspace.borrow(repository)
        base_commit = workspace.resolve(repository, base)
        head_commit = workspace.resolve(repository, head)
        merge_base = workspace.merge_base(base_commit, head_commit)
    except WorkspaceError as error:
        raise GradeError(str(error)) from error
    if merge_base is None:
        raise GradeError(f"{base} and {head} share no history")
    changes = list(workspace.changes(merge_base, head_commit))
    chosen = _language(changes, language)
    grading = Grading(
        str(repository), base_commit, head_commit, merge_base, chosen and chosen.value
    )
    if chosen is None:
        return grading
    changed = _changed(workspace, head_commit, changes, chosen)
    grading.findings.extend(changed.findings)
    if not changed.tests:
        return grading
    definition = CheckDefinition(
        id="grade",
        adapter=CheckAdapter.COMMAND,
        version=1,
        environment=environment or ENVIRONMENTS[chosen],
        argv=argv,
        timeout_seconds=timeout_seconds,
    )
    definition = definition.model_copy(update={"argv": reporting(definition)})
    grading.argv = definition.argv
    if definition.environment != ENVIRONMENTS[chosen] and chosen is not Language.PYTHON:
        grading.notes.append(
            f"{definition.environment} is not {ENVIRONMENTS[chosen]}, so {chosen.value} test "
            "names are not read and each file is graded by its run"
        )
    grading.environment = definition.environment
    runner = (make_runner or (lambda _: LOCAL))([definition.environment])
    grading.runner = "container" if getattr(runner, "isolated", False) else "local"
    prepare = getattr(runner, "prepare", None)
    dependencies = None if prepare is None or cache is None else prepare(cache, say)
    observer = Observer(workspace, definition, runner, dependencies, scratch / "logs")
    at_base, base_line = observer.observe(merge_base, "base", changed.files)
    at_head, head_line = observer.observe(head_commit, "head")
    grading.runs = [base_line, head_line]
    manifest = _text(workspace, head_commit, "go.mod")
    module = MODULE.search(manifest) if manifest else None
    selections: dict[str, Selection | None] = {}
    for path in changed.tests:
        now = _text(workspace, head_commit, path)
        then = _text(workspace, merge_base, path)
        picked = None if now is None else select(chosen, then, now)
        selections[path] = picked
        if picked is None and chosen in (Language.PYTHON, Language.GO):
            grading.notes.append(
                f"{path} is graded in full: it has a class or syntax the test selector cannot read"
            )
        elif picked is not None and picked.shell_changed and picked.changed:
            grading.notes.append(
                f"{path} changed module-level code beside its tests, so a test that uses it and "
                "was not edited is not graded"
            )

    def plain() -> Seen:
        seen, line = observer.observe(merge_base, "unchanged base")
        grading.runs.append(line)
        return seen

    judged = judge(
        recognise(definition),
        changed.tests,
        selections,
        module and module[1],
        at_base,
        at_head,
        plain,
    )
    grading.findings.extend(judged.findings)
    grading.untouched = judged.untouched
    grading.support = changed.support
    configs = config_changes([change.path for change in changes])
    if configs:
        grading.notes.append(
            f"the head changed {', '.join(configs[:5])}, which can stop a test loading at base"
        )
    grading.findings.sort(key=lambda item: (item.path, item.test or ""))
    return grading
