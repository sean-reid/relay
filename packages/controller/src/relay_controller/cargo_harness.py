"""The cargo targets whose harness the manifests of a tree turn off, read within fixed caps.

A target with its harness off starts and prints no `test result:` line, so `cargo test` does not
count it. Everything here answers None, which means no judgment, past a cap or on anything it
cannot read with certainty.
"""

import glob
import itertools
import os
import posixpath
import tomllib
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path

from relay_controller.expected_files import MAX_ENTRIES, MAX_TOTAL_BYTES, read_regular
from relay_domain.identifiers import glob_covers

TARGET_KINDS = ("lib", "bin", "test", "bench", "example")
TARGET_DIRECTORIES = {"test": "tests", "bench": "benches", "example": "examples"}
SKIPPED = frozenset({"vendor", "target", ".git", "node_modules"})
MAX_MANIFESTS = 2000
MAX_MANIFEST_BYTES = 1 << 20
MAX_PARSED_BYTES = 2 << 20
MAX_MEMBERS = 2000

Sources = frozenset[str]
Package = tuple[Sources, Sources]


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


def _absolute(path: str) -> bool:
    return path.startswith(("/", "\\", "~")) or path[1:2] == ":"


def _sources(parsed: Mapping[str, object]) -> list[str] | None:
    """The source paths, relative to the manifest's directory as cargo prints them, of the targets
    the manifest turns the harness off for, or None when one cannot be named or is absolute."""
    package = parsed.get("package")
    crate = package.get("name") if isinstance(package, dict) else None
    found: list[str] = []
    for kind, table in _off_tables(parsed):
        name = table.get("name", crate if kind == "lib" else None)
        if not isinstance(name, str):
            return None
        given = table.get("path")
        if isinstance(given, str):
            if _absolute(given):
                return None
            found.append(given)
        elif kind == "lib":
            found.append("src/lib.rs")
        elif kind == "bin":
            found += ["src/main.rs"] * (name == crate)
            found += [f"src/bin/{name}.rs", f"src/bin/{name}/main.rs"]
        else:
            directory = TARGET_DIRECTORIES[kind]
            found += [f"{directory}/{name}.rs", f"{directory}/{name}/main.rs"]
    return [posixpath.normpath(path) for path in found]


def _explicit(parsed: Mapping[str, object]) -> Sources:
    """The paths the manifest gives its targets, normalised."""
    return frozenset(
        posixpath.normpath(str(table["path"]))
        for kind in TARGET_KINDS
        for table in _tables(parsed, kind)
        if isinstance(table.get("path"), str)
    )


def _members(parsed: Mapping[str, object]) -> list[str]:
    workspace = parsed.get("workspace")
    members = workspace.get("members") if isinstance(workspace, dict) else None
    return [item for item in members if isinstance(item, str)] if isinstance(members, list) else []


