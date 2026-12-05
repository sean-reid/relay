"""In the unattended mode an outage is waited out, and a crash the same request repeats is not."""

from collections.abc import Callable
from typing import Any

import pytest
from enduring_support import HOUR2, Heard, api, default_limits
from question_support import Ticking
from slice_support import GOOD, Submit, altered, init_repo, submit_local_slice

from bundle_fixture import seam
from relay_controller.crashes import CRASHED, CUT_OFF, crash_detail, crash_key, quoted, stable
from relay_controller.enduring import REPEATED_REASON
from relay_controller.local import _Session, carry
from relay_controller.scripted import OutageError, Script, ScriptedWorker, Step, WorkerCrashError
from relay_controller.worker import Assignment, AttemptHeldError, Worker
from relay_controller.workspace import Workspace
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, FailureCategory, TaskState
from relay_store.errors import StoreUnavailableError
from relay_store.local import LocalStore

API_OK = GOOD.tasks["api"][0]
GAVE_UP = Step(status=ResultStatus.FAILED, summary="could not do it")
ONCE = altered(api=GOOD.tasks["api"] * 20)


class RefusedError(Exception):
    """A request that fails the same way each time, with an id and an amount that change."""


def refused(number: int) -> Exception:
    return RefusedError(
        f"the request was refused: image not found. Request ID: req_011CVn{number}Qx8ZtB2b, "
        f"spent ${number}.033 of the budget"
    )


class Raising(ScriptedWorker):
    """Plays the script, except that an attempt `errors` names an exception for raises it."""

    def __init__(
        self, workspace: Workspace, script: Script, errors: Callable[[int], Exception | None]
    ) -> None:
        super().__init__(script, workspace.commit_all)
        self.errors = errors

    def work(self, assignment: Assignment) -> TaskResult:
        error = self.errors(assignment.number) if assignment.task.id == "api" else None
        if error is not None:
            raise error
        return super().work(assignment)


class Scene:
    def __init__(
        self,
        store: LocalStore,
        run_id: str,
        errors: Callable[[int], Exception | None],
        script: Script = ONCE,
    ) -> None:
        self.store, self.run_id, self.errors, self.script = store, run_id, errors, script
        self.clock, self.heard = Ticking(), Heard()

    def go(self, enduring: bool = True) -> RunRecord:
        self.clock.wait(HOUR2)

        def make(workspace: Workspace) -> Worker:
            return Raising(workspace, self.script, self.errors)

        return carry(
            *seam(self.store), self.run_id, make, self.clock, enduring=enduring, notifier=self.heard
        )

    def task(self) -> Any:
        return api(self.store, self.run_id)

    def attempts(self) -> Any:
        return self.store.attempts(self.run_id, "api")


@pytest.fixture
def scene(store: LocalStore, submit_slice: Submit) -> Callable[..., Scene]:
    def make(
        errors: Callable[[int], Exception | None],
        edit: Callable[[dict[str, Any]], None] | None = None,
        script: Script = ONCE,
    ) -> Scene:
        def both(run: dict[str, Any]) -> None:
            default_limits(run)
            if edit is not None:
                edit(run)

        return Scene(store, submit_slice(both), errors, script)

    return make


def test_three_identical_crashes_fail_the_task_with_the_failure_quoted_and_one_notice(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: refused(n) if n <= 3 else None)
    for _ in range(2):
        run.go()
        assert run.task().state is TaskState.READY
    assert run.heard.notices == []
    run.go()
    task = run.task()
    assert (task.state, task.attempts, task.rung) == (TaskState.FAILED, 3, 0)
    assert task.blocker == (
        "the same failure ended the last 3 attempts: the request was refused: image not found. "
        "Request ID: req_011CVn3Qx8ZtB2b, spent $3.033 of the budget"
    )
    ((notice),) = run.heard.notices
    assert (notice.task_id, notice.reason, notice.count) == ("api", REPEATED_REASON, 3)
    run.go()
    assert len(run.heard.notices) == 1
    assert run.task().attempts == 3


def test_the_failure_and_the_notice_use_no_rung_scope_or_class_name(
    scene: Callable[..., Scene],
) -> None:
    run = scene(
        lambda n: RefusedError(f"ProcessError: the sandbox did not start, req_011CVn{n}Qx8ZtB2b")
    )
    for _ in range(3):
        run.go()
    words = f"{run.task().blocker} {run.heard.notices[0].reason}".lower()
    assert "rung" not in words
    assert "error:" not in words
    assert "run-" not in words
    assert "scope" not in words
    assert run.task().state is TaskState.FAILED


def test_two_identical_crashes_then_a_different_one_do_not_fail_the_task(
    scene: Callable[..., Scene],
) -> None:
    errors = {1: refused(1), 2: refused(2), 3: RefusedError("the disk is full")}
    run = scene(lambda n: errors.get(n))
    for _ in range(4):
        run.go()
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.ACCEPTED, 3)
    assert [n.reason for n in run.heard.notices] == [
        "attempts keep failing for infrastructure reasons"
    ]


