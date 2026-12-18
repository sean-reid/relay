"""A stop that removes the check containers sets the task aside with nothing counted, and the
candidate is checked again once the loop starts."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from host_cut_support import Cut, Shell, plain
from kept_support import SCOPES, WRONG, Scene, finishing, scene
from slice_support import GOOD, altered

from relay_controller.container import SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.enduring import not_before
from relay_controller.environments import Sandboxes
from relay_controller.session import Session
from relay_controller.worker import HOST_STOPPED
from relay_domain.states import AttemptState, RunState, TaskState

SCRIPT = altered(api=(GOOD.tasks["api"][0],))


def kept(cut: Cut) -> Any:
    class Worker(finishing(SCOPES["task"])):  # type: ignore[misc]
        def host_stopped(self) -> bool:
            return cut.on

    return Worker


def carry(run: Scene, worker: Any, shell: Shell, enduring: bool) -> Any:
    return run.carry(SCRIPT, worker, runner=ContainerRunner(Sandboxes(shell)), enduring=enduring)


@pytest.mark.parametrize("enduring", [True, False])
@pytest.mark.parametrize("kind", [plain, kept], ids=["plain", "kept"])
def test_a_cut_during_the_checks_counts_nothing_and_the_candidate_is_checked_again(
    tmp_path: Path, kind: Any, enduring: bool
) -> None:
    run = scene(tmp_path, retries=0)
    cut = Cut()
    carry(run, kind(cut), Shell(cut, cutting=True), enduring)
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 0)
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.SUBMITTED
    assert attempt.result is not None
    assert attempt.result.candidate_commit is not None
    cut.on = False
    assert carry(run, kind(cut), Shell(cut, cutting=False), enduring).state is RunState.PUBLISHING
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED
    assert run.task().attempts == 1


def test_without_a_cut_the_same_sandbox_failure_costs_a_retry(tmp_path: Path) -> None:
    run = scene(tmp_path, retries=1)
    cut = Cut()

    class Away(Shell):
        def run_in_place(self, *args: Any, **named: Any) -> Finished:
            raise SandboxError("docker went away")

    carry(run, plain(cut), Away(cut, False), enduring=True)
    assert run.task().infrastructure_retries == 1


class Ending(Shell):
    """Sets the cut after the check has run to its real verdict."""

    def run_in_place(self, *args: Any, **named: Any) -> Finished:
        finished = super().run_in_place(*args, **named)
        self.cut.on = True
        return finished


def test_a_refutation_that_finished_before_the_cut_is_held_and_judged_at_the_next_start(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path, escalation=False, limit=3)
    cut = Cut()
    script = altered(api=(WRONG, GOOD.tasks["api"][0]))
    run.carry(
        script, plain(cut), runner=ContainerRunner(Sandboxes(Ending(cut, False))), enduring=True
    )
    task = run.task()
    assert (task.state, task.infrastructure_retries, task.semantic_attempts) == (
        TaskState.READY,
        0,
        0,
    )
    assert [a.state for a in run.attempts()] == [AttemptState.SUBMITTED]
    cut.on = False
    run.carry(
        script,
        plain(cut),
        runner=ContainerRunner(Sandboxes(Shell(cut, False))),
        enduring=True,
    )
    states = [a.state for a in run.attempts()]
    assert states[0] is AttemptState.REJECTED
    assert run.task().state is TaskState.ACCEPTED


@pytest.mark.parametrize(
    ("error", "held"),
    [(SandboxError("No such container"), True), (OSError("gone"), True), (KeyError("task"), False)],
    ids=["sandbox", "os", "bug"],
)
def test_only_the_errors_a_removed_container_makes_are_held_under_a_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception, held: bool
) -> None:
    run = scene(tmp_path, retries=0)
    cut = Cut(after_work=True)

    def raising(*args: Any, **named: Any) -> Any:
        raise error

    monkeypatch.setattr("relay_controller.local.verify", raising)
    runner = ContainerRunner(Sandboxes(Shell(cut, False)))
    if held:
        run.carry(SCRIPT, plain(cut), runner=runner, enduring=True)
        assert (run.task().state, run.task().infrastructure_retries) == (TaskState.READY, 0)
    else:
        with pytest.raises(KeyError):
            run.carry(SCRIPT, plain(cut), runner=runner, enduring=True)


def test_a_cut_during_the_checks_of_a_retried_task_waits_no_backoff_and_the_next_claim_clears_it(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path, retries=2)
    cut = Cut()
    script = altered(api=(GOOD.tasks["api"][0],) * 2)

    class Away(Shell):
        def run_in_place(self, *args: Any, **named: Any) -> Finished:
            raise SandboxError("docker went away")

    def go(shell: Shell) -> Any:
        return run.carry(
            script, plain(cut), runner=ContainerRunner(Sandboxes(shell)), enduring=True
        )

    go(Away(cut, False))
    assert run.task().infrastructure_retries == 1
    run.clock.wait(timedelta(hours=2))
    go(Shell(cut, True))
    task = run.task()
    assert (task.state, task.infrastructure_retries, task.blocker) == (
        TaskState.READY,
        1,
        HOST_STOPPED,
    )
    assert not_before(task, run.attempts()) is None
    cut.on = False
    assert go(Shell(cut, False)).state is RunState.PUBLISHING
    assert run.task().blocker == ""


def test_a_restart_after_a_kill_checks_a_spent_candidate_and_counts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = scene(tmp_path, retries=1)
    real = Session._move

    def move(self: Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if target is AttemptState.SUBMITTED:
            raise KeyboardInterrupt
        return moved

    with monkeypatch.context() as patch:
        patch.setattr(Session, "_move", move)
        with pytest.raises(KeyboardInterrupt):
            run.carry(SCRIPT, kept(Cut()))
    (attempt,) = run.attempts()
    assert attempt.result is not None
    assert attempt.result.budget_spent
    assert run.carry(SCRIPT, kept(Cut())).state is RunState.PUBLISHING
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED
    assert (run.task().attempts, run.task().infrastructure_retries) == (1, 0)
