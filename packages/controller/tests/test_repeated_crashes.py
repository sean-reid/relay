"""In the unattended mode an outage is waited out, and a crash the same request repeats is not."""

import errno
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from enduring_support import HOUR2, Heard, api, default_limits
from question_support import Ticking
from slice_support import GOOD, Submit, altered, init_repo, submit_local_slice

from bundle_fixture import seam
from relay_controller import dockerio
from relay_controller.container import SetupError, SetupOutageError
from relay_controller.crashes import (
    CRASHED,
    CUT_OFF,
    LIMITED,
    REFUSED,
    crash_detail,
    crash_key,
    passed_over,
    quoted,
    stable,
)
from relay_controller.enduring import CRASHING_REASON, ENVIRONMENT_ERROR_LIMIT, REPEATED_REASON
from relay_controller.local import _Session, carry
from relay_controller.sandbox_memory import MemoryUnreadableError
from relay_controller.scripted import (
    LimitLoweredError,
    OutageError,
    ProviderRefusedError,
    Script,
    ScriptedWorker,
    Step,
    WorkerCrashError,
)
from relay_controller.worker import HOST_STOPPED, Assignment, AttemptHeldError, Worker
from relay_controller.workspace import Workspace
from relay_domain.quoted import without_quote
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
        "the same failure ended the last 3 attempts; the report has it. The failure: "
        "the request was refused: image not found. "
        "Request ID: req_011CVn3Qx8ZtB2b, spent $3.033 of the budget"
    )
    assert without_quote(task.blocker) == (
        "the same failure ended the last 3 attempts; the report has it."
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
    "disk": lambda n: OSError(errno.ENOSPC, "No space left on device"),
    "descriptors": lambda n: OSError(errno.EMFILE, "Too many open files"),
    "system descriptors": lambda n: OSError(errno.ENFILE, "Too many open files in system"),
    "memory": lambda n: OSError(errno.ENOMEM, "Cannot allocate memory"),
    "try again": lambda n: BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
    "store": lambda n: StoreUnavailableError("the store did not answer"),
    "gateway": lambda n: OutageError(
        "the model provider did not serve the attempt: the gateway refused"
    ),
    "setup timeout": lambda n: SetupOutageError("setup timed out after 600 seconds"),
    "setup memory": lambda n: SetupOutageError("setup killed by the memory limit: npm error"),
    "setup space": lambda n: SetupOutageError("setup ran out of space: npm error nospc"),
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


def test_an_outage_between_two_identical_crashes_does_not_reset_the_count(
    scene: Callable[..., Scene],
) -> None:
    errors = {1: refused(1), 2: ConnectionError("connection refused"), 3: refused(3), 4: refused(4)}
    run = scene(lambda n: errors.get(n))
    for _ in range(4):
        run.go()
    assert run.task().state is TaskState.FAILED
    assert run.task().attempts == 4


BOUNDED: dict[str, Callable[[int], Exception]] = {
    "missing file": lambda n: FileNotFoundError(2, "No such file or directory", "/srv/in/a.json"),
    "permission": lambda n: PermissionError(13, "Permission denied", "/srv/out"),
    "not a directory": lambda n: NotADirectoryError(20, "Not a directory", "/srv/in/a"),
    "name too long": lambda n: OSError(errno.ENAMETOOLONG, "File name too long"),
    "copy": lambda n: shutil.Error("cannot copy tree"),
    "no errno": lambda n: OSError("the pipe closed"),
    "setup exit": lambda n: SetupError("setup exited with status 1: npm error code EUSAGE"),
}


@pytest.mark.parametrize("kind", sorted(BOUNDED))
def test_an_oserror_that_no_time_or_operator_fixes_fails_the_task_at_the_third(
    scene: Callable[..., Scene], kind: str
) -> None:
    make = BOUNDED[kind]
    run = scene(lambda n: make(n) if n <= 3 else None)
    for _ in range(3):
        run.go()
    assert run.task().state is TaskState.FAILED
    assert all(a.detail.startswith(CRASHED) for a in run.attempts())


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


def test_attempts_the_host_cut_off_neither_count_nor_reset_the_crash_bound(
    scene: Callable[..., Scene],
) -> None:
    errors: dict[int, Exception] = {
        1: refused(1),
        2: AttemptHeldError(HOST_STOPPED),
        3: refused(3),
        4: AttemptHeldError(HOST_STOPPED),
        5: AttemptHeldError(HOST_STOPPED),
        6: refused(6),
    }
    run = scene(lambda n: errors.get(n))
    for _ in range(2):
        run.go()
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.READY, 2)
    run.go()
    assert run.task().state is TaskState.FAILED
    assert [a.state for a in run.attempts()].count(AttemptState.CANCELLED) == 3
    assert run.task().blocker.startswith("the same failure ended the last 3 attempts")
    assert all(passed_over(a) for a in run.attempts() if a.detail == HOST_STOPPED)


