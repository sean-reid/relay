"""Sets what the base run and the head run say about each changed test against each other."""

import posixpath
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from relay_controller.grade_report import Finding, Grade
from relay_controller.grade_select import Selection
from relay_controller.prove_classify import Kind, Verdict
from relay_controller.ran_tests import (
    go_outcomes,
    pytest_collection_errors,
    pytest_outcomes,
    pytest_report,
)
from relay_controller.runners import Runner

PYTEST_PASSED = "PASSED"
PYTEST_FAILED = ("FAILED", "ERROR")
GO_PASS = "PASS"
GO_FAIL = "FAIL"
INCONSISTENT = "the report disagrees with itself, so no result is trusted"
NO_CHANGED_TEST = (
    "the file changed but no test in it did; a module-level constant, fixture, helper or import "
    "did, and the tests that use it are not judged"
)


@dataclass(frozen=True)
class Seen:
    """One run: how prove's classifier sorted it, and the log it wrote."""

    verdict: Verdict
    log: bytes


@dataclass
class Judged:
    findings: list[Finding] = field(default_factory=list)
    untouched: int = 0


Plain = Callable[[], Seen]


def _absent(base: Seen) -> str:
    return "the base run timed out" if base.verdict.timed_out else "no result at base"


def _by_run(path: str, base: Seen, head: Seen, plain: Plain) -> Finding:
    """A file judged by its runs alone, where no log names its tests. It is meaningful only when
    the base passes without the head's tests, fails with them, and the head passes."""
    if head.verdict.kind is not Kind.PASSES:
        return Finding(path, None, Grade.FAILS_AT_HEAD, f"head: {head.verdict.reason}")
    found = base.verdict
    if found.timed_out:
        return Finding(path, None, Grade.UNREADABLE, "the base run timed out")
    if found.kind is Kind.PASSES:
        return Finding(path, None, Grade.PASSES_AT_BASE, "the run passes at base")
    if found.environment:
        return Finding(path, None, Grade.UNREADABLE, f"base: {found.reason}")
    if found.unrun:
        return Finding(path, None, Grade.FAILS_TO_LOAD, f"base: {found.reason}")
    if found.kind is not Kind.FAILS:
        return Finding(path, None, Grade.UNREADABLE, f"base: {found.reason}")
    without = plain().verdict
    if without.kind is Kind.PASSES:
        reason = "the base passes without the head's tests and fails with them"
        return Finding(path, None, Grade.MEANINGFUL, reason)
    return Finding(
        path,
        None,
        Grade.UNREADABLE,
        f"the base fails without the head's tests too: {without.reason}",
    )


def _split(
    files: Sequence[str], selections: Mapping[str, Selection | None], out: Judged
) -> list[str]:
    """The files with a test to grade; a file where no test changed is reported and left out."""
    kept = []
    for path in files:
        chosen = selections.get(path)
        if chosen is not None and not chosen.changed:
            out.untouched += chosen.total
            out.findings.append(Finding(path, None, Grade.NOT_JUDGED, NO_CHANGED_TEST))
        else:
            kept.append(path)
    return kept


def _wanted(
    chosen: Selection | None,
    path: str,
    name: str,
    known: Callable[[], Mapping[tuple[str, str], str] | None],
    out: Judged,
) -> bool:
    """Whether the test is one the change added or edited. A case a parametrize list gained is
    new only if the unchanged base has no test of that id."""
    key = name.partition("[")[0]
    if chosen is None or (
        key in chosen.changed and not (key in chosen.decorated_only and name != key)
    ):
        return True
    if key in chosen.decorated_only and name != key:
        found = known()
        if found is None or (path, name) not in found:
            return True
    out.untouched += 1
    return False


def _pytest(
    files: Sequence[str],
    selections: Mapping[str, Selection | None],
    base: Seen,
    head: Seen,
    plain: Plain,
) -> Judged:
    out = Judged()
    files = _split(files, selections, out)
    if not pytest_outcomes(head.log):
        out.findings += [_by_run(path, base, head, plain) for path in files]
        return out
    after = pytest_report(head.log)
    if after is None:
        out.findings += [Finding(path, None, Grade.UNREADABLE, INCONSISTENT) for path in files]
        return out
    before = pytest_report(base.log)
    original: list[Mapping[tuple[str, str], str] | None] = []

    def known() -> Mapping[tuple[str, str], str] | None:
        if not original:
            original.append(pytest_report(plain().log))
        return original[0]

    broken = pytest_collection_errors(base.log)
    unloaded = pytest_collection_errors(head.log)
    for path in files:
        tests = [(name, status) for (group, name), status in after.items() if group == path]
        if not tests:
            if path in unloaded:
                out.findings.append(Finding(path, None, Grade.FAILS_AT_HEAD, "did not collect"))
            else:
                reason = "no test of the file ran at head"
                out.findings.append(Finding(path, None, Grade.UNREADABLE, reason))
            continue
        chosen = selections.get(path)
        graded = [
            (name, status) for name, status in tests if _wanted(chosen, path, name, known, out)
        ]
        if not graded:
            reason = "none of the changed tests shows a result at head"
            out.findings.append(Finding(path, None, Grade.UNREADABLE, reason))
        for name, status in graded:
            found = _pytest_one(path, name, status, before, path in broken, base)
            out.findings.append(found)
    return out


