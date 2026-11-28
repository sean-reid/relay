"""The approved checks a run is judged by, `acceptance.json` in the bundle."""

import re
from enum import StrEnum
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.base import Contract
from relay_domain.identifiers import (
    RESERVED_PATHS,
    RelativeGlob,
    RelativePath,
    Sha256,
    Slug,
    VersionedRef,
    fold,
    glob_covers,
    may_write,
)
from relay_domain.manifest import RunManifest, TaskKind


class CheckOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    NOT_RUN = "not_run"
    ENVIRONMENT_ERROR = "environment_error"


class CheckAdapter(StrEnum):
    COMMAND = "command"
    LEAN_BUILD = "lean_build"
    LEAN_AXIOMS = "lean_axioms"
    LEAN_CHALLENGE = "lean_challenge"
    LEAN_RECHECK = "lean_recheck"
    DOCUMENT_BUILD = "document_build"
    CLAIM_MAP = "claim_map"


LEAN_ADAPTERS = frozenset(
    {
        CheckAdapter.LEAN_BUILD,
        CheckAdapter.LEAN_AXIOMS,
        CheckAdapter.LEAN_CHALLENGE,
        CheckAdapter.LEAN_RECHECK,
    }
)


HOLDS_OUT = frozenset({CheckAdapter.COMMAND, CheckAdapter.LEAN_CHALLENGE})


class CheckDefinition(Contract):
    id: Slug
    adapter: CheckAdapter
    version: int = Field(ge=1)
    environment: VersionedRef
    argv: tuple[str, ...] = ()
    timeout_seconds: int = Field(ge=1, le=6 * 3600)
    target: RelativePath | None = None
    target_sha256: Sha256 | None = None
    required_outputs: tuple[RelativePath, ...] = ()
    allowed_axioms: tuple[str, ...] = ()
    protected_paths: tuple[RelativeGlob, ...] = ()
    held_out: RelativePath | None = None
    proof_file: RelativePath | None = None
    feedback_pattern: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.held_out is not None and self.adapter not in HOLDS_OUT:
            raise ValueError(f"check {self.id} holds out files but is not a command or challenge")
        if self.adapter is CheckAdapter.LEAN_CHALLENGE and self.held_out is None:
            raise ValueError(f"challenge check {self.id} needs a held-out trusted file")
        if (self.adapter in LEAN_ADAPTERS) != (self.proof_file is not None):
            raise ValueError(
                f"check {self.id} needs a proof file if and only if it is a Lean check"
            )
        if self.feedback_pattern is not None:
            if self.held_out is None or self.adapter is not CheckAdapter.COMMAND:
                raise ValueError(f"check {self.id} has a feedback pattern without held-out files")
            try:
                re.compile(self.feedback_pattern)
            except re.error as error:
                raise ValueError(
                    f"check {self.id} has a feedback pattern that does not compile: {error}"
                ) from error
        if self.adapter is CheckAdapter.COMMAND and not self.argv:
            raise ValueError(f"command check {self.id} has no argv")
        if self.adapter is CheckAdapter.LEAN_CHALLENGE and not (self.target and self.target_sha256):
            raise ValueError(f"challenge check {self.id} needs a target and its sha256")
        if (self.target is None) != (self.target_sha256 is None):
            raise ValueError(f"check {self.id} gives a target without its hash, or the reverse")
        return self


