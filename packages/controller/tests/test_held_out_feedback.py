"""Feedback on a failed held-out check names only what the controller read from the held-out files."""

import time
from pathlib import Path

import pytest
from check_support import definition

from relay_controller import feedback, held_out
from relay_controller.held_out_names import Declared, declared_names
from relay_controller.worker import Feedback
from relay_domain.environments import GO, NODE, RUST, SHELL

GO_PATTERN = r"^--- FAIL: Test\w+"
PYTEST_PATTERN = r"FAILED checks/test_x\.py::test_[a-z_]+"
VITEST_PATTERN = r"FAIL  \S+ > .+"
RUST_PATTERN = r"^test \S+ \.\.\. FAILED$"
HEADER = "held-out check held failed"
GO_SOURCE = (
    'package holdout_test\n\nimport "testing"\n\n'
    "func TestTotalEmpty(t *testing.T) {}\nfunc TestTotalNegative(t *testing.T) {}\n"
    "func TestShoutEmpty(t *testing.T) {}\n"
)
PYTEST_SOURCE = (
    "def test_alpha(): pass\ndef test_beta(): pass\n"
    "class TestGroup:\n    def test_gamma(self): pass\n"
)
VITEST_SOURCE = (
    'import { describe, it } from "vitest";\n'
    'describe("lib", () => {\n  it("adds", () => {});\n  it("subtracts", () => {});\n});\n'
)
RUST_SOURCE = "#[test]\nfn total_of_nothing() {}\n#[test]\nfn total_counts_negatives() {}\n"
VITEST_FILE = "test/held/holdout.test.ts"


def names(
    root: Path, argv: tuple[str, ...], environment: str, landing: str, source: str
) -> Declared:
    stored = root / "stored"
    stored.write_text(source)
    found = declared_names(definition(*argv, environment=environment), {landing: stored})
    assert found is not None
    return found


def go_names(root: Path, *tests: str) -> Declared:
    source = 'package p\nimport "testing"\n' + "".join(
        f"func {name}(t *testing.T) {{}}\n" for name in tests
    )
    return names(root, ("go", "test", "./p"), GO, "p/a_test.go", source)


def pytest_file(root: Path, source: str, landing: str = "checks/test_x.py") -> Declared:
    return names(root, ("pytest", "checks"), SHELL, landing, source)


@pytest.fixture
def go(tmp_path: Path) -> Declared:
    return names(tmp_path, ("go", "test", "./holdout"), GO, "holdout/api_test.go", GO_SOURCE)


@pytest.fixture
def pytest_names(tmp_path: Path) -> Declared:
    return pytest_file(tmp_path, PYTEST_SOURCE)


@pytest.fixture
def vitest(tmp_path: Path) -> Declared:
    return names(tmp_path, ("npx", "vitest", "run", VITEST_FILE), NODE, VITEST_FILE, VITEST_SOURCE)


@pytest.fixture
def rust(tmp_path: Path) -> Declared:
    return names(
        tmp_path, ("cargo", "test", "--test", "holdout"), RUST, "tests/holdout.rs", RUST_SOURCE
    )


def told(pattern: str | None, log: str, declared: Declared | None) -> list[str]:
    return held_out.limited_feedback("held", pattern, log.encode(), declared).split("\n")


def test_a_failing_go_test_is_shown_by_its_declared_name(go: Declared) -> None:
    log = (
        "=== RUN   TestShoutEmpty\n--- FAIL: TestShoutEmpty (0.00s)\n"
        "=== RUN   TestTotalEmpty\n--- FAIL: TestTotalEmpty (0.00s)\n"
        "    --- FAIL: TestTotalEmpty/sub (0.00s)\nFAIL\n"
    )
    assert told(GO_PATTERN, log, go) == [HEADER, "failed: TestTotalEmpty", "failed: TestShoutEmpty"]


