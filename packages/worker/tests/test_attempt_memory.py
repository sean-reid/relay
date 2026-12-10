"""An attempt whose container the memory limit killed is not reported as a generic crash."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relay_controller.container import DockerSandbox
from relay_controller.container_start import Finished
from relay_controller.crashes import LIMITED, crash_detail
from relay_controller.environments import Sandboxes
from relay_controller.sandbox_memory import GIB, MEMORY_KILLED, limit_for
from relay_controller.scripted import LimitLoweredError
from relay_controller.worker import Assignment
from relay_worker import SdkWorker
from relay_worker.sdk_worker import AgentRunError

LOWERED = limit_for("10g", 8 * GIB)
STANDS = limit_for("2g", 8 * GIB)


class Killed(DockerSandbox):
    """The real sandbox class, whose container ends the way the test says."""

    def __init__(self, finished: Finished) -> None:
        super().__init__("image")
        self._ended = finished

    def run_finished(self, argv: Any, tree: Path, **options: Any) -> Finished:
        options["log"].write_text("ran\n")
        return self._ended


def work(make_worker: Callable[..., SdkWorker], assignment: Assignment, finished: Finished) -> str:
    with pytest.raises(AgentRunError) as caught:
        make_worker(Sandboxes(Killed(finished))).work(assignment)
    assert isinstance(caught.value, LimitLoweredError) == (
        finished.limit is not None and finished.limit.lowered
    )
    return str(caught.value)


def test_an_attempt_the_lowered_limit_killed_says_which_limit_and_why(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    said = work(make_worker, assignment, Finished(137, True, limit=LOWERED))
    assert said == (
        f"the agent was {MEMORY_KILLED}: limit lowered from 10.0 GB to 6.4 GB "
        "because the machine has 8.0 GB"
    )
    assert "help" not in said
    detail = crash_detail(LimitLoweredError(said))
    assert detail.startswith(LIMITED)


def test_an_attempt_a_limit_that_stands_killed_says_the_figure_and_not_a_bare_status(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    said = work(make_worker, assignment, Finished(137, True, limit=STANDS))
    assert said == f"the agent was {MEMORY_KILLED} (2.0 GB)"
    assert "status 137" not in said


def test_an_attempt_killed_with_no_limit_on_record_still_says_it_was_the_memory_limit(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    assert work(make_worker, assignment, Finished(137, True)) == f"the agent was {MEMORY_KILLED}"
