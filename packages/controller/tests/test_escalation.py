"""A task whose attempts are used up moves to a dearer tier, paid from the run's escalation pool."""

import json
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from question_support import ASK, Ticking
from slice_support import GOOD, OWNER, T0, altered, init_repo, submit_local_slice, write

from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.questions import ESCALATED_REPEAT
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.session import Session
from relay_controller.worker import Assignment, AttemptHeldError
from relay_domain.escalation import NO_ESCALATION
from relay_domain.evidence import Evidence
from relay_domain.money import format_usd, from_nanos
from relay_domain.questions import STOP, QuestionKind
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.scopes import (
    attempt_scope,
    escalated_scope,
    month_scope,
    pool_scope,
    run_scope,
    task_scope,
)
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence
from relay_store.local import LocalStore

GAVE_UP = Step(status=ResultStatus.FAILED, summary="could not do it")
WRONG = write("src/api.txt", "nothing useful\n")
API_OK = GOOD.tasks["api"][0]
USD = 10**9


class Played(ScriptedWorker):
    """Plays the script, notes each assignment, and leaves evidence of what a rung 1 attempt spent."""

    def __init__(
        self,
        script: Any,
        commit: Callable[[Path, str], str],
        store: LocalStore,
        seen: list[Assignment],
        spend: int,
        record: str = "final",
    ) -> None:
        super().__init__(script, commit)
        self.store, self.seen, self.spend, self.record = store, seen, spend, record

    def work(self, assignment: Assignment) -> TaskResult:
        self.seen.append(assignment)
        result = super().work(assignment)
        if assignment.rung:
            item = Evidence(
                run_id=assignment.run_id,
                task_id=assignment.task.id,
                attempt_id=assignment.attempt_id,
                number=assignment.number,
                rung=assignment.rung,
                model="top",
                effort="high",
                max_output_tokens=1,
                max_turns=1,
                outcome="candidate",
                detail=PROVISIONAL_DETAIL if self.record == "provisional" else "",
                ledger_nanos=self.spend,
                ledger_usd=format_usd(from_nanos(self.spend)),
            )
            data = b"{damaged" if self.record == "damaged" else item.model_dump_json().encode()
            FileEvidence(self.store.scratch).write(
                assignment.run_id, assignment.task.id, assignment.attempt_id, data
            )
        return result


def escalating(
    pool: str = "24.00",
    task: str = "12.00",
    attempts: int = 2,
    limit: int = 2,
    only_api: bool = True,
    **execution: Any,
) -> Callable[[dict[str, Any]], None]:
    def edit(run: dict[str, Any]) -> None:
        if only_api:
            run["tasks"] = run["tasks"][:1]
        run["execution"]["max_semantic_attempts_per_task"] = limit
        run["execution"]["escalation"] = {
            "to": "top-code@1",
            "task_budget_usd": task,
            "max_attempts": attempts,
        }
        run["execution"] |= execution
        run["budget"]["escalation_model_usd"] = pool

    return edit


def ticks() -> Callable[[], datetime]:
    count = iter(range(1_000_000))
    return lambda: T0 + timedelta(seconds=next(count))


class Scene:
    def __init__(self, tmp_path: Path, edit: Callable[[dict[str, Any]], None], name: str = "s"):
        self.store = LocalStore(tmp_path / name)
        self.run_id = submit_local_slice(init_repo(tmp_path / f"{name}-repo"), self.store, edit)
        self.clock = ticks()
        self.seen: list[Assignment] = []

    def carry(
        self, script: Any, spend: int = 0, record: str = "final", cls: Any = None, **options: Any
    ) -> Any:
        worker = cls or Played
        return carry(
            *seam(self.store),
            self.run_id,
            lambda workspace: worker(
                script, workspace.commit_all, self.store, self.seen, spend, record
            ),
            self.clock,
            **options,
        )

    def task(self, task_id: str = "api") -> Any:
        (found,) = [t for t in self.store.tasks(self.run_id) if t.task_id == task_id]
        return found

    def attempts(self, task_id: str = "api") -> Any:
        return self.store.attempts(self.run_id, task_id)

    def states(self) -> dict[str, TaskState]:
        return {t.task_id: t.state for t in self.store.tasks(self.run_id)}

    def rationales(self) -> list[str]:
        return [event.rationale for event in self.store.events(self.run_id)]


@pytest.fixture
def scene(tmp_path: Path) -> Callable[..., Scene]:
    return lambda edit=None, **kw: Scene(tmp_path, edit or escalating(**kw))


