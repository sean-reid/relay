"""The Rust paths a manifest or a cargo config points code at, which no name-based default covers."""

import posixpath
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path

from relay_cli.init_files import literal_pattern, tracked_file
from relay_domain.identifiers import glob_covers

MAX_MANIFESTS = 200
CONFIGS = (".cargo/config.toml", ".cargo/config")
SOURCE_KEYS = ("directory", "local-registry")
VENDORED = "vendor"


def _parsed(repo: Path, path: str) -> Mapping[str, object] | None:
    raw = tracked_file(repo, path)
    if raw is None:
        return None
    try:
        return tomllib.loads(raw.decode())
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _inside(base: str, relative: str) -> str | None:
    """`relative` resolved against `base`, or None when it leaves the tree or is absolute."""
    if relative.startswith(("/", "\\", "~")) or relative[1:2] == ":":
        return None
    joined = posixpath.normpath(posixpath.join(base, relative))
    return None if joined in (".", "..") or joined.startswith("../") else joined


def _vendor_directories(repo: Path, config: str) -> list[str | None]:
    """The directories a cargo config reads crate sources from, None for one that leaves the tree."""
    found = _parsed(repo, config)
    sources = found.get("source") if found else None
    if not isinstance(sources, dict):
        return []
    base = posixpath.dirname(posixpath.dirname(config))
    return [
        _inside(base, value)
        for table in sources.values()
        if isinstance(table, dict)
        for key in SOURCE_KEYS
        if isinstance(value := table.get(key), str)
    ]


def _manifest_targets(parsed: Mapping[str, object]) -> tuple[str | None, bool]:
    """The build script a manifest names, and whether its library is a proc-macro."""
    package = parsed.get("package")
    build = package.get("build") if isinstance(package, dict) else None
    library = parsed.get("lib")
    macro = isinstance(library, dict) and (
        library.get("proc-macro") is True or library.get("proc_macro") is True
    )
    return (build if isinstance(build, str) else None), macro


def manifest_protected(
    repo: Path,
    paths: frozenset[str],
    left_out: list[str],
    notes: list[str],
    covered: Iterable[str] = (),
) -> tuple[str, ...]:
    """The paths the committed manifests and cargo configs name as code a check runs: the
    directories cargo reads crate sources from, a build script under any name, and the directory
    of every proc-macro crate. A path that cannot stand as a pattern is added to `left_out`; a
    proc-macro crate that is the whole tree, or manifests past the cap, add a line to `notes`.
    A path a pattern of `covered` already reaches is not repeated."""
    pinned = tuple(covered)
    own = sorted(p for p in paths if f"/{VENDORED}/" not in f"/{p}")
    found: list[str] = []

    def protect(target: str | None, whole: bool, label: str) -> None:
        if target is None:
            notes.append(f"{label} is outside the tree, so it cannot be protected")
        elif literal_pattern(target):
            probe = f"{target}/x" if whole else target
            if not any(glob_covers(pattern, probe) for pattern in pinned):
                found.append(f"{target}/**" if whole else target)
        else:
            left_out.append(target)

    for config in (p for p in own if p.endswith(CONFIGS)):
        for directory in _vendor_directories(repo, config):
            protect(directory, True, f"{config} names a source directory that")
    manifests = [p for p in own if p.split("/")[-1] == "Cargo.toml"]
    if len(manifests) > MAX_MANIFESTS:
        notes.append(
            f"the commit has {len(manifests)} manifests, so init read none of them for build "
            "scripts and proc-macro crates; list those in protected_paths"
        )
        manifests = []
    for manifest in manifests:
        parsed = _parsed(repo, manifest)
        if parsed is None:
            continue
        directory = posixpath.dirname(manifest)
        build, macro = _manifest_targets(parsed)
        if build is not None:
            protect(_inside(directory, build), False, f"{manifest} names a build script that")
        if macro and directory:
            protect(directory, True, directory)
        elif macro:
            notes.append(
                f"{manifest} is a proc-macro crate at the root of the tree, so it cannot be "
                "protected by default: it is the code under test"
            )
    return tuple(dict.fromkeys(found))
