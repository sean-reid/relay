"""Sets what the base run and the head run say about each changed test file against each other."""

import posixpath
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from relay_controller.grade_report import Finding, Grade
from relay_controller.prove_classify import Kind, Verdict
from relay_controller.ran_tests import go_outcomes, pytest_collection_errors, pytest_outcomes
from relay_controller.runners import Runner
from relay_controller.testfiles import go_test_names

PYTEST_PASSED = "PASSED"
PYTEST_FAILED = ("FAILED", "ERROR")
GO_PASS = "PASS"
GO_FAIL = "FAIL"


@dataclass(frozen=True)
class Seen:
    """One run: how prove's classifier sorted it, and the log it wrote."""

    verdict: Verdict
    log: bytes


def _by_run(path: str, base: Seen, head: Seen) -> Finding:
    """A file judged by its run alone, where the log names no test of it."""
    if head.verdict.kind is not Kind.PASSES:
        return Finding(path, None, Grade.FAILS_AT_HEAD, f"head: {head.verdict.reason}")
    found = base.verdict
    if found.kind is Kind.PASSES:
        return Finding(path, None, Grade.PASSES_AT_BASE, "the run passes at base")
    if found.kind is Kind.FAILS:
        return Finding(path, None, Grade.MEANINGFUL, f"base: {found.reason}")
    if found.unrun:
        return Finding(path, None, Grade.MEANINGFUL, f"base: {found.reason}", weak=True)
    return Finding(path, None, Grade.UNREADABLE, f"base: {found.reason}")


def _pytest(files: Sequence[str], base: Seen, head: Seen) -> list[Finding]:
    after = pytest_outcomes(head.log)
    before = {(group, name): status for group, name, status in pytest_outcomes(base.log)}
    broken = pytest_collection_errors(base.log)
    found: list[Finding] = []
    for path in files:
        tests = [(name, status) for group, name, status in after if group == path]
        if not tests:
            found.append(_by_run(path, base, head))
        for name, status in tests:
            seen = before.get((path, name))
            if status in PYTEST_FAILED:
                grade, why = Grade.FAILS_AT_HEAD, f"{status.lower()} at head"
            elif status != PYTEST_PASSED:
                grade, why = Grade.UNREADABLE, f"{status.lower()} at head"
            elif seen == PYTEST_PASSED:
                grade, why = Grade.PASSES_AT_BASE, "passed at base"
            elif seen in PYTEST_FAILED:
                found.append(Finding(path, name, Grade.MEANINGFUL, f"{seen.lower()} at base"))
                continue
            elif seen is None and path in broken:
                found.append(
                    Finding(path, name, Grade.MEANINGFUL, "the file did not collect", weak=True)
                )
                continue
            else:
                grade, why = Grade.UNREADABLE, f"{(seen or 'no result').lower()} at base"
            found.append(Finding(path, name, grade, why))
    return found


def _package(results: Mapping[str, object], directory: str, module: str | None) -> str | None:
    if not directory:
        return module if module in results else None
    for package in results:
        if package == directory or package.endswith(f"/{directory}"):
            return package
    return None


def _go(
    files: Sequence[str], sources: Mapping[str, str], module: str | None, base: Seen, head: Seen
) -> list[Finding]:
    after, unbuilt_after = go_outcomes(head.log)
    before, unbuilt_before = go_outcomes(base.log)
    found: list[Finding] = []
    for path in files:
        directory = posixpath.dirname(path)
        names = go_test_names(sources.get(path, ""))
        package = _package(after, directory, module)
        if not names or package is None:
            found.append(_by_run(path, base, head))
            continue
        below = _package(before, directory, module)
        for name in names:
            now = after.get(package, {}).get(name)
            then = before.get(below, {}).get(name) if below else None
            if now is None and package in unbuilt_after:
                found.append(Finding(path, name, Grade.FAILS_AT_HEAD, "the package did not build"))
            elif now == GO_FAIL:
                found.append(Finding(path, name, Grade.FAILS_AT_HEAD, "failed at head"))
            elif now != GO_PASS:
                found.append(Finding(path, name, Grade.UNREADABLE, f"{now or 'no result'} at head"))
            elif then == GO_PASS:
                found.append(Finding(path, name, Grade.PASSES_AT_BASE, "passed at base"))
            elif then == GO_FAIL:
                found.append(Finding(path, name, Grade.MEANINGFUL, "failed at base"))
            elif then is None and below in unbuilt_before:
                found.append(
                    Finding(path, name, Grade.MEANINGFUL, "the package did not build", weak=True)
                )
            else:
                found.append(
                    Finding(path, name, Grade.UNREADABLE, f"{then or 'no result'} at base")
                )
    return found


def judge(
    runner: Runner,
    files: Sequence[str],
    sources: Mapping[str, str],
    module: str | None,
    base: Seen,
    head: Seen,
) -> list[Finding]:
    """One finding for each test of the changed test files `files` where the logs name tests, and
    for each file where they do not."""
    match runner:
        case Runner.PYTEST:
            return _pytest(files, base, head)
        case Runner.GO:
            return _go(files, sources, module, base, head)
        case _:
            return [_by_run(path, base, head) for path in files]
