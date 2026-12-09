"""A registry that is away, through a carry and the loop: no attempt, no money, a notice the owner
can read, a retry, and a run that can still expire."""

import contextlib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from kept_support import scene
from loop_support import Shop
from loop_support import shop as shop
from slice_support import GOOD

from relay_controller.scripted import ScriptedWorker
from relay_controller.session import RetryError
from relay_controller.workspace import Workspace
from relay_domain.states import RunState, TaskState

TEXT = (
    "the packages could not be downloaded from pypi.org and files.pythonhosted.org; "
    "relay tries again"
)


class Down:
    """A `prepare` that fails as a registry that is away does, until it is told to work."""

    def __init__(self) -> None:
        self.up = False
        self.calls = 0

    def __call__(self, source: object, environments: object) -> Any:
        from relay_controller.deps_types import DependencyOutageError

        self.calls += 1
        if self.up:
            return contextlib.nullcontext({})
        error = DependencyOutageError("the registry answered 503", network=True)
        error.hosts = ("pypi.org", "files.pythonhosted.org")
        raise error


class Counting(ScriptedWorker):
    attempts = 0

    def work(self, assignment: Any) -> Any:
        Counting.attempts += 1
        return super().work(assignment)


def counting(workspace: Workspace, store: Any, script: Any) -> Counting:
    return Counting(script, workspace.commit_all)


def test_an_outage_of_the_registry_ends_the_carry_with_a_retry_and_starts_no_attempt(
    tmp_path: Path,
) -> None:
    Counting.attempts = 0
    run = scene(tmp_path)
    down = Down()
    with pytest.raises(RetryError) as caught:
        run.carry(GOOD, counting, dependencies=down)
    assert caught.value.notice == TEXT
    assert "dependencies could not be fetched" in str(caught.value)
    assert Counting.attempts == 0
    assert run.attempts() == ()
    assert all(r.state is TaskState.PENDING for r in run.store.tasks(run.run_id))
    down.up = True
    run.carry(GOOD, counting, dependencies=down)
    assert Counting.attempts > 0
    assert run.attempts() != ()


def test_a_run_that_is_past_its_deadline_ends_even_while_the_registry_is_away(
    tmp_path: Path,
) -> None:
    Counting.attempts = 0
    run = scene(tmp_path)
    down = Down()
    with pytest.raises(RetryError):
        run.carry(GOOD, counting, dependencies=down)
    asked = down.calls
    run.clock.wait(timedelta(hours=1000))
    record = run.carry(GOOD, counting, dependencies=down)
    assert record.state in (RunState.FAILED, RunState.INCOMPLETE)
    assert down.calls == asked
    assert Counting.attempts == 0
    assert all(r.state is TaskState.CANCELLED for r in run.store.tasks(run.run_id))


def test_the_loop_tells_the_owner_what_went_wrong_and_tries_again(shop: Shop) -> None:
    run_id = shop.submit("one")
    down = Down()
    shop.loop(dependencies=down)
    assert shop.records.attempts(run_id, "api") == ()
    told = [n for n in shop.heard.notices if n.run_id == run_id]
    assert [n.reason for n in told] == [TEXT]
    assert "ControllerError" not in told[0].reason
    down.up = True
    shop.wall.jump(timedelta(hours=2))
    shop.until(lambda: shop.state(run_id) is RunState.COMPLETED_WITH_PR, dependencies=down)
    assert shop.records.attempts(run_id, "api") != ()
    assert down.calls > 1