def test_a_task_that_used_up_its_attempts_escalates_and_the_dearer_attempt_is_accepted(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False)
    assert run.carry(altered(api=(GAVE_UP, GAVE_UP, API_OK))).state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.rung, task.attempts, task.semantic_attempts) == (
        TaskState.ACCEPTED,
        1,
        3,
        0,
    )
    first, second, third = run.attempts()
    assert [(a.number, a.rung, a.route_policy) for a in (first, second, third)] == [
        (1, 0, "standard-code@1"),
        (2, 0, "standard-code@1"),
        (3, 1, "top-code@1"),
    ]
    assert third.state is AttemptState.ACCEPTED
    sent = [(a.attempt_id, a.route_policy, a.rung) for a in run.seen if a.task.id == "api"]
    assert sent == [
        ("api-1", "standard-code@1", 0),
        ("api-2", "standard-code@1", 0),
        ("api-3", "top-code@1", 1),
    ]
    seen = [a for a in run.seen if a.task.id == "api"]
    assert seen[2].base_commit == seen[0].base_commit
    assert [entry.attempt for entry in seen[2].feedback] == [1, 2]
    assert any(
        r.startswith("escalating to top-code@1: attempt 2 of 2 allowed was turned down")
        for r in run.rationales()
    )
    assert run.states() == dict.fromkeys(("api", "cli", "guide"), TaskState.ACCEPTED)
    assert [a.rung for a in run.attempts("guide")] == [0]
    assert run.store.questions(run.run_id) == ()


def test_a_task_the_pool_cannot_pay_for_keeps_to_its_own_limit_and_says_why(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, attempts=2, pool="23.00")
    script = altered(api=(GAVE_UP, GAVE_UP, API_OK), cli=(GAVE_UP, GAVE_UP, GOOD.tasks["cli"][0]))
    assert run.carry(script, spend=13 * USD).state is RunState.INCOMPLETE
    assert run.task("api").state is TaskState.ACCEPTED
    cli = run.task("cli")
    assert (cli.state, cli.rung) == (TaskState.FAILED, 0)
    assert cli.blocker.startswith("attempt 2 of 2 allowed was turned down (2 attempts ran)")
    assert "; the money set aside for stronger models is used up: " in cli.blocker
    assert run.states()["guide"] is TaskState.CANCELLED


@pytest.mark.parametrize(
    ("pool", "escalates"),
    [("24.00", True), ("23.99", False)],
    ids=["exactly enough", "one cent short"],
)
def test_the_pool_must_hold_one_whole_escalated_budget_beside_what_earlier_tasks_used(
    scene: Callable[..., Scene], pool: str, escalates: bool
) -> None:
    run = scene(only_api=False, pool=pool)
    script = altered(api=(GAVE_UP, GAVE_UP, API_OK), cli=(GAVE_UP, GAVE_UP, GOOD.tasks["cli"][0]))
    run.carry(script, spend=12 * USD)
    assert run.task("api").rung == 1
    assert (run.task("cli").rung == 1) is escalates
    assert (run.task("cli").state is TaskState.ACCEPTED) is escalates


@pytest.mark.parametrize(
    ("spent", "escalates"), [(1 * USD, True), (6 * USD, True), (7 * USD, False)]
)
def test_a_finished_dearer_task_commits_only_what_it_used(
    scene: Callable[..., Scene], spent: int, escalates: bool
) -> None:
    run = scene(only_api=False, pool="18.00")
    script = altered(api=(GAVE_UP, GAVE_UP, API_OK), cli=(GAVE_UP, GAVE_UP, GOOD.tasks["cli"][0]))
    run.carry(script, spend=spent)
    assert (run.task("cli").rung == 1) is escalates


def test_a_finished_dearer_task_commits_at_most_one_budget_however_much_its_attempts_used(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, pool="24.00")
    script = altered(
        api=(GAVE_UP, GAVE_UP, WRONG, API_OK), cli=(GAVE_UP, GAVE_UP, GOOD.tasks["cli"][0])
    )
    run.carry(script, spend=7 * USD)
    assert [a.rung for a in run.attempts()] == [0, 0, 1, 1]
    assert run.task("api").state is TaskState.ACCEPTED
    assert (run.task("cli").state, run.task("cli").rung) == (TaskState.ACCEPTED, 1)


def test_a_dearer_task_still_waiting_commits_its_whole_budget(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, limit=3, attempts=3, pool="18.00")
    cli_ok = GOOD.tasks["cli"][0]
    script = altered(api=(WRONG, WRONG, WRONG), cli=(GAVE_UP, GAVE_UP, GAVE_UP, cli_ok))
    assert run.carry(script).state is RunState.NEEDS_INPUT
    assert (run.task("api").state, run.task("api").rung) == (TaskState.BLOCKED, 1)
    cli = run.task("cli")
    assert (cli.state, cli.rung) == (TaskState.FAILED, 0)
    assert "; the money set aside for stronger models is used up: " in cli.blocker


