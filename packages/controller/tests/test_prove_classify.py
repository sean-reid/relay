import pytest
from check_support import definition

from relay_controller.check_result import MEMORY_KILLED, Executed, Fault
from relay_controller.prove_classify import Kind, classify, clipped
from relay_controller.runners import is_pytest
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
        (("uv", "run", "--", "pytest", "t"), True),
        (("uv", "run", "--with", "pytest", "--", "ruff", "check"), False),
        (("python", "-mpytest"), True),
        (("python", "-m", "py.test"), True),
        (("sh", "-c", "cd src && pytest -q"), True),
        (("sh", "-c", "make test"), False),
        (("uv", "run", "ruff", "check"), False),
        (("python", "-m", "unittest"), False),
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
    assert classify(definition("pytest"), ran, "", b"FAILED t.py::a\n1 failed in 0.1s").kind is kind


@pytest.mark.parametrize(
    "output",
    [
        b"/bin/python: No module named pytest",
        b"ERROR collecting t.py\n1 error in 0.1s",
        b"Interrupted: 1 error during collection",
        b"ModuleNotFoundError: No module named 'x'",
        b"ImportError while loading conftest '/w/conftest.py'.\nE   ModuleNotFoundError: x",
        b"ERROR: Error importing plugin \"x\": No module named 'x'",
        b"FAILED t.py::a - ModuleNotFoundError: x\nERROR t.py\n1 failed, 1 error in 0.1s",
        b"collected 3 items\n3 passed in 0.1s",
        b"",
    ],
)
def test_pytest_exiting_one_needs_a_failing_test_in_its_output(output: bytes) -> None:
    assert classify(definition("pytest"), FAILED, "", output).kind is Kind.WRONG_REASON


def test_output_shaped_like_pytest_is_held_to_the_same_rule() -> None:
    shaped = definition("make", "test")
    broken = classify(shaped, FAILED, "", b"collected 2 items\n2 passed in 1s")
    failing = classify(shaped, FAILED, "", b"collected 2 items\n1 failed, 1 passed in 1s")
    assert (broken.kind, failing.kind) == (Kind.WRONG_REASON, Kind.FAILS)


@pytest.mark.parametrize("status", [126, 127, 129, 130, 137, 159])
def test_a_command_that_could_not_run_or_was_killed_is_the_wrong_reason(status: int) -> None:
    ran = Executed(CheckOutcome.FAILED, status, f"exited with status {status}")
    assert classify(definition("make", "check"), ran, "", b"").kind is Kind.WRONG_REASON


def test_a_memory_kill_is_the_wrong_reason() -> None:
    ran = Executed(CheckOutcome.FAILED, 137, MEMORY_KILLED)
    assert classify(definition("make"), ran, "", b"").kind is Kind.WRONG_REASON


def test_exit_zero_with_a_missing_output_is_the_wrong_reason() -> None:
    ran = Executed(CheckOutcome.FAILED, 0, "missing required outputs: out.txt")
    verdict = classify(definition("make"), ran, "", b"")
    assert verdict.kind is Kind.WRONG_REASON
    assert "exited 0" in verdict.reason


def test_a_status_other_than_one_is_a_failure_with_a_caution() -> None:
    two = classify(definition("make"), Executed(CheckOutcome.FAILED, 2, "exited 2"), "", b"")
    one = classify(definition("make"), FAILED, "", b"")
    assert (two.kind, one.kind) == (Kind.FAILS, Kind.FAILS)
    assert two.caution is not None
    assert one.caution is None


def test_the_run_record_saying_environment_error_overrules_the_runner() -> None:
    verdict = classify(definition("make"), FAILED, "", b"", CheckOutcome.ENVIRONMENT_ERROR)
    assert verdict.kind is Kind.WRONG_REASON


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


@pytest.mark.parametrize(
    "output",
    [b"collected 0 items", b"Ran 0 tests in 0.0s", b"? pkg [no test files]", b"running 0 tests"],
)
def test_output_saying_no_test_ran_is_the_wrong_reason(output: bytes) -> None:
    assert classify(definition("make"), FAILED, "", output).kind is Kind.WRONG_REASON


def test_the_pattern_must_match_at_least_once() -> None:
    held = {"held_out": "h", "feedback_pattern": "case-[0-9]+"}
    matched = classify(definition("sh", **held), FAILED, "", b"case-4 broke\ncase-5 broke\n")
    missed = classify(definition("sh", **held), FAILED, "", b"nothing useful\n")
    assert (matched.kind, matched.reason) == (
        Kind.FAILS,
        "exit status 1, 2 distinct pattern matches",
    )
    assert (missed.kind, missed.reason) == (
        Kind.WRONG_REASON,
        "exit status 1, 0 distinct pattern matches",
    )


