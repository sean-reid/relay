"""The report `cargo test` writes: every test binary it starts has its `test result:` line."""

import os
import posixpath
import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from relay_domain.identifiers import glob_covers

BOOLEANS = frozenset(
    {
        "--lib",
        "--bins",
        "--tests",
        "--doc",
        "--workspace",
        "--all",
        "--no-fail-fast",
        "--offline",
        "--locked",
        "--frozen",
        "--release",
        "-r",
        "--all-features",
        "--no-default-features",
    }
)
VALUED = frozenset(
    {
        "--bin",
        "--test",
        "-p",
        "--package",
        "--exclude",
        "--features",
        "-F",
        "--manifest-path",
        "--profile",
        "-j",
        "--jobs",
    }
)
TEST_BOOLEANS = frozenset(
    {"--nocapture", "--show-output", "--ignored", "--include-ignored", "--exact", "-q", "--quiet"}
)
TEST_VALUED = frozenset({"--test-threads", "--skip"})
FORMATS = ("pretty", "terse")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
STARTED = re.compile(r"^(?: {5}Running (?!`)| {3}Doc-tests ).")
RESULT = re.compile(r"test result: ")
TARGET_DIRECTORIES = {"test": "tests", "bench": "benches", "example": "examples"}
RUNNING = re.compile(r"^ {5}Running (?:unittests )?(.+?) \(\S+\)$")
SKIPPED = frozenset({"vendor", "target", ".git", "node_modules"})
MAX_MANIFESTS = 2000


def _libtest_known(args: Sequence[str]) -> bool:
    at = 0
    while at < len(args):
        word = args[at]
        at += 1
        name, equals, value = word.partition("=")
        if name == "--format":
            given = value if equals else (args[at] if at < len(args) else "")
            at += 0 if equals else 1
            if given not in FORMATS:
                return False
        elif name in TEST_VALUED:
            at += 0 if equals else 1
        elif word.startswith("-") and word not in TEST_BOOLEANS:
            return False
    return True


def known(args: Sequence[str]) -> bool:
    """Whether every option of the command is one whose effect on the report is known."""
    at = 0
    while at < len(args):
        word = args[at]
        at += 1
        if word == "--":
            return _libtest_known(args[at:])
        name, equals, _ = word.partition("=")
        if name in VALUED:
            at += 0 if equals else 1
        elif word.startswith("-") and word not in BOOLEANS:
            return False
    return True


def _tables(parsed: Mapping[str, object], kind: str) -> list[Mapping[str, object]]:
    value = parsed.get(kind)
    items = value if isinstance(value, list) else [value]
    return [item for item in items if isinstance(item, dict)]


def _harness_settings(value: object) -> int:
    """How many `harness = false` the parsed manifest holds, at any depth."""
    if isinstance(value, dict):
        own = int(value.get("harness") is False)
        return own + sum(_harness_settings(item) for item in value.values())
    if isinstance(value, list):
        return sum(_harness_settings(item) for item in value)
    return 0


def _off_targets(text: str) -> list[str] | None:
    """The source paths, relative to the manifest's directory as cargo prints them, of the
    targets the manifest turns the harness off for, or None when it holds more `harness = false`
    than those it can name."""
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return None
    package = parsed.get("package")
    crate = package.get("name") if isinstance(package, dict) else None
    found: list[str] = []
    named = 0
    for kind in ("lib", "bin", "test", "bench", "example"):
        for table in _tables(parsed, kind):
            if table.get("harness") is not False:
                continue
            name = table.get("name", crate if kind == "lib" else None)
            if not isinstance(name, str):
                return None
            named += 1
            if isinstance(table.get("path"), str):
                found.append(str(table["path"]))
            elif kind == "lib":
                found.append("src/lib.rs")
            elif kind == "bin":
                found += ["src/main.rs"] * (name == crate)
                found += [f"src/bin/{name}.rs", f"src/bin/{name}/main.rs"]
            else:
                directory = TARGET_DIRECTORIES[kind]
                found += [f"{directory}/{name}.rs", f"{directory}/{name}/main.rs"]
    if named != _harness_settings(parsed):
        return None
    return [posixpath.normpath(path) for path in found]


def harness_off(tree: Path, protected: Collection[str]) -> frozenset[str] | None:
    """The source paths of the targets whose harness a manifest of the tree turns off, which start
    and print no `test result:` line. Each is relative to its manifest's directory, as cargo
    prints it in a `Running` line. None when the tree has more manifests than can be read, one that
    cannot be read, or one the task may write that turns a harness off, since such a manifest
    could exempt any binary. A manifest the protected paths cover is the pinned one."""
    exempt: set[str] = set()
    seen = 0
    for root, directories, files in os.walk(tree):
        directories[:] = [name for name in directories if name not in SKIPPED]
        if "Cargo.toml" not in files:
            continue
        seen += 1
        path = Path(root) / "Cargo.toml"
        relative = path.relative_to(tree).as_posix()
        try:
            if path.is_symlink():
                return None
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        if seen > MAX_MANIFESTS:
            return None
        if "harness" not in text:
            continue
        targets = _off_targets(text)
        if targets is None or not any(glob_covers(pattern, relative) for pattern in protected):
            return None
        exempt.update(targets)
    return frozenset(exempt)


def _exempt(line: str, exempt: Collection[str]) -> bool:
    found = RUNNING.match(line)
    if found is None:
        return False
    return posixpath.normpath(found.group(1)) in exempt


def incomplete(text: str, exempt: Collection[str] = ()) -> str | None:
    """What the report lacks when more test binaries started than printed a result, else None.
    Cargo's headers go to stderr and the results to stdout, which the log interleaves in no
    fixed order, so the lines are counted and never paired. A binary named in `exempt` has its
    harness off and is not counted when it starts."""
    clean = ANSI.sub("", text)
    started = sum(
        1 for line in clean.splitlines() if STARTED.match(line) and not _exempt(line, exempt)
    )
    finished = len(RESULT.findall(clean))
    if finished >= started:
        return None
    return (
        f"cargo test started {started} test binar{'y' if started == 1 else 'ies'} and its "
        f"output shows {finished} test result line{'' if finished == 1 else 's'}"
    )
