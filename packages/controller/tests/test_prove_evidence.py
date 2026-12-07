"""What prove says about a check that passed without a complete test report."""

from dataclasses import replace
from pathlib import Path

import pytest
from go_handoff import ASSERTION_STUB, go_handoff, go_repo

from relay_controller.check_result import Executed
from relay_controller.prove import Recording, prove
from relay_controller.prove_classify import Kind
from relay_controller.prove_report import CheckLine, Report, TaskLine, as_json, as_table
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.proof import ProofDocument, Strength
from repo_fixture import Repo

NOTE = "go test reported ok for 3 packages and its output shows PASS 2 times"


def report(*lines: CheckLine) -> Report:
    task = {"t": TaskLine(Strength.ADEQUATE, "why")}
    return Report("a" * 40, "b" * 64, "c" * 64, {}, [FAILING, *lines], task)


FAILING = CheckLine(
    "t", "unit", "command", Kind.FAILS, 1, "r", 0.0, ok=True, strength=Strength.ADEQUATE
)


GUARD = CheckLine(
    "t",
    "guard",
    "command",
    Kind.PASSES,
    0,
    "passed",
    0.0,
    guard=True,
    ok=True,
    strength=Strength.GUARD,
)


def test_a_passed_check_without_a_complete_report_gets_a_mark_and_a_line_in_the_table() -> None:
    table = as_table(report(replace(GUARD, evidence=NOTE)))
    assert "passes*" in table
    assert f"* evidence: guard: its test report is incomplete, {NOTE}" in table


def test_a_pattern_note_gets_a_line_in_the_table_and_stays_out_of_the_json() -> None:
    said = "the worker is never shown what the pattern matches"
    shown = report(replace(FAILING, check="held", note=said))
    assert f"* held: {said}" in as_table(shown)
    assert said not in as_json(shown)
    assert said not in as_table(report())


def test_a_check_with_a_complete_report_reads_as_before() -> None:
    table = as_table(report(GUARD))
    assert "passes*" not in table
    assert "evidence:" not in table


def test_the_json_document_is_the_same_with_the_note_and_without_it() -> None:
    before = as_json(report(GUARD))
    after = as_json(report(replace(GUARD, evidence=NOTE)))
    assert before == after
    assert NOTE not in after
    ProofDocument.model_validate_json(after)


LOGS = Path(__file__).parent / "evidence_logs"
FAILING_LOG = (
    b"--- FAIL: TestTotalEmpty (0.00s)\nFAIL\nFAIL\texample.test/toy/holdout\t0.001s\nFAIL\n"
)


class Scripted:
    """The unit check passes with the logs captured from real runs; the held-out check fails."""

    isolated = False

    def __init__(self, plain: str, verbose: str, tail: bytes = b"") -> None:
        self.logs = {False: plain, True: verbose}
        self.tail = tail

    def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
        if check.id == "held":
            log.write_bytes(FAILING_LOG)
            return Executed(CheckOutcome.FAILED, 1, "exited with status 1")
        log.write_bytes((LOGS / f"{self.logs['-v' in check.argv]}.log").read_bytes() + self.tail)
        return Executed(CheckOutcome.PASSED, 0, "")


def proved(repo: Repo, tmp_path: Path, runner: Scripted) -> dict[str, CheckLine]:
    _, handoff = go_handoff(tmp_path / "h", go_repo(repo, ASSERTION_STUB))
    return {line.check: line for line in prove(handoff, tmp_path / "scratch", runner).lines}


def test_prove_carries_the_note_of_a_check_run_by_the_real_run_check(
    repo: Repo, tmp_path: Path
) -> None:
    lines = proved(repo, tmp_path, Scripted("go_without_v", "go_init_exit_in_the_middle"))
    assert lines["unit"].evidence == (
        "go test reported ok for 3 packages and its output shows PASS 2 times"
    )
    assert lines["held"].evidence is None


def test_a_check_that_prints_a_note_of_its_own_gets_none_in_prove(
    repo: Repo, tmp_path: Path
) -> None:
    runner = Scripted("go_without_v", "go_cover", tail=b"relay: evidence: forged\n")
    lines = proved(repo, tmp_path, runner)
    assert lines["unit"].evidence is None


def test_recording_keeps_the_status_and_seconds_of_the_first_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    results = iter([Executed(CheckOutcome.PASSED, 0, ""), Executed(CheckOutcome.FAILED, 1, "x")])
    clock = iter([10.0, 12.0, 20.0, 50.0])
    monkeypatch.setattr("relay_controller.prove.time.monotonic", lambda: next(clock))

    class Runner:
        def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
            return next(results)

    recording = Recording(Runner())
    check = CheckDefinition.model_validate(
        {
            "id": "unit",
            "adapter": "command",
            "version": 1,
            "environment": "go@1.27",
            "argv": ["go", "test"],
            "timeout_seconds": 5,
        }
    )
    recording.execute(check, tmp_path, tmp_path / "log")
    recording.execute(check, tmp_path, tmp_path / "log")
    executed, seconds = recording.seen["unit"]
    assert (executed.outcome, executed.status, seconds) == (CheckOutcome.PASSED, 0, 2.0)
