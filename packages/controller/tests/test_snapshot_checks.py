"""A snapshot check run by the local runner on a base tree and a candidate's: real processes, real
trees, nothing between the check and its verdict."""

import sys
from pathlib import Path

import pytest
from check_support import definition
from snapshot_support import CHANGE_BETA, COMMIT, ROWS, run, snapshot, tree

from relay_controller.check_result import Executed, Fault, blamed
from relay_controller.checks import run_check
from relay_controller.snapshot_checks import SnapshotRunner
from relay_domain.acceptance import CheckOutcome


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
        if self._runs == 1:
            return Executed(CheckOutcome.PASSED, 0, "")
        return self._base


BASE_RUNS = [
    (
        Executed(CheckOutcome.INCONCLUSIVE, None, "timed out after 120 seconds", Fault.TIMED_OUT),
        "the command timed out on the base tree: timed out after 120 seconds",
    ),
    (
        Executed(CheckOutcome.INCONCLUSIVE, -9, "killed by signal 9", Fault.SIGNALLED, 9),
        "the command failed on the base tree: killed by signal 9",
    ),
    (
        Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "no such program", Fault.UNSTARTABLE),
        "the command failed on the base tree: no such program",
    ),
    (
        Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "setup exited 2", Fault.SETUP),
        "the command failed on the base tree: setup exited 2",
    ),
]


@pytest.mark.parametrize(("base", "said"), BASE_RUNS)
def test_a_fault_on_the_base_run_is_the_handoffs_and_never_blamed_on_the_worker(
    tmp_path: Path, base: Executed, said: str
) -> None:
    base_tree = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    log = tmp_path / "log"
    log.touch()
    ran = SnapshotRunner(_BaseFaults(base), base_tree, None).execute(snapshot(), work, log)
    assert (ran.outcome, ran.fault, ran.detail) == (
        CheckOutcome.ENVIRONMENT_ERROR,
        Fault.HANDOFF,
        f"handoff error: {said}",
    )
    assert blamed("unit", 10, ran, program=True, signals=True, setup=True) is None


def test_a_sandbox_fault_on_the_base_run_passes_through(tmp_path: Path) -> None:
    base = Executed(
        CheckOutcome.ENVIRONMENT_ERROR, None, "the sandbox failed: no container", Fault.SANDBOX
    )
    base_tree = tree(tmp_path, "base", ROWS)
    work = tree(tmp_path, "candidate", ROWS)
    log = tmp_path / "log"
    log.touch()
    ran = SnapshotRunner(_BaseFaults(base), base_tree, None).execute(snapshot(), work, log)
    assert ran == base
