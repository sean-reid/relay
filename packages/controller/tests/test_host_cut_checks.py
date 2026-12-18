"""A stop that removes the check containers sets the task aside with nothing counted, and the
candidate is checked again once the loop starts."""

import subprocess
from pathlib import Path
from typing import Any

import pytest
from kept_support import SCOPES, WRONG, Scene, finishing, scene
from slice_support import GOOD, altered

from relay_controller.container import SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.scripted import ScriptedWorker
from relay_domain.states import AttemptState, RunState, TaskState

SCRIPT = altered(api=(GOOD.tasks["api"][0],))


class Cut:
    def __init__(self, after_work: bool = False) -> None:
        self.on = False
        self.after_work = after_work


class Shell:
    """A check sandbox that, while `cutting`, is cut off as it starts: the host sets the cut and
    the container's removal raises, as the stop does."""

    def __init__(self, cut: Cut, cutting: bool) -> None:
        self.cut, self.cutting = cut, cutting

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(
        self, argv: list[str], tree: Path, *, env: dict[str, str], timeout_seconds: float, log: Path
    ) -> Finished:
        if self.cutting:
            self.cut.on = True
            raise SandboxError("No such container")
        done = subprocess.run(argv, cwd=tree, capture_output=True)
        log.write_bytes(done.stdout + done.stderr)
        return Finished(done.returncode, False)


def plain(cut: Cut) -> Any:
    class Worker(ScriptedWorker):
        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Any) -> Any:
            result = super().work(assignment)
            cut.on = cut.on or cut.after_work
            return result

        def host_stopped(self) -> bool:
            return cut.on

    return Worker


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
