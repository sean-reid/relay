"""How a container ends, read through a stand-in for the sandbox so no container runs."""

from pathlib import Path
from typing import Any, cast

import pytest
from check_support import definition, sh

from relay_controller import container_start
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.dockerio import SandboxError
from relay_domain.acceptance import CheckOutcome

COMMIT = "b" * 40


class Standin:
    def __init__(self, finished: Finished, found: bool = True) -> None:
        self.finished, self.found = finished, found

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return self.found

    def run_in_place(self, argv: Any, tree: Path, *, log: Path, **options: Any) -> Finished:
        log.touch()
        return self.finished


def check(tmp_path: Path, finished: Finished, found: bool = True, **options: Any) -> Any:
    runner = ContainerRunner(cast(DockerSandbox, Standin(finished, found)))
    tree, run_dir = tmp_path / "tree", tmp_path / "run"
    tree.mkdir(exist_ok=True)
    run_dir.mkdir(exist_ok=True)
    return run_check(sh("true"), tree, COMMIT, run_dir, "evidence", runner, **options)


@pytest.mark.parametrize(
    ("status", "detail"),
    [
        (137, "unit was stopped by signal 9"),
        (129, "unit was stopped by signal 1"),
        (159, "unit was stopped by signal 31"),
        (128, "exited with status 128"),
        (160, "exited with status 160"),
    ],
)
def test_a_status_of_a_signal_death_names_the_signal(
    tmp_path: Path, status: int, detail: str
) -> None:
    record = check(tmp_path, Finished(status))
    assert (record.outcome, record.exit_status, record.detail) == (
        CheckOutcome.FAILED,
        status,
        detail,
    )


def test_a_container_flagged_out_of_memory_keeps_its_own_line(tmp_path: Path) -> None:
    record = check(tmp_path, Finished(137, oom_killed=True))
    assert (record.outcome, record.detail) == (CheckOutcome.FAILED, "killed by the memory limit")


def test_a_timeout_names_the_check_and_its_limit(tmp_path: Path) -> None:
    record = check(tmp_path, Finished(None))
    assert (record.outcome, record.detail) == (
        CheckOutcome.FAILED,
        "unit timed out after 10 seconds",
    )


def test_a_program_the_image_lacks_is_the_candidates_only_when_it_controls_the_program(
    tmp_path: Path,
) -> None:
    runner = ContainerRunner(cast(DockerSandbox, Standin(Finished(0), found=False)))
    tree, run_dir = tmp_path / "tree", tmp_path / "run"
    tree.mkdir()
    run_dir.mkdir()
    program = definition("./tool")
    other = run_check(program, tree, COMMIT, run_dir, "evidence", runner)
    assert other.outcome is CheckOutcome.ENVIRONMENT_ERROR
    own = run_check(program, tree, COMMIT, run_dir, "evidence", runner, candidate_program=True)
    assert own.outcome is CheckOutcome.FAILED
    assert own.detail.endswith("its program is missing or not executable")


@pytest.mark.parametrize(
    "inspected",
    ["dead 137 false ", "exited 1 false cannot start the process", "exited"],
)
def test_a_container_that_is_dead_or_has_an_error_is_a_sandbox_error(
    monkeypatch: pytest.MonkeyPatch, inspected: str
) -> None:
    monkeypatch.setattr(container_start, "docker", lambda *args, **kwargs: inspected)
    with pytest.raises(SandboxError, match="did not run to the end"):
        container_start._finished("name")


def test_a_failed_inspect_is_a_sandbox_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any, **kwargs: Any) -> str:
        raise SandboxError("docker inspect failed: no such container")

    monkeypatch.setattr(container_start, "docker", broken)
    with pytest.raises(SandboxError, match="inspect failed"):
        container_start._finished("name")


def test_a_container_that_exited_cleanly_reports_its_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(container_start, "docker", lambda *args, **kwargs: "exited 137 true ")
    assert container_start._finished("name") == Finished(137, True)


@pytest.mark.parametrize(
    ("finished", "outcome", "detail"),
    [
        (
            Finished(137, False),
            CheckOutcome.ENVIRONMENT_ERROR,
            "the sandbox failed: setup killed by signal 9: Killed",
        ),
        (
            Finished(137, True),
            CheckOutcome.ENVIRONMENT_ERROR,
            "the sandbox failed: setup killed by the memory limit: Killed",
        ),
        (
            Finished(1, False),
            CheckOutcome.FAILED,
            "setup exited with status 1: Killed",
        ),
    ],
)
def test_a_killed_setup_is_never_the_candidates_even_without_the_memory_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    finished: Finished,
    outcome: CheckOutcome,
    detail: str,
) -> None:
    def launch(self: DockerSandbox, *given: Any) -> Finished:
        given[-1].write_text("Killed\n")
        return finished

    monkeypatch.setattr(DockerSandbox, "_launch", launch)
    tree = tmp_path / "tree"
    tree.mkdir()
    record = run_check(
        sh("true"),
        tree,
        COMMIT,
        tmp_path / "run",
        "evidence",
        ContainerRunner(DockerSandbox("image", setup=("true",))),
        candidate_setup=True,
    )
    assert record.outcome is outcome
    assert detail in record.detail
