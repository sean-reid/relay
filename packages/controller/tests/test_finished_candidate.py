"""A candidate the worker handed in is verified even when the budget ran out beside it."""

import stat
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from kept_support import (
    GAVE_UP,
    LIMIT_SENTENCE,
    RIGHT,
    SCOPES,
    SPENT,
    WRONG,
    Scene,
    finishing,
    scene,
)
from slice_support import OWNER, altered

from relay_controller import local
from relay_controller.candidate_scan import CandidateScan
from relay_controller.scripted import Step
from relay_controller.session import Session
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.gitio import GitError


def test_a_candidate_beside_a_spent_budget_that_passes_its_checks_is_accepted(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path)
    assert run.carry(altered(api=(RIGHT,)), finishing(SCOPES["task"])).state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.attempts, task.semantic_attempts, task.rung) == (
        TaskState.ACCEPTED,
        1,
        0,
        0,
    )
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED
    assert attempt.result is not None
    assert attempt.result.candidate_commit == task.accepted_commit
    assert not any(r.startswith("escalating") for r in run.rationales())


def test_a_refuted_candidate_beside_a_spent_task_budget_escalates_as_a_result_without_one_does(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path)
    script = altered(api=(WRONG, RIGHT))
    assert run.carry(script, finishing(SCOPES["task"])).state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.rung, task.attempts, task.semantic_attempts) == (
        TaskState.ACCEPTED,
        1,
        2,
        0,
    )
    first, second = run.attempts()
    assert (first.state, first.rung, second.state, second.rung) == (
        AttemptState.REJECTED,
        0,
        AttemptState.ACCEPTED,
        1,
    )
    assert any(
        r.startswith("escalating to top-code@1: the task's budget is spent: ")
        for r in run.rationales()
    )


def test_a_refuted_candidate_beside_a_spent_task_budget_fails_the_task_without_a_dearer_tier(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path, escalation=False, limit=3)
    carried = run.carry(altered(api=(WRONG, RIGHT)), finishing(SCOPES["task"]))
    assert carried.state is RunState.FAILED
    task = run.task()
    assert (task.state, task.attempts, task.semantic_attempts, task.rung) == (
        TaskState.FAILED,
        1,
        1,
        0,
    )
    assert task.blocker.startswith(f"{SPENT} (1 attempt ran): ")
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.REJECTED


@pytest.mark.parametrize(
    ("scope", "words"),
    [("run", "the run's budget"), ("pool", "the money set aside for stronger models")],
)
def test_a_refuted_candidate_beside_a_budget_that_is_not_the_tasks_own_never_escalates(
    tmp_path: Path, scope: str, words: str
) -> None:
    run = scene(tmp_path)
    carried = run.carry(altered(api=(WRONG, RIGHT)), finishing(SCOPES[scope]))
    assert carried.state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.FAILED, 0, 1)
    assert task.blocker.startswith(f"{words} is spent, so no attempt can follow (1 attempt ran)")


@pytest.mark.parametrize("scope", ["escalated", "pool"])
def test_a_refuted_candidate_beside_a_spent_budget_on_the_dearer_tier_fails_the_task(
    tmp_path: Path, scope: str
) -> None:
    run = scene(tmp_path, limit=1)
    script = altered(api=(GAVE_UP, WRONG, RIGHT))
    assert run.carry(script, finishing(SCOPES[scope], rungs=(1,))).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.FAILED, 1, 2)
    assert [a.rung for a in run.attempts()] == [0, 1]
    words = (
        "the task's budget on the stronger model"
        if scope == "escalated"
        else "the money set aside for stronger models"
    )
    assert task.blocker.startswith(f"{words} is spent, so no attempt can follow")


