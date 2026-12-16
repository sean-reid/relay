#!/usr/bin/env python3
"""Run the Lean test files of a project, then print a report of the tests that ran.

usage: relay-lean-test [-R ROOT] FILE...

Each FILE imports RelayTest and declares tests with `test "name" := body`, where body is an IO
action, or `test "name" in MetaM := body` for another monad. A test passes when its body returns
and fails when it throws. The project modules a file imports are compiled first, as
relay-lean-compile does. Lines `relay-lean-test: timing ...` give wall seconds per compile. The last line printed is
`relay-lean-test: ` and a JSON object whose
`finished` is true only when every file compiled to the end with status 0, no project source
declared an axiom or set warn.sorry, no project module or test file used a sorry, no panic ran,
and the file declared at least one test. The exit status is 0 only then and when every test passed.
The RelayTest library is read from /opt/relay-lean-lib, built with the image.
"""

import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

import compile_project

PREFIX = "relay-lean-test: "
LIBS = Path("/opt/relay-lean-lib")
SORRY = "declaration uses `sorry`"
MODULE = "RelayTest"
REPORT_ENV = "RELAY_TEST_REPORT"
PANIC_ENV = "LEAN_ABORT_ON_PANIC"
LITERAL = re.compile(r"""r(#*)".*?"\1|"(?:\\.|[^"\\])*"|(?<![\w'])'(?:\\.[^']*|[^\\'])'""", re.S)
SILENCED = re.compile(r"\bwarn\.sorry\b")
AXIOM = re.compile(r"(?<![\w.'])axiom(?![\w.'])")


def compile_timed(
    label: str,
    root: Path,
    scratch: Path,
    source: Path,
    module: str,
    output: list[str] | None = None,
) -> int:
    """Compile with the test library searched first, and print the wall seconds to stderr."""
    started = time.monotonic()
    status = compile_project.compile_file(root, scratch, source, module, LIBS, output)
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


def code(text: str) -> str:
    """`text` with comments and string and character literals blanked."""
    out: list[str] = []
    depth = i = 0
    while i < len(text):
        pair = text[i : i + 2]
        if pair == "/-":
            depth, i = depth + 1, i + 2
        elif depth and pair == "-/":
            depth, i = depth - 1, i + 2
        elif depth:
            i += 1
        elif pair == "--":
            i = text.find("\n", i) if "\n" in text[i:] else len(text)
        else:
            literal = LITERAL.match(text, i)
            out.append(" " if literal else text[i])
            i = literal.end() if literal else i + 1
    return "".join(out)


def hides_sorry(sources: list[Path]) -> str | None:
    """The first source that declares an axiom or turns off the sorry warning."""
    for source in sources:
        text = code(source.read_text(encoding="utf-8", errors="replace"))
        if AXIOM.search(text):
            return f"{source}: an axiom is not allowed"
        if SILENCED.search(text):
            return f"{source}: warn.sorry may not be set"
    return None


def run_file(root: Path, scratch: Path, source: Path, index: int) -> tuple[bool, list]:
    """Whether one test file compiled to the end with status 0 and without a `sorry`, and its
    tests. A test that does not elaborate records nothing, so the status settles it."""
    modules = compile_project.order(root, compile_project.imports(source))
    files = [root / f"{module.replace('.', '/')}.lean" for module in modules]
    refused = hides_sorry([*files, source])
    if refused:
        print(refused, file=sys.stderr)
        return False, []
    for module, file in zip(modules, files, strict=True):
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
    os.environ[REPORT_ENV] = str(report)
    os.environ[PANIC_ENV] = "1"
    try:
        status = compile_timed(source.name, root, scratch, source, module, printed)
    finally:
        del os.environ[REPORT_ENV], os.environ[PANIC_ENV]
    tests = parse(report.read_text(encoding="utf-8", errors="replace"))
    if SORRY in "".join(printed):
        print(f"{source.name}: a test file may not use sorry", file=sys.stderr)
        return False, tests
    return status == 0 and (scratch / f"{module}.olean").is_file(), tests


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
