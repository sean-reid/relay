"""The tests a run's own log shows, read per binary or file, to set against the listed names."""

import posixpath
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from relay_controller.expected_files import ExpectedTest
from relay_controller.runners import Runner

MAX_LOG_BYTES = 8 << 20
MAX_LINE_CHARS = 2000
PYTEST_COUNTED = frozenset(["passed", "failed", "skipped", "xfailed", "xpassed", "error", "errors"])
PYTEST_STATUSES = ("PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS")
VITEST_MARKS = tuple(chr(code) for code in (0x2713, 0x2714, 0xD7, 0x2717, 0x2193))
SCRIPT_EXTENSIONS = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx")
FOUND_IN = {
    Runner.GO: "package",
    Runner.CARGO: "test binary",
    Runner.PYTEST: "file",
    Runner.VITEST: "file",
}

PYTEST_COLLECTION_ERROR = re.compile(r"ERROR collecting (\S+\.py)|^ERROR (\S+\.py)(?: - |$)", re.M)
GO_RESULT = re.compile(r"^--- (PASS|FAIL|SKIP): (\w+) ")
GO_RESULT_ANYWHERE = re.compile(r"--- (?:PASS|FAIL|SKIP): \w+ ")
GO_UNBUILT = re.compile(r"\[(?:build|setup) failed\]")

Ran = dict[str, set[str]]


def read_log(path: Path) -> bytes | None:
    """The whole log, or None when it is missing or past the cap, so a cut log is never read as
    a short run."""
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_LOG_BYTES + 1)
    except OSError:
        return None
    return None if len(data) > MAX_LOG_BYTES else data


def _lines(log: bytes) -> Iterable[str]:
    for raw in log.decode("utf-8", errors="replace").splitlines():
        yield raw[:MAX_LINE_CHARS].rstrip("\r")


def _go(log: bytes) -> Ran:
    """`=== RUN` lines of a `-v` run, by the package whose `ok` or `FAIL` line follows them.
    A `=== RUN` that is not at the start of its line means output ran into it, so no name is
    trusted."""
    ran: Ran = defaultdict(set)
    current: set[str] = set()
    for line in _lines(log):
        if "=== RUN" in line and not line.startswith("=== RUN"):
            return {}
        if line.startswith("=== RUN"):
            name = line[7:].strip()
            if name and "/" not in name:
                current.add(name)
            continue
        head, tab, rest = line.partition("\t")
        if tab and head.strip() in ("ok", "FAIL", "?"):
            package = rest.split("\t")[0].split(" ")[0]
            ran[package] |= current
            current = set()
    return ran


def _counted(text: str) -> int | None:
    """The tests a `test result:` line of libtest accounts for."""
    total = 0
    found = False
    for part in text.partition(".")[2].split(";"):
        words = part.split()
        if (
            len(words) >= 2
            and words[0].isdigit()
            and words[1] in ("passed", "failed", "ignored", "measured")
        ):
            total += int(words[0])
            found = True
    return total if found else None


def _cargo(log: bytes) -> Ran:
    """The `test name ... status` lines of each integration binary. A binary whose lines are
    broken by captured output, or whose count disagrees with its `test result:` line, gives no
    names."""
    ran: Ran = defaultdict(set)
    group: str | None = None
    names: list[str] = []
    clean = True

    def close(counted: int | None) -> None:
        if group is not None and clean and (counted is None or counted == len(names)):
            ran[group].update(names)

    for line in _lines(log):
        text = line.strip()
        if text.startswith("Running "):
            close(None)
            words = text[8:].split(" ")
            group = None if words[0] == "unittests" else words[0]
            names, clean = [], True
        elif text.startswith("Doc-tests"):
            close(None)
            group, names, clean = None, [], True
        elif text.startswith("test result:"):
            close(_counted(text))
            group = None
        elif group is not None and text.startswith("test ") and " ... " in text:
            ended = text.endswith((" ok", " FAILED")) or " ignored" in text.rpartition(" ... ")[2]
            clean = clean and ended and line.startswith("test ")
            names.append(text[5 : text.index(" ... ")].removesuffix(" - should panic"))
        elif group is not None and "test " in line and " ... " in line:
            clean = False
    close(None)
    return ran


def _result_start(line: str) -> int:
    """Where the status word starts in a verbose pytest line, or -1. A skip may carry a reason
    in parentheses after it."""
    found = -1
    for status in PYTEST_STATUSES:
        at = line.rfind(f" {status}")
        rest = line[at + len(status) + 1 :] if at > 0 else "-"
        if rest == "" or rest.startswith(" ("):
            found = max(found, at)
    return found


def _summary(lines: Sequence[str]) -> int | None:
    """The number of tests pytest's closing line accounts for."""
    for line in reversed(lines):
        text = line.strip().strip("=").strip()
        counts, separator, seconds = text.rpartition(" in ")
        if separator and seconds.split()[:1] and seconds.split()[0].endswith("s"):
            total = 0
            for part in counts.split(","):
                words = part.split()
                if len(words) == 2 and words[0].isdigit() and words[1] in PYTEST_COUNTED:
                    total += int(words[0])
            return total
    return None


