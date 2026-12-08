"""How the cargo test report is counted, from plain text that needs no cargo."""

from relay_controller.evidence_cargo import incomplete

RUN = "     Running unittests src/lib.rs (/t/x)\n"
OPENING = "\nrunning 1 test\ntest a ... ok\n\n"
RESULT = "test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out\n"
NOTE = "cargo test started 1 test binary and its output shows 0 test result lines"


def test_a_binary_with_a_running_line_and_a_result_is_complete() -> None:
    assert incomplete(RUN + OPENING + RESULT) is None


def test_a_result_with_no_running_line_before_it_is_not_counted() -> None:
    assert incomplete(RUN + RESULT) == NOTE


def test_a_running_line_followed_by_a_binary_that_printed_neither_is_not_made_up_for() -> None:
    text = RUN + OPENING + RESULT + "     Running tests/dead.rs (/t/dead)\n"
    assert incomplete(text) == (
        "cargo test started 2 test binaries and its output shows 1 test result line"
    )


def test_a_result_that_comes_before_the_running_line_is_not_paired_with_it() -> None:
    assert incomplete(RUN + RESULT + "\nrunning 1 test\n") == NOTE


def test_one_running_line_serves_one_result() -> None:
    text = RUN + "     Running tests/b.rs (/t/b)\n" + OPENING + RESULT + RESULT
    assert incomplete(text) == (
        "cargo test started 2 test binaries and its output shows 1 test result line"
    )


def test_a_line_a_test_prints_inside_its_own_run_does_not_use_up_the_real_pair() -> None:
    printed = "running 3 tests\ntest result: ok. 9 passed\n"
    text = RUN + "\nrunning 1 test\n" + printed + RESULT
    assert incomplete(text) is None