def test_names_come_in_the_order_they_are_declared_whatever_the_log_order(go: Declared) -> None:
    forward = "--- FAIL: TestTotalEmpty\n--- FAIL: TestTotalNegative\n--- FAIL: TestShoutEmpty\n"
    backward = "--- FAIL: TestShoutEmpty\n--- FAIL: TestTotalNegative\n--- FAIL: TestTotalEmpty\n"
    assert told(GO_PATTERN, forward, go) == told(GO_PATTERN, backward, go)
    assert told(GO_PATTERN, backward, go)[1:] == [
        "failed: TestTotalEmpty",
        "failed: TestTotalNegative",
        "failed: TestShoutEmpty",
    ]


def test_a_failing_pytest_test_is_shown_with_its_file_and_without_its_parameters(
    pytest_names: Declared,
) -> None:
    log = (
        "FAILED checks/test_x.py::test_beta[1] - assert 1 == 2\n"
        "FAILED checks/test_x.py::TestGroup::test_gamma - boom\n"
        "FAILED checks/test_x.py::test_alpha\n"
    )
    pattern = r"FAILED checks/test_x\.py::\w+(::\w+)?"
    assert told(pattern, log, pytest_names) == [
        HEADER,
        "failed: checks/test_x.py::test_alpha",
        "failed: checks/test_x.py::test_beta",
        "failed: checks/test_x.py::TestGroup::test_gamma",
    ]


def test_a_pattern_that_matches_only_a_methods_own_name_still_shows_the_method(
    pytest_names: Declared,
) -> None:
    log = "FAILED checks/test_x.py::TestGroup::test_gamma - boom\n"
    assert told(r"::test_\w+", log, pytest_names) == [
        HEADER,
        "failed: checks/test_x.py::TestGroup::test_gamma",
    ]


def test_a_failing_vitest_test_is_shown_by_its_file_and_its_nested_title(vitest: Declared) -> None:
    log = f"FAIL  {VITEST_FILE} > lib > subtracts\nFAIL  {VITEST_FILE} > lib > adds 5ms\n"
    assert told(VITEST_PATTERN, log, vitest) == [
        HEADER,
        f"failed: {VITEST_FILE} > lib > adds",
        f"failed: {VITEST_FILE} > lib > subtracts",
    ]


def test_a_failing_rust_test_is_shown_by_its_declared_name(rust: Declared) -> None:
    log = "test total_counts_negatives ... FAILED\ntest total_of_nothing ... FAILED\n"
    assert told(RUST_PATTERN, log, rust) == [
        HEADER,
        "failed: total_of_nothing",
        "failed: total_counts_negatives",
    ]


def test_source_lines_printed_in_the_shape_of_the_pattern_show_nothing_but_a_count(
    go: Declared,
) -> None:
    printed = "".join(f"--- FAIL: Test{line.encode().hex()}\n" for line in GO_SOURCE.splitlines())
    printed += "--- FAIL: Test secret and more\n--- FAIL: Testfunc\n"
    lines = told(GO_PATTERN, printed, go)
    assert lines[0] == HEADER
    assert lines[1:] == ["and 6 other matches that name no declared test"]


def test_a_name_with_hex_data_behind_it_shows_nothing(go: Declared) -> None:
    log = "--- FAIL: TestTotalEmpty6162\n--- FAIL: TestShoutEmpty_00ff\n--- FAIL: TestTotalNegativeé\n"
    assert told(GO_PATTERN, log, go) == [
        HEADER,
        "and 3 other matches that name no declared test",
    ]


def test_a_declared_name_glued_to_other_text_is_not_a_whole_name(pytest_names: Declared) -> None:
    log = (
        "FAILED checks/test_x.py::test_alphabet\n"
        "FAILED checks/test_x.py::xtest_alpha\n"
        "FAILED checks/test_x.py::test_alpha1\n"
    )
    assert told(r"FAILED checks/test_x\.py::\w+", log, pytest_names) == [
        HEADER,
        "and 3 other matches that name no declared test",
    ]


