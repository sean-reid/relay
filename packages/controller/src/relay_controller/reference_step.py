"""The reference step shared by `prove --reference` and `vet --mutate-reference`: read a reference
solution, lay it over the pinned commit, and run checks on the result."""

from collections.abc import Sequence
from pathlib import Path

from relay_controller.checks import CheckRunner
from relay_controller.mutate_reference import Reference, UnreadableReferenceError, read_reference
from relay_controller.prove_classify import Kind, Verdict
from relay_controller.prove_fakes import verdict_overlay
from relay_controller.prove_handoff import Handoff
from relay_controller.verify import checked
from relay_controller.vet_diffs import Files, lay_files
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition
from relay_domain.manifest import TaskKind
from relay_domain.tasks import CheckRecord

PLAIN = {"expected_failure": None, "feedback_pattern": None}


class ReferenceFailedError(Exception):
    """A check does not pass the reference, so the reference or the check is wrong."""

    def __init__(self, check: str, reason: str) -> None:
        super().__init__(f"check {check} does not pass the reference: {reason}")
        self.check = check
        self.reason = reason


def load_reference(
    root: Path, handoff: Handoff, kinds: frozenset[TaskKind] = frozenset({TaskKind.CODE})
) -> Reference:
    """The files of `root` that some task of one of `kinds` may write. Raises
    UnreadableReferenceError when `root` cannot be read or holds none."""
    reference = read_reference(root, handoff, kinds)
    if not reference.files:
        raise UnreadableReferenceError(
            f"the reference holds no file a task may write ({reference.left_out} left out)"
        )
    return reference


def verdicts_on(
    handoff: Handoff,
    workspace: Workspace,
    runner: CheckRunner,
    checks: Sequence[CheckDefinition],
    files: Files,
    scratch: Path,
    name: str,
    evidence: str,
    touched: tuple[str, ...] | None = None,
) -> dict[str, Verdict]:
    """How each of `checks` fared on the pinned commit with `files` laid over, in `runner`, as
    plain checks: a check that did not conclude is left out."""
    return verdict_overlay(
        workspace,
        handoff.commit,
        [item.model_copy(update=PLAIN) for item in checks],
        handoff.held_out,
        runner,
        scratch / "logs",
        name,
        evidence,
        lay_files(files),
        touched,
    )


def records_on(
    handoff: Handoff,
    workspace: Workspace,
    runner: CheckRunner,
    checks: Sequence[CheckDefinition],
    files: Files,
    scratch: Path,
    name: str,
    evidence: str,
    touched: tuple[str, ...] | None = None,
) -> dict[str, CheckRecord]:
    """The record of each of `checks` of any adapter, run as the worker runs them, on the pinned
    commit with `files` laid over."""
    records = checked(
        workspace,
        checks,
        handoff.commit,
        name,
        scratch / "logs",
        evidence,
        runner,
        handoff.held_out,
        overlay=lay_files(files),
        touched=touched,
    )
    return {item.check_id: item for item in records}


def rejection(check: CheckDefinition, verdict: Verdict | None) -> ReferenceFailedError | None:
    """The error for a check that does not pass the reference, none when it does."""
    if verdict is None:
        return ReferenceFailedError(check.id, "the run did not conclude")
    if verdict.kind is not Kind.PASSES:
        return ReferenceFailedError(check.id, verdict.reason)
    return None