def pytest_outcomes(log: bytes) -> list[tuple[str, str, str]]:
    """The file, the test name with its parameters, and the status word of each result line of a
    verbose run."""
    found: list[tuple[str, str, str]] = []
    for line in _lines(log):
        head = line.rstrip()
        if head.endswith("%]") and "[" in head:
            head = head[: head.rindex("[")].rstrip()
        at = _result_start(head)
        group, separator, name = head[:at].partition("::")
        if at > 0 and separator and group.endswith(".py") and " " not in group:
            found.append((group, name, head[at:].split()[0]))
    return found


def pytest_collection_errors(log: bytes) -> set[str]:
    """The files pytest could not collect: import errors and syntax errors at collection."""
    return {
        match[1] or match[2]
        for match in PYTEST_COLLECTION_ERROR.finditer(log.decode("utf-8", errors="replace"))
    }


def pytest_report(log: bytes) -> dict[tuple[str, str], str] | None:
    """The status of each test of a verbose run by file and name, or None when the log cannot be
    trusted: a test has two statuses other than a pass and a later teardown error, or the result lines and the collection errors do not add up
    to the count of pytest's closing line, as when a test prints a result line of its own."""
    found: dict[tuple[str, str], str] = {}
    outcomes = pytest_outcomes(log)
    for group, name, status in outcomes:
        key = (group, name)
        if key in found and (found[key], status) != ("PASSED", "ERROR"):
            return None
        found[key] = status
    expected = _summary(list(_lines(log)))
    if expected is None or expected != len(outcomes) + len(pytest_collection_errors(log)):
        return None
    return found


def _pytest(log: bytes) -> Ran:
    """The result lines of a verbose run. When their number is not the number pytest's closing
    line accounts for, output such as `-s` hid some, and no name is trusted."""
    ran: Ran = defaultdict(set)
    found = pytest_outcomes(log)
    for group, name, _ in found:
        ran[group].add(name.partition("[")[0])
    return ran if _summary(list(_lines(log))) == len(found) else {}


def go_outcomes(log: bytes) -> tuple[dict[str, dict[str, str]], set[str], set[str]]:
    """For each package of a `go test -v` run, the status of each top-level test, the packages
    that did not build, and the packages whose lines disagree: a result with no `=== RUN` line
    before it, a test run or reported twice, or a result line that does not start its line."""
    results: dict[str, dict[str, str]] = {}
    unbuilt: set[str] = set()
    garbled: set[str] = set()
    current: dict[str, str] = {}
    ran: list[str] = []
    reported: list[str] = []
    for line in _lines(log):
        done = GO_RESULT.match(line)
        if not done and GO_RESULT_ANYWHERE.search(line):
            reported.append("")
        if done:
            current[done[2]] = done[1]
            reported.append(done[2])
            continue
        if line.startswith("=== RUN"):
            name = line[7:].strip()
            if name and "/" not in name:
                ran.append(name)
            continue
        head, tab, rest = line.partition("\t")
        if tab and head.strip() in ("ok", "FAIL"):
            package = rest.split("\t")[0].split(" ")[0]
            if GO_UNBUILT.search(rest):
                unbuilt.add(package)
            elif sorted(ran) != sorted(reported) or len(set(reported)) != len(reported):
                garbled.add(package)
            results.setdefault(package, {}).update(current)
            current, ran, reported = {}, [], []
    return results, unbuilt, garbled


def _vitest(log: bytes) -> Ran:
    """Verbose lines, each name both whole and without a trailing duration, since a title may
    itself end in something that reads as one."""
    ran: Ran = defaultdict(set)
    for line in _lines(log):
        text = line.strip()
        if not text.startswith(VITEST_MARKS):
            continue
        group, separator, name = text[1:].strip().partition(" > ")
        if not separator or not group.endswith(SCRIPT_EXTENSIONS) or posixpath.isabs(group):
            continue
        name = name.removesuffix(" [skipped]").strip()
        ran[group].add(name)
        words = name.rsplit(" ", 1)
        if len(words) == 2 and words[1][:1].isdigit() and words[1].endswith("s"):
            ran[group].add(words[0])
    return ran


READERS: dict[Runner, Callable[[bytes], Ran]] = {
    Runner.GO: _go,
    Runner.CARGO: _cargo,
    Runner.PYTEST: _pytest,
    Runner.VITEST: _vitest,
}


def unseen(runner: Runner, expected: Sequence[ExpectedTest], log: bytes) -> list[ExpectedTest]:
    """The listed tests the log shows no result for, in a binary or file where it shows a
    result for others. Where no test is named, as in a run that did not build, in a quiet run,
    or in a runner whose log gives no names per file, nothing is returned."""
    read = READERS.get(runner)
    if read is None:
        return []
    ran = read(log)
    return [test for test in expected if ran.get(test.group) and test.name not in ran[test.group]]


def caution(runner: Runner, missing: Sequence[ExpectedTest], listed: int) -> str | None:
    if not missing:
        return None
    shown = ", ".join(f"{test.name} in {test.group}" for test in missing[:3])
    more = f" and {len(missing) - 3} more" if len(missing) > 3 else ""
    return (
        f"{len(missing)} of {listed} listed tests show no result in the run, though others in "
        f"the same {FOUND_IN[runner]} do: {shown}{more}"
    )
