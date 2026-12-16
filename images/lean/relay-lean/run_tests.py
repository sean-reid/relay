#!/usr/bin/env python3
"""Run the Lean test files of a project, then print a report of the tests that ran.

usage: relay-lean-test [-R ROOT] FILE...

Each FILE imports RelayTest and declares tests with `test "name" := body`, where body is an IO
action, or `test "name" in MetaM := body` for another monad. A test passes when its body returns
and fails when it throws. The project modules a file imports are compiled first, as
relay-lean-compile does. Lines `relay-lean-test: timing ...` give wall seconds per compile. The last line printed is
`relay-lean-test: ` and a JSON object whose
`finished` is true only when every file compiled to the end with status 0, no project module or
test file used a sorry, no panic ran, the file declared at least one test, and a set of tests of
known outcome, compiled against the same project modules, came out as they should. The exit status is 0 only then and when every test passed.
The RelayTest library is read from /opt/relay-lean-lib, built with the image.
"""

import json
import os
import secrets
import shutil
import sys
import tempfile
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import compile_project

PREFIX = "relay-lean-test: "
LIBS = Path("/opt/relay-lean-lib")
SORRY = "declaration uses `sorry`"
MODULE = "RelayTest"
REPORT_ENV = "RELAY_TEST_REPORT"
PANIC_ENV = "LEAN_ABORT_ON_PANIC"
SAMPLES = {
    "nat": ("(2 + 2 : Nat)", "4", "5"),
    "string": ('"ab"', '"ab"', '"ba"'),
    "list": ("[1, 2]", "[1, 2]", "[1, 3]"),
    "bool": ("(true && false)", "false", "true"),
}


def compile_timed(
    label: str,
    root: Path,
    scratch: Path,
    source: Path,
    module: str,
    output: list[str] | None = None,
    echo: bool = True,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Compile with the test library searched first, and print the wall seconds to stderr."""
    started = time.monotonic()
    status = compile_project.compile_file(
        root, scratch, source, module, LIBS, output, echo, environ
    )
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


def canary(root: Path, scratch: Path, source: Path, index: int) -> bool:
    """Whether the test syntax and the equality of common types still judge as RelayTest does in
    the environment the test file sees: tests of known outcome are compiled against the same
    project modules, and each must come out as it should."""
    modules = compile_project.order(root, compile_project.imports(source))
    tag = secrets.token_hex(4)
    good = [f"{tag}-ok-{kind}" for kind in SAMPLES]
    bad = [f"{tag}-bad-{kind}" for kind in SAMPLES] + [f"{tag}-bad-throw", f"{tag}-bad-meta"]
    lines = ["import RelayTest", *(f"import {name}" for name in modules), "open RelayTest", ""]
    for kind, (left, same, other) in SAMPLES.items():
        lines.append(f'test "{tag}-ok-{kind}" := expectEq {left} {same}')
        lines.append(f'test "{tag}-bad-{kind}" := expectEq {left} {other}')
    lines.append(f'test "{tag}-bad-throw" := throw (IO.userError "no")')
    lines.append(f'test "{tag}-bad-meta" in Lean.Meta.MetaM := expect false')
    file = scratch / f"Canary{index}.lean"
    file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    report = scratch / f"canary-{index}"
    report.touch()
    compile_timed("canary", scratch, scratch, file, None, [], False, {REPORT_ENV: str(report)})
    seen = {str(test["name"]): test["passed"] for test in parse(report.read_text(errors="replace"))}
    return all(seen.get(name) is True for name in good) and all(
        seen.get(name) is False for name in bad
    )


def run_file(root: Path, scratch: Path, source: Path, index: int) -> tuple[bool, list]:
    """Whether one test file compiled to the end with status 0 and without a `sorry`, and its
    tests. A test that does not elaborate records nothing, so the status settles it."""
    for module in compile_project.order(root, compile_project.imports(source)):
        file = root / f"{module.replace('.', '/')}.lean"
        printed: list[str] = []
        label = f"{file.relative_to(root)}"
        if compile_timed(label, root, scratch, file, module, printed) != 0:
            return False, []
        if SORRY in "".join(printed):
            print(f"{label}: a project module may not use sorry", file=sys.stderr)
            return False, []
    report = scratch / f"report-{index}"
    report.touch()
    module = f"RelayTestFile{index}"
    printed = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        judged = pool.submit(canary, root, scratch, source, index)
        status = compile_timed(
            source.name,
            root,
            scratch,
            source,
            module,
            printed,
            environ={REPORT_ENV: str(report), PANIC_ENV: "1"},
        )
    tests = parse(report.read_text(encoding="utf-8", errors="replace"))
    if SORRY in "".join(printed):
        print(f"{source.name}: a test file may not use sorry", file=sys.stderr)
        return False, tests
    if status != 0 or not (scratch / f"{module}.olean").is_file():
        return False, tests
    if not judged.result():
        print(f"{source.name}: the test library does not judge as it should", file=sys.stderr)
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
    files: dict[str, list] = {}
    finished = True
    try:
        for index, name in enumerate(dict.fromkeys(os.path.normpath(a) for a in argv)):
            ended, tests = run_file(root, scratch, Path(name).resolve(), index)
            files[name] = tests
            if not tests:
                print(f"{name}: no test ran", file=sys.stderr)
            finished = finished and ended and bool(tests)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    passed = all(test["passed"] for tests in files.values() for test in tests)
    print(f"{PREFIX}timing total {time.monotonic() - begun:.2f}s", file=sys.stderr, flush=True)
    print(f"\n{PREFIX}{json.dumps({'finished': finished, 'files': files})}", flush=True)
    return 0 if finished and passed else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