class AcceptanceManifest(Contract):
    schema_version: Literal["1.0"]
    checks: tuple[CheckDefinition, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique(self) -> Self:
        ids = [check.id for check in self.checks]
        duplicates = sorted({check_id for check_id in ids if ids.count(check_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate check ids: {', '.join(duplicates)}")
        return self

    def check(self, check_id: str) -> CheckDefinition:
        for check in self.checks:
            if check.id == check_id:
                return check
        raise KeyError(check_id)


def bundle_problems(manifest: RunManifest, acceptance: AcceptanceManifest) -> list[str]:
    """Faults that only show when the run manifest and its acceptance manifest are read together."""
    defined = {check.id: check for check in acceptance.checks}
    problems: list[str] = []
    for task in manifest.tasks:
        absent = [check_id for check_id in task.acceptance_checks if check_id not in defined]
        if absent:
            problems.append(f"task {task.id} requires undefined checks: {', '.join(absent)}")
        if task.kind is TaskKind.LEAN_PROOF and not any(
            check_id in defined
            and defined[check_id].adapter is CheckAdapter.LEAN_CHALLENGE
            and defined[check_id].target == task.trusted_target
            for check_id in task.acceptance_checks
        ):
            problems.append(
                f"proof task {task.id} has no challenge check against its trusted target "
                f"{task.trusted_target}"
            )
    problems += _unwritable_problems(manifest, defined)
    problems += _lean_problems(manifest, defined)
    for check in acceptance.checks:
        if check.target is None:
            continue
        for task in manifest.tasks:
            for pattern in task.writable_paths:
                if glob_covers(pattern, check.target):
                    problems.append(
                        f"task {task.id} may write {pattern}, which covers the target "
                        f"{check.target} of check {check.id}"
                    )
    return problems


def _lean_problems(manifest: RunManifest, defined: dict[str, CheckDefinition]) -> list[str]:
    """Lean checks of one task read one proof file in one environment, and the file is writable."""
    problems: list[str] = []
    for task in manifest.tasks:
        lean = [
            defined[check_id]
            for check_id in task.acceptance_checks
            if check_id in defined and defined[check_id].adapter in LEAN_ADAPTERS
        ]
        if not lean:
            continue
        if len({check.proof_file for check in lean}) > 1:
            problems.append(f"the Lean checks of task {task.id} name different proof files")
        if len({check.environment for check in lean}) > 1:
            problems.append(f"the Lean checks of task {task.id} run in different environments")
        challenges = sum(check.adapter is CheckAdapter.LEAN_CHALLENGE for check in lean)
        verifying = any(check.adapter is not CheckAdapter.LEAN_BUILD for check in lean)
        if challenges > 1 or (verifying and challenges == 0):
            problems.append(
                f"task {task.id} needs exactly one challenge beside its verifying checks"
            )
        proof_file = lean[0].proof_file
        if proof_file is not None and not may_write(task.writable_paths, proof_file):
            problems.append(f"task {task.id} may not write its proof file {proof_file}")
    return problems


def _literal_prefix(glob: str) -> list[str]:
    segments = []
    for segment in fold(glob).split("/"):
        if any(char in segment for char in "*?"):
            break
        segments.append(segment)
    return segments


def certainly_covers(pin: str, writable: str) -> bool:
    """Whether every path `writable` can match lies under `pin`, which must be a directory or `dir/**`."""
    if fold(pin) == fold(writable):
        return True
    segments = fold(pin).split("/")
    if segments[-1] == "**":
        segments = segments[:-1]
    if any(char in segment for segment in segments for char in "*?"):
        return False
    return _literal_prefix(writable)[: len(segments)] == segments


def certainly_reserved(writable: str) -> bool:
    """Whether every path `writable` can match is one no candidate may change."""
    if any(certainly_covers(pin, writable) for pin in RESERVED_PATHS):
        return True
    return not any(char in writable for char in "*?") and any(
        glob_covers(pin, writable) for pin in RESERVED_PATHS
    )


def _unwritable_problems(manifest: RunManifest, defined: dict[str, CheckDefinition]) -> list[str]:
    problems: list[str] = []
    for task in manifest.tasks:
        if task.writable_paths and all(certainly_reserved(item) for item in task.writable_paths):
            problems.append(
                f"every writable path of task {task.id} is reserved, so it could write nothing"
            )
        protected = tuple(
            pattern
            for check_id in task.acceptance_checks
            if check_id in defined
            for pattern in defined[check_id].protected_paths
        )
        if (
            protected
            and task.writable_paths
            and all(
                any(certainly_covers(pin, pattern) for pin in protected)
                for pattern in task.writable_paths
            )
        ):
            problems.append(
                f"every writable path of task {task.id} is protected by its own checks, "
                "so it could write nothing"
            )
    return problems


def bundle_warnings(manifest: RunManifest, acceptance: AcceptanceManifest) -> list[str]:
    """Holes that do not stop a run: unpinned commands and protected paths another task may write."""
    warnings = [
        f"check {check.id} runs a command and protects no paths, so nothing pins the files it runs"
        for check in acceptance.checks
        if check.adapter is CheckAdapter.COMMAND
        and not check.protected_paths
        and check.held_out is None
    ]
    used = {check_id for task in manifest.tasks for check_id in task.acceptance_checks}
    for check in acceptance.checks:
        if check.id not in used:
            continue
        for task in manifest.tasks:
            if check.id in task.acceptance_checks:
                continue
            for pattern in task.writable_paths:
                if any(certainly_covers(pin, pattern) for pin in check.protected_paths):
                    warnings.append(
                        f"task {task.id} may write {pattern}, which check {check.id} protects, "
                        "so the task's candidate will be refused if it does"
                    )
    return warnings
