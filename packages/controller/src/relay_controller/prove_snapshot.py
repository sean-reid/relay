"""What the pinned commit says about a snapshot check: it must run the same twice, apply its
expected diff to what it prints, and change something."""

import time

from relay_controller.check_result import Executed
from relay_controller.checks import CheckRunner
from relay_controller.held_out import HeldOutFiles, OverlayError, ShortOfRoomError
from relay_controller.prove_classify import Kind, Verdict, clipped
from relay_controller.snapshot_checks import (
    Captured,
    OutputTooLargeError,
    capture,
    diff_text,
    differing,
    names_of,
    settled,
)
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.manifest import Task
from relay_domain.snapshot import SnapshotDiffError, expected_outputs

DEPENDENT = (
    "the task depends on other tasks, whose work the base of its attempts includes, so its "
    "expected diff would be applied to different output than the source commit prints"
)
EXPECTED_CHANGE_MISSING = "the pinned commit does not make the expected change yet"


def _refused(reason: str, status: int | None = None, environment: bool = False) -> Verdict:
    return Verdict(Kind.WRONG_REASON, status, clipped(reason), environment=environment)


def _not_passing(which: str, ran: Executed) -> Verdict:
    return _refused(
        f"the command did not pass on the pinned commit, {which} run: {ran.detail}",
        ran.status,
        environment=ran.fault is not None or ran.outcome is CheckOutcome.ENVIRONMENT_ERROR,
    )


def _verdict(
    definition: CheckDefinition, first: Captured, second: Captured, diff: bytes | None
) -> Verdict:
    for which, run in (("first", first), ("second", second)):
        if run.executed.outcome is not CheckOutcome.PASSED:
            return _not_passing(which, run.executed)
    unstable = differing(settled(first.outputs), second.outputs)
    if unstable:
        return _refused(
            f"it is not deterministic: {', '.join(unstable)} differs between two runs on the "
            "pinned commit, so no expected diff can hold"
        )
    if diff is None:
        return _refused(f"handoff error: the expected diff {definition.expected_diff} is missing")
    try:
        wanted = expected_outputs(first.outputs, diff, names_of(definition))
    except SnapshotDiffError as error:
        return _refused(f"handoff error: {error}")
    if not differing(wanted, first.outputs):
        return _refused("the expected diff changes nothing, so the check passes now")
    return Verdict(Kind.FAILS, 0, EXPECTED_CHANGE_MISSING)


def prove_snapshot(
    task: Task,
    definition: CheckDefinition,
    workspace: Workspace,
    commit: str,
    name: str,
    runner: CheckRunner,
    held_out: HeldOutFiles,
) -> tuple[Verdict, float]:
    """The verdict on `definition` at `commit` and the seconds it took: the command is run twice
    on the commit, and the expected diff is applied to what it printed."""
    started = time.monotonic()
    if task.depends_on:
        return _refused(DEPENDENT), 0.0
    tree = workspace.export(commit, name)
    try:
        files = held_out.get(definition.id)
        first = capture(definition, tree, runner, files)
        second = capture(definition, tree, runner, files)
        diff = diff_text(definition, tree, files)
        verdict = _verdict(definition, first, second, diff)
    except (OverlayError, ShortOfRoomError):
        verdict = _refused("the tree could not be copied for a run", environment=True)
    except OutputTooLargeError as error:
        verdict = _refused(f"an output is too large to compare: {error}")
    finally:
        workspace.remove(tree)
    return verdict, time.monotonic() - started
