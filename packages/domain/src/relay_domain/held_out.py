"""Files a check runs that the worker never sees: where they land and what is wrong with them."""

import posixpath
import re
from collections.abc import Iterable, Sequence

from relay_domain.acceptance import AcceptanceManifest, CheckAdapter, CheckDefinition
from relay_domain.bundle import (
    ATTACHMENTS_DIR,
    DECISIONS_FILE,
    INDEX_FILE,
    RUN_FILE,
    SOURCE_BUNDLE_FILE,
    SOURCE_FILE,
    BundleFile,
)
from relay_domain.environments import GO, NODE, NODE_BROWSER, OPS, RUST, TOFU
from relay_domain.identifiers import fold, glob_covers
from relay_domain.lean_imports import held_landing
from relay_domain.manifest import RunManifest


def landings(check: CheckDefinition, files: Iterable[BundleFile]) -> dict[str, BundleFile]:
    """Each file under the check's held-out directory, keyed by the path it lands at in a tree."""
    if check.held_out is None:
        return {}
    depth = len(check.held_out.split("/"))
    return {
        "/".join(entry.path.split("/")[depth:]): entry
        for entry in files
        if within(entry.path, check.held_out)
    }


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
        problems += _argv_problems(check, found)
        problems += _snapshot_problems(check, found)
        problems += _trusted_problems(check, found)
        problems += _case_problems(check, found)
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


def _trusted_problems(check: CheckDefinition, found: dict[str, BundleFile]) -> list[str]:
    """A challenge holds out exactly its trusted file, at its target, and the trusted copy of
    each upstream file, all with the pinned hashes."""
    if check.adapter is not CheckAdapter.LEAN_CHALLENGE or not found:
        return []
    entry = found.get(check.target or "")
    wanted = {held_landing(item.module): item for item in check.upstream}
    if entry is None or set(found) != {check.target, *wanted}:
        more = " and its upstream files" if wanted else ""
        return [f"challenge check {check.id} must hold out exactly its target {check.target}{more}"]
    if entry.sha256 != check.target_sha256:
        return [f"challenge check {check.id} pins a hash that is not the bundle's {check.target}"]
    return [
        f"challenge check {check.id} pins a hash that is not the bundle's {landing}"
        for landing, item in wanted.items()
        if found[landing].sha256 != item.sha256
    ]


def _argv_problems(check: CheckDefinition, found: dict[str, BundleFile]) -> list[str]:
    program = fold(posixpath.normpath(check.argv[0])) if check.argv else ""
    if program and program in {fold(path) for path in found}:
        return [
            f"check {check.id} runs {check.argv[0]}, one of its own held-out files; "
            "a held-out script must be run through an interpreter"
        ]
    return []


def _snapshot_problems(check: CheckDefinition, found: dict[str, BundleFile]) -> list[str]:
    """A held-out snapshot check holds out its expected diff, which the worker must not read."""
    if check.adapter is not CheckAdapter.SNAPSHOT or not found:
        return []
    if check.expected_diff not in found:
        return [
            f"snapshot check {check.id} holds out files but not its expected diff "
            f"{check.expected_diff}"
        ]
    return []


def _case_problems(check: CheckDefinition, found: dict[str, BundleFile]) -> list[str]:
    folded: dict[str, str] = {}
    problems = []
    for path in sorted(found):
        earlier = folded.setdefault(fold(path), path)
        if earlier != path:
            problems.append(
                f"check {check.id} holds out {earlier} and {path}, which differ only by case"
            )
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
            if earlier[0] != check.id and earlier[1] != entry.sha256:
                problems.append(
                    f"checks {earlier[0]} and {check.id} land different content at {path}"
                )
    return problems


def held_out_warnings(acceptance: AcceptanceManifest) -> list[str]:
    warnings: list[str] = []
    for check in acceptance.checks:
        if check.expected_failure is not None and _loose(check.expected_failure):
            warnings.append(
                f"check {check.id} has an expected failure that matches the empty string or has "
                "no literal character, so almost any failure matches it"
            )
        warnings += [
            f"check {check.id} has a {name} pattern that matches the empty string, so it "
            "matches every line"
            for name, patterns in (
                ("normalize", check.normalize),
                ("known_diffs", check.known_diffs),
            )
            for pattern in patterns
            if re.compile(pattern).search("") is not None
        ]
        if check.held_out is None or check.adapter is not CheckAdapter.COMMAND:
            continue
        if not check.protected_paths:
            files = {
                GO: "go.mod or go.work",
                RUST: "Cargo.toml or .cargo/config.toml",
                NODE: "package.json or vitest.config.ts",
                NODE_BROWSER: "package.json or playwright.config.ts",
                OPS: ".shellcheckrc or .editorconfig",
                TOFU: ".tflint.hcl or .terraform.lock.hcl",
            }.get(check.environment, "conftest.py or pyproject.toml")
            warnings.append(
                f"held-out check {check.id} protects no paths, so a file a task may write, such "
                f"as {files}, can change how the hidden files run"
            )
        if check.feedback_pattern is not None and _loose(check.feedback_pattern):
            warnings.append(
                f"check {check.id} has a feedback pattern that matches the empty string or has "
                "no literal character, so candidate output can be made to match it"
            )
    return warnings


_NOT_LITERAL = re.compile(r"\\.|\[[^\]]*\]|\{[^}]*\}")


def _loose(pattern: str) -> bool:
    """Whether a pattern matches nothing at all, or has no literal character to anchor it."""
    if re.compile(pattern).search("") is not None:
        return True
    return all(char in ".^$*+?|()" for char in _NOT_LITERAL.sub("", pattern))
