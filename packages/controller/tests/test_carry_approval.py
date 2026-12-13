"""A carried task that reopens at run time can lift the ceiling its owner approved."""

from typing import Any

import pytest
from carry_support import OWNER, Clock, again, remove_bundle, work
from carry_support import backend as backend
from control_support import playing
from slice_support import GOOD, metered, submit_slice_to

from relay_domain.questions import TRY_AGAIN
from relay_domain.states import RunState, TaskState
from relay_store.answering import record
from relay_store.backend import Backend
from repo_fixture import Repo


def dear(run: dict[str, Any]) -> None:
    """Three tasks of $10, so the whole run is over the $25 line and two of them are not."""
    for task in run["tasks"]:
        task["model_budget_usd"] = "10.00"
    run["budget"].update(total_usd="33.00", model_usd="31.00")


def settled(backend: Backend, repo: Repo, clock: Clock) -> str:
    run_id = submit_slice_to(repo, backend.records, backend.inputs, dear)
    work(backend, run_id, clock, metered(backend.evidence))
    return run_id


def test_tasks_that_reopen_past_the_approval_line_wait_for_the_owner(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = settled(backend, repo, clock)
    run_id = again(backend, repo, earlier, manifest=dear)
    remove_bundle(backend, earlier, "api")
    remove_bundle(backend, earlier, "cli")

    seen: list[str] = []
    held = work(backend, run_id, clock, playing(seen, GOOD))

    assert held.state is RunState.NEEDS_INPUT
    assert seen == []
    states = {task.task_id: task.state for task in backend.records.tasks(run_id)}
    assert states == {
        "api": TaskState.BLOCKED,
        "cli": TaskState.PENDING,
        "guide": TaskState.PENDING,
    }
    (asked,) = backend.records.questions(run_id)
    assert "from $3.00 to $33.00, over the $25 approval line" in asked.text
    assert asked.choices[0] == TRY_AGAIN

    record(backend.records, backend.evidence, asked, TRY_AGAIN, OWNER, clock())
    done = work(backend, run_id, clock, playing(seen, GOOD))
    assert done.state is RunState.PUBLISHING
    assert seen == ["api-1", "cli-1", "guide-1"]
    assert len(backend.records.questions(run_id)) == 1
    assert "run again, so the ceiling is $33.00, not the $3.00 approved" in capsys.readouterr().err


def test_tasks_that_reopen_under_the_line_run_and_say_so(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    earlier = settled(backend, repo, clock)
    run_id = again(backend, repo, earlier, manifest=dear)
    remove_bundle(backend, earlier, "cli")

    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, GOOD))

    assert done.state is RunState.PUBLISHING
    assert seen == ["cli-1", "guide-1"]
    assert backend.records.questions(run_id) == ()
    assert "run again, so the ceiling is $23.00, not the $3.00 approved" in capsys.readouterr().err