def test_a_name_followed_by_a_separator_shows_only_the_declared_name(go: Declared) -> None:
    log = "--- FAIL: TestTotalEmpty/68656c6c6f (0.00s)\n--- FAIL: TestShoutEmpty-secret\n"
    assert told(GO_PATTERN, log, go) == [HEADER, "failed: TestTotalEmpty", "failed: TestShoutEmpty"]


def test_a_longer_declared_name_wins_over_a_declared_prefix(tmp_path: Path) -> None:
    declared = go_names(tmp_path, "TestA", "TestAB")
    assert told(GO_PATTERN, "--- FAIL: TestAB\n--- FAIL: TestA (1s)\n", declared) == [
        HEADER,
        "failed: TestA",
        "failed: TestAB",
    ]


def test_a_pattern_that_stops_inside_a_failing_name_shows_that_name_and_not_its_prefix_python(
    tmp_path: Path,
) -> None:
    declared = pytest_file(tmp_path, "def test_case(): pass\ndef test_case2(): pass\n")
    log = "FAILED checks/test_x.py::test_case2 - boom\n"
    assert told(PYTEST_PATTERN, log, declared) == [
        HEADER,
        "failed: checks/test_x.py::test_case2",
    ]
    only_prefix = pytest_file(tmp_path, "def test_case(): pass\n")
    assert told(PYTEST_PATTERN, log, only_prefix) == [
        HEADER,
        "and 1 other match that names no declared test",
    ]


def test_a_pattern_that_stops_inside_a_failing_name_shows_that_name_and_not_its_prefix_go(
    tmp_path: Path,
) -> None:
    declared = go_names(tmp_path, "TestTotal", "TestTotalEmpty")
    log = "--- FAIL: TestTotalEmpty (0.00s)\n"
    assert told(r"^--- FAIL: Test[A-Z][a-z]+", log, declared) == [HEADER, "failed: TestTotalEmpty"]
    assert told(r"^--- FAIL: Test[A-Z][a-z]+", log, go_names(tmp_path, "TestTotal")) == [
        HEADER,
        "and 1 other match that names no declared test",
    ]


def test_a_pattern_that_stops_inside_a_failing_name_shows_that_name_and_not_its_prefix_rust(
    tmp_path: Path,
) -> None:
    source = "#[test]\nfn total() {}\n#[test]\nfn total_zero() {}\n"
    declared = names(tmp_path, ("cargo", "test"), RUST, "tests/h.rs", source)
    log = "test total_zero ... FAILED\n"
    assert told(r"^test [a-z]+", log, declared) == [HEADER, "failed: total_zero"]
    prefix = names(tmp_path, ("cargo", "test"), RUST, "tests/h.rs", "#[test]\nfn total() {}\n")
    assert told(r"^test [a-z]+", log, prefix) == [
        HEADER,
        "and 1 other match that names no declared test",
    ]


def test_the_file_decides_when_a_test_is_named_like_its_file(tmp_path: Path) -> None:
    declared = pytest_file(tmp_path, "def test_x(): pass\ndef test_real(): pass\n")
    log = "FAILED checks/test_x.py::test_real - assert 0\n"
    assert told(r"FAILED \S+", log, declared) == [HEADER, "failed: checks/test_x.py::test_real"]


def test_a_test_of_the_same_name_in_another_file_is_not_the_held_out_one(
    pytest_names: Declared,
) -> None:
    log = "FAILED checks/other.py::test_alpha\nFAILED test_y.py::test_alpha\nFAILED test_alpha\n"
    assert told(r"FAILED \S+", log, pytest_names) == [
        HEADER,
        "failed: checks/test_x.py::test_alpha",
        "and 2 other matches that name no declared test",
    ]


def test_a_path_printed_relative_to_another_rootdir_still_finds_the_held_out_test(
    pytest_names: Declared,
) -> None:
    for line in (
        "FAILED test_x.py::test_alpha",
        "FAILED tests/checks/test_x.py::test_alpha",
        "FAILED ./checks/test_x.py::test_alpha",
    ):
        assert told(r"FAILED \S+", f"{line}\n", pytest_names) == [
            HEADER,
            "failed: checks/test_x.py::test_alpha",
        ]


