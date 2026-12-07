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
RUNNING = re.compile(r"^ {5}Running (?:unittests )?(.+?) \(([^()]+)\)$")
TARGET_KINDS = ("lib", "bin", "test", "bench", "example")
MAX_MANIFEST_BYTES = 1 << 20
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


def _off_tables(parsed: Mapping[str, object]) -> list[tuple[str, Mapping[str, object]]]:
    """The target tables whose `harness` is false, which is where the setting applies."""
    return [
        (kind, table)
        for kind in TARGET_KINDS
        for table in _tables(parsed, kind)
        if table.get("harness") is False
    ]


def _sources(parsed: Mapping[str, object]) -> list[str] | None:
    """The source paths, relative to the manifest's directory as cargo prints them, of the targets
    the manifest turns the harness off for, or None when one cannot be named."""
    package = parsed.get("package")
    crate = package.get("name") if isinstance(package, dict) else None
    found: list[str] = []
    for kind, table in _off_tables(parsed):
        name = table.get("name", crate if kind == "lib" else None)
        if not isinstance(name, str):
            return None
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
    return [posixpath.normpath(path) for path in found]


def _manifest(path: Path) -> Mapping[str, object] | None:
    """The parsed manifest, or None when it is a link, past the size cap, unreadable or not TOML."""
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as handle:
            data = handle.read(MAX_MANIFEST_BYTES + 1)
        if len(data) > MAX_MANIFEST_BYTES:
            return None
        if b"harness" not in data and b"path" not in data:
            return {}
        return tomllib.loads(data.decode("utf-8", errors="replace"))
    except (OSError, tomllib.TOMLDecodeError):
        return None


def _explicit(parsed: Mapping[str, object]) -> frozenset[str]:
    """The paths the manifest gives its targets, normalised."""
    return frozenset(
        posixpath.normpath(str(table["path"]))
        for kind in TARGET_KINDS
        for table in _tables(parsed, kind)
        if isinstance(table.get("path"), str)
    )


def _shared(
    tree: Path, packages: Mapping[str, tuple[frozenset[str], frozenset[str]]], owner: str, path: str
) -> bool:
    """Whether another package of the tree could print a `Running` line for `path` without
    exempting it, which cargo's header does not tell from the exempt one's. A path inside the
    package is its own file if it has one; a path that leaves it is only run when its manifest
    names it."""
    return any(
        directory != owner
        and path not in exempt
        and (
            path in explicit
            if path.startswith("..")
            else (tree / posixpath.normpath(posixpath.join(directory, path))).is_file()
        )
        for directory, (exempt, explicit) in packages.items()
    )


def harness_off(tree: Path, protected: Collection[str]) -> frozenset[str] | None:
    """The source paths of the targets whose harness a manifest of the tree turns off, which start
    and print no `test result:` line. Each is relative to its manifest's directory, as cargo
    prints it in a `Running` line, which does not name the package.

    None, so no judgment, when the tree has more manifests than can be read, a manifest cannot be
    read or parsed, one the task may write sets `harness = false` on a target, one sets it where
    no target can be named, or an exempt path is also a file of a package that does not exempt it.
    A manifest the protected paths cover is the pinned one. A manifest without the setting, as in
    a key or a comment that only contains the word, changes nothing.

    A target with its harness off that prints its own `test result:` line makes up for a missing
    one in another binary, so such a run can hide an early exit."""
    packages: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
    seen = 0
    for root, directories, files in os.walk(tree):
        directories[:] = [name for name in directories if name not in SKIPPED]
        if "Cargo.toml" not in files:
            continue
        seen += 1
        if seen > MAX_MANIFESTS:
            return None
        path = Path(root) / "Cargo.toml"
        relative = path.relative_to(tree).as_posix()
        covered = any(glob_covers(pattern, relative) for pattern in protected)
        parsed = _manifest(path)
        if parsed is None:
            return None
        applying = _off_tables(parsed)
        sources = _sources(parsed)
        if applying and not covered:
            return None
        if sources is None:
            return None
        packages[posixpath.dirname(relative)] = (frozenset(sources), _explicit(parsed))
    exempt = frozenset(path for sources, _ in packages.values() for path in sources)
    if any(
        _shared(tree, packages, owner, path)
        for owner, (sources, _) in packages.items()
        for path in sources
    ):
        return None
    return exempt


def _exempt(line: str, exempt: Collection[str]) -> bool:
    found = RUNNING.match(line)
    return found is not None and posixpath.normpath(found.group(1)) in exempt


def incomplete(text: str, exempt: Collection[str] = ()) -> str | None:
    """What the report lacks when more test binaries started than printed a result, else None.
    Cargo's headers go to stderr and the results to stdout, which the log interleaves in no
    fixed order, so the lines are counted and never paired. A binary named in `exempt` has its
    harness off and is not counted when it starts. When something is exempt and a `Running` line
    does not read as `Running <path> (<binary>)`, which binary it is cannot be told: no judgment."""
    clean = ANSI.sub("", text)
    lines = [line for line in clean.splitlines() if STARTED.match(line)]
    if exempt and any(
        line.startswith("     Running") and RUNNING.match(line) is None for line in lines
    ):
        return None
    started = sum(1 for line in lines if not _exempt(line, exempt))
    finished = len(RESULT.findall(clean))
    if finished >= started:
        return None
    return (
        f"cargo test started {started} test binar{'y' if started == 1 else 'ies'} and its "
        f"output shows {finished} test result line{'' if finished == 1 else 's'}"
    )
