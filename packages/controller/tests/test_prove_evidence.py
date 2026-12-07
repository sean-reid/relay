"""What prove says about a check that passed without a complete test report."""

from dataclasses import replace

from relay_controller.prove_classify import Kind
from relay_controller.prove_report import CheckLine, Report, TaskLine, as_json, as_table
from relay_domain.proof import ProofDocument, Strength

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
