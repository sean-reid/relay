import shutil
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from check_support import definition, sh
from slice_support import Clock, Submit, scripted

from bundle_fixture import seam
from relay_controller.check_result import held_out_sandbox_line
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


def test_a_command_past_its_limit_rejects_the_candidate(check: Callable[..., CheckRecord]) -> None:
    started = time.monotonic()
    record = check(sh("sleep 60", timeout_seconds=2))
    assert record.outcome is CheckOutcome.FAILED
    assert record.exit_status is None
    assert record.detail == f"{record.check_id} timed out after 2 seconds"
    assert time.monotonic() - started < 30


def test_a_required_output_is_read_back(check: Callable[..., CheckRecord]) -> None:
    made = check(sh("echo built > report.txt", required_outputs=["report.txt"]))
    assert made.outcome is CheckOutcome.PASSED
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
    run = carry(*seam(store), run_id, scripted(), clock, runner)
    assert run.state is RunState.PUBLISHING
    states = {task.task_id: task.state for task in store.tasks(run_id)}
    assert set(states.values()) == {TaskState.ACCEPTED}
    candidate = store.candidate(run_id)
    assert candidate is not None
    assert [check.outcome for check in candidate.checks] == [CheckOutcome.PASSED] * 3
    (guide,) = store.attempts(run_id, "guide")
    assert [check.outcome for check in guide.checks] == [CheckOutcome.PASSED]
    log = (
        store.scratch.run_directory(run_id) / "tasks/guide/attempts/1/checks/guide-covers-both.log"
    )
    assert log.is_file()


def test_a_missing_program_is_an_environment_error(check: Callable[..., CheckRecord]) -> None:
    record = check(definition("no-such-program", "--flag"))
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "could not start no-such-program: not found"


def test_a_program_the_candidate_controls_that_cannot_run_rejects_the_candidate(
    tree: Path, tmp_path: Path, runner: ContainerRunner
) -> None:
    (tree / "plain.sh").write_text("#!/bin/sh\n")
    (tree / "plain.sh").chmod(0o644)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    record = run_check(
        definition("./plain.sh"), tree, COMMIT, run_dir, "evidence", runner, candidate_program=True
    )
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail.endswith("its program is missing or not executable")


def test_a_check_that_exits_127_itself_is_a_failure(check: Callable[..., CheckRecord]) -> None:
    record = check(sh("exit 127"))
    assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, 127)


def test_a_check_that_kills_itself_rejects_the_candidate(check: Callable[..., CheckRecord]) -> None:
    record = check(sh("kill -9 $$"))
    assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, 137)
    assert record.detail == "unit was stopped by signal 9"


def test_every_exit_status_above_zero_fails_including_those_that_read_as_signals(
    check: Callable[..., CheckRecord],
) -> None:
    for status in (1, 130, 192):
        record = check(sh(f"exit {status}"))
        assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, status)


def test_a_check_that_exhausts_memory_fails(docker_image: str, tree: Path, tmp_path: Path) -> None:
    small = ContainerRunner(DockerSandbox(docker_image, memory="64m"))
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    hog = "x = b'x' * (400 << 20); print(len(x))"
    record = run_check(definition("python", "-c", hog), tree, COMMIT, run_dir, "evidence", small)
    assert record.outcome is CheckOutcome.FAILED
    assert record.exit_status == 137
    assert record.detail in ("killed by the memory limit", "unit was stopped by signal 9")


def test_a_log_that_cannot_be_opened_is_an_environment_error(
    runner: ContainerRunner, tree: Path, tmp_path: Path
) -> None:
    outcome, status, detail, *_ = runner.execute(sh("true"), tree, tmp_path / "missing" / "x.log")
    assert (outcome, status) == (CheckOutcome.ENVIRONMENT_ERROR, None)
    assert detail.startswith("the sandbox failed:")


def test_a_tree_the_check_locked_can_still_be_removed(
    check: Callable[..., CheckRecord], tree: Path
) -> None:
    record = check(sh("mkdir d; echo a > d/a; chmod 000 d/a d"))
    assert record.outcome is CheckOutcome.PASSED
    shutil.rmtree(tree)


def test_a_controller_running_as_root_gets_an_environment_error(
    check: Callable[..., CheckRecord], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("relay_controller.container._host_ids", lambda: (0, 0))
    record = check(sh("true"))
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert "root" in record.detail


def test_a_held_out_check_runs_its_files_in_the_container_and_leaves_the_export_clean(
    runner: ContainerRunner, tree: Path, tmp_path: Path
) -> None:
    stored = tmp_path / "stored.sh"
    stored.write_text("test -s present.txt && echo case-7: expected 1 got 0 && exit 1\n")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    record = run_check(
        sh(
            "sh checks/hidden.sh",
            held_out="heldout",
            feedback_pattern=r"case-\d+: expected \d+",
            feedback_shows_output=True,
        ),
        tree,
        COMMIT,
        run_dir,
        "evidence",
        runner,
        {"unit": {"checks/hidden.sh": stored}},
    )
    assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, 1)
    assert record.detail == "held-out check unit failed\nno test name could be read"
    assert "got 0" in (run_dir / "evidence" / "unit.log").read_text()
    assert not (tree / "checks").exists()


def test_a_held_out_check_the_sandbox_cannot_start_gives_only_the_fixed_line(
    runner: ContainerRunner, tree: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("relay_controller.container._host_ids", lambda: (0, 0))
    stored = tmp_path / "stored.sh"
    stored.write_text("exit 0\n")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    record = run_check(
        sh("sh checks/hidden.sh", held_out="heldout"),
        tree,
        COMMIT,
        run_dir,
        "evidence",
        runner,
        {"unit": {"checks/hidden.sh": stored}},
    )
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == held_out_sandbox_line("unit")
    assert "the sandbox failed" in (run_dir / "evidence" / "unit.log").read_text()
