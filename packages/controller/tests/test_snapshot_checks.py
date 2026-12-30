"""A snapshot check run by the local runner on a base tree and a candidate's: real processes, real
trees, nothing between the check and its verdict."""

import sys
from pathlib import Path
from typing import cast

import pytest
from check_support import definition
from snapshot_support import CHANGE_BETA, COMMIT, ROWS, run, snapshot, tree

from relay_controller.check_result import (
    MEMORY_KILLED,
    Executed,
    Fault,
    blamed,
    is_sandbox_failure,
)
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.snapshot_checks import SnapshotRunner
from relay_controller.verify import Verdict
from relay_domain.acceptance import CheckOutcome
from relay_domain.tasks import CheckRecord


def test_a_candidate_that_makes_exactly_the_expected_change_passes(tmp_path: Path) -> None:
    record = run(tmp_path, "alpha 1\nbeta 20\ngamma 3\n")
    assert (record.outcome, record.detail) == (CheckOutcome.PASSED, "")


@pytest.mark.parametrize(
    ("rows", "shown"),
    [
        ("alpha 1\nbeta 2\ngamma 3\n", "-BETA 20"),
        ("alpha 1\nbeta 20\ngamma 3\ndelta 4\n", "+DELTA 4"),
        ("alpha 1\nbeta 20\n", "-GAMMA 3"),
        ("alpha 1\nbeta 20\ngamma 30\n", "+GAMMA 30"),
        ("alpha 10\nbeta 20\ngamma 3\n", "+ALPHA 10"),
    ],
)
def test_any_other_difference_in_the_output_fails(tmp_path: Path, rows: str, shown: str) -> None:
    record = run(tmp_path, rows)
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail.splitlines()[0] == (
        "the output differs from the expected change in stdout"
    )
    assert shown in record.detail.splitlines()


def test_a_diff_that_does_not_apply_to_the_base_output_is_not_the_candidates_fault(
    tmp_path: Path,
) -> None:
    record = run(
        tmp_path, "alpha 1\nbeta 20\ngamma 3\n", diff=CHANGE_BETA.replace("BETA 2\n", "BETA 7\n")
    )
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail.startswith("handoff error: hunk 1 of stdout")


def test_a_missing_expected_diff_is_a_handoff_error(tmp_path: Path) -> None:
    base = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    (base / "table.diff").unlink()
    record = run_check(snapshot(), work, COMMIT, tmp_path / "run", "evidence", base_tree=base)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == "handoff error: the expected diff table.diff is missing"


def test_a_command_that_fails_on_the_base_is_a_handoff_error(tmp_path: Path) -> None:
    broken = definition(
        sys.executable,
        "-c",
        "import pathlib, sys\nsys.exit(0 if pathlib.Path('rows.txt').read_text() != 'x\\n' else 3)",
        adapter="snapshot",
        expected_diff="table.diff",
    )
    record = run(tmp_path, "alpha 1\n", broken, base_rows="x\n")
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail.startswith("handoff error: the command did not pass on the base tree")


def test_a_candidate_whose_command_fails_fails(tmp_path: Path) -> None:
    crashing = definition(
        sys.executable,
        "-c",
        "import sys; sys.exit(4)",
        adapter="snapshot",
        expected_diff="table.diff",
    )
    base = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    record = run_check(crashing, work, COMMIT, tmp_path / "run", "evidence", base_tree=base)
    assert (record.outcome, record.exit_status) == (CheckOutcome.FAILED, 4)


def test_a_missing_final_newline_is_not_held_against_the_output(tmp_path: Path) -> None:
    printer = definition(
        sys.executable,
        "-c",
        "import pathlib, sys\nsys.stdout.write(pathlib.Path('rows.txt').read_text().rstrip('\\n'))",
        adapter="snapshot",
        expected_diff="table.diff",
    )
    diff = "--- stdout\n+++ stdout\n@@ -2 +2 @@\n-beta 2\n+beta 20\n"
    record = run(tmp_path, "alpha 1\nbeta 20\ngamma 3\n", printer, diff=diff)
    assert (record.outcome, record.detail) == (CheckOutcome.PASSED, "")