def test_an_unknown_runner_with_a_pattern_cautions_that_the_worker_never_sees_it() -> None:
    held = {"held_out": "h", "feedback_pattern": "case-[0-9]+"}
    output = b"case-4 broke\n"
    plain = classify(definition("sh", **held), FAILED, "", output)
    assert (
        plain.note == "the worker is never shown what the pattern matches, only declared test names"
    )
    assert plain.caution is None
    named = classify(definition("pytest", "-q", "t.py", **held), FAILED, "", b"FAILED t.py::a\n")
    assert named.note is None


def test_a_lean_check_cautions_only_when_no_name_can_be_read() -> None:
    held = {"held_out": "h", "feedback_pattern": "fail", "environment": "lean@4.36.0"}
    check = definition("relay-lean-test", "T.lean", **held)
    output = b'relay-lean-test: test fail "a"\n'
    blind = classify(check, FAILED, "", output)
    assert blind.note is not None
    assert classify(check, FAILED, "", output, names_read=True).note is None
    other = classify(definition("sh", **held), FAILED, "", output, names_read=True)
    assert other.note is not None


def test_a_pattern_matcher_that_gives_no_answer_has_its_own_reason() -> None:
    held = {"held_out": "h", "feedback_pattern": "(a+)+$"}
    verdict = classify(definition("sh", **held), FAILED, "", b"a" * 40 + b"!")
    assert verdict.kind is Kind.WRONG_REASON
    assert "pattern match" not in verdict.reason


def test_a_held_out_reason_never_carries_output_or_detail() -> None:
    ran = Executed(CheckOutcome.FAILED, 1, "SECRET detail")
    verdict = classify(definition("sh", held_out="h"), ran, "SECRET", b"SECRET output")
    assert "SECRET" not in verdict.reason


def test_a_reason_is_one_line_of_at_most_200_characters() -> None:
    assert len(clipped("word " * 100)) == 200
    assert "\n" not in clipped("a\nb")


PYTEST_BODY_IMPORT = b"""\
collecting ... collected 1 item

test_body.py::test_a FAILED                                              [100%]

=================================== FAILURES ===================================
____________________________________ test_a ____________________________________

    def test_a():
>       from newmod import thing
E       ModuleNotFoundError: No module named 'newmod'

test_body.py:2: ModuleNotFoundError
=========================== short test summary info ============================
FAILED test_body.py::test_a - ModuleNotFoundError: No module named 'newmod'
============================== 1 failed in 0.02s ===============================
"""
PYTEST_TOP_IMPORT = b"""\
collecting ... collected 0 items / 1 error

==================================== ERRORS ====================================
_________________________ ERROR collecting test_top.py _________________________
ImportError while importing test module '/work/test_top.py'.
Traceback:
test_top.py:1: in <module>
    from newmod import thing
E   ModuleNotFoundError: No module named 'newmod'
=========================== short test summary info ============================
ERROR test_top.py
=============================== 1 error in 0.02s ===============================
"""
PYTEST_BOTH = b"""\
collecting ... collected 1 item / 1 error

test_body.py::test_a FAILED                                              [100%]

==================================== ERRORS ====================================
_________________________ ERROR collecting test_top.py _________________________
E   ModuleNotFoundError: No module named 'newmod'
=================================== FAILURES ===================================
E       ModuleNotFoundError: No module named 'newmod'
=========================== short test summary info ============================
FAILED test_body.py::test_a - ModuleNotFoundError: No module named 'newmod'
ERROR test_top.py
===================== 1 failed, 1 error in 0.03s =====================
"""
PYTEST_BOTH_QUIET = b"FAILED test_body.py::test_a - ModuleNotFoundError: x\nERROR ../test_top.py\n"
PYTEST_CONFTEST = (
    b"ImportError while loading conftest '/work/conftest.py'.\n"
    b"conftest.py:1: in <module>\nE   ModuleNotFoundError: No module named 'nothere'\n"
)


@pytest.mark.parametrize(
    ("output", "kind"),
    [
        (PYTEST_BODY_IMPORT, Kind.FAILS),
        (PYTEST_TOP_IMPORT, Kind.WRONG_REASON),
        (PYTEST_BOTH, Kind.WRONG_REASON),
        (PYTEST_BOTH_QUIET, Kind.WRONG_REASON),
        (PYTEST_CONFTEST, Kind.WRONG_REASON),
    ],
    ids=["body", "top", "both", "both-quiet", "conftest"],
)
def test_a_missing_module_fails_a_test_only_when_the_test_ran(output: bytes, kind: Kind) -> None:
    check = definition("pytest", "--continue-on-collection-errors", "-v")
    assert classify(check, FAILED, "", output).kind is kind


def test_a_missing_module_in_a_fixture_means_no_test_ran() -> None:
    output = b"ERROR t.py::test_a - ModuleNotFoundError: No module named 'x'\n1 error in 0.1s"
    verdict = classify(definition("pytest"), FAILED, "", output)
    assert (verdict.kind, verdict.unrun) == (Kind.WRONG_REASON, True)