def test_a_class_method_of_another_class_is_not_a_function_of_the_same_name(
    pytest_names: Declared,
) -> None:
    assert told(r"FAILED \S+", "FAILED checks/test_x.py::Other::test_alpha\n", pytest_names) == [
        HEADER,
        "and 1 other match that names no declared test",
    ]


def test_the_title_as_declared_is_shown_for_a_table_whatever_filled_its_placeholders(
    tmp_path: Path,
) -> None:
    source = (
        "import { test, it } from 'vitest';\n"
        "test.each([[1, 2]])('adds %i and %i', () => {});\n"
        "it.each`\n a | b\n ${1} | ${2}\n`('multiplies $a by $b', () => {});\n"
        "it('plain', () => {});\n"
    )
    declared = names(tmp_path, ("npx", "vitest", "run"), NODE, VITEST_FILE, source)
    log = (
        f"FAIL  {VITEST_FILE} > multiplies 3 by secret-text\n"
        f"FAIL  {VITEST_FILE} > adds 1 and 2\n"
        f"FAIL  {VITEST_FILE} > adds 1 plus 2\n"
    )
    assert told(VITEST_PATTERN, log, declared) == [
        HEADER,
        f"failed: {VITEST_FILE} > adds %i and %i",
        f"failed: {VITEST_FILE} > multiplies $a by $b",
        "and 1 other match that names no declared test",
    ]


def test_rust_tests_behind_other_attributes_and_go_examples_are_shown(tmp_path: Path) -> None:
    rust = names(
        tmp_path,
        ("cargo", "test"),
        RUST,
        "tests/h.rs",
        "#[tokio::test]\nasync fn waits() {}\n#[rstest]\nfn cases(#[case] n: i32) {}\n",
    )
    log = "test waits ... FAILED\ntest cases::case_1 ... FAILED\n"
    assert told(RUST_PATTERN, log, rust) == [HEADER, "failed: waits", "failed: cases"]
    example = names(
        tmp_path,
        ("go", "test", "./p"),
        GO,
        "p/example_test.go",
        "package p_test\n\nfunc ExampleShout() {}\n",
    )
    assert told(
        GO_PATTERN.replace("Test", "Example"), "--- FAIL: ExampleShout (0.00s)\n", example
    ) == [
        HEADER,
        "failed: ExampleShout",
    ]


def test_matches_that_name_nothing_are_counted_up_to_twenty_and_then_only_said_to_be_more(
    go: Declared,
) -> None:
    few = "".join(f"--- FAIL: Testx{n}\n" for n in range(3))
    assert told(GO_PATTERN, few, go)[1:] == ["and 3 other matches that name no declared test"]
    some = "".join(f"--- FAIL: Testx{n}\n" for n in range(20))
    assert told(GO_PATTERN, some, go)[1:] == ["and 20 other matches that name no declared test"]
    many = "".join(f"--- FAIL: Testx{n}\n" for n in range(21))
    most = "".join(f"--- FAIL: Testx{n}\n" for n in range(900))
    assert told(GO_PATTERN, many, go) == told(GO_PATTERN, most, go)
    assert told(GO_PATTERN, many, go)[1:] == [
        "and more than 20 other matches that name no declared test"
    ]


def test_a_named_match_and_a_nameless_one_each_get_their_line(go: Declared) -> None:
    log = "--- FAIL: TestShoutEmpty\n--- FAIL: Testother\n"
    assert told(GO_PATTERN, log, go) == [
        HEADER,
        "failed: TestShoutEmpty",
        "and 1 other match that names no declared test",
    ]


def test_thousands_of_matches_cost_one_line_per_declared_name_and_a_count(go: Declared) -> None:
    log = "".join(f"--- FAIL: Test{n}\n" for n in range(5000))
    log += "--- FAIL: TestShoutEmpty\n" * 3000 + "--- FAIL: TestTotalEmpty\n"
    started = time.monotonic()
    text = told(GO_PATTERN, log, go)
    assert text == [
        HEADER,
        "failed: TestTotalEmpty",
        "failed: TestShoutEmpty",
        "and more than 20 other matches that name no declared test",
    ]
    assert time.monotonic() - started < 5


