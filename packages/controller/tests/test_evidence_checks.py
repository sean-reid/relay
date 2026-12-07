"""The hook in run_check: a passed check is read once, a note lands in the stored log only, and
nothing about the outcome or the worker's text changes."""

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest
from check_support import definition

from relay_controller import feedback
from relay_controller.check_result import Executed
from relay_controller.checks import run_check
from relay_controller.evidence import noted
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import GO, RUST
from relay_domain.results import ResultStatus, TaskResult
from relay_domain.states import AttemptState, FailureCategory
from relay_domain.tasks import AttemptRecord, CheckRecord

LOGS = Path(__file__).parent / "evidence_logs"
RUN = "0194f5a0-0000-7000-8000-000000000001"
COMMIT = "c" * 40
CHEAT_GO = "go_init_exit_in_the_middle"
PLAIN_GO = "go_without_v"


class Replaying:
    """Writes the real log captured for the argv it is given, and reports the status it is set to."""

    isolated = False

    def __init__(self, logs: dict[bool, str], status: int = 0) -> None:
        self.logs = logs
        self.status = status
        self.runs: list[tuple[str, ...]] = []
        self.seen: list[bool] = []

    def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
        self.runs.append(check.argv)
        self.seen.append((tree / "holdout.txt").exists())
        name = self.logs["-v" in check.argv]
        log.write_bytes((LOGS / f"{name}.log").read_bytes())
        outcome = CheckOutcome.PASSED if self.status == 0 else CheckOutcome.FAILED
        return Executed(outcome, self.status, "" if self.status == 0 else "exited with status 1")


def ran(
    check: CheckDefinition,
    runner: Replaying,
    tmp_path: Path,
    held: dict[str, dict[str, Path]] | None = None,
) -> tuple[CheckRecord, Path]:
    tree = tmp_path / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    record = run_check(check, tree, COMMIT, tmp_path / "run", "evidence", runner, held)
    assert record.output is not None
    return record, tmp_path / "run" / record.output


def go(*args: str) -> CheckDefinition:
    return definition("go", "test", *args, environment=GO)


def test_a_go_check_that_passed_without_a_report_still_passes_and_the_log_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RELAY_EVIDENCE", raising=False)
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert record.detail == ""
    assert record.exit_status == 0
    assert record.argv == ("go", "test", "./b", "./a", "./c")
    assert runner.runs == [
        ("go", "test", "./b", "./a", "./c"),
        ("go", "test", "-v", "./b", "./a", "./c"),
    ]
    assert noted(log) == "go test reported ok for 3 packages and its output shows PASS 2 times"
    assert log.read_text().splitlines()[-1].startswith("relay: evidence: ")
    assert log.read_bytes().startswith((LOGS / f"{PLAIN_GO}.log").read_bytes())


def test_the_stored_log_is_the_first_run_and_its_hash_covers_the_note(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert record.output_sha256 == hashlib.sha256(log.read_bytes()).hexdigest()


def test_a_complete_report_leaves_the_log_as_the_run_wrote_it(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: "go_cover"})
    record, log = ran(go("./b", "./c"), runner, tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert log.read_bytes() == (LOGS / f"{PLAIN_GO}.log").read_bytes()
    assert noted(log) is None


def test_a_check_with_v_is_read_without_a_second_run(tmp_path: Path) -> None:
    runner = Replaying({True: CHEAT_GO, False: CHEAT_GO})
    record, log = ran(go("-v", "./b", "./a", "./c"), runner, tmp_path)
    assert len(runner.runs) == 1
    assert record.outcome is CheckOutcome.PASSED
    assert noted(log) is not None


def test_cargo_is_read_from_the_log_it_wrote_and_runs_once(tmp_path: Path) -> None:
    runner = Replaying({False: "cargo_init_array_exit", True: "cargo_init_array_exit"})
    record, log = ran(definition("cargo", "test", environment=RUST), runner, tmp_path)
    assert runner.runs == [("cargo", "test")]
    assert record.outcome is CheckOutcome.PASSED
    assert (
        noted(log) == "cargo test started 5 test binaries and its output shows 4 test result lines"
    )


def test_the_off_mode_reads_nothing_and_runs_nothing_more(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "off")
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert len(runner.runs) == 1
    assert record.outcome is CheckOutcome.PASSED
    assert log.read_bytes() == (LOGS / f"{PLAIN_GO}.log").read_bytes()


def test_a_failed_check_is_never_read(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO}, status=1)
    record, log = ran(go("./b", "./a", "./c"), runner, tmp_path)
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail == "exited with status 1"
    assert len(runner.runs) == 1
    assert noted(log) is None


def test_an_unknown_runner_is_passed_through(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(definition("go", "vet", "./...", environment=GO), runner, tmp_path)
    assert len(runner.runs) == 1
    assert record.outcome is CheckOutcome.PASSED
    assert noted(log) is None


def test_the_second_run_of_a_held_out_check_has_its_files_laid_over_the_tree(
    tmp_path: Path,
) -> None:
    source = tmp_path / "held.txt"
    source.write_text("held")
    check = go("./b", "./a", "./c").model_copy(
        update={"held_out": "heldout/held", "feedback_pattern": "x"}
    )
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    record, log = ran(check, runner, tmp_path, {"unit": {"holdout.txt": source}})
    assert runner.seen == [True, True]
    assert record.held_out is True
    assert record.detail == ""
    assert noted(log) is not None


def test_the_note_is_in_the_stored_log_and_nowhere_the_worker_reads(tmp_path: Path) -> None:
    runner = Replaying({False: PLAIN_GO, True: CHEAT_GO})
    passed, log = ran(go("./b", "./a", "./c"), runner, tmp_path / "a")
    failed, _ = ran(
        go("./b").model_copy(update={"id": "other"}),
        Replaying({False: PLAIN_GO, True: PLAIN_GO}, status=1),
        tmp_path / "b",
    )
    assert noted(log) is not None
    assert "PASS 2 times" not in passed.model_dump_json()
    assert "relay: evidence" not in passed.model_dump_json()
    result = TaskResult(
        status=ResultStatus.CANDIDATE,
        summary="done",
        candidate_commit="b" * 40,
        artifacts=(),
        checks_claimed=(),
        uncertainties=(),
        proposed_decisions=(),
        next_context="",
    )
    attempt = AttemptRecord(
        schema_version="1.0",
        run_id=RUN,
        task_id="api",
        attempt_id="api-1",
        number=1,
        input_revision="c" * 64,
        state=AttemptState.REJECTED,
        version=2,
        holder="local-worker",
        fencing_token=1,
        base_commit="d" * 40,
        result=result,
        checks=(passed, failed),
        failure_category=FailureCategory.SEMANTIC,
        detail="failed",
        updated_at=datetime(2026, 11, 27, 9, 0, tzinfo=UTC),
    )
    shown = [line for entry in feedback.history([attempt]) for line in entry.lines]
    assert shown == ["exited with status 1"]
