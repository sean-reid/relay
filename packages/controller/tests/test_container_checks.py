import time
from collections.abc import Callable
from pathlib import Path

import pytest
from check_support import definition, sh
from slice_support import Clock, Submit, scripted

from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.local import carry
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.states import RunState, TaskState
from relay_domain.tasks import CheckRecord
from relay_store.local import LocalStore
from repo_fixture import Repo

pytestmark = pytest.mark.docker

COMMIT = "b" * 40


@pytest.fixture
def runner(docker_image: str) -> ContainerRunner:
    return ContainerRunner(DockerSandbox(docker_image))


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    path = tmp_path / "tree"
    path.mkdir()
    (path / "present.txt").write_text("here\n")
    return path


@pytest.fixture
def check(tree: Path, tmp_path: Path, runner: ContainerRunner) -> Callable[..., CheckRecord]:
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    def go(candidate: CheckDefinition) -> CheckRecord:
        return run_check(candidate, tree, COMMIT, run_dir, "evidence", runner)

    return go


def test_a_passing_command_passes(check: Callable[..., CheckRecord], tmp_path: Path) -> None:
    record = check(sh("test -s present.txt && echo fine"))
    assert (record.outcome, record.exit_status, record.detail) == (CheckOutcome.PASSED, 0, "")
    assert (tmp_path / "run" / "evidence" / "unit.log").read_text() == "fine\n"


def test_a_failing_command_fails(check: Callable[..., CheckRecord]) -> None:
    record = check(sh("echo no; exit 3"))
    assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, 3)
    assert record.detail == "exited with status 3"


def test_a_slow_command_is_inconclusive(check: Callable[..., CheckRecord]) -> None:
    started = time.monotonic()
    record = check(sh("sleep 60", timeout_seconds=2))
    assert record.outcome is CheckOutcome.INCONCLUSIVE
    assert record.exit_status is None
    assert record.detail == "timed out after 2 seconds"
    assert time.monotonic() - started < 30


def test_a_required_output_is_read_back(check: Callable[..., CheckRecord], tree: Path) -> None:
    made = check(sh("echo built > report.txt", required_outputs=["report.txt"]))
    assert made.outcome is CheckOutcome.PASSED
    assert (tree / "report.txt").read_text() == "built\n"
    missing = check(sh("true", required_outputs=["absent.txt"]))
    assert missing.outcome is CheckOutcome.FAILED
    assert missing.detail == "missing required outputs: absent.txt"


def test_a_required_output_that_is_a_symlink_does_not_count(
    check: Callable[..., CheckRecord],
) -> None:
    record = check(sh("ln -s present.txt report.txt", required_outputs=["report.txt"]))
    assert record.outcome is CheckOutcome.FAILED


def test_a_check_that_reaches_for_the_network_fails(check: Callable[..., CheckRecord]) -> None:
    probe = "import socket; socket.create_connection(('1.1.1.1', 443), 3)"
    record = check(definition("python", "-c", probe))
    assert record.outcome is CheckOutcome.FAILED


def test_a_check_cannot_see_the_host(check: Callable[..., CheckRecord]) -> None:
    home = str(Path.home())
    record = check(sh(f'test ! -e {home} && test "$(id -u)" != 0'))
    assert record.outcome is CheckOutcome.PASSED


def test_docker_failing_is_an_environment_error(tree: Path, tmp_path: Path) -> None:
    broken = ContainerRunner(DockerSandbox("relay-missing:0"))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    record = run_check(sh("true"), tree, COMMIT, run_dir, "evidence", broken)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert (run_dir / "evidence" / "unit.log").is_file()


def test_a_run_is_carried_with_every_check_in_a_container(
    repo: Repo, store: LocalStore, submit_slice: Submit, clock: Clock, runner: ContainerRunner
) -> None:
    run_id = submit_slice()
    run = carry(store, run_id, scripted(), clock, runner)
    assert run.state is RunState.PUBLISHING
    states = {task.task_id: task.state for task in store.tasks(run_id)}
    assert set(states.values()) == {TaskState.ACCEPTED}
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [check.outcome for check in candidate.checks] == [CheckOutcome.PASSED] * 3
    (guide,) = store.attempts(run_id, "guide")
    assert [check.outcome for check in guide.checks] == [CheckOutcome.PASSED]
    log = store.run_directory(run_id) / "tasks/guide/attempts/1/checks/guide-covers-both.log"
    assert log.is_file()