def interrupt_after_submission(patch: pytest.MonkeyPatch) -> None:
    real = Session._move

    def move(self: Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if target is AttemptState.SUBMITTED:
            raise KeyboardInterrupt
        return moved

    patch.setattr(Session, "_move", move)


def shape(run: Scene) -> tuple[Any, ...]:
    task = run.task()
    return (
        task.state,
        task.rung,
        task.attempts,
        task.semantic_attempts,
        [(a.number, a.rung, a.state) for a in run.attempts()],
    )


@pytest.mark.parametrize("steps", [(RIGHT,), (WRONG, RIGHT)], ids=["passes", "fails"])
def test_a_restart_between_the_result_and_its_verification_ends_where_an_uninterrupted_run_does(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: tuple[Step, ...]
) -> None:
    worker = finishing(SCOPES["task"])
    script = altered(api=steps)
    whole, cut = scene(tmp_path, name="whole"), scene(tmp_path, name="cut")
    whole.carry(script, worker)
    with monkeypatch.context() as patch:
        interrupt_after_submission(patch)
        with pytest.raises(KeyboardInterrupt):
            cut.carry(script, worker)
    assert [a.state for a in cut.attempts()] == [AttemptState.SUBMITTED]
    cut.carry(script, worker)
    assert shape(cut) == shape(whole)
    assert cut.attempts()[0].state is not AttemptState.CRASHED


def test_the_failure_and_the_escalation_say_which_limit_ran_out(tmp_path: Path) -> None:
    with_tier = scene(tmp_path, name="tier")
    with_tier.carry(altered(api=(WRONG, RIGHT)), finishing(SCOPES["task"]))
    assert any(
        r.startswith("escalating to top-code@1: the task's budget is spent: ")
        and r.endswith(f"; {LIMIT_SENTENCE}")
        for r in with_tier.rationales()
    )
    alone = scene(tmp_path, escalation=False, limit=3, name="alone")
    alone.carry(altered(api=(WRONG, RIGHT)), finishing(SCOPES["task"]))
    assert alone.task().blocker.endswith(f"; {LIMIT_SENTENCE}")
    assert LIMIT_SENTENCE in alone.attempts()[0].detail


def scan(tmp_path: Path, kind: str, kills: int = 0) -> CandidateScan:
    """A candidate scan that is killed by a signal `kills` times and then passes (`flaky`), or
    whose program is missing, which no candidate can have caused (`absent`)."""
    program = tmp_path / "scan.sh"
    if kind == "absent":
        return CandidateScan((str(program),))
    counter = tmp_path / "scans"
    program.write_text(
        f"#!/bin/sh\necho x >> {counter}\n"
        f'[ "$(wc -l < {counter})" -le {kills} ] && kill -9 $$\nexit 0\n'
    )
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return CandidateScan((str(program),))


def scans(tmp_path: Path) -> int:
    counter = tmp_path / "scans"
    return len(counter.read_text().split()) if counter.exists() else 0


def test_a_kept_candidate_whose_checks_fail_transiently_is_checked_again_and_accepted(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path, retries=3)
    worker = finishing(SCOPES["task"])
    run.carry(altered(api=(RIGHT,)), worker, candidate_scan=scan(tmp_path, "flaky", kills=2))
    task = run.task()
    assert (task.state, task.attempts, task.infrastructure_retries) == (TaskState.ACCEPTED, 1, 2)
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.ACCEPTED
    assert scans(tmp_path) == 3


def test_a_kept_candidate_whose_checks_never_reach_a_verdict_ends_where_infrastructure_retries_end(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path, retries=2)
    worker = finishing(SCOPES["task"])
    carried = run.carry(
        altered(api=(RIGHT,)), worker, candidate_scan=scan(tmp_path, "flaky", kills=99)
    )
    assert carried.state is RunState.FAILED
    task = run.task()
    assert (task.state, task.attempts, task.rung) == (TaskState.FAILED, 1, 0)
    assert task.blocker.startswith("infrastructure retries ran out: ")
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.REJECTED
    assert scans(tmp_path) == 3


def test_a_kept_candidate_whose_checks_cannot_run_blocks_the_task_and_starts_no_attempt(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path)
    worker = finishing(SCOPES["task"])
    run.carry(altered(api=(RIGHT,)), worker, candidate_scan=scan(tmp_path, "absent"))
    task = run.task()
    assert (task.state, task.attempts, task.rung) == (TaskState.BLOCKED, 1, 0)
    (attempt,) = run.attempts()
    assert attempt.state is AttemptState.SUBMITTED
    assert not any(r.startswith("escalating") for r in run.rationales())


def test_an_owner_resuming_a_blocked_kept_candidate_has_it_checked_again(tmp_path: Path) -> None:
    run = scene(tmp_path)
    worker = finishing(SCOPES["task"])
    run.carry(altered(api=(RIGHT,)), worker, candidate_scan=scan(tmp_path, "absent"))
    blocked = run.task()
    assert blocked.state is TaskState.BLOCKED
    run.store.advance(
        blocked, TaskState.READY, actor=OWNER, at=run.clock(), rationale="the owner fixed it"
    )
    assert run.carry(altered(api=(RIGHT,)), worker).state is RunState.PUBLISHING
    assert (run.task().state, run.task().attempts) == (TaskState.ACCEPTED, 1)


def test_enduring_mode_checks_a_kept_candidate_again_for_as_long_as_it_takes_and_says_so(
    tmp_path: Path,
) -> None:
    run = scene(tmp_path, retries=2)
    worker = finishing(SCOPES["task"])
    heard: list[Any] = []

    class Heard:
        def notify(self, notice: Any) -> None:
            heard.append(notice)

    flaky = scan(tmp_path, "flaky", kills=6)
    for _ in range(12):
        run.clock.wait(timedelta(hours=2))
        run.carry(
            altered(api=(RIGHT,)), worker, candidate_scan=flaky, enduring=True, notifier=Heard()
        )
        if run.task().state is TaskState.ACCEPTED:
            break
    task = run.task()
    assert (task.state, task.attempts, task.infrastructure_retries) == (TaskState.ACCEPTED, 1, 6)
    assert [n.count for n in heard] == [3, 6]
    assert scans(tmp_path) == 7


def test_a_repository_error_on_a_kept_candidate_ends_on_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kwargs: Any) -> Any:
        raise GitError("the object is damaged")

    monkeypatch.setattr(local, "verify", broken)
    run = scene(tmp_path, escalation=False)
    run.carry(altered(api=(RIGHT,)), finishing(SCOPES["task"]))
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.FAILED, 1)
    assert task.blocker.startswith(f"{SPENT} (1 attempt ran): git could not process")
    assert task.blocker.endswith(LIMIT_SENTENCE)


