"""A candidate kept beside a spent budget is checked again when the sandbox fails, and settled when
its task ends."""

import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from control_support import ask
from kept_support import RIGHT, SCOPES, Scene, finishing, scene
from slice_support import OWNER, altered

from relay_controller.container import SandboxError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.questions import KEPT_NOTE
from relay_controller.session import Session
from relay_domain.control import Wanted
from relay_domain.questions import STOP, TRY_AGAIN
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local_control import LocalControl

HOUR2 = timedelta(hours=2)
SCRIPT = altered(api=(RIGHT,))


class Shell:
    """The shell environment's sandbox: it raises a sandbox error for each check while `down`,
    and otherwise runs the check's command on the candidate's tree."""

    def __init__(self, down: bool = False, missing: bool = False) -> None:
        self.down, self.missing, self.runs = down, missing, 0

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return not self.missing

    def run_in_place(
        self, argv: list[str], tree: Path, *, env: dict[str, str], timeout_seconds: float, log: Path
    ) -> Finished:
        self.runs += 1
        if self.down:
            raise SandboxError("docker went away")
        done = subprocess.run(argv, cwd=tree, capture_output=True)
        log.write_bytes(done.stdout + done.stderr)
        return Finished(done.returncode, False)


def runner(shell: Shell) -> ContainerRunner:
    return ContainerRunner(Sandboxes(shell))


class Run:
    def __init__(self, tmp_path: Path, retries: int = 2, name: str = "s") -> None:
        self.scene: Scene = scene(tmp_path, retries=retries, name=name)
        self.control = LocalControl(self.scene.store)
        self.heard: list[Any] = []

    def carry(self, shell: Shell, *, enduring: bool = True, **options: Any) -> Any:
        heard = self.heard

        class Notifier:
            def notify(self, notice: Any) -> None:
                heard.append(notice)

        return self.scene.carry(
            SCRIPT,
            finishing(SCOPES["task"]),
            runner=runner(shell),
            enduring=enduring,
            notifier=Notifier(),
            control=self.control,
            **options,
        )

    def wait(self) -> None:
        self.scene.clock.wait(HOUR2)

    def task(self) -> Any:
        return self.scene.task()

    def attempts(self) -> Any:
        return self.scene.attempts()


def test_enduring_mode_checks_a_kept_candidate_again_after_a_sandbox_failure_and_waits_between(
    tmp_path: Path,
) -> None:
    run, shell = Run(tmp_path), Shell(down=True)
    run.carry(shell)
    assert (run.task().infrastructure_retries, run.task().state) == (1, TaskState.READY)
    assert run.task().blocker.startswith("the checks could not be run to a verdict: ")
    run.carry(shell)
    assert run.task().infrastructure_retries == 1
    for expected in (2, 3):
        run.wait()
        run.carry(shell)
        assert run.task().infrastructure_retries == expected
    shell.down = False
    run.carry(shell)
    assert run.task().state is TaskState.READY
    run.wait()
    assert run.carry(shell).state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.attempts, task.infrastructure_retries) == (TaskState.ACCEPTED, 1, 3)
    assert [a.state for a in run.attempts()] == [AttemptState.ACCEPTED]
    assert [n.count for n in run.heard] == [3]


def test_a_kept_candidate_is_accepted_once_docker_is_back_outside_enduring_mode(
    tmp_path: Path,
) -> None:
    run, shell = Run(tmp_path), Shell(down=True)

    real = shell.run_in_place

    def once_down(*args: Any, **kwargs: Any) -> Finished:
        try:
            return real(*args, **kwargs)
        finally:
            shell.down = False

    shell.run_in_place = once_down  # type: ignore[method-assign]
    assert run.carry(shell, enduring=False).state is RunState.PUBLISHING
    assert (run.task().attempts, run.task().infrastructure_retries) == (1, 1)


def test_ordinary_mode_fails_a_kept_candidate_whose_sandbox_never_recovers(
    tmp_path: Path,
) -> None:
    run, shell = Run(tmp_path), Shell(down=True)
    assert run.carry(shell, enduring=False).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.attempts, task.infrastructure_retries) == (TaskState.FAILED, 1, 3)
    assert task.blocker.startswith("infrastructure retries ran out: ")
    assert [a.state for a in run.attempts()] == [AttemptState.REJECTED]


