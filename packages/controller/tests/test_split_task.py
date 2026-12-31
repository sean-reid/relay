import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any, ClassVar

import pytest
from slice_support import (
    OWNER,
    PLANNED,
    SPLIT,
    Clock,
    Metered,
    metered,
    states,
    stop_at,
    submit_slice_to,
    write,
)

from bundle_fixture import file_evidence, seam
from relay_cli.gates import gross_ceiling
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_controller.worker import Assignment, AttemptHeldError
from relay_controller.workspace import Workspace
from relay_domain.questions import RUN_AS_WRITTEN, RUN_PLAN, STOP
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.splitting import SplitPlan, sub_tasks
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_domain.tasks import AttemptRecord
from relay_store.history import run_rows
from relay_store.local import LocalStore
from relay_store.plans import plans_of
from relay_store.report import build, status
from repo_fixture import Repo

Alter = Callable[[dict[str, Any]], None]

BROKE = Step(status=ResultStatus.FAILED, summary="the budget is spent")
ALL = Step(
    write={
        "src/api.txt": "reach is described\n",
        "src/state.txt": "ready\n",
        "src/joined.txt": "joined\n",
    },
    summary="all of it",
)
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
    run = carry(*seam(store), run_id, metered(file_evidence(store), PLANNED), clock)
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


def settled(store: LocalStore, run_id: str, task_id: str) -> Decimal:
    return sum(
        (
            Decimal(found["ledger_usd"])
            for attempt in store.attempts(run_id, task_id)
            if (found := evidence_of(store, run_id, attempt)) is not None
        ),
        Decimal(0),
    )


def evidence_of(store: LocalStore, run_id: str, attempt: AttemptRecord) -> dict[str, Any] | None:
    found = file_evidence(store).read_one(run_id, attempt.task_id, attempt.attempt_id)
    return None if found is None or found.body is None else json.loads(found.body)


