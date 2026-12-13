from collections.abc import Callable
from typing import Any

import pytest
from slice_support import OWNER, PLANNED, SPLIT, Clock, scripted, states, submit_slice_to, write

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.worker import Assignment
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.splitting import SplitPlan, sub_tasks
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

Alter = Callable[[dict[str, Any]], None]

BIG = Step(status=ResultStatus.FAILED, summary="the task is too big for one attempt", too_big=True)


def submit(repo: Repo, store: LocalStore, manifest: Alter | None = None) -> str:
    return submit_slice_to(repo, store, store, manifest, fixture=SPLIT)


def planned(change: Callable[[dict[str, Any]], None]) -> Script:
    """The fixture's script with its plan altered."""
    plan = PLANNED.plans["api"].model_dump(mode="json")
    change(plan)
    return PLANNED.model_copy(update={"plans": {"api": SplitPlan.model_validate(plan)}})


def scripted_tasks(**steps: tuple[Step, ...]) -> Script:
    return PLANNED.model_copy(update={"tasks": {**PLANNED.tasks, **steps}})


def no_permission(manifest: dict[str, Any]) -> None:
    del manifest["tasks"][0]["may_split"]
    manifest["schema_version"] = "1.0"


def outside(plan: dict[str, Any]) -> None:
    plan["tasks"][0]["writable_paths"] = ["docs/**"]


def without_check(plan: dict[str, Any]) -> None:
    plan["tasks"][2]["approved_checks"] = []


def test_a_task_that_is_too_big_runs_its_plan_and_the_join_decides(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, scripted(PLANNED), clock)
    assert run.state is RunState.PUBLISHING
    assert states(store, run_id) == dict.fromkeys(
        ["api", "api-reach", "api-state", "api-join", "guide"], TaskState.ACCEPTED
    )

    first, planning = store.attempts(run_id, "api")
    assert first.state is AttemptState.REJECTED
    assert planning.state is AttemptState.ACCEPTED
    assert planning.plan is not None
    assert planning.plan.task_id(planning.plan.join) == "api-join"

    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == [
        "api-reach",
        "api-state",
        "api-join",
        "guide",
    ]
    tasks = {item.task_id: item for item in store.tasks(run_id)}
    assert tasks["api"].joined_by == "api-join"
    assert tasks["api"].accepted_commit == tasks["api-join"].accepted_commit

    (decided,) = store.attempts(run_id, "api-join")
    assert [check.check_id for check in decided.checks] == ["api-covers-both"]
    (reach,) = store.attempts(run_id, "api-reach")
    assert [check.check_id for check in reach.checks] == ["reach-described"]

    moves = [
        event.new_state
        for event in store.events(run_id)
        if event.task_id == "api" and event.entity.value == "task"
    ]
    assert moves == ["ready", "running", "splitting", "accepted"]
    assert [check.check_id for check in candidate.checks] == ["api-covers-both", "guide-covers-api"]


def test_the_sub_tasks_share_the_parents_budget_and_the_manifest_is_unchanged(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    revision = store.run(run_id).input_revision
    before = store.input_file(revision, "run.yaml").read_text()
    carry(*seam(store), run_id, scripted(PLANNED), clock)
    manifest = store.manifest(revision)
    parent = manifest.task("api")
    pieces = sub_tasks(parent, PLANNED.plans["api"])
    assert sum(item.model_budget_usd for item in pieces) <= parent.model_budget_usd
    assert [item.id for item in manifest.tasks] == ["api", "guide"]
    assert store.input_file(revision, "run.yaml").read_text() == before


def test_a_plan_with_a_path_outside_the_task_goes_to_the_owner(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, scripted(planned(outside)), clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert not any(name.startswith("api-") for name in states(store, run_id))
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert question.task_id == "api"
    assert "may write docs/**, outside the task's paths" in question.text
    _, rejected = store.attempts(run_id, "api")
    assert rejected.state is AttemptState.REJECTED
    assert rejected.plan is not None


def test_a_plan_that_drops_a_parent_check_is_not_run(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, scripted(planned(without_check)), clock)
    assert run.state is RunState.NEEDS_INPUT
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert "drops the approved checks api-covers-both" in question.text
    assert not any(name.startswith("api-") for name in states(store, run_id))


def test_a_task_without_permission_fails_as_before(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store, no_permission)
    run = carry(*seam(store), run_id, scripted(PLANNED), clock)
    assert run.state is RunState.FAILED
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert all(attempt.plan is None for attempt in store.attempts(run_id, "api"))
    assert not any(name.startswith("api-") for name in states(store, run_id))


def test_a_task_that_ran_out_of_attempts_is_split(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    bad = write("src/api.txt", "nothing about it\n")
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, scripted(scripted_tasks(api=(bad, bad))), clock)
    assert run.state is RunState.PUBLISHING
    first, second, planning = store.attempts(run_id, "api")
    assert (first.state, second.state) == (AttemptState.REJECTED, AttemptState.REJECTED)
    assert planning.plan is not None


def test_a_task_whose_budget_is_spent_is_split(repo: Repo, store: LocalStore, clock: Clock) -> None:
    class Spending(ScriptedWorker):
        def work(self, assignment: Assignment) -> TaskResult:
            result = super().work(assignment)
            spent = assignment.task.id == "api"
            return result.model_copy(update={"budget_spent": spent})

    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, lambda w: Spending(PLANNED, w.commit_all), clock)
    assert run.state is RunState.PUBLISHING
    assert any(attempt.plan for attempt in store.attempts(run_id, "api"))


def test_a_task_is_split_once(repo: Repo, store: LocalStore, clock: Clock) -> None:
    script = planned(outside).model_copy(
        update={"tasks": {**PLANNED.tasks, "api": (BIG, BIG, BIG)}}
    )
    run_id = submit(repo, store)
    carry(*seam(store), run_id, scripted(script), clock)
    for question in store.questions(run_id):
        if question.pending:
            store.answer_question(question, "Try again", OWNER, clock())
    run = carry(*seam(store), run_id, scripted(script), clock)
    assert run.state is RunState.FAILED
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert sum(attempt.plan is not None for attempt in store.attempts(run_id, "api")) == 1


def test_a_sub_task_that_fails_fails_the_task(repo: Repo, store: LocalStore, clock: Clock) -> None:
    bad = write("src/state.txt", "nothing\n")
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, scripted(scripted_tasks(**{"api-state": (bad, bad)})), clock)
    assert run.state is RunState.INCOMPLETE
    found = states(store, run_id)
    assert found["api"] is TaskState.FAILED
    assert found["api-state"] is TaskState.FAILED
    assert found["api-join"] is TaskState.CANCELLED
    assert found["guide"] is TaskState.CANCELLED


@pytest.mark.parametrize("name", ["api-reach", "api-state"])
def test_a_sub_task_cannot_write_outside_its_paths(
    repo: Repo, store: LocalStore, clock: Clock, name: str
) -> None:
    stray = write("src/other.txt", "reach ready\n")
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, scripted(scripted_tasks(**{name: (stray, stray)})), clock)
    assert run.state in (RunState.FAILED, RunState.INCOMPLETE)
    assert states(store, run_id)[name] is TaskState.FAILED
