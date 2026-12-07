"""The tests a run's own log shows, read per binary or file, to set against the listed names."""

import posixpath
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from relay_controller.expected_files import ExpectedTest
from relay_controller.runners import Runner

MAX_LOG_BYTES = 8 << 20
MAX_LINE_CHARS = 2000
PYTEST_STATUSES = ("PASSED", "FAILED", "ERROR", "SKIPPED", "XFAIL", "XPASS")
VITEST_MARKS = tuple(chr(code) for code in (0x2713, 0x2714, 0xD7, 0x2717, 0x2193))
SCRIPT_EXTENSIONS = (".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx")
FOUND_IN = {
    Runner.GO: "package",
    Runner.CARGO: "test binary",
    Runner.PYTEST: "file",
    Runner.VITEST: "file",
}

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
    """`=== RUN` lines of a `-v` run, by the package whose `ok` or `FAIL` line follows them."""
    ran: Ran = defaultdict(set)
    current: set[str] = set()
    for line in _lines(log):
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


def _cargo(log: bytes) -> Ran:
    ran: Ran = defaultdict(set)
    group: str | None = None
    for line in _lines(log):
        text = line.strip()
        if text.startswith("Running "):
            words = text[8:].split(" ")
            group = None if words[0] == "unittests" else words[0]
        elif text.startswith("Doc-tests"):
            group = None
        elif group is not None and text.startswith("test ") and " ... " in text:
            ran[group].add(text[5 : text.index(" ... ")].removesuffix(" - should panic"))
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


def _pytest(log: bytes) -> Ran:
    ran: Ran = defaultdict(set)
    for line in _lines(log):
        head = line.rstrip()
        if head.endswith("%]") and "[" in head:
            head = head[: head.rindex("[")].rstrip()
        at = _result_start(head)
        group, separator, name = head[:at].partition("::")
        if at > 0 and separator and group.endswith(".py") and " " not in group:
            ran[group].add(name.partition("[")[0])
    return ran


def _vitest(log: bytes) -> Ran:
    ran: Ran = defaultdict(set)
    for line in _lines(log):
        text = line.strip()
        if not text.startswith(VITEST_MARKS):
            continue
        group, separator, name = text[1:].strip().partition(" > ")
        if not separator or not group.endswith(SCRIPT_EXTENSIONS) or posixpath.isabs(group):
            continue
        words = name.rsplit(" ", 1)
        if len(words) == 2 and words[1][:1].isdigit() and words[1].endswith("s"):
            name = words[0]
        ran[group].add(name.removesuffix(" [skipped]").strip())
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