def test_a_real_merge_conflict_on_a_kept_candidate_ends_on_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Session, "_merged", lambda self, task_id, candidate: None)
    run = scene(tmp_path, escalation=False)
    run.carry(altered(api=(RIGHT,)), finishing(SCOPES["task"]))
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.FAILED, 1)
    assert "conflicts with the run branch" in task.blocker
    assert task.blocker.endswith(LIMIT_SENTENCE)


@pytest.mark.parametrize("point", ["ready", "resumed"])
def test_a_restart_between_two_checks_carries_on_with_the_same_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    run = scene(tmp_path, retries=3)
    worker = finishing(SCOPES["task"])
    flaky = scan(tmp_path, "flaky", kills=1)
    real = Session._move

    def move(self: Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        again = target is TaskState.RUNNING and "again" in args[0]
        retried = target is TaskState.READY and kwargs.get("infrastructure_retries")
        if (point == "ready" and retried) or (point == "resumed" and again):
            raise KeyboardInterrupt
        return moved

    with monkeypatch.context() as patch:
        patch.setattr(Session, "_move", move)
        with pytest.raises(KeyboardInterrupt):
            run.carry(altered(api=(RIGHT,)), worker, candidate_scan=flaky)
    run.clock.wait(timedelta(hours=2))
    run.carry(altered(api=(RIGHT,)), worker, candidate_scan=flaky)
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.ACCEPTED, 1)
    assert [a.state for a in run.attempts()] == [AttemptState.ACCEPTED]