def test_the_lines_of_a_full_report_all_reach_the_prompt(tmp_path: Path) -> None:
    declared = go_names(tmp_path, *(f"TestN{n:02d}" for n in range(40)))
    log = "".join(f"--- FAIL: TestN{n:02d}\n" for n in reversed(range(40)))
    log += "--- FAIL: Testunknown\n"
    lines = told(GO_PATTERN, log, declared)
    assert len(lines) == feedback.FEEDBACK_ENTRY_LINES
    assert lines[1:3] == ["failed: TestN00", "failed: TestN01"]
    assert lines[-2:] == [
        "and 23 more not shown",
        "and 1 other match that names no declared test",
    ]
    entry = Feedback(attempt=1, check_id="held", lines=tuple(lines))
    assert feedback._bounded(entry).lines == entry.lines


def test_without_the_unnamed_line_nineteen_names_fit(tmp_path: Path) -> None:
    declared = go_names(tmp_path, *(f"TestN{n:02d}" for n in range(30)))
    log = "".join(f"--- FAIL: TestN{n:02d}\n" for n in range(19))
    lines = told(GO_PATTERN, log, declared)
    assert len(lines) == feedback.FEEDBACK_ENTRY_LINES
    assert lines[-1] == "failed: TestN18"
    more = told(GO_PATTERN, log + "--- FAIL: TestN19\n", declared)
    assert len(more) == feedback.FEEDBACK_ENTRY_LINES
    assert more[-1] == "and 2 more not shown"


def test_a_very_long_line_cannot_carry_a_name_past_the_line_cap(go: Declared) -> None:
    log = "--- FAIL: Test" + "a" * 100_000 + " TestTotalEmpty\n"
    assert told(r"--- FAIL: .+", log, go) == [
        HEADER,
        "and 1 other match that names no declared test",
    ]
    short = "--- FAIL: " + "x" * 3000 + " TestTotalEmpty\n"
    assert told(r"--- FAIL: .+", short, go) == [HEADER, "failed: TestTotalEmpty"]


def test_text_the_process_printed_never_reaches_the_worker(go: Declared) -> None:
    secret = "wanted-secret-value"
    log = f"--- FAIL: TestTotalEmpty {secret}\nTestShoutEmpty {secret}\n{secret}\n"
    text = held_out.limited_feedback("held", r"^.+$", log.encode(), go)
    assert secret not in text
    assert text.split("\n") == [
        HEADER,
        "failed: TestTotalEmpty",
        "failed: TestShoutEmpty",
        "and 1 other match that names no declared test",
    ]


def test_a_pattern_that_backtracks_without_end_shows_no_name(
    go: Declared, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(held_out, "MATCH_TIMEOUT_SECONDS", 1)
    log = "a" * 40 + "!\n--- FAIL: TestTotalEmpty\n"
    assert told(r"(a+)+$", log, go) == [HEADER]


def test_without_names_the_pattern_matches_are_shown_as_before() -> None:
    log = "--- FAIL: Whatever 6162\nbad-1\n"
    assert told(r"^--- FAIL: \w+ \w+", log, None) == [HEADER, "--- FAIL: Whatever 6162"]
    assert told(None, log, None) == [HEADER]


def test_hostile_code_can_still_choose_which_declared_names_to_list(go: Declared) -> None:
    chosen = "--- FAIL: TestShoutEmpty\n--- FAIL: TestTotalEmpty\n"
    assert told(GO_PATTERN, chosen, go) == [
        HEADER,
        "failed: TestTotalEmpty",
        "failed: TestShoutEmpty",
    ]
    other = "--- FAIL: TestTotalNegative\n"
    assert told(GO_PATTERN, other, go) == [HEADER, "failed: TestTotalNegative"]