def test_a_different_failure_in_between_resets_the_count(scene: Callable[..., Scene]) -> None:
    errors = {1: refused(1), 2: refused(2), 3: RefusedError("the disk is full")}
    run = scene(lambda n: errors.get(n, refused(n)) if n <= 6 else None)
    for _ in range(5):
        run.go()
        assert run.task().state is TaskState.READY
    run.go()
    assert run.task().state is TaskState.FAILED
    assert [n.reason for n in run.heard.notices][-1] == REPEATED_REASON
    assert run.task().attempts == 6
    assert "ended the last 3 attempts" in run.task().blocker


def test_exit_statuses_that_alternate_never_make_three_in_a_row(
    scene: Callable[..., Scene],
) -> None:
    statuses = {1: 1, 2: 137, 3: 1, 4: 137}
    run = scene(
        lambda n: WorkerCrashError(f"the agent exited with status {statuses[n]}") if n < 5 else None
    )
    for _ in range(5):
        run.go()
    assert run.task().state is TaskState.ACCEPTED


OUTAGES: dict[str, Callable[[int], Exception]] = {
    "provider": lambda n: OutageError(
        f"the agent exited with status 1 after the model provider answered 529 {n}"
    ),
    "timeout": lambda n: TimeoutError("the read timed out"),
    "connection": lambda n: ConnectionError("connection refused"),
    "disk": lambda n: OSError("the disk went away"),
    "store": lambda n: StoreUnavailableError("the store did not answer"),
    "gateway": lambda n: OutageError(
        "the model provider did not serve the attempt: the gateway refused"
    ),
}


@pytest.mark.parametrize("kind", sorted(OUTAGES))
def test_ten_outages_in_a_row_do_not_fail_the_task(scene: Callable[..., Scene], kind: str) -> None:
    make = OUTAGES[kind]
    run = scene(lambda n: make(n) if n <= 10 else None)
    for _ in range(10):
        run.go()
        assert run.task().state is TaskState.READY
    assert run.task().infrastructure_retries == 10
    assert {a.state for a in run.attempts()} == {AttemptState.CRASHED}
    assert {n.reason for n in run.heard.notices} == {
        "attempts keep failing for infrastructure reasons"
    }
    assert all(a.detail.startswith(CUT_OFF) for a in run.attempts())
    run.go()
    assert run.task().state is TaskState.ACCEPTED


def test_an_outage_between_two_other_crashes_is_not_one_of_them(
    scene: Callable[..., Scene],
) -> None:
    errors = {1: refused(1), 2: ConnectionError("connection refused"), 3: refused(3)}
    run = scene(lambda n: errors.get(n))
    for _ in range(4):
        run.go()
    assert run.task().state is TaskState.ACCEPTED


def test_a_hold_between_two_crashes_is_passed_over(scene: Callable[..., Scene]) -> None:
    errors: dict[int, Exception] = {
        1: refused(1),
        2: AttemptHeldError("the month's limit is reached"),
        3: refused(3),
        4: refused(4),
    }
    run = scene(lambda n: errors.get(n))
    for _ in range(4):
        run.go()
    assert run.task().state is TaskState.FAILED
    assert [a.state for a in run.attempts()] == [
        AttemptState.CRASHED,
        AttemptState.CANCELLED,
        AttemptState.CRASHED,
        AttemptState.CRASHED,
    ]
    assert run.task().blocker.startswith("the same failure ended the last 3 attempts")


def dearer(run: dict[str, Any]) -> None:
    run["tasks"] = run["tasks"][:1]
    run["execution"]["max_semantic_attempts_per_task"] = 2
    run["execution"]["escalation"] = {
        "to": "top-code@1",
        "task_budget_usd": "12.00",
        "max_attempts": 2,
    }
    run["budget"]["escalation_model_usd"] = "24.00"


def test_a_crash_loop_on_the_dearer_tier_fails_the_task_and_escalates_nothing(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: refused(n) if n >= 3 else None, dearer, altered(api=(GAVE_UP, GAVE_UP)))
    for _ in range(2):
        run.go()
    assert (run.task().state, run.task().rung) == (TaskState.READY, 1)
    for _ in range(3):
        run.go()
        assert run.task().rung == 1
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.FAILED, 5)
    assert [(a.number, a.rung) for a in run.attempts()] == [(1, 0), (2, 0), (3, 1), (4, 1), (5, 1)]
    assert task.blocker.startswith("the same failure ended the last 3 attempts")
    assert sum(r.startswith("escalating") for r in rationales(run)) == 1


def rationales(run: Scene) -> list[str]:
    return [event.rationale for event in run.store.events(run.run_id)]


def shape(run: Scene) -> tuple[Any, ...]:
    task = run.task()
    return (
        task.state,
        task.attempts,
        task.infrastructure_retries,
        [(a.number, a.state) for a in run.attempts()],
        [(n.reason, n.count) for n in run.heard.notices],
    )