def test_a_host_cut_off_costs_no_retry_and_sends_no_notice(scene: Callable[..., Scene]) -> None:
    run = scene(lambda n: AttemptHeldError(HOST_STOPPED) if n <= 5 else None)
    run.go()
    task = run.task()
    assert (task.state, task.infrastructure_retries) == (TaskState.ACCEPTED, 0)
    assert run.heard.notices == []
    cut = [a for a in run.attempts() if a.state is AttemptState.CANCELLED]
    assert len(cut) == 5
    assert all(a.failure_category is FailureCategory.INFRASTRUCTURE for a in cut)


def test_a_host_cut_off_after_a_crash_starts_again_without_a_backoff(
    scene: Callable[..., Scene],
) -> None:
    errors: dict[int, Exception] = {1: refused(1), 2: AttemptHeldError(HOST_STOPPED)}
    run = scene(lambda n: errors.get(n))
    run.go()
    assert run.task().state is TaskState.READY
    run.go()
    task = run.task()
    assert (task.state, task.attempts, task.infrastructure_retries) == (TaskState.ACCEPTED, 3, 1)
    assert task.blocker == ""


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


def docker_failure(monkeypatch: pytest.MonkeyPatch, command: str, stderr: str) -> str:
    """What the controller's own docker wrapper raises when the daemon answers with `stderr`."""

    def answer(args: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 125, "", stderr)

    monkeypatch.setattr("relay_controller.dockerio.subprocess.run", answer)
    with pytest.raises(dockerio.SandboxError) as raised:
        dockerio.docker(command, "relay-sandbox")
    return CRASHED + str(raised.value)


def test_a_container_name_and_id_that_change_leave_the_same_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken = (
        'Error response from daemon: Conflict. The container name "/relay-{name}" is already in '
        'use by container "{ident}". You have to remove (or rename) that container to be able '
        "to reuse that name."
    )
    first = docker_failure(
        monkeypatch,
        "create",
        taken.format(name="4c2f9a1e7b3d", ident="3f1c9ab2e07d4c58a6b1d2f9e8c7a6b5d4e3f201"),
    )
    second = docker_failure(
        monkeypatch,
        "create",
        taken.format(name="7d1e3b5a9c2f", ident="9a8b7c6d5e4f30211e0d9c8b7a6f5e4d3c2b1a09"),
    )
    assert first.startswith("the worker crashed: docker create failed: Error response from daemon")
    assert first != second
    assert stable(first) == stable(second)


def test_the_docker_start_failure_differs_from_the_create_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    said = "Error response from daemon: no such image"
    created = docker_failure(monkeypatch, "create", said)
    started = docker_failure(monkeypatch, "start", said)
    assert "docker start failed" in started
    assert stable(created) != stable(started)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (
            "the agent exited with status 1: prompt is too long: 213456 tokens > 200000 maximum",
            "the agent exited with status 1: prompt is too long: 213789 tokens > 200000 maximum",
        ),
        (
            "the agent was killed after 3600 seconds, 12.5s past the limit",
            "the agent was killed after 3600 seconds, 14.1s past the limit",
        ),
        ("the budget is $0.033 short", "the budget is $0.066 short"),
        ("copied 4212 files in 300ms", "copied 4977 files in 450ms"),
        ("used 512MiB of 2048MiB", "used 530MiB of 2048MiB"),
        ("the disk is 97% full", "the disk is 98% full"),
        ("lost the lock at 10:15:32", "lost the lock at 10:16:41"),
        ("lost the lock at 9:05", "lost the lock at 10:16"),
        ("failed at 2026-12-05T10:15:32Z", "failed at 2026-12-05T10:16:41Z"),
        ("failed at 2026-12-05 10:15:32.481+01:00", "failed at 2026-12-06 00:01:02.004+01:00"),
        ("copied to /tmp/relay-k3j2h1x9/out", "copied to /tmp/relay-q8w7e6r5/out"),
    ],
)
def test_counts_durations_sizes_and_amounts_that_change_leave_the_same_failure(
    first: str, second: str
) -> None:
    assert first != second
    assert stable(CRASHED + first) == stable(CRASHED + second)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("the agent exited with status 1", "the agent exited with status 137"),
        ("the agent exited with status 12", "the agent exited with status 125"),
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


