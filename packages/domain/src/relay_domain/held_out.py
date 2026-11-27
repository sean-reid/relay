"""Files a check runs that the worker never sees: where they land and what is wrong with them."""

from collections.abc import Iterable, Sequence

from relay_domain.acceptance import AcceptanceManifest, CheckDefinition
from relay_domain.bundle import (
    ATTACHMENTS_DIR,
    DECISIONS_FILE,
    INDEX_FILE,
    RUN_FILE,
    SOURCE_BUNDLE_FILE,
    SOURCE_FILE,
    BundleFile,
)
from relay_domain.identifiers import fold, glob_covers
from relay_domain.manifest import RunManifest


def landings(check: CheckDefinition, files: Iterable[BundleFile]) -> dict[str, BundleFile]:
    """Each file under the check's held-out directory, keyed by the path it lands at in a tree."""
    if check.held_out is None:
        return {}
    prefix = f"{check.held_out}/"
    return {entry.path[len(prefix) :]: entry for entry in files if entry.path.startswith(prefix)}


def held_out_prefixes(acceptance: AcceptanceManifest) -> tuple[str, ...]:
    return tuple(sorted({check.held_out for check in acceptance.checks if check.held_out}))


def within(path: str, directory: str) -> bool:
    return fold(path).startswith(f"{fold(directory)}/")


def overlaps(first: str, second: str) -> bool:
    """Whether two paths are the same or one lies under the other."""
    return fold(first) == fold(second) or within(first, second) or within(second, first)


def held_out_problems(
    manifest: RunManifest, acceptance: AcceptanceManifest, files: Sequence[BundleFile]
) -> list[str]:
    """Faults in the held-out files of a bundle, read against the files the bundle lists."""
    held = [check for check in acceptance.checks if check.held_out]
    problems: list[str] = []
    reserved = {
        RUN_FILE,
        manifest.brief,
        manifest.context,
        manifest.acceptance.checks_manifest,
        DECISIONS_FILE,
        SOURCE_FILE,
        SOURCE_BUNDLE_FILE,
        INDEX_FILE,
    }
    for check in held:
        found = landings(check, files)
        if not found:
            problems.append(f"check {check.id} holds out {check.held_out}, which has no files")
        for entry in found.values():
            if entry.path in reserved or within(entry.path, ATTACHMENTS_DIR):
                problems.append(f"check {check.id} holds out {entry.path}, which the bundle needs")
        for task in manifest.tasks:
            problems += [
                f"task {task.id} may write {pattern}, which covers {path}, held out by check "
                f"{check.id}"
                for path in found
                for pattern in task.writable_paths
                if glob_covers(pattern, path)
            ]
    problems += _directory_problems(held)
    problems += _landing_problems(held, files)
    return problems


def _directory_problems(held: Sequence[CheckDefinition]) -> list[str]:
    return [
        f"checks {first.id} and {second.id} hold out directories that contain one another"
        for index, first in enumerate(held)
        for second in held[index + 1 :]
        if first.held_out != second.held_out
        and overlaps(first.held_out or "", second.held_out or "")
    ]


def _landing_problems(held: Sequence[CheckDefinition], files: Sequence[BundleFile]) -> list[str]:
    seen: dict[str, tuple[str, str]] = {}
    problems: list[str] = []
    for check in held:
        for path, entry in landings(check, files).items():
            earlier = seen.setdefault(fold(path), (check.id, entry.sha256))
            if earlier[1] != entry.sha256:
                problems.append(
                    f"checks {earlier[0]} and {check.id} land different content at {path}"
                )
    return problems