@pytest.mark.parametrize("number", [1, 2, 3])
def test_a_replay_after_a_crash_between_the_attempt_and_the_task_counts_it_once(
    store: LocalStore,
    submit_slice: Submit,
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    number: int,
) -> None:
    whole = Scene(store, submit_slice(default_limits), lambda n: refused(n) if n <= 3 else None)
    for _ in range(3):
        whole.go()
    assert whole.task().state is TaskState.FAILED

    other = LocalStore(tmp_path / "other")
    cut = Scene(
        other,
        submit_local_slice(init_repo(tmp_path / "other-repo"), other, default_limits),
        lambda n: refused(n) if n <= 3 else None,
    )
    real = _Session._move

    def move(self: _Session, record: Any, target: Any, *args: Any, **kwargs: Any) -> Any:
        moved = real(self, record, target, *args, **kwargs)
        if target is AttemptState.CRASHED and record.number == number:
            raise KeyboardInterrupt
        return moved

    for step in range(3):
        if step == number - 1:
            with monkeypatch.context() as patch:
                patch.setattr(_Session, "_move", move)
                with pytest.raises(KeyboardInterrupt):
                    cut.go()
        else:
            cut.go()
    for _ in range(4):
        cut.go()
    assert shape(cut) == shape(whole)
    assert len(cut.heard.notices) == 1


def test_the_attended_mode_keeps_its_cap_for_a_crash_and_an_outage_alike(
    scene: Callable[..., Scene],
) -> None:
    for make in (refused, lambda n: OutageError(f"the model provider answered 529 {n}")):
        run = scene(make)
        for _ in range(3):
            run.go(enduring=False)
        task = run.task()
        assert (task.state, task.infrastructure_retries) == (TaskState.FAILED, 3)
        assert task.blocker.startswith("infrastructure retries ran out")
        assert run.heard.notices == []


def test_with_no_retries_allowed_the_first_unexplained_crash_fails_the_task(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: refused(n), lambda r: r["execution"].update(max_infrastructure_retries=0))
    run.go()
    assert run.task().state is TaskState.FAILED
    assert "ended the last 1 attempts" in run.task().blocker


REAL_TEXTS = [
    (
        "the worker crashed: the agent exited with status 1: ResultError: the model returned an "
        'error result: API Error: 400 {"type":"error","error":{"type":"invalid_request_error",'
        '"message":"prompt is too long"},"request_id":"req_011CVn3Qx8ZtB2bKd9wLm4pR"} '
        "(exit code: 1)",
        "the worker crashed: the agent exited with status 1: ResultError: the model returned an "
        'error result: API Error: 400 {"type":"error","error":{"type":"invalid_request_error",'
        '"message":"prompt is too long"},"request_id":"req_011CVn9Zk2WqP7cYh1xNv6sT"} '
        "(exit code: 1)",
    ),
    (
        "the worker crashed: docker run failed: Error response from daemon: no such image "
        "sha256:3f1c9ab2e07d4c58a6b1d2f9e8c7a6b5d4e3f201 (task 4c2f9a1e7b3d)",
        "the worker crashed: docker run failed: Error response from daemon: no such image "
        "sha256:9a8b7c6d5e4f30211e0d9c8b7a6f5e4d3c2b1a09 (task 7d1e3b5a9c2f)",
    ),
    (
        "the worker crashed: the budget is $0.033 short of the $1.00 limit",
        "the worker crashed: the budget is $0.066 short of the $1.00 limit",
    ),
]


@pytest.mark.parametrize(("first", "second"), REAL_TEXTS)
def test_what_changes_between_two_crashes_of_one_cause_is_left_out_of_the_comparison(
    first: str, second: str
) -> None:
    assert first != second
    assert stable(first) == stable(second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("the agent exited with status 1", "the agent exited with status 137"),
        ("no route for policy small-code", "no route for policy top-code"),
        ("the agent's result.json is missing", "the agent's result.json is invalid"),
    ],
)
def test_the_status_the_route_and_the_cause_are_part_of_the_comparison(
    first: str, second: str
) -> None:
    assert stable(CRASHED + first) != stable(CRASHED + second)


def test_the_quote_drops_the_controllers_prefix_and_exception_names_and_stays_short() -> None:
    said = quoted(CRASHED + "ResultError: the model returned an error: " + "x" * 400)
    assert said.startswith("the model returned an error: ")
    assert len(said) < 400
    assert said.endswith("...")


def test_only_the_workers_crash_has_a_key(scene: Callable[..., Scene]) -> None:
    run = scene(
        lambda n: (
            refused(n) if n == 1 else ConnectionError("connection refused") if n == 2 else None
        )
    )
    run.go()
    run.go()
    first, second = run.attempts()
    assert crash_key(first) is not None
    assert first.failure_category is FailureCategory.INFRASTRUCTURE
    assert crash_key(second) is None
    assert second.detail == crash_detail(ConnectionError("connection refused"))
    assert (
        crash_key(
            first.model_copy(
                update={"detail": "the controller stopped while this attempt was open"}
            )
        )
        is None
    )
    assert crash_key(first.model_copy(update={"rung": 1})) != crash_key(first)
