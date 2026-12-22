"""The approved checks a run is judged by, `acceptance.json` in the bundle."""

import re
from enum import StrEnum
from typing import Any, Literal, Self

from pydantic import (
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

from relay_domain.base import Contract, known_version
from relay_domain.environments import FORBIDDEN_AXIOMS, environment_problem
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
from relay_domain.lean_args import args_problem
from relay_domain.lean_imports import MAX_UPSTREAM_FILES, UpstreamFile
from relay_domain.manifest import RunManifest, Task, TaskKind
from relay_domain.routes import route_policy_problem
from relay_domain.snapshot import STDOUT


class CheckOutcome(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    INCONCLUSIVE = "inconclusive"
    NOT_RUN = "not_run"
    ENVIRONMENT_ERROR = "environment_error"


class CheckAdapter(StrEnum):
    COMMAND = "command"
    SNAPSHOT = "snapshot"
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


RUNS_ARGV = frozenset({CheckAdapter.COMMAND, CheckAdapter.SNAPSHOT})
EXECUTABLE_ADAPTERS = RUNS_ARGV | LEAN_ADAPTERS


MAX_THEOREM_CHARS = 512
MAX_REQUIREMENT_CHARS = 500
MAX_REQUIREMENTS = 100
MAX_SOURCE_CHARS = 500
MAX_INSTANCES = 50
MAX_INSTANCE_CHARS = 200


def theorem_name(value: str) -> str:
    """A theorem name the driver can match against the trusted file's public targets: one word of
    bounded length, in dotted parts that are not empty, internal or quoted, and text that can be
    written to a file. Raises ValueError for any other."""
    if not value or len(value) > MAX_THEOREM_CHARS or any(c.isspace() for c in value):
        raise ValueError("a theorem name is one word of at most 512 characters")
    parts = value.split(".")
    if not all(parts) or any(part.startswith("_") for part in parts):
        raise ValueError("a theorem name has empty or internal parts")
    if "«" in value or "»" in value:
        raise ValueError("a theorem name has no quoted parts")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("a theorem name must be text") from None
    return value


HOLDS_OUT = frozenset({CheckAdapter.COMMAND, CheckAdapter.SNAPSHOT, CheckAdapter.LEAN_CHALLENGE})
MAX_SNAPSHOT_FILES = 20
MAX_PATTERNS = 20
MAX_PATTERN_CHARS = 200


class StatementInstance(Contract):
    """Arguments to apply a theorem to, and whether its proposition should hold on them."""

    args: str = Field(
        min_length=1,
        max_length=MAX_INSTANCE_CHARS,
        pattern=r"^[^\x00-\x1f\x7f]*$",
        description="Lean text for the theorem's explicit arguments, on one line.",
    )
    expect: bool = True

    @field_validator("args")
    @classmethod
    def _data_only(cls, value: str) -> str:
        if (problem := args_problem(value)) is not None:
            raise ValueError(problem)
        return value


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
    theorem: str | None = Field(default=None, pattern=r"^\S+$", max_length=MAX_THEOREM_CHARS)
    upstream: tuple[UpstreamFile, ...] = Field(default=(), max_length=MAX_UPSTREAM_FILES)
    feedback_pattern: str | None = Field(default=None, min_length=1, max_length=500)
    feedback_shows_output: bool = Field(
        default=False,
        description=(
            "Accepted so earlier specs still load; it changes nothing. The worker is shown "
            "the declared test names a feedback pattern matches, and never text a held-out "
            "check printed."
        ),
    )
    regression_guard: bool = False
    expected_failure: str | None = Field(
        default=None,
        min_length=1,
        max_length=500,
        description=(
            "A regular expression the output of a failing run must match on one line, "
            "so the check fails for the failure it was written to reproduce."
        ),
    )
    covers: tuple[Slug, ...] = Field(
        default=(),
        description="The ids of the requirements this check enforces.",
    )

    source: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_SOURCE_CHARS,
        pattern=r"^[^\x00-\x1f\x7f]*$",
        description="The sentence the trusted statement formalizes, shown beside it in review.",
    )
    instances: tuple[StatementInstance, ...] = Field(
        default=(),
        max_length=MAX_INSTANCES,
        description=(
            "Concrete arguments the statement's proposition is evaluated on before submit, "
            "with the result the owner expects."
        ),
    )

    expected_diff: RelativePath | None = Field(
        default=None,
        description=(
            "A snapshot check's expected change: a unified diff, in a file of the tree or of the "
            "held-out files, with one section for stdout and one for each snapshot file it "
            "changes. The candidate's output must equal the base output with the diff applied. "
            "Nothing is normalized except a final newline, which an output may lack. Stdout is "
            "what the command's log records, stdout and stderr together."
        ),
    )
    snapshot_files: tuple[RelativePath, ...] = Field(
        default=(),
        max_length=MAX_SNAPSHOT_FILES,
        description=(
            "Files the snapshot command writes, compared like stdout; a file the command does "
            "not write is an absent output."
        ),
    )

    normalize: tuple[str, ...] = Field(
        default=(),
        max_length=MAX_PATTERNS,
        description=(
            "Regular expressions a replay check removes from the recorded and the replayed "
            "output before it compares them. The check's process reads them as a JSON list in "
            "RELAY_NORMALIZE."
        ),
    )
    known_diffs: tuple[str, ...] = Field(
        default=(),
        max_length=MAX_PATTERNS,
        description=(
            "Regular expressions for the lines the owner expects to differ between the recorded "
            "and the replayed output; a replay check ignores them. The check's process reads "
            "them as a JSON list in RELAY_KNOWN_DIFFS."
        ),
    )

    @model_serializer(mode="wrap")
    def _omit_what_is_unset(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A check that is not a snapshot serializes as it did before snapshots existed, so the
        hash of every earlier record holds."""
        data: dict[str, Any] = handler(self)
        for name in ("expected_diff", "snapshot_files"):
            if not data.get(name):
                data.pop(name, None)
        return data

    @field_validator("theorem")
    @classmethod
    def _name_the_driver_can_find(cls, value: str | None) -> str | None:
        return None if value is None else theorem_name(value)

    def _snapshot_shape(self) -> None:
        if self.adapter is not CheckAdapter.SNAPSHOT:
            if self.expected_diff is not None or self.snapshot_files:
                raise ValueError(
                    f"check {self.id} has an expected diff or snapshot files but is not a snapshot"
                )
            return
        if self.expected_diff is None:
            raise ValueError(f"snapshot check {self.id} needs an expected_diff")
        if not self.argv:
            raise ValueError(f"snapshot check {self.id} has no argv")
        if len(set(self.snapshot_files)) != len(self.snapshot_files):
            raise ValueError(f"snapshot check {self.id} lists a snapshot file twice")
        if STDOUT in self.snapshot_files or self.expected_diff in self.snapshot_files:
            raise ValueError(
                f"snapshot check {self.id} lists stdout or its expected diff as a snapshot file"
            )
        if self.expected_failure is not None:
            raise ValueError(f"snapshot check {self.id} cannot expect a failure")

    @model_validator(mode="after")
    def _shape(self) -> Self:
        if self.regression_guard and self.adapter is not CheckAdapter.COMMAND:
            raise ValueError(f"check {self.id} is a regression guard but is not a command check")
        self._snapshot_shape()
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
        if self.feedback_shows_output and self.feedback_pattern is None:
            raise ValueError(f"check {self.id} shows feedback output without a feedback pattern")
        if self.expected_failure is not None:
            if self.adapter is not CheckAdapter.COMMAND:
                raise ValueError(f"check {self.id} expects a failure but is not a command check")
            if self.regression_guard:
                raise ValueError(
                    f"check {self.id} is a regression guard, which passes now, so it cannot "
                    "expect a failure"
                )
            try:
                re.compile(self.expected_failure)
            except re.error as error:
                raise ValueError(
                    f"check {self.id} has an expected failure that does not compile: {error}"
                ) from error
        for name, patterns in (("normalize", self.normalize), ("known_diffs", self.known_diffs)):
            if patterns and self.adapter is not CheckAdapter.COMMAND:
                raise ValueError(f"check {self.id} has {name} but is not a command check")
            for pattern in patterns:
                if not pattern or len(pattern) > MAX_PATTERN_CHARS:
                    raise ValueError(
                        f"check {self.id} has a {name} pattern that is empty or over "
                        f"{MAX_PATTERN_CHARS} characters"
                    )
                try:
                    re.compile(pattern)
                except re.error as error:
                    raise ValueError(
                        f"check {self.id} has a {name} pattern that does not compile: {error}"
                    ) from error
        if self.allowed_axioms and self.adapter is not CheckAdapter.LEAN_AXIOMS:
            raise ValueError(f"check {self.id} lists allowed axioms but is not an axioms check")
        if forbidden := sorted(set(self.allowed_axioms) & set(FORBIDDEN_AXIOMS)):
            raise ValueError(f"check {self.id} allows {', '.join(forbidden)}, which proves nothing")
        if self.adapter in RUNS_ARGV and not self.argv:
            raise ValueError(f"command check {self.id} has no argv")
        if self.adapter is CheckAdapter.LEAN_CHALLENGE and not (self.target and self.target_sha256):
            raise ValueError(f"challenge check {self.id} needs a target and its sha256")
        if (self.target is None) != (self.target_sha256 is None):
            raise ValueError(f"check {self.id} gives a target without its hash, or the reverse")
        if self.theorem is not None and self.adapter is not CheckAdapter.LEAN_CHALLENGE:
            raise ValueError(f"check {self.id} names a theorem but is not a challenge")
        if self.upstream and self.adapter is not CheckAdapter.LEAN_CHALLENGE:
            raise ValueError(f"check {self.id} lists upstream files but is not a challenge")
        if (self.source or self.instances) and self.adapter is not CheckAdapter.LEAN_CHALLENGE:
            raise ValueError(f"check {self.id} has a source or instances but is not a challenge")
        modules = [item.module for item in self.upstream]
        if len(set(modules)) != len(modules):
            raise ValueError(f"check {self.id} lists an upstream module twice")
        return self


UNMOUNTABLE = frozenset(',"\n\r')


class Requirement(Contract):
    """One thing the work must do, stated by the owner and traced to the checks that enforce it."""

    id: Slug
    text: str = Field(
        min_length=1, max_length=MAX_REQUIREMENT_CHARS, pattern=r"^[^\x00-\x1f\x7f]*$"
    )


class AcceptanceManifest(Contract):
    schema_version: Literal["1.0", "1.1", "1.2"]
    checks: tuple[CheckDefinition, ...] = Field(min_length=1)
    requirements: tuple[Requirement, ...] = Field(default=(), max_length=MAX_REQUIREMENTS)

    @field_validator("schema_version", mode="before")
    @classmethod
    def _readable(cls, value: object) -> object:
        return known_version(value, ("1.0", "1.1", "1.2"))

    @model_validator(mode="after")
    def _unique(self) -> Self:
        if self.schema_version == "1.0" and any(c.normalize or c.known_diffs for c in self.checks):
            raise ValueError("normalize and known_diffs need schema_version 1.1")
        if self.schema_version != "1.2" and any(
            c.adapter is CheckAdapter.SNAPSHOT for c in self.checks
        ):
            raise ValueError("a snapshot check needs schema_version 1.2")
        ids = [check.id for check in self.checks]
        duplicates = sorted({check_id for check_id in ids if ids.count(check_id) > 1})
        if duplicates:
            raise ValueError(f"duplicate check ids: {', '.join(duplicates)}")
        return self

    @model_validator(mode="after")
    def _covered_requirements_exist(self) -> Self:
        wanted = [item.id for item in self.requirements]
        repeated = sorted({name for name in wanted if wanted.count(name) > 1})
        if repeated:
            raise ValueError(f"duplicate requirement ids: {', '.join(repeated)}")
        for check in self.checks:
            unknown = [name for name in check.covers if name not in wanted]
            if unknown:
                raise ValueError(
                    f"check {check.id} covers the unknown requirements: {', '.join(unknown)}"
                )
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
    problems += _guard_problems(manifest, defined)
    problems += _snapshot_dependency_problems(manifest, defined)
    problems += _change_problems(manifest, defined)
    problems += _unexecutable_problems(acceptance)
    problems += _route_problems(manifest)
    problems += _unwritable_problems(manifest, defined)
    problems += _lean_problems(manifest, defined)
    problems += _check_problems(acceptance, problems)
    problems += _shared_proof_problems(manifest, defined)
    problems += _upstream_problems(manifest, defined)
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


def _guard_problems(manifest: RunManifest, defined: dict[str, CheckDefinition]) -> list[str]:
    """One problem for each task, other than a refactor, whose checks are all regression guards."""
    return [
        f"task {task.id} has only regression guards, which pass now; give it a check that fails now"
        for task in manifest.tasks
        if not task.refactor
        and task.acceptance_checks
        and all(
            check_id in defined and defined[check_id].regression_guard
            for check_id in task.acceptance_checks
        )
    ]


def _snapshot_dependency_problems(
    manifest: RunManifest, defined: dict[str, CheckDefinition]
) -> list[str]:
    """One problem for each task with a snapshot check that depends on another task: the base the
    check compares with merges what the dependencies delivered, so its expected diff would be
    applied to different output than the source commit prints."""
    return [
        f"task {task.id} depends on other tasks and has the snapshot check {check_id}, whose "
        "expected diff is written against the source commit's output"
        for task in manifest.tasks
        if task.depends_on
        for check_id in task.acceptance_checks
        if check_id in defined and defined[check_id].adapter is CheckAdapter.SNAPSHOT
    ]


def _change_problems(manifest: RunManifest, defined: dict[str, CheckDefinition]) -> list[str]:
    """One problem for each change task with no snapshot check, the check that holds the change
    to the diff it names."""
    return [
        f"task {task.id} is a change but has no snapshot check"
        for task in manifest.tasks
        if task.change
        and not any(
            check_id in defined and defined[check_id].adapter is CheckAdapter.SNAPSHOT
            for check_id in task.acceptance_checks
        )
    ]


def _unexecutable_problems(acceptance: AcceptanceManifest) -> list[str]:
    """One problem for each check whose adapter nothing can run."""
    return [
        f"check {check.id} uses the {check.adapter.value} adapter, which nothing can run; "
        "use a command check"
        for check in acceptance.checks
        if check.adapter not in EXECUTABLE_ADAPTERS
    ]


def _route_problems(manifest: RunManifest) -> list[str]:
    found = [route_policy_problem(task.route_policy, f"task {task.id}") for task in manifest.tasks]
    escalation = manifest.execution.escalation
    if escalation is not None:
        found.append(route_policy_problem(escalation.to, "execution.escalation"))
    return [problem for problem in found if problem]


def _shared_proof_problems(manifest: RunManifest, defined: dict[str, CheckDefinition]) -> list[str]:
    """One proof file belongs to the Lean checks of one task."""
    owners: dict[str, list[str]] = {}
    for task in manifest.tasks:
        for check_id in task.acceptance_checks:
            check = defined.get(check_id)
            if check is not None and check.adapter in LEAN_ADAPTERS and check.proof_file:
                tasks = owners.setdefault(str(check.proof_file), [])
                if task.id not in tasks:
                    tasks.append(task.id)
    return [
        f"the Lean checks of tasks {' and '.join(tasks)} name the same proof file {file}"
        for file, tasks in owners.items()
        if len(tasks) > 1
    ]


def _dependencies(manifest: RunManifest, task_id: str) -> set[str]:
    """The tasks `task_id` depends on, directly or through others."""
    by_id = {task.id: task for task in manifest.tasks}
    found: set[str] = set()
    pending = list(by_id[task_id].depends_on)
    while pending:
        current = pending.pop()
        if current not in found:
            found.add(current)
            pending.extend(by_id[current].depends_on)
    return found


def _proof_checks(
    manifest: RunManifest, defined: dict[str, CheckDefinition]
) -> dict[str, CheckDefinition]:
    """The challenge check of each proof task, by task id."""
    found: dict[str, CheckDefinition] = {}
    for task in manifest.tasks:
        for check_id in task.acceptance_checks:
            check = defined.get(check_id)
            if check is not None and check.adapter is CheckAdapter.LEAN_CHALLENGE:
                found[task.id] = check
    return found


def _upstream_problems(manifest: RunManifest, defined: dict[str, CheckDefinition]) -> list[str]:
    """Each upstream file of a proof task is pinned: one no task writes, or the proof file of a
    task it depends on, with that task's own trusted statement."""
    challenges = _proof_checks(manifest, defined)
    problems: list[str] = []
    for task in manifest.tasks:
        check = challenges.get(task.id)
        if check is None:
            continue
        for item in check.upstream:
            if item.path == check.proof_file:
                problems.append(f"task {task.id} lists its own proof file {item.path} as upstream")
            elif item.owner is None:
                problems += [
                    f"task {other.id} may write {pattern}, which covers upstream file "
                    f"{item.path} of task {task.id}, so it is not fixed"
                    for other in manifest.tasks
                    for pattern in other.writable_paths
                    if glob_covers(pattern, item.path)
                ]
            else:
                problems += _owner_problems(manifest, challenges, task, item)
    return problems


def _owner_problems(
    manifest: RunManifest,
    challenges: dict[str, CheckDefinition],
    task: Task,
    item: UpstreamFile,
) -> list[str]:
    owner = challenges.get(item.owner or "")
    if owner is None or owner.proof_file != item.path:
        return [
            f"task {task.id} says {item.path} is the proof file of task {item.owner}, "
            "which it is not"
        ]
    if item.owner not in _dependencies(manifest, task.id):
        return [
            f"task {task.id} imports {item.module}, the proof file of task {item.owner}, "
            f"which it does not depend on"
        ]
    if item.sha256 != owner.target_sha256:
        return [
            f"task {task.id} pins {item.path} to a hash that is not the trusted statement of "
            f"task {item.owner}"
        ]
    return []


def _check_problems(acceptance: AcceptanceManifest, known: list[str]) -> list[str]:
    """Faults of any check in the acceptance file, whether or not a task requires it."""
    problems: list[str] = []
    for check in acceptance.checks:
        found = environment_problem(
            check.environment, f"check {check.id}", lean=check.adapter in LEAN_ADAPTERS
        )
        if found and found not in known and found not in problems:
            problems.append(found)
        for what, path in (
            ("proof file", check.proof_file),
            ("target", check.target),
            ("held-out directory", check.held_out),
            ("expected diff", check.expected_diff),
        ):
            if path is not None and UNMOUNTABLE & set(path):
                problems.append(
                    f"check {check.id} names a {what} with a comma, a quote or a line break"
                )
    return problems


def _lean_problems(manifest: RunManifest, defined: dict[str, CheckDefinition]) -> list[str]:
    """Environments are known, and the Lean checks of one task are one set that agrees."""
    problems: list[str] = []
    for task in manifest.tasks:
        proof = task.kind is TaskKind.LEAN_PROOF
        found = environment_problem(task.environment, f"task {task.id}", lean=proof)
        problems += [found] if found else []
        checks = [defined[c] for c in task.acceptance_checks if c in defined]
        for check in checks:
            found = environment_problem(
                check.environment, f"check {check.id}", lean=check.adapter in LEAN_ADAPTERS
            )
            problems += [found] if found and found not in problems else []
        lean = [check for check in checks if check.adapter in LEAN_ADAPTERS]
        if lean or proof:
            problems += _lean_task_problems(task, lean)
    return problems


def _lean_task_problems(task: Task, lean: list[CheckDefinition]) -> list[str]:
    problems: list[str] = []
    adapters = [check.adapter for check in lean]
    repeated = sorted({a.value for a in adapters if adapters.count(a) > 1})
    if repeated:
        problems.append(f"task {task.id} has more than one {', '.join(repeated)} check")
    missing = sorted(a.value for a in LEAN_ADAPTERS if a not in adapters)
    if missing and task.kind is TaskKind.LEAN_PROOF:
        problems.append(f"proof task {task.id} lacks the checks {', '.join(missing)}")
    elif missing:
        problems.append(f"task {task.id} has Lean checks and lacks the checks {', '.join(missing)}")
    if len({check.proof_file for check in lean}) > 1:
        problems.append(f"the Lean checks of task {task.id} name different proof files")
    if len({check.environment for check in lean}) > 1:
        problems.append(f"the Lean checks of task {task.id} run in different environments")
    proof_file = lean[0].proof_file if lean else None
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
        if check.adapter in RUNS_ARGV and not check.protected_paths and check.held_out is None
    ]
    warnings += [
        f"snapshot check {check.id} does not protect {path}, so a task may rewrite what it "
        "is judged against"
        for check in acceptance.checks
        if check.adapter is CheckAdapter.SNAPSHOT
        for path in (
            *([check.expected_diff] if check.held_out is None else []),
            *check.snapshot_files,
        )
        if path is not None and not any(glob_covers(pin, path) for pin in check.protected_paths)
    ]
    warnings += [
        f"task {task.id} is a refactor but none of its checks is a regression guard"
        for task in manifest.tasks
        if task.refactor
        and not any(
            check.regression_guard
            for check in acceptance.checks
            if check.id in task.acceptance_checks
        )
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