def test_a_dearer_task_still_waiting_leaves_room_when_the_pool_holds_both(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, limit=3, attempts=3, pool="24.00")
    cli_ok = GOOD.tasks["cli"][0]
    script = altered(api=(WRONG, WRONG, WRONG), cli=(GAVE_UP, GAVE_UP, GAVE_UP, cli_ok))
    run.carry(script)
    assert (run.task("cli").state, run.task("cli").rung) == (TaskState.ACCEPTED, 1)


@pytest.mark.parametrize("record", ["provisional", "damaged"])
def test_a_dearer_attempt_whose_cost_cannot_be_read_blocks_a_second_escalation(
    scene: Callable[..., Scene], record: str
) -> None:
    run = scene(only_api=False, pool="48.00")
    script = altered(api=(GAVE_UP, GAVE_UP, API_OK), cli=(GAVE_UP, GAVE_UP, GOOD.tasks["cli"][0]))
    run.carry(script, spend=USD, record=record)
    assert run.task("api").state is TaskState.ACCEPTED
    cli = run.task("cli")
    assert (cli.state, cli.rung) == (TaskState.FAILED, 0)
    assert (
        "; what is left of the money set aside for stronger models could not be read: "
        in cli.blocker
    )
    assert "is spent" not in cli.blocker


def test_evidence_the_tally_could_not_read_leaves_no_room_to_escalate(
    scene: Callable[..., Scene], monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(*args: Any) -> Any:
        raise OSError("the evidence store did not answer")

    monkeypatch.setattr("relay_store.tally.settled_nanos", unreadable)
    run = scene()
    run.carry(altered(api=(GAVE_UP, GAVE_UP, API_OK)))
    task = run.task()
    assert (task.state, task.rung) == (TaskState.FAILED, 0)
    assert (
        "; what is left of the money set aside for stronger models could not be read: "
        in task.blocker
    )


def test_an_unreadable_pool_asks_instead_of_escalating_a_repeated_failure(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, limit=3, pool="48.00")
    cli_wrong = (write("cli/main.txt", ""), write("cli/main.txt", ""))
    script = altered(api=(GAVE_UP, GAVE_UP, GAVE_UP, API_OK), cli=cli_wrong)
    assert run.carry(script, spend=USD, record="damaged").state is RunState.NEEDS_INPUT
    (question,) = run.store.questions(run.run_id)
    assert (
        "What is left of the money set aside for stronger models could not be read."
        in question.text
    )


def test_two_tasks_escalate_while_the_pool_has_room_and_both_dearer_attempts_are_accepted(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, pool="24.00")
    script = altered(api=(GAVE_UP, GAVE_UP, API_OK), cli=(GAVE_UP, GAVE_UP, GOOD.tasks["cli"][0]))
    assert run.carry(script, spend=5 * USD).state is RunState.PUBLISHING
    assert (run.task("api").rung, run.task("cli").rung, run.task("guide").rung) == (1, 1, 0)


def test_a_repeated_failure_escalates_instead_of_asking(scene: Callable[..., Scene]) -> None:
    run = scene(limit=3)
    assert run.carry(altered(api=(WRONG, WRONG, API_OK))).state is RunState.PUBLISHING
    assert run.store.questions(run.run_id) == ()
    task = run.task()
    assert (task.state, task.rung, task.semantic_attempts) == (TaskState.ACCEPTED, 1, 0)
    assert [(a.number, a.rung) for a in run.attempts()] == [(1, 0), (2, 0), (3, 1)]
    assert "escalating to top-code@1: attempt 2 failed what attempt 1 did" in run.rationales()


def test_a_repeated_failure_with_the_pool_spent_asks_and_says_so(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, limit=3, pool="12.00")
    script = altered(
        api=(WRONG, WRONG, API_OK), cli=(write("cli/main.txt", ""), write("cli/main.txt", ""))
    )
    assert run.carry(script, spend=13 * USD).state is RunState.NEEDS_INPUT
    (question,) = run.store.questions(run.run_id)
    assert question.kind is QuestionKind.STUCK
    assert "The money set aside for stronger models is used up." in question.text
    assert (run.task("cli").state, run.task("cli").rung) == (TaskState.BLOCKED, 0)


def test_a_repeated_failure_on_the_dearer_tier_asks_the_owner_and_says_the_check_may_be_wrong(
    scene: Callable[..., Scene],
) -> None:
    run = scene(limit=3, attempts=3)
    assert run.carry(altered(api=(WRONG, WRONG, WRONG, API_OK))).state is RunState.NEEDS_INPUT
    (question,) = run.store.questions(run.run_id)
    assert question.kind is QuestionKind.STUCK
    assert ESCALATED_REPEAT in question.text
    assert "pool" not in question.text
    task = run.task()
    assert (task.state, task.rung, task.semantic_attempts) == (TaskState.BLOCKED, 1, 1)
    assert [a.rung for a in run.attempts()] == [0, 0, 1]


def test_attempts_used_up_on_the_dearer_tier_fail_the_task_for_good(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False)
    script = altered(api=(GAVE_UP,) * 5)
    assert run.carry(script).state is RunState.INCOMPLETE
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.FAILED, 1, 4)
    assert task.blocker.startswith(
        "attempt 2 of 2 allowed was turned down (4 attempts ran: 2 on the first model, 2 on the stronger one)"
    )
    assert [a.number for a in run.attempts()] == [1, 2, 3, 4]
    assert run.states()["guide"] is TaskState.CANCELLED


