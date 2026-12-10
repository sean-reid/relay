"""A kill by a limit this machine lowered is the environment's fault, in every step that runs a
container; a kill by a limit that stands is still the candidate's."""

from pathlib import Path
from typing import Any

import pytest
from check_support import sh

from relay_controller import container
from relay_controller.check_result import blamed, is_sandbox_failure
from relay_controller.container import DockerSandbox, SetupLimitError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.deps import Dependencies
from relay_controller.deps_build import Builder
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import DependencyError, DependencyLimitError, Step
from relay_controller.sandbox_memory import GIB, MEMORY_KILLED, limit_for
from relay_domain.acceptance import CheckOutcome

LOWERED = limit_for("10g", 8 * GIB)
STANDS = limit_for("2g", 8 * GIB)
LINE = "limit lowered from 10.0 GB to 6.4 GB because the machine has 8.0 GB"


def killed(limit: Any) -> Finished:
    return Finished(137, True, None, limit=limit)


class Box:
    """A sandbox whose container ends the way the test says."""

    def __init__(self, finished: Finished, setup: bool = False) -> None:
        self.finished = finished
        self.setup = setup

    def set_up(self, tree: Path) -> None:
        if self.setup:
            raise SetupLimitError(f"setup {self.finished.killed()}")

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(self, *args: Any, **options: Any) -> Finished:
        return self.finished


def executed(box: Box, tmp_path: Path) -> Any:
    runner = ContainerRunner(box)  # type: ignore[arg-type]
    return runner.execute(sh("true"), tmp_path, tmp_path / "log")


def test_a_check_the_lowered_limit_killed_is_an_environment_error_with_the_limit(
    tmp_path: Path,
) -> None:
    found = executed(Box(killed(LOWERED)), tmp_path)
    assert found.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert found.detail == f"{MEMORY_KILLED}: {LINE}"
    assert found.fault is None
    assert not is_sandbox_failure(found.detail)
    assert blamed("unit", 60, found, True, True, True) is None


def test_a_check_killed_by_the_environments_own_figure_is_still_the_candidates(
    tmp_path: Path,
) -> None:
    found = executed(Box(killed(STANDS)), tmp_path)
    assert (found.outcome, found.detail) == (CheckOutcome.FAILED, MEMORY_KILLED)


def test_a_setup_the_lowered_limit_killed_is_the_environments_and_not_the_trees(
    tmp_path: Path,
) -> None:
    found = executed(Box(killed(LOWERED), setup=True), tmp_path)
    assert found.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert found.detail == f"setup {MEMORY_KILLED}: {LINE}"
    assert found.fault is None
    assert blamed("unit", 60, found, True, True, True) is None


def test_a_real_setup_killed_by_the_lowered_limit_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = DockerSandbox("x:y", setup=("true",))
    monkeypatch.setattr(sandbox, "_launch", lambda *a, **o: killed(LOWERED))
    with pytest.raises(SetupLimitError, match=f"^setup {MEMORY_KILLED}: {LINE}$"):
        sandbox.set_up(tmp_path)


def test_a_real_setup_killed_by_a_limit_that_stands_is_the_machines_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = DockerSandbox("x:y", setup=("true",))
    monkeypatch.setattr(sandbox, "_launch", lambda *a, **o: killed(STANDS))
    with pytest.raises(container.SetupOutageError, match=f"^setup {MEMORY_KILLED}"):
        sandbox.set_up(tmp_path)


class Steps:
    def __init__(self, finished: Finished) -> None:
        self.finished = finished

    def run_step(self, *args: Any, **options: Any) -> Finished:
        return self.finished


def run_install(finished: Finished) -> None:
    builder = Builder(Steps(finished), PYTHON)  # type: ignore[arg-type]
    builder._run("the build", Step(argv=("true",)), [], "none", 5)


def test_an_install_the_lowered_limit_killed_is_retried_like_a_timeout() -> None:
    with pytest.raises(DependencyLimitError, match=f"^the build was {MEMORY_KILLED}: {LINE}$") as e:
        run_install(killed(LOWERED))
    assert LINE in e.value.notice()
    assert "relay tries again" in e.value.notice()
    assert "help" not in e.value.notice()


def test_an_install_a_limit_that_stands_killed_is_the_locks_fault() -> None:
    with pytest.raises(DependencyError) as e:
        run_install(killed(STANDS))
    assert not isinstance(e.value, DependencyLimitError)


def test_an_install_given_up_after_the_lowered_limit_says_so_and_not_a_timeout() -> None:
    said = Dependencies._given_up(f"the build was {MEMORY_KILLED}: {LINE}", 3)
    assert "hit the memory limit 3 times in a row" in said
    assert "timed out" not in said
    assert "timed out 3 times in a row" in Dependencies._given_up("the build timed out", 3)
