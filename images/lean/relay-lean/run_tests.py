#!/usr/bin/env python3
"""Run the Lean test files of a project, then print a report of the tests that ran.

usage: relay-lean-test [-R ROOT] FILE...

Each FILE imports RelayTest and declares tests with `test "name" := body`, where body is an IO
action, or `test "name" in MetaM := body` for another monad. A test passes when its body returns
and fails when it throws. The project modules a file imports are compiled first, as
relay-lean-compile does. Lines `relay-lean-test: timing ...` give wall seconds per compile.
Before the report, each test has a line `relay-lean-test: test pass NAME` or
`relay-lean-test: test fail NAME`, NAME a JSON string. The last line printed is
`relay-lean-test: ` and a JSON object whose
`finished` is true only when every file compiled to the end with status 0, no sorry is in a
test file, no panic ran, the file declared at least one test, and its canaries held. A test that
throws prints `test failed: NAME: MESSAGE`, records no pass, and does not fail the compile, so a
failed test shows in the report and the exit status, not in `finished`. Each file is compiled
with canary tests appended, which the file's own code must not be able to pass: tests that throw,
in IO and in MetaM, and comparisons of values that differ, followed by a constant declared last.
A canary that never started, that passed, or whose constant is missing from the compiled module
fails the file and prints a line naming it to stderr; canaries are never reported. A file that
ends with `#exit` fails this way. `flagged` lists each project source, by path under the
root, with a reason, read by a separate lean process that imports the compiled modules as data: `sorry` for a module that
uses sorryAx, `axiom` for one that declares an axiom other than propext, Classical.choice and
Quot.sound, `forgery` for one that declares a constant in the RelayTest namespace or a macro or
elaborator for the test syntax or `#eval`, and `instance` for one that declares a BEq, Repr, DecidableEq,
Hashable or Ord instance for a type no project module declares, abbreviations unfolded. It does not change the exit
status, since only the reader of the report knows which of those files the task wrote. The exit
status is 0 only when finished and every test passed.
The RelayTest library is read from /opt/relay-lean-lib, built with the image.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import canary
import compile_project

PREFIX = "relay-lean-test: "
LIBS = Path("/opt/relay-lean-lib")
MODULE = "RelayTest"
REPORT_ENV = "RELAY_TEST_REPORT"
PANIC_ENV = "LEAN_ABORT_ON_PANIC"
CHECKER = Path(__file__).resolve().with_name("AxiomCheck.lean")
REASONS = ("sorry", "axiom", "forgery", "instance")
UNFINISHED = "unfinished"
DISTRUST = "test results can't be trusted, a canary test did not fail or did not finish"


def compile_timed(
    label: str,
    root: Path,
    scratch: Path,
    source: Path,
    module: str,
    output: list[str] | None = None,
    base: Path | None = None,
) -> int:
    """Compile with the test library searched first, and print the wall seconds to stderr."""
    started = time.monotonic()
    status = compile_project.compile_file(root, scratch, source, module, LIBS, output, False, base)
    print(f"{PREFIX}timing compile {label} {time.monotonic() - started:.2f}s", file=sys.stderr)
    return status


def parse(text: str) -> list[dict[str, object]]:
    """The tests a report file records: each `start NAME` opens one, and `pass NAME` closes the
    latest open one of that name."""
    tests: list[dict[str, object]] = []
    for line in text.splitlines():
        kind, _, name = line.partition(" ")
        if kind == "start":
            tests.append({"name": name, "passed": False})
        elif kind == "pass":
            for test in reversed(tests):
                if test["name"] == name and not test["passed"]:
                    test["passed"] = True
                    break
    return tests


def lines_of_tests(files: dict[str, list[dict[str, object]]]) -> list[str]:
    """One line for each test that ran, so a report too long for a reader's line cap still names
    every failure."""
    return [
        f"{PREFIX}test {'pass' if test['passed'] else 'fail'} {json.dumps(test['name'])}"
        for tests in files.values()
        for test in tests
    ]


def audit(
    root: Path, scratch: Path, modules: dict[str, str], done: str
) -> set[tuple[str, str]] | None:
    """The (path, reason) pairs of the compiled `modules`, a map of module name to path, that
    declare an axiom beyond the three standard ones or use sorryAx, read from their oleans by a
    separate lean process that loads them as data, so no task code runs there. None when it
    fails. The first module is the test file; the reason `unfinished` is listed for it when its
    olean does not declare the constant `done`."""
    started = time.monotonic()
    oleans = {
        str(scratch / f"{name.replace('.', '/')}.olean"): path for name, path in modules.items()
    }
    ran = subprocess.run(
        [compile_project.LEAN, "--run", str(CHECKER), done, *oleans],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        errors="replace",
    )
    print(f"{PREFIX}timing audit {time.monotonic() - started:.2f}s", file=sys.stderr)
    found: set[tuple[str, str]] = set()
    for line in ran.stdout.splitlines():
        olean, _, reason = line.rpartition(" ")
        if olean not in oleans or reason not in (*REASONS, UNFINISHED):
            return None
        found.add((oleans[olean], reason))
    return found if ran.returncode == 0 else None


def run_file(
    root: Path, scratch: Path, source: Path, index: int, flagged: set[tuple[str, str]]
) -> tuple[bool, list[dict[str, object]]]:
    """Whether one test file compiled to the end with status 0, and its tests. A test that does
    not elaborate records nothing, so the status settles it. A sorry in the test file fails it;
    those of the project modules, and any axiom, are added to `flagged` as (path relative to
    `root`, reason) and left to the reader of the report."""
    modules: dict[str, str] = {}
    for module in compile_project.order(root, compile_project.imports(source)):
        file = root / f"{module.replace('.', '/')}.lean"
        label = file.relative_to(root).as_posix()
        if compile_timed(label, root, scratch, file, module) != 0:
            return False, []
        modules[module] = label
    report = scratch / f"report-{index}"
    report.touch()
    module = f"RelayTestFile{index}"
    label = Path(os.path.relpath(source, root)).as_posix()
    text, names, done = canary.append(source.read_bytes())
    copy = scratch / "src" / f"{module}.lean"
    copy.parent.mkdir(exist_ok=True)
    copy.write_bytes(text)
    os.environ[REPORT_ENV] = str(report)
    os.environ[PANIC_ENV] = "1"
    printed: list[str] = []
    try:
        status = compile_timed(source.name, root, scratch, copy, module, printed, copy.parent)
    finally:
        del os.environ[REPORT_ENV], os.environ[PANIC_ENV]
    shown = canary.quiet("".join(printed), names)
    print(shown.replace(str(copy), str(source)), end="", flush=True)
    everything = parse(report.read_text(encoding="utf-8", errors="replace"))
    tests = canary.without(everything, names)
    if status != 0:
        return False, tests
    trusted = canary.trusted(everything, names)
    if not (scratch / f"{module}.olean").is_file():
        if not trusted:
            print(f"{label}: {DISTRUST}", file=sys.stderr)
        return False, tests
    found = audit(root, scratch, {module: label, **modules}, done)
    if found is None:
        print(f"{label}: the axioms of the compiled modules could not be read", file=sys.stderr)
        if not trusted:
            print(f"{label}: {DISTRUST}", file=sys.stderr)
        return False, tests
    if (label, UNFINISHED) in found:
        found.discard((label, UNFINISHED))
        trusted = False
    flagged.update(found)
    if not trusted:
        print(f"{label}: {DISTRUST}", file=sys.stderr)
        return False, tests
    if (label, "sorry") in found:
        print(f"{label}: a test file may not use sorry", file=sys.stderr)
        return False, tests
    return True, tests


def main(argv: list[str]) -> int:
    root = Path.cwd()
    if argv[:1] == ["-R"] and len(argv) >= 2:
        root, argv = Path(argv[1]), argv[2:]
    if not argv or not all(Path(name).is_file() for name in argv):
        print("usage: relay-lean-test [-R ROOT] FILE...", file=sys.stderr)
        return 2
    root = root.resolve()
    if (root / f"{MODULE}.lean").exists() or (root / MODULE).exists():
        print(f"{MODULE} is reserved for the test library", file=sys.stderr)
        return 2
    begun = time.monotonic()
    scratch = Path(tempfile.mkdtemp(prefix="relay-lean-"))
    files: dict[str, list[dict[str, object]]] = {}
    finished = True
    flagged: set[tuple[str, str]] = set()
    try:
        for index, name in enumerate(dict.fromkeys(os.path.normpath(a) for a in argv)):
            ended, tests = run_file(root, scratch, Path(name).resolve(), index, flagged)
            files[name] = tests
            if not tests:
                print(f"{name}: no test ran", file=sys.stderr)
            finished = finished and ended and bool(tests)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    passed = all(test["passed"] for tests in files.values() for test in tests)
    print(f"{PREFIX}timing total {time.monotonic() - begun:.2f}s", file=sys.stderr, flush=True)
    for line in lines_of_tests(files):
        print(line)
    found = [{"path": path, "reason": reason} for path, reason in sorted(flagged)]
    report = {"finished": finished, "files": files, "flagged": found}
    print(f"\n{PREFIX}{json.dumps(report)}", flush=True)
    return 0 if finished and passed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