def test_a_manifest_without_the_block_fails_a_task_as_it_always_did(
    scene: Callable[..., Scene],
) -> None:
    def plain(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:1]

    run = scene(edit=plain)
    assert run.carry(altered(api=(GAVE_UP,) * 3)).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung) == (TaskState.FAILED, 0)
    assert task.blocker.startswith("attempt 2 of 2 allowed was turned down (2 attempts ran): ")
    assert "pool" not in task.blocker


def test_a_task_already_on_the_target_tier_fails_as_before_while_its_neighbour_escalates(
    scene: Callable[..., Scene],
) -> None:
    def edit(run: dict[str, Any]) -> None:
        escalating(only_api=False)(run)
        run["tasks"] = run["tasks"][:2]
        run["tasks"][0]["route_policy"] = "top-code@1"

    run = scene(edit=edit)
    cli_ok = GOOD.tasks["cli"][0]
    run.carry(altered(api=(GAVE_UP,) * 4, cli=(GAVE_UP, GAVE_UP, cli_ok)))
    api = run.task("api")
    assert (api.state, api.rung, api.attempts) == (TaskState.FAILED, 0, 2)
    assert "pool" not in api.blocker
    assert (run.task("cli").state, run.task("cli").rung) == (TaskState.ACCEPTED, 1)


def interrupt_after(
    patch: pytest.MonkeyPatch, when: Callable[[Any, Any, dict[str, Any]], bool]
) -> None:
    real = Session._move

    def move(self: Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if when(record, target, kwargs):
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
        [(a.number, a.rung, a.route_policy, a.state) for a in run.attempts()],
        len(run.store.questions(run.run_id)),
    )


CRASH_POINTS = {
    "the attempt that used the rung up is turned down": lambda r, t, k: (
        t is AttemptState.REJECTED and r.number == 2
    ),
    "the task is moved to ready on rung 1": lambda r, t, k: k.get("rung") == 1,
    "the rung 1 attempt is accepted": lambda r, t, k: t is AttemptState.ACCEPTED,
}


@pytest.mark.parametrize("point", sorted(CRASH_POINTS))
@pytest.mark.parametrize("path", ["gave up", "repeated"])
def test_a_crash_around_the_escalation_replays_to_what_an_uninterrupted_run_reaches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str, path: str
) -> None:
    steps = (GAVE_UP, GAVE_UP, API_OK) if path == "gave up" else (WRONG, WRONG, API_OK)
    script = altered(api=steps)
    whole = Scene(tmp_path, escalating(limit=2 if path == "gave up" else 3), "whole")
    cut = Scene(tmp_path, escalating(limit=2 if path == "gave up" else 3), "cut")
    whole.carry(script)
    with monkeypatch.context() as patch:
        interrupt_after(patch, CRASH_POINTS[point])
        with pytest.raises(KeyboardInterrupt):
            cut.carry(script)
    cut.carry(script)
    assert shape(cut) == shape(whole)
    assert cut.task().state is TaskState.ACCEPTED
    assert [a.attempt_id for a in cut.attempts()] == ["api-1", "api-2", "api-3"]
    assert sum(r.startswith("escalating to") for r in cut.rationales()) == 1