def _pytest_one(
    path: str,
    name: str,
    status: str,
    before: Mapping[tuple[str, str], str] | None,
    unloaded: bool,
    base: Seen,
) -> Finding:
    if status in PYTEST_FAILED:
        return Finding(path, name, Grade.FAILS_AT_HEAD, f"{status.lower()} at head")
    if status != PYTEST_PASSED:
        return Finding(path, name, Grade.UNREADABLE, f"{status.lower()} at head")
    if unloaded:
        return Finding(path, name, Grade.FAILS_TO_LOAD, "the file did not collect at base")
    if before is None:
        reason = "the base run timed out" if base.verdict.timed_out else INCONSISTENT
        return Finding(path, name, Grade.UNREADABLE, reason)
    seen = before.get((path, name))
    if seen == PYTEST_PASSED:
        return Finding(path, name, Grade.PASSES_AT_BASE, "passed at base")
    if seen in PYTEST_FAILED:
        return Finding(path, name, Grade.MEANINGFUL, f"{seen.lower()} at base")
    return Finding(path, name, Grade.UNREADABLE, f"{(seen or _absent(base)).lower()} at base")


def _package(results: Mapping[str, object], directory: str, module: str | None) -> str | None:
    if not directory:
        return module if module in results else None
    for package in results:
        if package == directory or package.endswith(f"/{directory}"):
            return package
    return None


def _go(
    files: Sequence[str],
    selections: Mapping[str, Selection | None],
    module: str | None,
    base: Seen,
    head: Seen,
    plain: Plain,
) -> Judged:
    out = Judged()
    files = _split(files, selections, out)
    after, unbuilt_after, garbled_after = go_outcomes(head.log)
    before, unbuilt_before, garbled_before = go_outcomes(base.log)
    if not after:
        out.findings += [_by_run(path, base, head, plain) for path in files]
        return out
    for path in files:
        package = _package(after, posixpath.dirname(path), module)
        below = _package(before, posixpath.dirname(path), module)
        chosen = selections.get(path)
        if package is None or chosen is None:
            reason = "no test of the package ran at head"
            out.findings.append(Finding(path, None, Grade.UNREADABLE, reason))
            continue
        if package in garbled_after:
            out.findings.append(Finding(path, None, Grade.UNREADABLE, INCONSISTENT))
            continue
        out.untouched += chosen.total - len(chosen.changed)
        for name in sorted(chosen.changed):
            out.findings.append(
                _go_one(
                    path,
                    name,
                    package,
                    below,
                    after,
                    before,
                    unbuilt_after,
                    unbuilt_before,
                    garbled_before,
                    base,
                )
            )
    return out


def _go_one(
    path: str,
    name: str,
    package: str,
    below: str | None,
    after: Mapping[str, Mapping[str, str]],
    before: Mapping[str, Mapping[str, str]],
    unbuilt_after: set[str],
    unbuilt_before: set[str],
    garbled_before: set[str],
    base: Seen,
) -> Finding:
    now = after[package].get(name)
    if package in unbuilt_after:
        return Finding(path, name, Grade.FAILS_AT_HEAD, "the package did not build")
    if now == GO_FAIL:
        return Finding(path, name, Grade.FAILS_AT_HEAD, "failed at head")
    if now != GO_PASS:
        return Finding(path, name, Grade.UNREADABLE, f"{now or 'no result'} at head")
    if below in unbuilt_before:
        return Finding(path, name, Grade.FAILS_TO_LOAD, "the package did not build at base")
    if below is None or below in garbled_before:
        reason = "the base run timed out" if base.verdict.timed_out else INCONSISTENT
        return Finding(path, name, Grade.UNREADABLE, reason)
    then = before[below].get(name)
    if then == GO_PASS:
        return Finding(path, name, Grade.PASSES_AT_BASE, "passed at base")
    if then == GO_FAIL:
        return Finding(path, name, Grade.MEANINGFUL, "failed at base")
    return Finding(path, name, Grade.UNREADABLE, f"{then or _absent(base)} at base")


def judge(
    runner: Runner,
    files: Sequence[str],
    selections: Mapping[str, Selection | None],
    module: str | None,
    base: Seen,
    head: Seen,
    plain: Plain,
) -> Judged:
    """One finding for each changed test where the logs name tests, and for each file where they do
    not. `plain` runs the base with none of the head's tests, which only a file judged by its run
    needs. Tests the change did not touch are counted."""
    match runner:
        case Runner.PYTEST:
            return _pytest(files, selections, base, head, plain)
        case Runner.GO:
            return _go(files, selections, module, base, head, plain)
        case _:
            return Judged([_by_run(path, base, head, plain) for path in files])