def test_a_snapshot_file_is_compared_like_stdout(tmp_path: Path) -> None:
    check = snapshot(snapshot_files=["out/report.txt"])
    diff = CHANGE_BETA + "--- out/report.txt\n+++ out/report.txt\n@@ -2 +2 @@\n-beta 2\n+beta 20\n"
    assert run(tmp_path, "alpha 1\nbeta 20\ngamma 3\n", check, diff=diff).outcome is (
        CheckOutcome.PASSED
    )
    other = tmp_path / "other"
    other.mkdir()
    only_stdout = run(other, "alpha 1\nbeta 20\ngamma 3\n", check)
    assert only_stdout.outcome is CheckOutcome.FAILED
    assert "in out/report.txt" in only_stdout.detail


def test_a_held_out_snapshot_check_tells_the_worker_nothing_of_its_diff(tmp_path: Path) -> None:
    base = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    for path in (base, work):
        (path / "table.diff").unlink()
    secret = tmp_path / "secret.diff"
    secret.write_text(CHANGE_BETA)
    check = snapshot(held_out="heldout/table")
    held = {check.id: {"table.diff": secret}}
    record = run_check(
        check, work, COMMIT, tmp_path / "run", "evidence", held_out=held, base_tree=base
    )
    assert (record.outcome, record.detail) == (CheckOutcome.FAILED, "held-out check unit failed")
    passing = tree(tmp_path, "passing", "alpha 1\nbeta 20\ngamma 3\n")
    (passing / "table.diff").unlink()
    done = run_check(
        check, passing, COMMIT, tmp_path / "run", "evidence", held_out=held, base_tree=base
    )
    assert done.outcome is CheckOutcome.PASSED


def test_a_snapshot_check_without_a_base_tree_is_an_environment_error(tmp_path: Path) -> None:
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    record = run_check(snapshot(), work, COMMIT, tmp_path / "run", "evidence")
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR


class _BaseFaults:
    """Passes the first run, the candidate's, and ends the second, the base tree's, as told."""

    def __init__(self, base: Executed) -> None:
        self._base = base
        self._runs = 0

    def execute(self, definition: object, tree: Path, log: Path) -> Executed:
        self._runs += 1
        log.touch()
        if self._runs == 1:
            return Executed(CheckOutcome.PASSED, 0, "")
        return self._base


class _BaseOutOfMemory:
    """A sandbox whose first run, the candidate's, ends well and whose second is out of memory."""

    def __init__(self) -> None:
        self.runs = 0

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(self, argv: object, tree: Path, *, log: Path, **options: object) -> Finished:
        self.runs += 1
        log.touch()
        return Finished(0) if self.runs == 1 else Finished(137, oom_killed=True)


LOAD_RUNS = [
    (
        Executed(CheckOutcome.INCONCLUSIVE, None, "timed out after 120 seconds", Fault.TIMED_OUT),
        "the command timed out on the base tree: timed out after 120 seconds",
    ),
    (
        Executed(CheckOutcome.INCONCLUSIVE, -9, "killed by signal 9", Fault.SIGNALLED, 9),
        "the command was killed on the base tree: killed by signal 9",
    ),
    (
        Executed(CheckOutcome.FAILED, 137, MEMORY_KILLED),
        "the command was killed on the base tree: killed by the memory limit",
    ),
]
HANDOFF_RUNS = [
    (
        Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "no such program", Fault.UNSTARTABLE),
        "handoff error: the command failed on the base tree: no such program",
    ),
    (
        Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "setup exited 2", Fault.SETUP),
        "handoff error: the command failed on the base tree: setup exited 2",
    ),
]


def _ran(tmp_path: Path, base: Executed) -> Executed:
    base_tree = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    log = tmp_path / "log"
    log.touch()
    return SnapshotRunner(_BaseFaults(base), base_tree, None).execute(snapshot(), work, log)


def _recorded(root: Path, base: Executed) -> CheckRecord:
    root.mkdir()
    base_tree = tree(root, "base", ROWS)
    work = tree(root, "candidate", ROWS)
    (root / "run").mkdir()
    return run_check(
        snapshot(),
        work,
        COMMIT,
        root / "run",
        "evidence",
        _BaseFaults(base),
        base_tree=base_tree,
        candidate_program=True,
        candidate_signals=True,
        candidate_setup=True,
    )