def test_a_crash_inside_a_dearer_attempt_keeps_the_rung_and_the_route(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = altered(api=(GAVE_UP, GAVE_UP, GAVE_UP, API_OK))
    cut = Scene(tmp_path, escalating(), "cut")
    with monkeypatch.context() as patch:
        interrupt_after(patch, lambda r, t, k: t is AttemptState.RUNNING and r.number == 3)
        with pytest.raises(KeyboardInterrupt):
            cut.carry(script)
    cut.carry(script)
    assert cut.task().state is TaskState.ACCEPTED
    assert [(a.number, a.rung, a.route_policy, a.state) for a in cut.attempts()][2:] == [
        (3, 1, "top-code@1", AttemptState.CRASHED),
        (4, 1, "top-code@1", AttemptState.ACCEPTED),
    ]
    assert sum(r.startswith("escalating to") for r in cut.rationales()) == 1


@pytest.mark.parametrize("stage", ["after the escalation move", "before the stop"])
def test_a_crash_before_the_task_fails_for_good_replays_to_the_same_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    script = altered(api=(GAVE_UP,) * 4)
    whole = Scene(tmp_path, escalating(), "whole")
    cut = Scene(tmp_path, escalating(), "cut")
    whole.carry(script)
    point = (
        (lambda r, t, k: k.get("rung") == 1)
        if stage == "after the escalation move"
        else (lambda r, t, k: t is AttemptState.REJECTED and r.number == 4)
    )
    with monkeypatch.context() as patch:
        interrupt_after(patch, point)
        with pytest.raises(KeyboardInterrupt):
            cut.carry(script)
    cut.carry(script)
    assert shape(cut) == shape(whole)
    assert cut.task().state is TaskState.FAILED
    assert cut.task().blocker == whole.task().blocker


def test_an_owner_stop_never_escalates(scene: Callable[..., Scene]) -> None:
    run = scene()
    script = altered(api=(ASK, API_OK))
    assert run.carry(script).state is RunState.NEEDS_INPUT
    asked = run.store.questions(run.run_id)[0]
    run.store.answer_question(asked, STOP, OWNER, run.clock())
    assert run.carry(script).state is RunState.FAILED
    assert (run.task().state, run.task().rung) == (TaskState.FAILED, 0)
    assert [a.rung for a in run.attempts()] == [0]


def test_a_worker_that_keeps_asking_fails_without_escalating(scene: Callable[..., Scene]) -> None:
    run = scene(limit=2)
    script = altered(api=(ASK,) * 4)
    for _ in range(2):
        assert run.carry(script).state is RunState.NEEDS_INPUT
        run.store.answer_question(
            run.store.questions(run.run_id)[-1], "Keep asking", OWNER, run.clock()
        )
    assert run.carry(script).state is RunState.FAILED
    assert (run.task().state, run.task().rung) == (TaskState.FAILED, 0)
    assert "the worker asked 2 times" in run.task().blocker


def test_the_ask_limit_counts_each_tier_on_its_own(scene: Callable[..., Scene]) -> None:
    run = scene(limit=2)
    script = altered(api=(ASK, ASK, GAVE_UP, GAVE_UP, ASK, API_OK))
    carried = run.carry(script)
    for _ in range(3):
        assert carried.state is RunState.NEEDS_INPUT
        run.store.answer_question(
            run.store.questions(run.run_id)[-1], "Keep going", OWNER, run.clock()
        )
        carried = run.carry(script)
    assert carried.state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.rung) == (TaskState.ACCEPTED, 1)
    assert [a.rung for a in run.attempts()] == [0, 0, 0, 0, 1, 1]


def test_crashes_and_infrastructure_failures_never_escalate(scene: Callable[..., Scene]) -> None:
    run = scene(max_infrastructure_retries=1)
    crash = Step(crash=True)
    assert run.carry(altered(api=(crash,) * 4)).state is RunState.FAILED
    assert (run.task().state, run.task().rung) == (TaskState.FAILED, 0)
    assert run.task().blocker.startswith("infrastructure retries ran out")


def test_an_escalated_attempt_the_worker_has_no_escalation_block_for_ends_the_task_with_a_reason(
    scene: Callable[..., Scene],
) -> None:
    class Blind(Played):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.rung:
                self.seen.append(assignment)
                raise RuntimeError(NO_ESCALATION)
            return super().work(assignment)

    run = scene(max_infrastructure_retries=1)
    assert run.carry(altered(api=(GAVE_UP,) * 2), cls=Blind).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung, task.infrastructure_retries) == (TaskState.FAILED, 1, 2)
    assert task.blocker == f"infrastructure retries ran out: the worker crashed: {NO_ESCALATION}"
    assert [(a.rung, a.state) for a in run.attempts()] == [
        (0, AttemptState.REJECTED),
        (0, AttemptState.REJECTED),
        (1, AttemptState.CRASHED),
        (1, AttemptState.CRASHED),
    ]
    assert sum(r.startswith("escalating to") for r in run.rationales()) == 1
    assert run.store.questions(run.run_id) == ()


