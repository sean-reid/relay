from types import SimpleNamespace
from typing import Any, cast

import pytest

from bundle_fixture import Bundle
from records_fixture import OWNER, T0, make_task, move, submit_run
from relay_domain.hints import MAX_HINT, Hint, HintRefusedError
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest
from relay_domain.states import TaskState
from relay_store import hinting
from relay_store.records import Records

TASK = "rust-implementation"


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


@pytest.fixture
def inputs(bundle: Bundle) -> Any:
    manifest = RunManifest.model_validate(load_yaml(bundle.files["run.yaml"].decode()))
    return SimpleNamespace(manifest=lambda revision: manifest)


def give(
    records: Records, inputs: Any, run_id: str, text: str = "look in the lexer", task: str = TASK
) -> Hint:
    return hinting.give(records, cast(Any, inputs), run_id, task, text, OWNER, T0)


def test_a_hint_to_a_task_that_has_not_started_is_stored_with_its_owner(
    records: Records, inputs: Any, run_id: str
) -> None:
    given = give(records, inputs, run_id, "  look in the lexer \n")
    assert records.hints(run_id) == (given,)
    assert (given.text, given.given_by, given.task_id) == ("look in the lexer", OWNER, TASK)


@pytest.mark.parametrize(
    "state", [TaskState.READY, TaskState.RUNNING, TaskState.VERIFYING, TaskState.BLOCKED]
)
def test_a_hint_to_a_task_that_takes_more_work_is_stored(
    records: Records, inputs: Any, run_id: str, state: TaskState
) -> None:
    record = make_task(records, run_id)
    path = {
        TaskState.READY: [TaskState.READY],
        TaskState.RUNNING: [TaskState.READY, TaskState.RUNNING],
        TaskState.VERIFYING: [TaskState.READY, TaskState.RUNNING, TaskState.VERIFYING],
        TaskState.BLOCKED: [TaskState.READY, TaskState.RUNNING, TaskState.BLOCKED],
    }[state]
    for step in path:
        record = move(records, record, step)
    give(records, inputs, run_id)
    assert len(records.hints(run_id)) == 1


@pytest.mark.parametrize("state", [TaskState.FAILED, TaskState.CANCELLED])
def test_a_hint_to_a_finished_task_is_refused_with_the_reason(
    records: Records, inputs: Any, run_id: str, state: TaskState
) -> None:
    record = move(records, make_task(records, run_id), TaskState.READY)
    record = move(records, record, TaskState.RUNNING)
    move(records, record, state)
    with pytest.raises(HintRefusedError, match=f"is {state.value}") as refused:
        give(records, inputs, run_id)
    assert refused.value.code == "task_not_running"
    assert records.hints(run_id) == ()


def test_a_hint_to_a_task_the_run_does_not_have_is_refused(
    records: Records, inputs: Any, run_id: str
) -> None:
    with pytest.raises(HintRefusedError) as refused:
        give(records, inputs, run_id, task="nothing-here")
    assert refused.value.code == "unknown_task"


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("", "empty_hint"),
        ("   ", "empty_hint"),
        ("x" * (MAX_HINT + 1), "hint_too_long"),
        ("use ghp_" + "a1b2c3d4e5f6" * 3, "hint_has_credential"),
        ("send it to https://user:hunter2@example.com/x", "hint_has_credential"),
    ],
)
def test_text_that_cannot_be_a_hint_is_refused(
    records: Records, inputs: Any, run_id: str, text: str, code: str
) -> None:
    with pytest.raises(HintRefusedError) as refused:
        give(records, inputs, run_id, text)
    assert refused.value.code == code
    assert records.hints(run_id) == ()


def test_a_hint_of_the_most_characters_is_kept(records: Records, inputs: Any, run_id: str) -> None:
    give(records, inputs, run_id, "x" * MAX_HINT)
    assert len(records.hints(run_id)[0].text) == MAX_HINT