def test_the_sub_tasks_share_what_the_parent_has_left_and_the_manifest_is_unchanged(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    revision = store.run(run_id).input_revision
    before = store.input_file(revision, "run.yaml").read_text()
    carry(*seam(store), run_id, metered(file_evidence(store), PLANNED), clock)
    manifest = store.manifest(revision)
    parent = manifest.task("api")
    plan = plans_of(manifest, store, run_id)["api"]
    assert plan.budget_usd == Decimal("1.975")
    pieces = sub_tasks(parent, plan)
    assert {item.model_budget_usd for item in pieces} == {Decimal("0.65")}
    assert sum(item.model_budget_usd for item in pieces) + settled(store, run_id, "api") <= (
        parent.model_budget_usd
    )
    assert [item.id for item in manifest.tasks] == ["api", "guide"]
    assert store.input_file(revision, "run.yaml").read_text() == before
    assert gross_ceiling(manifest, ()) == gross_ceiling(store.manifest(revision), ())


def test_a_parent_that_spent_part_of_its_budget_shares_the_rest(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    spends = {"api-1": 500_000_000}
    carry(*seam(store), run_id, metered(file_evidence(store), PLANNED, spends), clock)
    manifest = store.manifest(store.run(run_id).input_revision)
    plan = plans_of(manifest, store, run_id)["api"]
    assert plan.budget_usd == Decimal("1.4875")
    pieces = sub_tasks(manifest.task("api"), plan)
    assert {item.model_budget_usd for item in pieces} == {Decimal("0.49")}
    shares = sum(item.model_budget_usd for item in pieces)
    assert shares + settled(store, run_id, "api") <= manifest.task("api").model_budget_usd


def test_a_share_under_the_first_request_of_the_route_asks_the_owner(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    spends = {"api-1": 1_000_000_000}
    run = carry(*seam(store), run_id, metered(file_evidence(store), PLANNED, spends), clock)
    assert run.state is RunState.NEEDS_INPUT
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert "each of 3 sub-tasks would get 0.32, under the 0.35" in question.text
    assert not any(name.startswith("api-") for name in states(store, run_id))


def test_a_parent_with_nothing_left_asks_the_owner_instead_of_splitting(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    spends = {"api-1": 1_995_000_000}
    run = carry(*seam(store), run_id, metered(file_evidence(store), PLANNED, spends), clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert not any(name.startswith("api-") for name in states(store, run_id))
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert "too little to share" in question.text
    assert RUN_PLAN not in question.choices


def test_a_plan_with_a_path_outside_the_task_goes_to_the_owner(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, metered(file_evidence(store), planned(outside)), clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert not any(name.startswith("api-") for name in states(store, run_id))
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert question.task_id == "api"
    assert "may write docs/**, outside the task's paths" in question.text
    assert question.choices == (RUN_PLAN, RUN_AS_WRITTEN, STOP)
    _, waiting = store.attempts(run_id, "api")
    assert waiting.state is AttemptState.SUBMITTED
    assert waiting.plan is not None


def test_a_plan_that_drops_a_parent_check_is_not_run(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, metered(file_evidence(store), planned(without_check)), clock)
    assert run.state is RunState.NEEDS_INPUT
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert "drops the approved checks api-covers-both" in question.text
    assert not any(name.startswith("api-") for name in states(store, run_id))


def test_a_task_without_permission_fails_as_before(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store, no_permission)
    run = carry(*seam(store), run_id, metered(file_evidence(store), PLANNED), clock)
    assert run.state is RunState.FAILED
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert all(attempt.plan is None for attempt in store.attempts(run_id, "api"))
    assert not any(name.startswith("api-") for name in states(store, run_id))


def test_a_task_that_ran_out_of_attempts_is_split(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    bad = write("src/api.txt", "nothing about it\n")
    run_id = submit(repo, store)
    run = carry(
        *seam(store), run_id, metered(file_evidence(store), scripted_tasks(api=(bad, bad))), clock
    )
    assert run.state is RunState.PUBLISHING
    first, second, planning = store.attempts(run_id, "api")
    assert (first.state, second.state) == (AttemptState.REJECTED, AttemptState.REJECTED)
    assert planning.plan is not None


def test_a_task_whose_budget_is_spent_is_split(repo: Repo, store: LocalStore, clock: Clock) -> None:
    run_id = submit(repo, store)
    script = scripted_tasks(api=(BROKE,))
    worker = metered(file_evidence(store), script, refused=frozenset({"api-1"}))
    run = carry(*seam(store), run_id, worker, clock)
    assert run.state is RunState.PUBLISHING
    assert any(attempt.plan for attempt in store.attempts(run_id, "api"))


def test_a_budget_that_is_not_the_tasks_own_does_not_split_it(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    class Elsewhere(Metered):
        def _leave(self, assignment: Assignment) -> None:
            super()._leave(assignment)
            path = file_evidence(store).read_one(
                assignment.run_id, assignment.task.id, assignment.attempt_id
            )
            assert path is not None
            assert path.body is not None
            data = json.loads(path.body)
            data["refusal_scope"] = f"run:{assignment.run_id}"
            file_evidence(store).write(
                assignment.run_id,
                assignment.task.id,
                assignment.attempt_id,
                json.dumps(data).encode(),
            )

    run_id = submit(repo, store)
    refused = frozenset({"api-1"})
    run = carry(
        *seam(store),
        run_id,
        lambda w: Elsewhere(file_evidence(store), scripted_tasks(api=(BROKE,)), w, refused=refused),
        clock,
    )
    assert run.state is RunState.FAILED
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert all(attempt.plan is None for attempt in store.attempts(run_id, "api"))


def test_a_task_is_split_once(repo: Repo, store: LocalStore, clock: Clock) -> None:
    script = planned(outside).model_copy(
        update={"tasks": {**PLANNED.tasks, "api": (BIG, BIG, BIG)}}
    )
    run_id = submit(repo, store)
    carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    for question in store.questions(run_id):
        if question.pending:
            store.answer_question(question, "Try again", OWNER, clock())
    run = carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    assert run.state is RunState.FAILED
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert sum(attempt.plan is not None for attempt in store.attempts(run_id, "api")) == 1


def test_a_sub_task_that_fails_fails_the_task(repo: Repo, store: LocalStore, clock: Clock) -> None:
    bad = write("src/state.txt", "nothing\n")
    run_id = submit(repo, store)
    run = carry(
        *seam(store),
        run_id,
        metered(file_evidence(store), scripted_tasks(**{"api-state": (bad, bad)})),
        clock,
    )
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
    run = carry(
        *seam(store),
        run_id,
        metered(file_evidence(store), scripted_tasks(**{name: (stray, stray)})),
        clock,
    )
    assert run.state in (RunState.FAILED, RunState.INCOMPLETE)
    assert states(store, run_id)[name] is TaskState.FAILED


def approvable(plan: dict[str, Any]) -> None:
    plan["proposed_decisions"] = [
        {
            "summary": "touch the shared notes",
            "rationale": "the join needs them",
            "changes_scope": True,
            "changes_theorem_meaning": False,
            "changes_budget": False,
        }
    ]


def answer(store: LocalStore, run_id: str, clock: Clock, text: str) -> None:
    for question in store.questions(run_id):
        if question.pending:
            store.answer_question(question, text, OWNER, clock())


def test_a_plan_the_owner_allows_runs(repo: Repo, store: LocalStore, clock: Clock) -> None:
    script = planned(approvable)
    run_id = submit(repo, store)
    run = carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    assert run.state is RunState.NEEDS_INPUT
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert question.choices == (RUN_PLAN, RUN_AS_WRITTEN, STOP)
    assert "touch the shared notes" in question.text
    assert "- api-reach: Describe reach in src/api.txt." in question.text
    answer(store, run_id, clock, RUN_PLAN)
    run = carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    assert run.state is RunState.PUBLISHING
    assert states(store, run_id)["api"] is TaskState.ACCEPTED
    assert states(store, run_id)["api-join"] is TaskState.ACCEPTED


def test_a_plan_the_owner_does_not_allow_is_dropped_and_the_task_runs_as_written(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = planned(approvable)
    script = script.model_copy(update={"tasks": {**script.tasks, "api": (BIG, BIG, ALL)}})
    run_id = submit(repo, store)
    carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    answer(store, run_id, clock, RUN_AS_WRITTEN)
    run = carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    assert run.state is RunState.PUBLISHING
    found = states(store, run_id)
    assert found["api"] is TaskState.ACCEPTED
    assert not any(name.startswith("api-") for name in found)
    _first, planning, again = store.attempts(run_id, "api")
    assert planning.state is AttemptState.REJECTED
    assert again.state is AttemptState.ACCEPTED


def escalating(run: dict[str, Any]) -> None:
    run["execution"]["escalation"] = {
        "to": "top-code@1",
        "task_budget_usd": "12.00",
        "max_attempts": 2,
    }
    run["budget"].update(total_usd="40.00", model_usd="30.00", escalation_model_usd="24.00")


def test_a_sub_task_that_runs_out_of_attempts_is_weighed_against_the_escalation_pool(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    bad = write("src/state.txt", "nothing\n")
    good = write("src/state.txt", "ready: the state a task starts in\n")
    run_id = submit(repo, store, escalating)
    script = scripted_tasks(**{"api-state": (bad, bad, good, good)})
    run = carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    assert run.state is RunState.PUBLISHING
    assert all(state is TaskState.ACCEPTED for state in states(store, run_id).values())
    assert {attempt.rung for attempt in store.attempts(run_id, "api-state")} == {0, 1}


def test_a_task_left_splitting_before_its_planning_attempt_fails(
    repo: Repo, store: LocalStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = submit(repo, store)
    worker = metered(file_evidence(store), PLANNED)
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_plan")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, worker, clock)
    assert states(store, run_id)["api"] is TaskState.SPLITTING
    assert len(store.attempts(run_id, "api")) == 1
    run = carry(*seam(store), run_id, worker, clock)
    assert run.state is RunState.FAILED
    assert states(store, run_id)["api"] is TaskState.FAILED
    assert "relay stopped while planning" in store.tasks(run_id)[0].blocker
    assert states(store, run_id)["guide"] is TaskState.CANCELLED


def test_a_task_left_splitting_after_its_planning_attempt_crashed_fails(
    repo: Repo, store: LocalStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Failing(Metered):
        def plan(self, assignment: Assignment) -> SplitPlan:
            raise RuntimeError("the planner broke")

    run_id = submit(repo, store)
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_fail_split")
        with pytest.raises(KeyboardInterrupt):
            carry(
                *seam(store),
                run_id,
                lambda w: Failing(file_evidence(store), PLANNED, w),
                clock,
            )
    assert states(store, run_id)["api"] is TaskState.SPLITTING
    assert store.attempts(run_id, "api")[-1].state is AttemptState.CRASHED
    run = carry(*seam(store), run_id, metered(file_evidence(store), PLANNED), clock)
    assert run.state is RunState.FAILED
    assert states(store, run_id)["api"] is TaskState.FAILED


def test_a_task_left_splitting_with_a_rejected_plan_asks_the_owner(
    repo: Repo, store: LocalStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = metered(file_evidence(store), planned(without_check))
    run_id = submit(repo, store)
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_ask_plan")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, worker, clock)
    assert states(store, run_id)["api"] is TaskState.SPLITTING
    assert store.attempts(run_id, "api")[-1].state is AttemptState.REJECTED
    run = carry(*seam(store), run_id, worker, clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert "drops the approved checks api-covers-both" in question.text


def test_the_report_and_the_history_count_the_sub_tasks_of_an_accepted_plan(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    run_id = submit(repo, store, escalating)
    carry(*seam(store), run_id, metered(file_evidence(store), PLANNED), clock)
    report = build(store, store, file_evidence(store), run_id)
    names = ["api", "api-reach", "api-state", "api-join", "guide"]
    assert [task["id"] for task in report["tasks"]] == names
    assert all("escalation" in task for task in report["tasks"])
    parent = report["tasks"][0]
    assert parent["plan"]["tasks"] == names[1:4]
    assert parent["plan"]["budget_usd"] == "1.975"
    assert parent["record"]["joined_by"] == "api-join"
    assert "split into api-reach, api-state, api-join, joined by api-join" in status(report)
    rows = run_rows(store, store, file_evidence(store), run_id) or []
    assert [row.task_id for row in rows] == names


def test_a_task_left_splitting_with_a_submitted_plan_judges_it_again(
    repo: Repo, store: LocalStore, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = planned(approvable)
    worker = metered(file_evidence(store), script)
    run_id = submit(repo, store)
    carry(*seam(store), run_id, worker, clock)
    answer(store, run_id, clock, RUN_PLAN)
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_judge_plan")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, worker, clock)
    assert states(store, run_id)["api"] is TaskState.SPLITTING
    assert store.attempts(run_id, "api")[-1].state is AttemptState.SUBMITTED
    run = carry(*seam(store), run_id, worker, clock)
    assert run.state is RunState.PUBLISHING
    assert states(store, run_id)["api-join"] is TaskState.ACCEPTED


def test_a_plan_the_owner_allowed_that_became_hard_asks_again_without_the_answer(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = planned(approvable)
    worker = metered(file_evidence(store), script)
    run_id = submit(repo, store)
    carry(*seam(store), run_id, worker, clock)
    planning = store.attempts(run_id, "api")[-1]
    found = evidence_of(store, run_id, planning)
    assert found is not None
    found.update(ledger_nanos=1_990_000_000, ledger_usd="1.99")
    file_evidence(store).write(run_id, "api", planning.attempt_id, json.dumps(found).encode())
    answer(store, run_id, clock, RUN_PLAN)
    run = carry(*seam(store), run_id, worker, clock)
    assert run.state is RunState.NEEDS_INPUT
    assert states(store, run_id)["api"] is TaskState.BLOCKED
    assert not any(name.startswith("api-") for name in states(store, run_id))
    (question,) = (item for item in store.questions(run_id) if item.pending)
    assert "too little to share" in question.text
    assert RUN_PLAN not in question.choices
    (record,) = (item for item in store.tasks(run_id) if item.task_id == "api")
    assert record.allowed_plan is None


def test_an_escalated_task_that_is_split_shares_what_its_own_rung_left(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    bad = write("src/api.txt", "nothing\n")
    run_id = submit(repo, store, escalating)
    script = scripted_tasks(api=(bad, bad, BIG))
    spends = {"api-3": 1_900_000_000, "api-4": 1_900_000_000}
    run = carry(*seam(store), run_id, metered(file_evidence(store), script, spends), clock)
    assert run.state is RunState.PUBLISHING
    manifest = store.manifest(store.run(run_id).input_revision)
    plan = plans_of(manifest, store, run_id)["api"]
    assert plan.budget_usd == Decimal("1.975")
    assert {attempt.rung for attempt in store.attempts(run_id, "api")} == {0, 1}


class Holding(Metered):
    """Holds its first planning attempt, as a worker whose month closed does."""

    held = False

    def plan(self, assignment: Assignment) -> SplitPlan:
        if not Holding.held:
            Holding.held = True
            self._leave(assignment)
            raise AttemptHeldError("the limit for 2026-12 is reached")
        return super().plan(assignment)


def test_a_planning_attempt_that_is_held_is_planned_again_by_the_next_carry(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    Holding.held = False
    run_id = submit(repo, store)

    def make(workspace: Workspace) -> Holding:
        return Holding(file_evidence(store), PLANNED, workspace)

    run = carry(*seam(store), run_id, make, clock)
    assert run.state is RunState.RUNNING
    assert states(store, run_id)["api"] is TaskState.SPLITTING
    first, held = store.attempts(run_id, "api")
    assert first.state is AttemptState.REJECTED
    assert (held.state, held.failure_category) == (
        AttemptState.CANCELLED,
        FailureCategory.INFRASTRUCTURE,
    )
    assert held.plan is None

    run = carry(*seam(store), run_id, make, clock)
    assert run.state is RunState.PUBLISHING
    assert all(state is TaskState.ACCEPTED for state in states(store, run_id).values())
    _first, held, planning = store.attempts(run_id, "api")
    assert (held.attempt_id, planning.attempt_id) == ("api-2", "api-3")
    assert planning.state is AttemptState.ACCEPTED


class Seeing(Metered):
    seen: ClassVar[dict[str, bool]] = {}

    def work(self, assignment: Assignment) -> TaskResult:
        Seeing.seen[assignment.attempt_id] = assignment.can_split
        return super().work(assignment)


def test_only_a_task_with_no_plan_yet_may_say_it_is_too_big(
    repo: Repo, store: LocalStore, clock: Clock
) -> None:
    script = planned(approvable)
    script = script.model_copy(update={"tasks": {**script.tasks, "api": (BIG, BIG, ALL)}})
    run_id = submit(repo, store)
    Seeing.seen = {}

    def make(workspace: Workspace) -> Seeing:
        return Seeing(file_evidence(store), script, workspace)

    carry(*seam(store), run_id, make, clock)
    answer(store, run_id, clock, RUN_AS_WRITTEN)
    carry(*seam(store), run_id, make, clock)
    assert {k: v for k, v in Seeing.seen.items() if k.startswith("api-")} == {
        "api-1": True,
        "api-3": False,
    }