def test_an_attempt_that_is_held_back_never_escalates(scene: Callable[..., Scene]) -> None:
    run = scene(limit=1)

    class Held(Played):
        def work(self, assignment: Assignment) -> TaskResult:
            raise AttemptHeldError("the month is closed")

    carried = carry(
        *seam(run.store),
        run.run_id,
        lambda workspace: Held(GOOD, workspace.commit_all, run.store, [], 0),
        run.clock,
        pace=lambda record: True,
    )
    assert carried.state is RunState.RUNNING
    assert (run.task().state, run.task().rung, run.task().semantic_attempts) == (
        TaskState.READY,
        0,
        0,
    )


DAMAGED = "damaged evidence"


def refusing(
    scope: Callable[[Assignment], str | None], rungs: tuple[int, ...] = (0,), held: int = 0
) -> Any:
    """A worker whose attempts on `rungs` are refused funds by the scope the gateway would name,
    left in the attempt's evidence as the real worker leaves it."""

    class Refused(Played):
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.rung not in rungs:
                return super().work(assignment)
            self.seen.append(assignment)
            named = scope(assignment)
            item = Evidence(
                run_id=assignment.run_id,
                task_id=assignment.task.id,
                attempt_id=assignment.attempt_id,
                number=assignment.number,
                rung=assignment.rung,
                model="m",
                effort="high",
                max_output_tokens=1,
                max_turns=1,
                outcome="out_of_funds",
                refusal_reason="funds" if named else None,
                refusal_scope=named,
                refusal_limit_usd="1" if named else None,
                held_nanos=held,
            )
            damaged = named == DAMAGED
            FileEvidence(self.store.scratch).write(
                assignment.run_id,
                assignment.task.id,
                assignment.attempt_id,
                b"{damaged" if damaged else item.model_dump_json(exclude_defaults=True).encode(),
            )
            return TaskResult(
                status=ResultStatus.FAILED,
                summary="the model budget ran out",
                candidate_commit=None,
                artifacts=(),
                checks_claimed=(),
                uncertainties=(),
                proposed_decisions=(),
                next_context="",
                budget_spent=True,
            )

    return Refused


SCOPES: dict[str, Callable[[Assignment], str | None]] = {
    "task": lambda a: task_scope(a.run_id, a.task.id),
    "attempt": lambda a: attempt_scope(a.run_id, a.task.id, a.attempt_id),
    "run": lambda a: run_scope(a.run_id),
    "month": lambda a: month_scope("2026-11"),
    "pool": lambda a: pool_scope(a.run_id),
    "escalated": lambda a: escalated_scope(a.run_id, a.task.id),
    "other task": lambda a: task_scope(a.run_id, "cli"),
    "unnamed": lambda a: None,
    "damaged": lambda a: DAMAGED,
}


@pytest.mark.parametrize("scope", ["task", "attempt"])
def test_a_spent_task_budget_on_the_first_tier_escalates(
    scene: Callable[..., Scene], scope: str
) -> None:
    run = scene()
    carried = run.carry(altered(api=(GAVE_UP, API_OK)), cls=refusing(SCOPES[scope]), spend=USD)
    assert carried.state is RunState.PUBLISHING
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.ACCEPTED, 1, 2)
    assert [(a.number, a.rung, a.route_policy) for a in run.attempts()] == [
        (1, 0, "standard-code@1"),
        (2, 1, "top-code@1"),
    ]
    assert run.attempts()[0].state is AttemptState.REJECTED
    assert any(
        r.startswith("escalating to top-code@1: the task's budget is spent: ")
        for r in run.rationales()
    )
    assert run.store.questions(run.run_id) == ()


@pytest.mark.parametrize(
    ("scope", "words"),
    [
        ("run", "the run's budget"),
        ("month", "the month's budget"),
        ("pool", "the money set aside for stronger models"),
        ("escalated", "the task's budget on the stronger model"),
        ("other task", "the task's budget"),
        ("unnamed", "the model budget"),
        ("damaged", "the model budget"),
    ],
)
def test_a_spent_budget_that_is_not_the_tasks_own_never_escalates(
    scene: Callable[..., Scene], scope: str, words: str
) -> None:
    run = scene()
    assert run.carry(GOOD, cls=refusing(SCOPES[scope])).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung, task.attempts, task.semantic_attempts) == (
        TaskState.FAILED,
        0,
        1,
        1,
    )
    assert task.blocker.startswith(f"{words} is spent, so no attempt can follow (1 attempt ran)")
    unread = "; the attempt's record of which budget refused could not be read: "
    assert (unread in task.blocker) is (scope in ("unnamed", "damaged"))
    assert not any(r.startswith("escalating to") for r in run.rationales())


