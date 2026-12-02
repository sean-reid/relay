"""The files `agentctl init` reads: the spec's directory, and the commit the handoff pins."""

import os
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from relay_cli.source import looks_secret
from relay_domain.identifiers import RelativePath
from relay_store.gitio import git

REGULAR_MODES = ("100644", "100755")
OS_NOISE = frozenset({".DS_Store", "Thumbs.db"})
PYTHON_MARKERS = ("pyproject.toml", "setup.py", "setup.cfg", "pytest.ini", "tox.ini")
PROTECTED_FILES = ("pyproject.toml", "conftest.py", "pytest.ini", "tox.ini", "setup.cfg")
_PLAIN = TypeAdapter(RelativePath)


def tracked_file(repo: Path, path: str) -> bytes | None:
    """The bytes of a regular file the commit holds at exactly `path`, else None."""
    listed = git(repo, "ls-tree", "-z", "--full-tree", "HEAD", "--", path, check=False)
    entries = [entry for entry in listed.stdout.split(b"\0") if entry]
    if listed.returncode != 0 or len(entries) != 1:
        return None
    meta, _, name = entries[0].partition(b"\t")
    mode, kind, sha = meta.decode().split(" ")
    if name.decode(errors="replace") != path or kind != "blob" or mode not in REGULAR_MODES:
        return None
    return git(repo, "cat-file", "blob", sha, check=False).stdout


def head_paths(repo: Path) -> frozenset[str]:
    """Every path of a file the commit holds."""
    listed = git(repo, "ls-tree", "-r", "-z", "--name-only", "--full-tree", "HEAD", check=False)
    names = (entry.decode(errors="replace") for entry in listed.stdout.split(b"\0") if entry)
    return frozenset(names)


def is_python_project(paths: frozenset[str]) -> bool:
    return any(marker in paths for marker in PYTHON_MARKERS)


def default_protected(paths: frozenset[str]) -> tuple[str, ...]:
    """The test and configuration paths that decide how Python tests run, as far as the commit has them."""
    found = ["tests/**"] if any(path.startswith("tests/") for path in paths) else []
    for name in PROTECTED_FILES:
        found += [name] if name in paths else []
        if name == "conftest.py" and any(path.endswith("/conftest.py") for path in paths):
            found.append("**/conftest.py")
    return tuple(found)


def inside(spec_path: Path, name: str, what: str, kind: str) -> tuple[Path | None, str | None]:
    """A path inside the spec's directory, reached without a symlink."""
    base = spec_path.parent.resolve(strict=True)
    current = base
    for part in name.split("/"):
        current = current / part
        if current.is_symlink():
            return None, f"{what} {name} passes through the symlink {current.name}"
    try:
        resolved = current.resolve(strict=True)
        resolved.relative_to(base)
    except (OSError, ValueError):
        return None, f"{what} {name} is not a {kind} inside the spec's directory"
    return resolved, None


def held_out_files(spec_path: Path, name: str) -> tuple[dict[str, bytes], list[str]]:
    """The files of a held-out directory beside the spec, keyed by path under it."""
    where = f"the held-out directory {name}"
    root, why = inside(spec_path, name, "the held-out directory", "directory")
    if root is None or not root.is_dir():
        return {}, [why or f"{where} is not a directory inside the spec's directory"]
    found: dict[str, bytes] = {}
    problems: list[str] = []
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in sorted(entries, key=lambda item: item.name):
                relative = Path(entry.path).relative_to(root).as_posix()
                if entry.name in OS_NOISE:
                    continue
                if entry.is_symlink():
                    problems.append(f"{where} holds the symlink {relative}")
                elif entry.is_dir():
                    pending.append(Path(entry.path))
                elif not entry.is_file() or looks_secret(entry.name) or _unusable(relative):
                    problems.append(
                        f"{where} holds {relative}, which is not a plain file to hold out"
                    )
                else:
                    found[relative] = Path(entry.path).read_bytes()
    if not found and not problems:
        problems.append(f"{where} holds no files")
    return dict(sorted(found.items())), problems


def _unusable(relative: str) -> bool:
    try:
        _PLAIN.validate_python(relative)
    except ValidationError:
        return True
    return False