def test_the_quote_replaces_the_home_and_temporary_directories_of_this_machine(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home" / "sean"))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "scratch"))
    home, scratch = tmp_path / "home" / "sean", tmp_path / "scratch"
    said = quoted(f"{CRASHED}could not read {home}/work/in.json and {scratch}/relay-1/out")
    assert said == "could not read <home>/work/in.json and <tmp>/relay-1/out"


def test_the_last_twice_the_limit_attempts_all_crashing_fail_the_task_whatever_the_text(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: RefusedError(f"crash number {n}: {TEXTS[n % len(TEXTS)]}"))
    for _ in range(5):
        run.go()
        assert run.task().state is TaskState.READY
    run.go()
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.FAILED, 6)
    assert task.blocker.startswith(
        "the last 6 attempts all crashed; the report has it. The failure: "
    )
    assert "crash number 6" in task.blocker
    (notice,) = [n for n in run.heard.notices if n.reason == CRASHING_REASON]
    assert notice.count == 6


TEXTS = [
    "docker create failed: Error response from daemon: No such image: relay-python:38ba",
    "docker start failed: Error response from daemon: cannot start the container",
    "no route for policy standard-code@1; the known ones are small-code@1",
    "the agent's result.json is invalid: 1 validation error for Report",
    "the agent exited with status 1: prompt is too long",
]


def test_outages_between_crashes_of_different_text_do_not_reset_the_larger_bound(
    scene: Callable[..., Scene],
) -> None:
    def error(n: int) -> Exception:
        if n % 2:
            return ConnectionError("connection refused")
        return RefusedError(f"crash {n}: {TEXTS[n % len(TEXTS)]}")

    run = scene(error)
    for _ in range(12):
        run.go()
        if run.task().state is TaskState.FAILED:
            break
    assert run.task().state is TaskState.FAILED
    assert run.task().blocker.startswith("the last 6 attempts all crashed")


def failed_setup(n: int) -> Exception:
    log = f"/tmp/npm-cache/_logs/2026-12-06T01_5{n}_34_147Z-debug-0.log"
    return SetupError(
        "setup exited with status 1: npm error code ENOTCACHED | npm error request to "
        f"https://registry.npmjs.org/left-pad failed | npm error A complete log is in {log}"
    )


def test_three_setups_that_fail_the_same_way_before_an_attempt_fail_the_task_with_the_reason(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: failed_setup(n) if n <= 3 else None)
    for _ in range(3):
        run.go()
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.FAILED, 3)
    assert all(a.detail.startswith(CRASHED) for a in run.attempts())
    assert all(a.failure_category is FailureCategory.INFRASTRUCTURE for a in run.attempts())
    assert task.blocker.startswith("the same failure ended the last 3 attempts; the report has it.")
    assert "setup exited with status 1: npm error code ENOTCACHED" in task.blocker
    assert "left-pad" in task.blocker


def test_a_setup_that_times_out_rides_through_ten_attempts_and_then_the_task_goes_on(
    scene: Callable[..., Scene],
) -> None:
    run = scene(
        lambda n: SetupOutageError("setup timed out after 600 seconds") if n <= 10 else None
    )
    for _ in range(10):
        run.go()
        assert run.task().state is TaskState.READY
    assert all(a.detail.startswith(CUT_OFF) for a in run.attempts())
    assert "setup timed out after 600 seconds" in run.attempts()[0].detail
    run.go()
    assert run.task().state is TaskState.ACCEPTED