def test_a_task_budget_held_for_an_earlier_attempt_does_not_escalate(
    scene: Callable[..., Scene],
) -> None:
    run = scene()

    class CutOffThenRefused(refusing(SCOPES["task"])):  # type: ignore[misc]
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.number > 1:
                result: TaskResult = super().work(assignment)
                return result
            self.seen.append(assignment)
            item = Evidence(
                run_id=assignment.run_id,
                task_id=assignment.task.id,
                attempt_id=assignment.attempt_id,
                number=1,
                model="m",
                effort="high",
                max_output_tokens=1,
                max_turns=1,
                outcome="candidate",
                ledger_nanos=USD,
                held_nanos=USD // 2,
            )
            FileEvidence(self.store.scratch).write(
                assignment.run_id,
                assignment.task.id,
                assignment.attempt_id,
                item.model_dump_json().encode(),
            )
            return TaskResult(
                status=ResultStatus.FAILED,
                summary="could not do it",
                candidate_commit=None,
                artifacts=(),
                checks_claimed=(),
                uncertainties=(),
                proposed_decisions=(),
                next_context="",
            )

    assert run.carry(GOOD, cls=CutOffThenRefused).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung) == (TaskState.FAILED, 0)
    assert [a.rung for a in run.attempts()] == [0, 0]
    assert task.blocker.startswith(
        "the task's budget is spent, so no attempt can follow (2 attempts ran); "
        "part of it is reserved for an attempt that was cut off: "
    )


@pytest.mark.parametrize("scope", ["escalated", "attempt"])
def test_a_spent_budget_on_the_dearer_tier_fails_the_task_for_good(
    scene: Callable[..., Scene], scope: str
) -> None:
    run = scene(only_api=False)

    def named(a: Assignment) -> str | None:
        return SCOPES["task" if a.rung == 0 else scope](a)

    assert run.carry(GOOD, cls=refusing(named, rungs=(0, 1)), spend=USD).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung, task.attempts) == (TaskState.FAILED, 1, 2)
    assert [a.rung for a in run.attempts()] == [0, 1]
    assert task.blocker.startswith(
        "the task's budget is spent, so no attempt can follow "
        "(2 attempts ran: 1 on the first model, 1 on the stronger one)"
        if scope == "attempt"
        else "the task's budget on the stronger model is spent, so no attempt can follow "
        "(2 attempts ran: 1 on the first model, 1 on the stronger one)"
    )
    assert sum(r.startswith("escalating to") for r in run.rationales()) == 1
    assert run.states()["guide"] is TaskState.CANCELLED


def test_a_spent_task_budget_with_the_pool_spent_fails_and_names_both(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, pool="12.00")

    def first_tier_of_cli(a: Assignment) -> str | None:
        return SCOPES["task"](a)

    class Mixed(refusing(first_tier_of_cli)):  # type: ignore[misc]
        def work(self, assignment: Assignment) -> TaskResult:
            if assignment.task.id == "api" and assignment.rung == 0:
                return Played.work(self, assignment)
            result: TaskResult = super().work(assignment)
            return result

    script = altered(api=(GAVE_UP, GAVE_UP, API_OK))
    run.carry(script, cls=Mixed, spend=12 * USD)
    assert run.task("api").state is TaskState.ACCEPTED
    cli = run.task("cli")
    assert (cli.state, cli.rung) == (TaskState.FAILED, 0)
    assert cli.blocker.startswith(
        "the task's budget is spent, so no attempt can follow (1 attempt ran); "
        "the money set aside for stronger models is used up: "
    )


def test_a_spent_task_budget_without_an_escalation_block_fails_the_task(
    scene: Callable[..., Scene],
) -> None:
    def plain(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:1]

    run = scene(edit=plain)
    assert run.carry(GOOD, cls=refusing(SCOPES["task"])).state is RunState.FAILED
    task = run.task()
    assert (task.state, task.rung) == (TaskState.FAILED, 0)
    assert task.blocker.startswith("the task's budget is spent, so no attempt can follow")
    assert "pool" not in task.blocker


