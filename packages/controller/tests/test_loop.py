"""The controller loop over a file store, with the scripted worker and an injected clock."""

import fcntl
import json
import os
import signal
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from held_out_support import submit_held_out
from loop_support import Shop
from question_support import ASK
from slice_support import GOOD, OWNER, SLICE, T0, altered, scripted, submit_local_slice

import relay_controller.loop as loop_module
from bundle_fixture import seam
from relay_controller.local import carry
from relay_controller.loop_main import STOPS, stopping
from relay_controller.main import main
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.session import ControllerError
from relay_controller.worker import Assignment, Worker
from relay_controller.workspace import Workspace
from relay_domain.events import EntityKind
from relay_domain.states import RunState, TaskState
from relay_publish.publish import branch_name
from relay_store.local import LocalStore
from relay_store.records import every_run, sort_key

CRASH = Step(crash=True)
DEADLINE_HOURS = 2


def fast_deadline(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=DEADLINE_HOURS, max_infrastructure_retries=2)


def patient(run: dict[str, Any]) -> None:
    run["execution"].update(deadline_hours=720, max_infrastructure_retries=2)


def watch_carry(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The run id of every call the loop makes to carry, passed through to the real one."""
    calls: list[str] = []
    real = carry

    def spy(records: Any, inputs: Any, scratch: Any, run_id: str, *rest: Any, **named: Any) -> Any:
        calls.append(run_id)
        return real(records, inputs, scratch, run_id, *rest, **named)

    monkeypatch.setattr(loop_module, "carry", spy)
    return calls


def attempts(shop: Shop, run_id: str) -> int:
    return sum(task.attempts for task in shop.records.tasks(run_id))


def published(shop: Shop) -> bool:
    return all(state is RunState.COMPLETED_WITH_PR for state in shop.states().values())


def attempt_order(shop: Shop) -> list[str]:
    """The run of each attempt, in the order the attempts started, read from the audit events."""
    started = [
        (event.at, event.run_id)
        for run in shop.runs()
        for event in shop.events(run.run_id)
        if event.entity is EntityKind.ATTEMPT and event.new_state == "running"
    ]
    return [run_id for _, run_id in sorted(started)]


class Playing(ScriptedWorker):
    def __init__(self, workspace: Workspace, shop: Shop, scripts: dict[str, Script]) -> None:
        super().__init__(GOOD, workspace.commit_all)
        self.shop, self.scripts = shop, scripts

    def work(self, assignment: Assignment) -> Any:
        self.shop.wall.jump(timedelta(seconds=1))
        self._script = self.scripts.get(assignment.run_id, GOOD)
        return super().work(assignment)


class PerRun:
    """Makes a worker that plays a different script for each run."""

    def __init__(self, shop: Shop, scripts: dict[str, Script]) -> None:
        self.shop, self.scripts = shop, scripts

    def __call__(self, workspace: Workspace) -> Worker:
        return Playing(workspace, self.shop, self.scripts)


def test_a_second_loop_on_the_store_refuses_and_a_later_one_can_start(
    shop: Shop, capsys: pytest.CaptureFixture[str]
) -> None:
    shop.submit("one")
    second: list[int] = []

    def stop() -> bool:
        if not second:
            second.append(
                main(["loop", "--script", str(SLICE / "script.json"), "--store", str(shop.root)])
            )
        return True

    assert shop.loop(stop=stop) == 0
    assert second == [2]
    assert "another controller loop is already working this store" in capsys.readouterr().err
    assert shop.loop() == 0
    assert (
        main(["loop", "--script", str(SLICE / "script.json"), "--store", str(shop.root), "--once"])
        == 0
    )


def test_three_runs_take_turns_and_each_ends_where_one_carry_would_take_it(
    shop: Shop, tmp_path: Path
) -> None:
    names = ("one", "two", "three")
    ids = [shop.submit(name) for name in names]
    shop.until(lambda: published(shop))
    in_turn = sorted(ids, key=lambda run_id: sort_key(shop.records.run(run_id)))
    assert attempt_order(shop) == in_turn * 3

    alone = LocalStore(tmp_path / "alone")
    for name, run_id in zip(names, ids, strict=True):
        mine = submit_local_slice(
            shop.repo,
            alone,
            lambda run, name=name: run.update(project_id=f"slice-{name}"),  # type: ignore[misc]
        )
        carry(*seam(alone), mine, scripted(), lambda: T0 + timedelta(hours=1))
        looped, single = shop.records.candidate(run_id), alone.candidate(mine)
        assert looped is not None
        assert single is not None
        assert looped.head == single.head
        assert [s.task_id for s in looped.integrated] == [s.task_id for s in single.integrated]


def test_a_run_waiting_for_its_owner_costs_no_attempts_and_is_picked_up_within_a_cycle(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    waiting = shop.submit("asks")
    shop.script = altered(api=(ASK, *GOOD.tasks["api"]))
    shop.until(lambda: shop.state(waiting) is RunState.NEEDS_INPUT)
    spent = attempts(shop, waiting)
    calls = watch_carry(monkeypatch)
    shop.cycles(5)
    assert (attempts(shop, waiting), calls) == (spent, [])
    assert shop.state(waiting) is RunState.NEEDS_INPUT

    (question,) = [q for q in shop.records.questions(waiting) if q.pending]

    shop.records.answer_question(question, "The check", OWNER, shop.wall())
    shop.loop()
    assert calls == [waiting]
    assert shop.state(waiting) is not RunState.NEEDS_INPUT
    shop.until(lambda: published(shop))


def test_a_running_run_past_its_deadline_is_stopped_within_one_cycle(shop: Shop) -> None:
    late = shop.submit("late", fast_deadline)
    shop.loop()
    assert shop.state(late) is RunState.RUNNING
    shop.wall.jump(timedelta(hours=DEADLINE_HOURS + 12))
    shop.loop()
    assert shop.state(late) is RunState.INCOMPLETE
    states = {task.task_id: task.state for task in shop.records.tasks(late)}
    assert states == {
        "api": TaskState.ACCEPTED,
        "cli": TaskState.CANCELLED,
        "guide": TaskState.CANCELLED,
    }


def test_an_expired_run_is_stopped_even_while_all_its_tasks_are_backing_off(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck, steady = shop.submit("stuck", fast_deadline), shop.submit("steady", patient)
    crashing = altered(api=(CRASH,) * 8, cli=(CRASH,) * 8)
    worker = PerRun(shop, {stuck: crashing, steady: crashing})
    calls = watch_carry(monkeypatch)
    shop.cycles(4, make_worker=worker)
    assert sorted(calls) == sorted([stuck, steady] * 3)
    assert (attempts(shop, stuck), attempts(shop, steady)) == (2, 2)

    shop.wall.jump(timedelta(hours=DEADLINE_HOURS + 1))
    shop.loop(make_worker=worker)
    assert shop.state(stuck) is RunState.FAILED
    assert {t.state for t in shop.records.tasks(stuck)} == {TaskState.CANCELLED}
    assert "passed its deadline" in shop.events(stuck)[-1].rationale
    assert shop.state(steady) is RunState.RUNNING
    assert attempts(shop, steady) == 3


def test_the_loop_sleeps_until_the_next_thing_is_due_and_never_longer_than_the_interval(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = shop.submit("slow", patient)
    worker = PerRun(shop, {run: altered(api=(CRASH, *GOOD.tasks["api"]))})
    calls = watch_carry(monkeypatch)

    def api_tried_twice() -> bool:
        return any(t.task_id == "api" and t.attempts >= 2 for t in shop.records.tasks(run))

    shop.loop(once=False, make_worker=worker, stop=api_tried_twice)
    assert shop.wall.slept == [15.0, 14.0]
    assert calls == [run] * 4


def test_a_long_sleep_of_the_machine_fails_nothing_and_the_deadlines_use_the_new_time(
    shop: Shop,
) -> None:
    backing = shop.submit("backing", patient)
    midway = shop.submit("midway", patient)
    expiring = shop.submit("expiring", fast_deadline)
    worker = PerRun(shop, {backing: altered(api=(CRASH, *GOOD.tasks["api"]))})
    shop.loop(make_worker=worker)
    task = shop.records.tasks(backing)
    assert [t.infrastructure_retries for t in task if t.task_id == "api"] == [1]
    assert shop.state(midway) is RunState.RUNNING
    before = attempts(shop, midway)

    shop.wall.jump(timedelta(hours=6))
    shop.until(lambda: shop.state(expiring) is RunState.INCOMPLETE, limit=3, make_worker=worker)
    shop.until(
        lambda: all(
            shop.state(run_id) is RunState.COMPLETED_WITH_PR for run_id in (backing, midway)
        ),
        make_worker=worker,
    )
    assert shop.state(expiring) is RunState.INCOMPLETE
    assert attempts(shop, midway) > before
    for run_id in (backing, midway):
        assert shop.state(run_id) is RunState.COMPLETED_WITH_PR
        assert all(t.state is TaskState.ACCEPTED for t in shop.records.tasks(run_id))
    (api,) = [t for t in shop.records.tasks(backing) if t.task_id == "api"]
    assert api.attempts == 2


def test_a_stop_during_a_step_lets_it_finish_releases_the_lock_and_a_restart_goes_on(
    shop: Shop,
) -> None:
    ids = [shop.submit("first"), shop.submit("second")]
    first, second = sorted(ids, key=lambda run_id: sort_key(shop.records.run(run_id)))
    asked = {"stop": False}

    class Stopping(ScriptedWorker):
        def work(self, assignment: Assignment) -> Any:
            asked["stop"] = True
            return super().work(assignment)

    stopped = shop.loop(
        once=False,
        stop=lambda: asked["stop"],
        make_worker=lambda workspace: Stopping(GOOD, workspace.commit_all),
    )
    assert stopped == 0
    assert (attempts(shop, first), attempts(shop, second)) == (1, 0)
    for task in shop.records.tasks(first):
        assert task.state in (TaskState.ACCEPTED, TaskState.PENDING, TaskState.READY)
        assert task.lease is None or not task.lease.live(shop.wall())
    (api,) = [t for t in shop.records.tasks(first) if t.task_id == "api"]
    assert api.state is TaskState.ACCEPTED

    shop.until(lambda: published(shop))
    assert attempt_order(shop).count(first) == 3


def test_a_run_whose_carry_raises_is_backed_off_and_told_of_and_the_rest_finish(
    shop: Shop,
) -> None:
    good = [shop.submit("one"), shop.submit("two")]
    broken = submit_held_out(shop.repo, shop.records)
    for _ in range(3):
        shop.loop(scripted=False)
    (first,) = [n for n in shop.heard.notices if n.run_id == broken]
    assert (first.count, first.task_id) == (1, "")
    assert first.reason == f"{loop_module.STEP_REASON} (ControllerError)"
    assert shop.records.run(broken).state is RunState.QUEUED

    state = json.loads((shop.root / "loop" / "state.json").read_text())
    assert state["runs"][broken]["step"]["count"] == 1
    assert good[0] not in state["runs"]

    for failure in range(2, 9):
        shop.wall.jump(timedelta(hours=1))
        shop.loop(scripted=False)
        assert (
            json.loads((shop.root / "loop" / "state.json").read_text())["runs"][broken]["step"][
                "count"
            ]
            == failure
        )
    counts = [n.count for n in shop.heard.notices if n.run_id == broken]
    assert counts == [1, 2, 4, 8]

    shop.until(lambda: all(shop.state(run_id) is RunState.COMPLETED_WITH_PR for run_id in good))
    assert shop.state(broken) is RunState.QUEUED


def test_a_failure_with_other_text_is_told_by_its_type_alone(shop: Shop) -> None:
    run = shop.submit("one")

    def make_worker(workspace: Workspace) -> Worker:
        raise RuntimeError("ghs_secret_token_value in the worker output")

    shop.loop(make_worker=make_worker)
    (notice,) = shop.heard.notices
    assert notice.run_id == run
    assert "RuntimeError" in notice.reason
    assert "ghs_secret" not in notice.reason
    assert shop.state(run) is RunState.QUEUED
    shop.loop(make_worker=make_worker)
    assert len(shop.heard.notices) == 1


def test_a_controller_error_keeps_its_text_off_the_notice_and_on_say(shop: Shop) -> None:
    shop.submit("one")

    def make_worker(workspace: Workspace) -> Worker:
        raise ControllerError("the record held ghs_secret_token_value")

    said: list[str] = []
    shop.loop(make_worker=make_worker, say=said.append)
    (notice,) = shop.heard.notices
    assert notice.reason == f"{loop_module.STEP_REASON} (ControllerError)"
    assert any("ghs_secret_token_value" in line for line in said)


def test_a_run_held_by_a_manual_controller_is_skipped_not_failed(shop: Shop) -> None:
    run = shop.submit("one")
    held = shop.backend.scratch.controller_lock(run)
    with held.open("ab") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        shop.cycles(2)
    assert shop.heard.notices == []
    assert attempts(shop, run) == 0
    assert not (shop.root / "loop" / "state.json").read_text().count(run)
    shop.until(lambda: published(shop))


def test_the_heartbeat_and_the_state_file_say_what_the_loop_did(shop: Shop) -> None:
    run = shop.submit("one")
    shop.loop(once=False, stop=lambda: attempts(shop, run) >= 2)
    beat = json.loads((shop.root / "loop" / "heartbeat.json").read_text())
    assert set(beat) == {
        "at",
        "pid",
        "host",
        "cycle",
        "last",
        "limit_seconds",
        "started_at",
        "stopped",
    }
    assert beat["pid"] == os.getpid()
    assert beat["cycle"] == 2
    assert beat["last"] == f"carry {run}"
    assert beat["at"] == shop.wall().isoformat()
    state = json.loads((shop.root / "loop" / "state.json").read_text())
    assert state == {
        "schema_version": 1,
        "cutover_at": "2026-11-25T13:00:00Z",
        "runs": {},
    }
    assert sorted(path.name for path in (shop.root / "loop").iterdir()) == [
        "heartbeat.json",
        "state.json",
    ]


def test_runs_listed_late_get_a_step_every_cycle(shop: Shop) -> None:
    ids = [shop.submit(name) for name in "abcde"]
    shop.loop()
    assert [attempts(shop, run_id) for run_id in ids] == [1] * 5
    assert len(list(every_run(shop.records))) == 5


def test_the_loop_command_works_a_store_one_cycle_at_a_time(
    shop: Shop, capsys: pytest.CaptureFixture[str]
) -> None:
    run = shop.submit("command", at=datetime.now(UTC))
    command = [
        "loop",
        "--script",
        str(SLICE / "script.json"),
        "--store",
        str(shop.root),
        "--remote",
        str(shop.remote),
        "--interval",
        "5",
        "--once",
    ]
    for _ in range(8):
        assert main(command) == 0
        if shop.state(run) is RunState.COMPLETED_WITH_PR:
            break
    assert shop.state(run) is RunState.COMPLETED_WITH_PR
    assert [pull["branch"] for pull in shop.pulls()] == [branch_name(run)]

    beat = json.loads((shop.root / "loop" / "heartbeat.json").read_text())
    assert (beat["pid"], beat["cycle"]) == (os.getpid(), 1)
    assert beat["last"] == f"publish {run}"
    state = json.loads((shop.root / "loop" / "state.json").read_text())
    assert set(state) == {"schema_version", "cutover_at", "runs"}
    assert state["runs"] == {}

    assert main(["loop", "--script", str(shop.root / "missing.json"), "--once"]) == 2
    assert "missing.json" in capsys.readouterr().err


def test_the_first_signal_asks_the_loop_to_stop_and_the_second_raises_through() -> None:
    stopped = threading.Event()
    before = {number: signal.getsignal(number) for number in STOPS}
    with stopping(stopped):
        os.kill(os.getpid(), signal.SIGTERM)
        assert stopped.is_set()
        with pytest.raises(KeyboardInterrupt):
            os.kill(os.getpid(), signal.SIGINT)
    assert {number: signal.getsignal(number) for number in STOPS} == before