def key_refused(number: int) -> Exception:
    return ProviderRefusedError("the model provider refused the attempt's key: 401")


def test_refusals_count_and_the_outages_between_them_neither_count_nor_reset(
    scene: Callable[..., Scene],
) -> None:
    errors = {1: key_refused, 2: lambda n: ConnectionError("down"), 3: key_refused}
    errors |= {4: lambda n: ConnectionError("down"), 5: key_refused}
    run = scene(lambda n: errors[n](n))
    for _ in range(4):
        run.go()
        assert run.task().state is TaskState.READY
    run.go()
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.FAILED, 5)
    assert task.blocker is not None
    assert "ended the last 3 attempts" in task.blocker
    assert "the model provider refused the attempt's key: 401" in task.blocker
    assert REFUSED not in task.blocker
    assert [n.reason for n in run.heard.notices][-1] == REPEATED_REASON


def test_five_attempts_alternating_a_refusal_and_another_crash_leave_the_task_ready(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: key_refused(n) if n % 2 else refused(n))
    for _ in range(5):
        run.go()
        assert run.task().state is TaskState.READY
    assert REPEATED_REASON not in [n.reason for n in run.heard.notices]


def test_records_with_the_wording_the_earlier_release_stored_are_classified_as_before(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: refused(n))
    run.go()
    (stored,) = run.attempts()
    refusal = stored.model_copy(
        update={"detail": f"{CUT_OFF}the model provider did not serve the attempt: 401"}
    )
    docker = stored.model_copy(update={"detail": f"{CRASHED}docker run failed: daemon gone"})
    assert crash_key(refusal) is None
    assert passed_over(refusal)
    assert crash_key(docker) is not None
    assert not passed_over(docker)


LOWERED_LINE = "limit lowered from 10.0 GB to 6.4 GB because the machine has 8.0 GB"


def test_an_attempt_the_lowered_limit_keeps_killing_blocks_the_task_with_the_line_and_never_fails_it(
    scene: Callable[..., Scene],
) -> None:
    killed = LimitLoweredError(f"the agent was killed by the memory limit: {LOWERED_LINE}")
    run = scene(lambda n: killed)
    for _ in range(ENVIRONMENT_ERROR_LIMIT - 1):
        run.go()
        assert run.task().state is TaskState.READY
    run.go()
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.BLOCKED, ENVIRONMENT_ERROR_LIMIT)
    assert LOWERED_LINE in task.blocker
    assert all(a.state is AttemptState.CRASHED for a in run.attempts())
    assert all(a.detail.startswith(LIMITED) for a in run.attempts())
    (question,) = [q for q in run.store.questions(run.run_id) if q.pending]
    assert LOWERED_LINE in question.text
    assert "help" not in question.text
    assert run.heard.notices == [] or all(n.reason != REPEATED_REASON for n in run.heard.notices)


def test_a_lowered_limit_kill_is_not_a_crash_the_task_is_failed_for() -> None:
    attempt_detail = f"{LIMITED}the agent was killed by the memory limit: {LOWERED_LINE}"
    assert not attempt_detail.startswith((CRASHED, REFUSED))
    assert crash_detail(LimitLoweredError("x")).startswith(LIMITED)


def test_an_attempt_a_limit_that_stands_killed_fails_the_task_after_three_like_any_crash(
    scene: Callable[..., Scene],
) -> None:
    killed = WorkerCrashError("the agent was killed by the memory limit (2.0 GB)")
    run = scene(lambda n: killed)
    for _ in range(3):
        run.go()
    task = run.task()
    assert (task.state, task.attempts) == (TaskState.FAILED, 3)
    assert "the same failure ended the last 3 attempts" in task.blocker
    assert "killed by the memory limit (2.0 GB)" in task.blocker


def test_an_unreadable_machine_never_fails_the_task_however_often_it_ends_an_attempt(
    scene: Callable[..., Scene],
) -> None:
    run = scene(lambda n: MemoryUnreadableError("the machine's memory could not be read"))
    for _ in range(8):
        run.go()
        assert run.task().state is TaskState.READY
    assert all(a.detail.startswith(CUT_OFF) for a in run.attempts())
    assert all(passed_over(a) for a in run.attempts())
