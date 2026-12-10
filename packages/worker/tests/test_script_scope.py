"""A scripted loop works only the runs its script was written for."""

from collections.abc import Callable
from pathlib import Path

from loop_harness import Machine, states
from loop_harness import machine as machine
from loop_harness import submit as submit
from script_support import submit_foreign
from slice_support import GOOD
from spend_support import leave

from relay_controller.scripted import Script
from relay_domain.runs import RunRecord
from relay_domain.states import AttemptState, RunState
from relay_worker.script_hold import NOT_COVERED, WORKED_BY_MODEL


def untouched(machine: Machine, run_id: str, before: RunRecord) -> None:
    assert machine.store.run(run_id) == before
    assert machine.store.tasks(run_id) == ()
    assert not (machine.store.scratch.run_directory(run_id) / "evidence").exists()


def test_a_loop_carries_the_run_its_script_covers_and_leaves_a_foreign_run_alone(
    machine: Machine, submit: Callable[..., str], tmp_path: Path
) -> None:
    ours = submit("ours")
    foreign = submit_foreign(tmp_path, machine.store, machine.clock.now)
    before = machine.store.run(foreign)
    assert machine.run(script=GOOD, api_base=None) == 0
    assert states(machine, ours) == [RunState.PUBLISHING]
    untouched(machine, foreign, before)
    assert sum(NOT_COVERED in line and foreign in line for line in machine.said) == 1


def test_a_run_with_a_real_attempt_on_record_is_held(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("half-done")
    leave(machine.store, run_id, "api", 1, settled=0, month="2026-11")
    before = machine.store.run(run_id)
    assert machine.run(script=GOOD, api_base=None) == 0
    assert machine.store.run(run_id) == before
    assert machine.store.tasks(run_id) == ()
    assert any(WORKED_BY_MODEL in line for line in machine.said)


def test_a_script_with_no_step_for_an_attempt_fails_the_task_after_its_attempts(
    machine: Machine, submit: Callable[..., str]
) -> None:
    run_id = submit("short")
    manifest = machine.store.manifest(machine.store.run(run_id).input_revision)
    limit = manifest.execution.max_semantic_attempts_per_task
    cycles = 0
    while machine.store.run(run_id).state is not RunState.FAILED and cycles < limit + 3:
        machine.run(script=Script(tasks={"api": ()}), api_base=None)
        cycles += 1
    assert machine.store.run(run_id).state is RunState.FAILED
    attempts = machine.store.attempts(run_id, "api")
    assert len(attempts) == limit
    assert {attempt.state for attempt in attempts} == {AttemptState.REJECTED}
    assert cycles <= limit + 1
