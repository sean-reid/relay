"""The report Playwright writes: a JSON file at the end of every run, which a second run reads.

A run that exits 0 before Playwright reports, or one whose terminal output is only dots, shows
nothing about the tests. The second run goes through a shell that has Playwright write its JSON
report to a file and prints a summary of it behind a nonce the controller chose for that run: the
counts and one line per test. The counts must account for every test line, no test may have
failed or been left out by an error, and a test the trusted spec files declare must be among
those that ran.
"""

import json
import posixpath
import re
import secrets
from collections.abc import Sequence

from relay_controller.expected_files import ExpectedTest

MARKER = "relay-playwright"
TREE = "/work"
SUMMARY = (
    "const r = JSON.parse(require('fs').readFileSync(process.argv[1], 'utf8')); const out = []; "
    "const walk = (s, path) => { for (const p of s.specs || []) for (const t of p.tests) "
    "out.push([p.file, [...path, p.title].join(' > '), t.status]); "
    "for (const c of s.suites || []) walk(c, [...path, c.title]); }; "
    "for (const s of r.suites || []) walk(s, []); "
    "console.log(JSON.stringify({stats: r.stats, errors: (r.errors || []).length, root: (r.config || {}).rootDir, tests: out}));"
)
SCRIPT = f"""
n=$1; shift
f=$(mktemp) || exit $?
PLAYWRIGHT_JSON_OUTPUT_FILE="$f" "$@" --reporter=json; code=$?
printf '\\n'
if [ -s "$f" ]; then
  line=$(node -e "{SUMMARY}" "$f" 2>/dev/null) && printf '%s %s %s\\n' "{MARKER}" "$n" "$line"
fi
rm -f "$f"; exit $code
"""
DENIED = ("--reporter", "--list", "--ui", "--debug", "--help", "-h", "--version", "-V")
PASSED = frozenset({"expected", "flaky"})
STATS = ("expected", "skipped", "unexpected", "flaky")
SHOWN = 3
MAX_LINE = 4 << 20


def known(args: Sequence[str]) -> bool:
    """Whether the run is expected to write a report: no option changes the reporter or only
    prints information, and no `--` turns a flag into a path."""
    return not any(arg == "--" or arg.partition("=")[0] in DENIED for arg in args)


def nonce() -> str:
    return secrets.token_hex(16)


def with_report(argv: Sequence[str], token: str) -> tuple[str, ...]:
    """`argv` run under a shell that prints a summary of Playwright's JSON report behind `token`."""
    return ("sh", "-c", SCRIPT, "sh", token, *argv)


def _read(text: str, token: str) -> dict[str, object] | None:
    for found in re.finditer(rf"^{MARKER} {re.escape(token)} (\{{.*\}})$", text, re.MULTILINE):
        if len(found.group(1)) > MAX_LINE:
            continue
        try:
            report = json.loads(found.group(1))
        except (ValueError, RecursionError):
            continue
        if isinstance(report, dict):
            return report
    return None


def _accounted(report: dict[str, object]) -> list[list[str]] | None:
    """The test lines of a report whose counts add up to them, or None."""
    stats, tests = report.get("stats"), report.get("tests")
    if not isinstance(stats, dict) or not isinstance(tests, list):
        return None
    counts = [stats.get(name) for name in STATS]
    total = 0
    for count in counts:
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            return None
        total += count
    if total != len(tests) or not all(
        isinstance(line, list) and len(line) == 3 and all(isinstance(x, str) for x in line)
        for line in tests
    ):
        return None
    return tests


def _same(test: ExpectedTest, root: object, file: str, title: str) -> bool:
    """Whether a test of the report is the listed one: the same title, in the file the report
    names relative to the config's test directory. With that directory under the tree it is
    compared as a whole path; when it cannot be read, by the end of the listed path."""
    if test.name.strip() != title:
        return False
    if isinstance(root, str) and (root == TREE or root.startswith(f"{TREE}/")):
        return posixpath.normpath(f"{root}/{file}") == posixpath.normpath(f"{TREE}/{test.group}")
    return test.group == file or test.group.endswith(f"/{file.removeprefix('./')}")


def incomplete(text: str, token: str, expected: Sequence[ExpectedTest] = ()) -> str | None:
    """What the second run lacks when it passed: a report that accounts for its tests, none
    failed or left out by an error, one ran, and every listed test is among those that did."""
    report = _read(text, token)
    tests = None if report is None else _accounted(report)
    if report is None or tests is None:
        return "playwright passed without writing a JSON report that accounts for its tests"
    stats = report["stats"]
    assert isinstance(stats, dict)
    if report.get("errors") or stats["unexpected"]:
        return "playwright passed, but its report shows a failed test or an error"
    ran = [(file, title) for file, title, status in tests if status in PASSED]
    if not ran:
        return "playwright's report shows no test that ran"
    root = report.get("root")
    absent: set[int] = set()
    order = sorted(range(len(expected)), key=lambda at: (-len(expected[at].group), expected[at]))
    for at in order:
        found = next((n for n, item in enumerate(ran) if _same(expected[at], root, *item)), None)
        if found is None:
            absent.add(at)
        else:
            del ran[found]
    missing = [test for at, test in enumerate(expected) if at in absent]
    if not missing:
        return None
    shown = ", ".join(f"{test.name} in {test.group}" for test in missing[:SHOWN])
    more = f" and {len(missing) - SHOWN} more" if len(missing) > SHOWN else ""
    return (
        f"playwright's report has no result for {len(missing)} of {len(expected)} listed "
        f"test{'' if len(expected) == 1 else 's'}: {shown}{more}"
    )
