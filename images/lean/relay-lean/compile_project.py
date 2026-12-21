#!/usr/bin/env python3
"""Compile a Lean file of a project: first the project modules it imports, in dependency order,
into a scratch directory under /tmp, then the file itself.

usage: relay-lean-compile [-R ROOT] FILE

ROOT is where module A.B is the file A/B.lean, the current directory unless given. The scratch
directory is removed on exit. The exit status is the first failing compile's, else 0.
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

LEAN = "lean"
FLAGS = ["-DautoImplicit=false"]
COMMENT = re.compile(r"/-.*?-/|--[^\n]*", re.DOTALL)
IMPORT = re.compile(
    r"^[ \t]*(?:(?:public|private|meta)[ \t]+)*import[ \t]+(?:all[ \t]+)?([\w.]+)", re.M
)


def imports(path: Path) -> list[str]:
    return IMPORT.findall(COMMENT.sub("", path.read_text(encoding="utf-8")))


def order(root: Path, start: list[str]) -> list[str]:
    """The project modules reached from `start`, each after the ones it imports."""
    found: list[str] = []
    seen: set[str] = set()

    def visit(module: str) -> None:
        source = root / f"{module.replace('.', '/')}.lean"
        if module in seen or not source.is_file():
            return
        seen.add(module)
        for name in imports(source):
            visit(name)
        found.append(module)

    for module in start:
        visit(module)
    return found


def compile_file(
    root: Path,
    scratch: Path,
    source: Path,
    module: str | None,
    first: Path | None = None,
    output: list[str] | None = None,
    show: bool = True,
    text: str | None = None,
) -> int:
    """Compile `source`; `first` is searched for modules before `scratch`, and `output` collects
    what lean printed, which is printed too unless `show` is false. With `text`, lean reads that
    from standard input instead of the file, and names it `<stdin>` in its messages."""
    argv = [LEAN, *FLAGS, "-R", str(root)]
    if module is not None:
        target = scratch / f"{module.replace('.', '/')}.olean"
        target.parent.mkdir(parents=True, exist_ok=True)
        argv += ["-o", str(target)]
    extra = os.pathsep.join(str(path) for path in (first, scratch) if path is not None)
    env = dict(os.environ, LEAN_PATH_EXTRA=extra)
    argv.append("--stdin" if text is not None else str(source))
    if output is None:
        return subprocess.run(
            argv, env=env, cwd=root, check=False, input=text, text=True, encoding="utf-8"
        ).returncode
    done = subprocess.run(
        argv,
        input=text,
        env=env,
        cwd=root,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if show:
        sys.stdout.write(done.stdout)
        sys.stdout.flush()
    output.append(done.stdout)
    return done.returncode


def main(argv: list[str]) -> int:
    root = Path.cwd()
    if argv[:1] == ["-R"] and len(argv) >= 2:
        root, argv = Path(argv[1]), argv[2:]
    if len(argv) != 1 or not Path(argv[0]).is_file():
        print("usage: relay-lean-compile [-R ROOT] FILE", file=sys.stderr)
        return 2
    root = root.resolve()
    source = Path(argv[0]).resolve()
    scratch = Path(tempfile.mkdtemp(prefix="relay-lean-"))
    try:
        for module in order(root, imports(source)):
            file = root / f"{module.replace('.', '/')}.lean"
            status = compile_file(root, scratch, file, module)
            if status != 0:
                return status
        return compile_file(root, scratch, source, None)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
