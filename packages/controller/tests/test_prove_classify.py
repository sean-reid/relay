import pytest
from check_support import definition

from relay_controller.check_result import Executed, Fault
from relay_controller.prove_classify import Kind, classify, clipped, is_pytest
from relay_domain.acceptance import CheckOutcome

FAILED = Executed(CheckOutcome.FAILED, 1, "exited with status 1")


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (("pytest", "-q"), True),
        (("/venv/bin/pytest",), True),
        (("python", "-m", "pytest"), True),
        (("python3.12", "-I", "-m", "pytest", "t"), True),
        (("uv", "run", "pytest", "t"), True),
        (("uv", "run", "--frozen", "python", "-m", "pytest"), True),
        (("uv", "run", "ruff", "check"), False),
        (("python", "-m", "unittest"), False),
        (("sh", "-c", "pytest"), False),
        ((), False),
    ],
)
def test_pytest_is_found_behind_its_launchers(argv: tuple[str, ...], expected: bool) -> None:
    assert is_pytest(argv) is expected


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (1, Kind.FAILS),
        (2, Kind.WRONG_REASON),
        (3, Kind.WRONG_REASON),
        (4, Kind.WRONG_REASON),
        (5, Kind.WRONG_REASON),
    ],
)
def test_pytest_statuses_two_to_five_mean_the_run_broke(status: int, kind: Kind) -> None:
    ran = Executed(CheckOutcome.FAILED, status, f"exited with status {status}")
    assert classify(definition("pytest"), ran, "", b"1 failed").kind is kind


def test_a_nonzero_exit_from_another_program_counts_as_failing() -> None:
    ran = Executed(CheckOutcome.FAILED, 127, "exited with status 127")
    assert classify(definition("make", "check"), ran, "", b"").kind is Kind.FAILS


def test_a_passing_check_passes() -> None:
    ran = Executed(CheckOutcome.PASSED, 0, "")
    assert classify(definition("true"), ran, "", b"").kind is Kind.PASSES


@pytest.mark.parametrize(
    "ran",
    [
        Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "could not start x", Fault.UNSTARTABLE),
        Executed(CheckOutcome.INCONCLUSIVE, None, "timed out after 1 second", Fault.TIMED_OUT),
        Executed(CheckOutcome.INCONCLUSIVE, -9, "killed", Fault.SIGNALLED, 9),
        Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "the sandbox failed", Fault.SANDBOX),
        Executed(CheckOutcome.INCONCLUSIVE, None, "no verdict"),
    ],
)
def test_no_verdict_from_the_check_is_the_wrong_reason(ran: Executed) -> None:
    assert classify(definition("x"), ran, "", b"").kind is Kind.WRONG_REASON


def test_a_run_that_never_started_is_the_wrong_reason() -> None:
    verdict = classify(definition("x"), None, "target t is missing or changed", b"")
    assert (verdict.kind, verdict.reason) == (Kind.WRONG_REASON, "target t is missing or changed")


def test_output_saying_no_test_ran_is_the_wrong_reason() -> None:
    assert classify(definition("make"), FAILED, "", b"collected 0 items").kind is Kind.WRONG_REASON


def test_the_pattern_must_match_at_least_once() -> None:
    held = {"held_out": "h", "feedback_pattern": "case-[0-9]+"}
    matched = classify(definition("sh", **held), FAILED, "", b"case-4 broke\ncase-5 broke\n")
    missed = classify(definition("sh", **held), FAILED, "", b"nothing useful\n")
    assert (matched.kind, matched.reason) == (Kind.FAILS, "exit status 1, 2 pattern matches")
    assert (missed.kind, missed.reason) == (Kind.WRONG_REASON, "exit status 1, 0 pattern matches")


def test_a_held_out_reason_never_carries_output_or_detail() -> None:
    ran = Executed(CheckOutcome.FAILED, 1, "SECRET detail")
    verdict = classify(definition("sh", held_out="h"), ran, "SECRET", b"SECRET output")
    assert "SECRET" not in verdict.reason


def test_a_reason_is_one_line_of_at_most_200_characters() -> None:
    assert len(clipped("word " * 100)) == 200
    assert "\n" not in clipped("a\nb")
