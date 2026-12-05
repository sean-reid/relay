"""The closing line of the prove table for each mix of checks, from the report alone."""

from relay_controller.prove_classify import Kind
from relay_controller.prove_report import CheckLine, Report, as_table


def line(kind: Kind, ok: bool, check: str = "c") -> CheckLine:
    return CheckLine("t", check, "k", kind, None, "r", 0.0, ok=ok)


def closing(*lines: CheckLine) -> str:
    return as_table(Report("c0", "a", "m", {}, list(lines))).splitlines()[-1]


def test_one_lean_check_is_singular() -> None:
    assert closing(line(Kind.NOT_EXECUTED, True)) == (
        "1 Lean check was not executed and its structure is in order; the run is its real test"
    )


def test_lean_checks_beside_a_check_that_did_not_fail_are_not_proven() -> None:
    found = closing(line(Kind.NOT_EXECUTED, True), line(Kind.PASSES, False, "other"))
    assert found == "not proven"


def test_lean_checks_whose_structure_is_wrong_are_not_proven() -> None:
    assert closing(line(Kind.NOT_EXECUTED, False)) == "not proven"


def test_a_report_with_no_checks_claims_nothing_about_lean() -> None:
    assert closing() == "every check fails as a check"