@pytest.mark.parametrize(("base", "said"), LOAD_RUNS)
def test_a_base_run_cut_short_is_never_blamed_on_the_worker_and_reruns(
    tmp_path: Path, base: Executed, said: str
) -> None:
    ran = _ran(tmp_path, base)
    assert (ran.outcome, ran.fault, ran.detail) == (CheckOutcome.INCONCLUSIVE, None, said)
    assert blamed("unit", 10, ran, program=True, signals=True, setup=True) is None
    verdict = Verdict(checks=(_recorded(tmp_path / "again", base),))
    assert verdict.transient
    assert not verdict.handoff_error


@pytest.mark.parametrize(("base", "said"), HANDOFF_RUNS)
def test_a_base_run_that_cannot_start_is_a_handoff_error(
    tmp_path: Path, base: Executed, said: str
) -> None:
    ran = _ran(tmp_path, base)
    assert (ran.outcome, ran.fault, ran.detail) == (
        CheckOutcome.ENVIRONMENT_ERROR,
        Fault.HANDOFF,
        said,
    )
    verdict = Verdict(checks=(_recorded(tmp_path / "again", base),))
    assert verdict.handoff_error
    assert not verdict.transient


def test_a_base_timeout_through_run_check_is_not_blamed_and_is_transient(tmp_path: Path) -> None:
    base = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    slow = snapshot(timeout_seconds=1)
    (base / "report.py").write_text("import time\ntime.sleep(30)\n")
    (work / "report.py").write_text("")
    record = run_check(
        slow,
        work,
        COMMIT,
        tmp_path / "run",
        "evidence",
        base_tree=base,
        candidate_program=True,
        candidate_signals=True,
        candidate_setup=True,
    )
    assert record.outcome is CheckOutcome.INCONCLUSIVE
    assert record.detail == "the command timed out on the base tree: timed out after 1 second"
    assert Verdict(checks=(record,)).transient


def test_a_base_run_the_container_runner_reports_as_memory_killed_is_unfinished(
    tmp_path: Path,
) -> None:
    sandbox = _BaseOutOfMemory()
    runner = ContainerRunner(cast(DockerSandbox, sandbox))
    base_tree = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (tmp_path / "run").mkdir()
    record = run_check(
        snapshot(), work, COMMIT, tmp_path / "run", "evidence", runner, base_tree=base_tree
    )
    assert sandbox.runs == 2
    assert (record.outcome, record.detail) == (
        CheckOutcome.INCONCLUSIVE,
        "the command was killed on the base tree: killed by the memory limit",
    )
    assert Verdict(checks=(record,)).base_cut


def test_a_sandbox_fault_on_the_base_run_passes_through(tmp_path: Path) -> None:
    base = Executed(
        CheckOutcome.ENVIRONMENT_ERROR, None, "the sandbox failed: no container", Fault.SANDBOX
    )
    ran = _ran(tmp_path, base)
    assert ran == base
    assert is_sandbox_failure(ran.detail)


def test_a_held_out_check_whose_base_run_times_out_shows_a_fixed_line_and_logs_the_cause(
    tmp_path: Path,
) -> None:
    base = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    (work / "table.diff").unlink()
    (base / "table.diff").unlink()
    (tmp_path / "run").mkdir()
    secret = tmp_path / "secret.diff"
    secret.write_text(CHANGE_BETA)
    check = snapshot(held_out="heldout/table")
    timed_out = Executed(
        CheckOutcome.INCONCLUSIVE, None, "timed out after 5 seconds", Fault.TIMED_OUT
    )
    record = run_check(
        check,
        work,
        COMMIT,
        tmp_path / "run",
        "evidence",
        _BaseFaults(timed_out),
        held_out={check.id: {"table.diff": secret}},
        base_tree=base,
    )
    assert (record.outcome, record.detail) == (
        CheckOutcome.INCONCLUSIVE,
        "held-out check unit gave no verdict",
    )
    assert Verdict(checks=(record,)).base_cut
    (log,) = (tmp_path / "run").rglob("unit.log")
    assert "the command timed out on the base tree: timed out after 5 seconds" in log.read_text()