def test_a_spent_task_budget_past_the_deadline_starts_no_dearer_attempt(
    scene: Callable[..., Scene], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = scene(deadline_hours=1)
    clock = Ticking()
    run.clock = clock
    real = Session._out_of_budget

    def late(self: Session, record: Any, attempt: Any, detail: str) -> None:
        clock.wait(timedelta(hours=2))
        real(self, record, attempt, detail)

    monkeypatch.setattr(Session, "_out_of_budget", late)
    assert run.carry(GOOD, cls=refusing(SCOPES["task"])).state is RunState.FAILED
    assert [a.rung for a in run.attempts()] == [0]
    assert run.task().blocker.startswith("the task's budget is spent, so no attempt can follow")


SPENT_CRASH_POINTS = {
    "the attempt that spent the budget is turned down": lambda r, t, k: (
        t is AttemptState.REJECTED and r.number == 1
    ),
    "the task is moved to ready on the dearer tier": lambda r, t, k: k.get("rung") == 1,
    "the dearer attempt is accepted": lambda r, t, k: t is AttemptState.ACCEPTED,
}


@pytest.mark.parametrize("point", sorted(SPENT_CRASH_POINTS))
def test_a_crash_around_an_escalation_for_a_spent_budget_replays_to_the_same_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    worker = refusing(SCOPES["task"])
    script = altered(api=(GAVE_UP, API_OK))
    whole = Scene(tmp_path, escalating(), "whole")
    cut = Scene(tmp_path, escalating(), "cut")
    whole.carry(script, cls=worker, spend=USD)
    with monkeypatch.context() as patch:
        interrupt_after(patch, SPENT_CRASH_POINTS[point])
        with pytest.raises(KeyboardInterrupt):
            cut.carry(script, cls=worker, spend=USD)
    cut.carry(script, cls=worker, spend=USD)
    assert shape(cut) == shape(whole)
    assert cut.task().state is TaskState.ACCEPTED
    assert [(a.attempt_id, a.rung) for a in cut.attempts()] == [("api-1", 0), ("api-2", 1)]
    assert sum(r.startswith("escalating to") for r in cut.rationales()) == 1


def test_a_task_refused_by_the_run_budget_fails_the_same_way_after_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = refusing(SCOPES["run"])
    whole = Scene(tmp_path, escalating(), "whole")
    cut = Scene(tmp_path, escalating(), "cut")
    whole.carry(GOOD, cls=worker)
    with monkeypatch.context() as patch:
        interrupt_after(patch, lambda r, t, k: t is AttemptState.REJECTED and r.number == 1)
        with pytest.raises(KeyboardInterrupt):
            cut.carry(GOOD, cls=worker)
    cut.carry(GOOD, cls=worker)
    assert shape(cut) == shape(whole)
    assert cut.task().state is TaskState.FAILED
    assert cut.task().blocker == whole.task().blocker


def test_a_run_past_its_deadline_starts_no_dearer_attempt(
    scene: Callable[..., Scene], monkeypatch: pytest.MonkeyPatch
) -> None:
    run = scene(only_api=False, limit=1, deadline_hours=1)
    clock = Ticking()
    run.clock = clock
    real = Session._retry_semantic

    def late(self: Session, record: Any, detail: str) -> None:
        clock.wait(timedelta(hours=2))
        real(self, record, detail)

    monkeypatch.setattr(Session, "_retry_semantic", late)
    carried = run.carry(altered(api=(GAVE_UP, GAVE_UP, API_OK)))
    assert carried.state is RunState.FAILED
    assert [a.rung for a in run.attempts()] == [0]
    assert run.states()["api"] is TaskState.FAILED
    assert run.task().rung == 0
    assert not any(r.startswith("escalating to") for r in run.rationales())


def test_a_dependant_cancelled_by_a_failed_task_never_escalates(
    scene: Callable[..., Scene],
) -> None:
    run = scene(only_api=False, pool="12.00")
    run.carry(altered(api=(GAVE_UP,) * 4), spend=13 * USD)
    assert run.states()["guide"] is TaskState.CANCELLED
    assert run.task("guide").rung == 0
    assert run.attempts("guide") == ()


def test_a_run_without_the_block_stores_the_records_of_an_older_controller(
    scene: Callable[..., Scene],
) -> None:
    def plain(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:1]

    run = scene(edit=plain)
    assert run.carry(GOOD).state is RunState.PUBLISHING
    (task_file,) = (run.store.root / "runs" / run.run_id / "tasks").glob("*/task.json")
    task = json.loads(task_file.read_text())
    assert set(task) == {
        "schema_version",
        "run_id",
        "task_id",
        "input_revision",
        "state",
        "version",
        "attempts",
        "semantic_attempts",
        "infrastructure_retries",
        "lease",
        "accepted_commit",
        "bundle",
        "blocker",
        "rung",
        "updated_at",
    }
    assert (task["rung"], task["semantic_attempts"]) == (0, 0)
