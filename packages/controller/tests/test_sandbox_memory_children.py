"""A container whose child the memory limit killed is not a memory kill, and a machine whose memory
cannot be read is an outage at every place a container starts."""

from pathlib import Path
from typing import Any

import pytest
from check_support import sh

from relay_controller import container
from relay_controller.check_result import Fault, is_sandbox_failure
from relay_controller.container import DockerSandbox, MemoryKilledError, SetupLimitError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.crashes import CUT_OFF, crash_detail, is_outage
from relay_controller.deps_build import Builder
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import DependencyOutageError, DependencyTimeoutError, Step
from relay_controller.lean_container import _ended
from relay_controller.lean_steps import Ended
from relay_controller.sandbox_memory import GIB, MemoryUnreadableError, limit_for
from relay_domain.acceptance import CheckOutcome

LOWERED = limit_for("10g", 8 * GIB)
CHILD = Finished(0, True, None, limit=LOWERED)
UNREAD = "the machine's memory could not be read"


class Box:
    def __init__(self, finished: Finished) -> None:
        self.finished = finished

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(self, *args: Any, **options: Any) -> Finished:
        return self.finished


class Steps:
    def __init__(self, finished: Finished | None) -> None:
        self.finished = finished

    def run_step(self, *args: Any, **options: Any) -> Finished:
        if self.finished is None:
            raise MemoryUnreadableError(UNREAD)
        return self.finished


class Unreadable(DockerSandbox):
    def __init__(self, **options: Any) -> None:
        super().__init__("x:y", **options)

    def _limit(self) -> Any:
        raise MemoryUnreadableError(UNREAD)


def test_only_a_container_ended_by_a_signal_is_a_memory_kill() -> None:
    assert not CHILD.memory_killed
    assert not CHILD.lowered_kill
    assert not Finished(1, True, None, limit=LOWERED).memory_killed
    assert not Finished(None, True, None, limit=LOWERED).memory_killed
    assert Finished(137, True, None, limit=LOWERED).lowered_kill
    assert Finished(139, True, None, limit=LOWERED).memory_killed


def test_an_attempt_whose_child_the_limit_killed_gets_its_status_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = DockerSandbox("x:y")
    options: dict[str, Any] = {
        "env": {},
        "files": {},
        "out": tmp_path,
        "gateway_port": None,
        "timeout_seconds": 5,
        "log": tmp_path / "log",
    }
    monkeypatch.setattr(sandbox, "run_finished", lambda *a, **o: CHILD)
    assert sandbox.run(["true"], tmp_path, **options) == 0
    killed = Finished(137, True, None, limit=LOWERED)
    monkeypatch.setattr(sandbox, "run_finished", lambda *a, **o: killed)
    with pytest.raises(MemoryKilledError):
        sandbox.run(["true"], tmp_path, **options)


def test_a_check_whose_child_the_limit_killed_passes(tmp_path: Path) -> None:
    runner = ContainerRunner(Box(CHILD))  # type: ignore[arg-type]
    found = runner.execute(sh("true"), tmp_path, tmp_path / "log")
    assert (found.outcome, found.detail) == (CheckOutcome.PASSED, "")


def test_a_setup_whose_child_the_limit_killed_is_judged_by_its_own_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox = DockerSandbox("x:y", setup=("true",))
    monkeypatch.setattr(sandbox, "_launch", lambda *a, **o: CHILD)
    sandbox.set_up(tmp_path)
    failed = Finished(1, True, None, limit=LOWERED)
    monkeypatch.setattr(sandbox, "_launch", lambda *a, **o: failed)
    with pytest.raises(container.SetupError, match=r"^setup exited with status 1") as caught:
        sandbox.set_up(tmp_path)
    assert not isinstance(caught.value, SetupLimitError)


def test_an_install_step_whose_child_the_limit_killed_goes_on() -> None:
    builder = Builder(Steps(CHILD), PYTHON)  # type: ignore[arg-type]
    finished, _ = builder._run("the build", Step(argv=("true",)), [], "none", 5)
    assert finished.status == 0


def test_a_lean_step_whose_child_the_limit_killed_keeps_the_drivers_exit() -> None:
    assert _ended(CHILD, 60, "build").ended is Ended.PASSED
    assert _ended(Finished(20, True, None, limit=LOWERED), 60, "build").ended is Ended.FAILED


def test_an_unreadable_machine_is_an_outage_and_its_detail_says_so() -> None:
    error = MemoryUnreadableError(UNREAD)
    assert is_outage(error)
    assert crash_detail(error) == f"{CUT_OFF}{UNREAD}"


def test_a_check_that_cannot_start_for_want_of_the_machines_memory_blames_the_sandbox(
    tmp_path: Path,
) -> None:
    runner = ContainerRunner(Unreadable())
    found = runner.execute(sh("true"), tmp_path, tmp_path / "log")
    assert found.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert is_sandbox_failure(found.detail)
    assert found.fault is Fault.SANDBOX


def test_a_setup_on_an_unreadable_machine_is_not_the_trees_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(container, "docker", lambda *a, **o: "[]")
    with pytest.raises(MemoryUnreadableError) as caught:
        Unreadable(setup=("true",)).set_up(tmp_path)
    assert not isinstance(caught.value, container.SetupError)


def test_an_install_on_an_unreadable_machine_is_an_outage_to_retry() -> None:
    builder = Builder(Steps(None), PYTHON)  # type: ignore[arg-type]
    with pytest.raises(DependencyOutageError, match="memory could not be read") as caught:
        builder._run("the build", Step(argv=("true",)), [], "none", 5)
    assert not isinstance(caught.value, DependencyTimeoutError)