@pytest.mark.parametrize("enduring", [True, False])
def test_a_program_the_candidate_does_not_own_that_is_missing_blocks_the_task_at_once(
    tmp_path: Path, enduring: bool
) -> None:
    run, shell = Run(tmp_path), Shell(missing=True)
    run.carry(shell, enduring=enduring)
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.BLOCKED, 1)
    assert [a.state for a in run.attempts()] == [AttemptState.SUBMITTED]
    (question,) = run.scene.store.questions(run.scene.run_id)
    assert question.text.endswith(KEPT_NOTE)
    assert "next attempt" not in question.text
    assert shell.runs == 0


def test_an_answer_lets_a_blocked_kept_candidate_start_once_and_a_later_failure_backs_off(
    tmp_path: Path,
) -> None:
    run = Run(tmp_path)
    run.carry(Shell(missing=True))
    (question,) = run.scene.store.questions(run.scene.run_id)
    run.scene.store.answer_question(question, TRY_AGAIN, OWNER, run.scene.clock())
    shell = Shell(down=True)
    run.carry(shell)
    assert (run.task().infrastructure_retries, run.task().state) == (1, TaskState.READY)
    run.carry(shell)
    assert run.task().infrastructure_retries == 1
    run.wait()
    run.carry(shell)
    assert run.task().infrastructure_retries == 2
    run.carry(shell)
    assert run.task().infrastructure_retries == 2
    shell.down = False
    run.wait()
    assert run.carry(shell).state is RunState.PUBLISHING
    assert (run.task().state, run.task().attempts) == (TaskState.ACCEPTED, 1)


def test_the_deadline_settles_the_attempt_of_a_kept_candidate_and_a_repeat_finishes_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, shell = Run(tmp_path), Shell(down=True)
    run.carry(shell)
    assert run.task().state is TaskState.READY
    run.scene.clock.wait(timedelta(hours=800))
    store = run.scene.store
    real = store.advance

    def advance(record: Any, target: Any, **kwargs: Any) -> Any:
        moved = real(record, target, **kwargs)
        if target is AttemptState.CANCELLED:
            raise KeyboardInterrupt
        return moved

    with monkeypatch.context() as patch:
        patch.setattr(store, "advance", advance)
        with pytest.raises(KeyboardInterrupt):
            run.carry(shell)
    assert [a.state for a in run.attempts()] == [AttemptState.CANCELLED]
    assert run.task().state is TaskState.READY
    run.carry(shell)
    assert run.task().state is TaskState.CANCELLED
    reasons = [e.rationale for e in store.events(run.scene.run_id) if "not used" in e.rationale]
    assert len(reasons) == 1


def test_dropping_a_blocked_kept_candidate_settles_its_attempt_and_a_repeat_finishes_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = Run(tmp_path)
    run.carry(Shell(missing=True))
    (question,) = run.scene.store.questions(run.scene.run_id)
    run.scene.store.answer_question(question, STOP, OWNER, run.scene.clock())
    real = Session._move

    def move(self: Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if target is AttemptState.CANCELLED:
            raise KeyboardInterrupt
        return moved

    with monkeypatch.context() as patch:
        patch.setattr(Session, "_move", move)
        with pytest.raises(KeyboardInterrupt):
            run.carry(Shell())
    assert [a.state for a in run.attempts()] == [AttemptState.CANCELLED]
    assert run.task().state is TaskState.BLOCKED
    run.carry(Shell())
    task = run.task()
    assert (task.state, task.blocker) == (TaskState.FAILED, "the owner dropped the task")
    assert [a.state for a in run.attempts()] == [AttemptState.CANCELLED]


def test_a_cancel_while_a_kept_candidate_waits_settles_it_and_checks_nothing_more(
    tmp_path: Path,
) -> None:
    run, shell = Run(tmp_path), Shell(down=True)
    run.carry(shell)
    ask(run.scene.store, run.scene.run_id, Wanted.CANCELLED, run.scene.clock)
    run.wait()
    runs = shell.runs
    run.carry(shell)
    assert shell.runs == runs
    assert [a.state for a in run.attempts()] == [AttemptState.CANCELLED]
    assert run.task().state is TaskState.CANCELLED


def test_a_pause_while_a_kept_candidate_waits_checks_nothing_until_it_is_lifted(
    tmp_path: Path,
) -> None:
    run, shell = Run(tmp_path), Shell(down=True)
    run.carry(shell)
    ask(run.scene.store, run.scene.run_id, Wanted.PAUSED, run.scene.clock)
    shell.down = False
    run.wait()
    run.carry(shell)
    assert run.task().state is TaskState.READY
    ask(run.scene.store, run.scene.run_id, Wanted.RUNNING, run.scene.clock)
    run.wait()
    assert run.carry(shell).state is RunState.PUBLISHING
    assert (run.task().attempts, run.task().state) == (1, TaskState.ACCEPTED)