class _Scan:
    """The files of a tree outside the skipped directories, and the manifests among them, read
    within caps on entries, manifests and the bytes read and parsed."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.manifests: list[str] = []
        self.files: set[str] = set()
        self._entries = 0
        self._read = 0
        self._parsed = 0
        self._walked: set[str] = set()

    def walk(self, start: str) -> bool:
        """Add `start`, a directory of the tree, below which the skipped names are skipped."""
        if start in self._walked:
            return True
        self._walked.add(start)
        for here, directories, names in os.walk(self.root / start if start else self.root):
            directories[:] = [name for name in directories if name not in SKIPPED]
            relative = Path(here).relative_to(self.root).as_posix()
            prefix = "" if relative == "." else f"{relative}/"
            self._entries += len(directories) + len(names)
            if self._entries > MAX_ENTRIES:
                return False
            self.files.update(prefix + name for name in names)
            if "Cargo.toml" in names:
                self.manifests.append(f"{prefix}Cargo.toml")
                if len(self.manifests) > MAX_MANIFESTS:
                    return False
        return True

    def read(self, relative: str) -> bytes | None:
        data = read_regular(self.root / relative, MAX_MANIFEST_BYTES)
        if data is None:
            return None
        self._read += len(data)
        return data if self._read <= MAX_TOTAL_BYTES else None

    def parse(self, data: bytes) -> Mapping[str, object] | None:
        self._parsed += len(data)
        if self._parsed > MAX_PARSED_BYTES:
            return None
        try:
            return tomllib.loads(data.decode("utf-8", errors="replace"))
        except (tomllib.TOMLDecodeError, RecursionError):
            return None

    def members(self, directory: str, patterns: list[str]) -> Iterator[str] | None:
        """The directories the workspace members that reach into a skipped directory name, or None
        when a pattern leaves the tree or names too many."""
        found: list[str] = []
        for pattern in patterns:
            segments = pattern.split("/")
            if not SKIPPED.intersection(segments):
                continue
            if _absolute(pattern) or ".." in segments:
                return None
            base = str(self.root / directory)
            for item in itertools.islice(glob.iglob(pattern, root_dir=base), MAX_MEMBERS + 1):
                found.append(posixpath.normpath(posixpath.join(directory, item)))
            if len(found) > MAX_MEMBERS:
                return None
        return iter(found)


def _ambiguous(files: Collection[str], packages: Mapping[str, Package], exempt: Sources) -> bool:
    """Whether another package could print a `Running` line for an exempt path without exempting
    it, which cargo's header does not tell from the exempt one's: it has a file there, or, for a
    path that leaves the package, names it in its manifest."""
    for own, explicit in packages.values():
        if any(path.startswith("..") and path in exempt and path not in own for path in explicit):
            return True
    for path in files:
        parts = path.split("/")
        for depth in range(len(parts)):
            directory = "/".join(parts[:depth])
            inside = "/".join(parts[depth:])
            if directory in packages and inside in exempt and inside not in packages[directory][0]:
                return True
    return False


def harness_off(tree: Path, protected: Collection[str]) -> Sources | None:
    """The source paths of the targets whose harness a manifest of the tree turns off. Each is
    relative to its manifest's directory, as cargo prints it in a `Running` line, which does not
    name the package.

    None, so no judgment, when the tree or its manifests pass a cap, a manifest is a link, cannot
    be read or parsed, one the task may write sets `harness = false` on a target, one sets it
    where no target can be named or gives an absolute path, or an exempt path is also one of a
    package that does not exempt it. A manifest the protected paths cover is the pinned one. A
    manifest without the setting, as in a key or a comment that only contains the word, changes
    nothing. Directories named in `SKIPPED` are not read unless a workspace lists a member in one.

    A target with its harness off that prints a `running N tests` line and a `test result:` line of
    its own makes up for a missing one in another binary; one that prints only the result does not."""
    scan = _Scan(tree)
    if not scan.walk(""):
        return None
    packages: dict[str, Package] = {}
    unread: list[str] = []
    at = 0
    while at < len(scan.manifests):
        relative = scan.manifests[at]
        at += 1
        data = scan.read(relative)
        if data is None:
            return None
        directory = posixpath.dirname(relative)
        if b"harness" not in data and b"members" not in data:
            packages[directory] = (frozenset(), frozenset())
            if b"path" in data:
                unread.append(relative)
            continue
        parsed = scan.parse(data)
        if parsed is None:
            return None
        sources = _sources(parsed)
        covered = any(glob_covers(pattern, relative) for pattern in protected)
        if sources is None or (_off_tables(parsed) and not covered):
            return None
        packages[directory] = (frozenset(sources), _explicit(parsed))
        reached = scan.members(directory, _members(parsed))
        if reached is None:
            return None
        for member in reached:
            if os.path.islink(tree / member) or not scan.walk(member):
                return None
    exempt = frozenset(path for own, _ in packages.values() for path in own)
    if not exempt:
        return exempt
    for relative in unread if any(path.startswith("..") for path in exempt) else ():
        data = scan.read(relative)
        parsed = scan.parse(data) if data is not None else None
        if parsed is None:
            return None
        directory = posixpath.dirname(relative)
        packages[directory] = (packages[directory][0], _explicit(parsed))
    return None if _ambiguous(scan.files, packages, exempt) else exempt
