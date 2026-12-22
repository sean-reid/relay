"""Feedback on a failed held-out check names only what the controller read from the held-out files."""

import time
from pathlib import Path

import pytest
from check_support import definition

from relay_controller import feedback, held_out
from relay_controller.held_out_names import Declared, declared_names
from relay_controller.worker import Feedback
from relay_domain.environments import GO, NODE, NODE_BROWSER, RUST, SHELL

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
PLAYWRIGHT_SOURCE = (
    'import { expect, test } from "@playwright/test";\n'
    'test("opens the page", async ({ page }) => {});\n'
    'test.describe("cart", () => {\n  test("starts empty", async ({ page }) => {});\n});\n'
)
PLAYWRIGHT_FILE = "tests/held/cart.spec.js"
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


def told(
    pattern: str | None,
    log: str,
    declared: Declared | None,
    held: frozenset[str] = frozenset(),
) -> list[str]:
    text = held_out.limited_feedback("held", pattern, log.encode(), declared, held)
    return text.split("\n")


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


def test_a_failing_playwright_test_is_shown_by_its_file_and_its_describe_titles(
    tmp_path: Path,
) -> None:
    declared = names(
        tmp_path,
        ("npx", "playwright", "test", PLAYWRIGHT_FILE),
        NODE_BROWSER,
        PLAYWRIGHT_FILE,
        PLAYWRIGHT_SOURCE,
    )
    log = (
        f"  1) [chromium] \u203a {PLAYWRIGHT_FILE}:4:3 \u203a cart \u203a starts empty \u2500\u2500\n"
        f"  2) [chromium] \u203a {PLAYWRIGHT_FILE}:2:1 \u203a opens the page \u2500\u2500\n"
    )
    pattern = r"\d+\) \[chromium\] \u203a \S+ \u203a [^\u2500]+"
    assert told(pattern, log, declared) == [
        HEADER,
        f"failed: {PLAYWRIGHT_FILE} \u203a opens the page",
        f"failed: {PLAYWRIGHT_FILE} \u203a cart \u203a starts empty",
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
    assert lines[1:] == ["and 6 other matches not tied to a test name"]


def test_a_name_with_hex_data_behind_it_shows_nothing(go: Declared) -> None:
    log = "--- FAIL: TestTotalEmpty6162\n--- FAIL: TestShoutEmpty_00ff\n--- FAIL: TestTotalNegativeé\n"
    assert told(GO_PATTERN, log, go) == [
        HEADER,
        "and 3 other matches not tied to a test name",
    ]


def test_a_declared_name_glued_to_other_text_is_not_a_whole_name(pytest_names: Declared) -> None:
    log = (
        "FAILED checks/test_x.py::test_alphabet\n"
        "FAILED checks/test_x.py::xtest_alpha\n"
        "FAILED checks/test_x.py::test_alpha1\n"
    )
    assert told(r"FAILED checks/test_x\.py::\w+", log, pytest_names) == [
        HEADER,
        "and 3 other matches not tied to a test name",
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
        "and 1 other match not tied to a test name",
    ]


def test_a_pattern_that_stops_inside_a_failing_name_shows_that_name_and_not_its_prefix_go(
    tmp_path: Path,
) -> None:
    declared = go_names(tmp_path, "TestTotal", "TestTotalEmpty")
    log = "--- FAIL: TestTotalEmpty (0.00s)\n"
    assert told(r"^--- FAIL: Test[A-Z][a-z]+", log, declared) == [HEADER, "failed: TestTotalEmpty"]
    assert told(r"^--- FAIL: Test[A-Z][a-z]+", log, go_names(tmp_path, "TestTotal")) == [
        HEADER,
        "and 1 other match not tied to a test name",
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
        "and 1 other match not tied to a test name",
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
        "and 2 other matches not tied to a test name",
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
        "and 1 other match not tied to a test name",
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
        "and 1 other match not tied to a test name",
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
    assert told(GO_PATTERN, few, go)[1:] == ["and 3 other matches not tied to a test name"]
    some = "".join(f"--- FAIL: Testx{n}\n" for n in range(20))
    assert told(GO_PATTERN, some, go)[1:] == ["and 20 other matches not tied to a test name"]
    many = "".join(f"--- FAIL: Testx{n}\n" for n in range(21))
    most = "".join(f"--- FAIL: Testx{n}\n" for n in range(900))
    assert told(GO_PATTERN, many, go) == told(GO_PATTERN, most, go)
    assert told(GO_PATTERN, many, go)[1:] == [
        "and more than 20 other matches not tied to a test name"
    ]


def test_a_named_match_and_a_nameless_one_each_get_their_line(go: Declared) -> None:
    log = "--- FAIL: TestShoutEmpty\n--- FAIL: Testother\n"
    assert told(GO_PATTERN, log, go) == [
        HEADER,
        "failed: TestShoutEmpty",
        "and 1 other match not tied to a test name",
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
        "and more than 20 other matches not tied to a test name",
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
        "and 1 other match not tied to a test name",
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
        "and 1 other match not tied to a test name",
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
        "and 1 other match not tied to a test name",
    ]


def test_a_pattern_that_backtracks_without_end_shows_no_name(
    go: Declared, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(held_out, "MATCH_TIMEOUT_SECONDS", 1)
    log = "a" * 40 + "!\n--- FAIL: TestTotalEmpty\n"
    assert told(r"(a+)+$", log, go) == [HEADER]


def test_without_names_the_worker_is_told_none_could_be_read_and_sees_no_output() -> None:
    log = "--- FAIL: Whatever 6162\nbad-1\n"
    assert told(r"^--- FAIL: \w+ \w+", log, None) == [HEADER, "no test name could be read"]
    assert told(None, log, None) == [HEADER]


def test_a_shown_line_holding_a_line_of_a_held_out_file_is_dropped(go: Declared) -> None:
    log = "--- FAIL: TestTotalEmpty\n--- FAIL: TestShoutEmpty\n"
    held = frozenset({"TestShoutEmpty"})
    assert told(GO_PATTERN, log, go, held) == [HEADER, "failed: TestTotalEmpty"]


def test_hostile_code_can_still_choose_which_declared_names_to_list(go: Declared) -> None:
    chosen = "--- FAIL: TestShoutEmpty\n--- FAIL: TestTotalEmpty\n"
    assert told(GO_PATTERN, chosen, go) == [
        HEADER,
        "failed: TestTotalEmpty",
        "failed: TestShoutEmpty",
    ]
    other = "--- FAIL: TestTotalNegative\n"
    assert told(GO_PATTERN, other, go) == [HEADER, "failed: TestTotalNegative"]


def vitest_file(root: Path, source: str) -> Declared:
    return names(root, ("npx", "vitest", "run"), NODE, VITEST_FILE, source)


def test_a_title_with_a_dollar_sign_is_a_table_only_when_it_comes_from_each(
    tmp_path: Path,
) -> None:
    declared = vitest_file(tmp_path, "import { it } from 'vitest';\nit('costs $5', () => {});\n")
    assert told(VITEST_PATTERN, f"FAIL  {VITEST_FILE} > costs $5\n", declared) == [
        HEADER,
        f"failed: {VITEST_FILE} > costs $5",
    ]
    assert told(VITEST_PATTERN, f"FAIL  {VITEST_FILE} > costs 7\n", declared) == [
        HEADER,
        "and 1 other match not tied to a test name",
    ]


def test_a_table_title_with_little_of_its_own_is_found_only_by_its_file_and_last(
    tmp_path: Path,
) -> None:
    source = (
        "import { it } from 'vitest';\nit.each([1])('%s %s', () => {});\nit('plain', () => {});\n"
    )
    declared = vitest_file(tmp_path, source)
    log = (
        f"FAIL  other.test.ts > one two\nFAIL  {VITEST_FILE} > plain\n"
        f"FAIL  {VITEST_FILE} > one two\nFAIL  one two\n"
    )
    assert told(VITEST_PATTERN, log, declared) == [
        HEADER,
        f"failed: {VITEST_FILE} > %s %s",
        f"failed: {VITEST_FILE} > plain",
        "and 1 other match not tied to a test name",
    ]
    only = told(VITEST_PATTERN, f"FAIL  {VITEST_FILE} > plain\n", declared)
    assert only == [HEADER, f"failed: {VITEST_FILE} > plain"]


def test_a_stronger_template_wins_over_a_weak_one_for_the_same_line(tmp_path: Path) -> None:
    source = (
        "import { it } from 'vitest';\n"
        "it.each([1])('%s %s', () => {});\n"
        "it.each([1])('adds %i and %i', () => {});\n"
    )
    declared = vitest_file(tmp_path, source)
    log = f"FAIL  {VITEST_FILE} > adds 1 and 2\n"
    assert told(VITEST_PATTERN, log, declared) == [
        HEADER,
        f"failed: {VITEST_FILE} > adds %i and %i",
    ]


def test_a_title_for_node_test_is_never_a_template(tmp_path: Path) -> None:
    source = "import { test } from 'node:test';\ntest.each([1])('sums %s', () => {});\n"
    declared = names(
        tmp_path, ("node", "--test", "test/held/h.node.ts"), NODE, "test/held/h.node.ts", source
    )
    cross = chr(0x2716)
    assert told(rf"{cross} .+", f"{cross} sums %s\n{cross} sums 1\n", declared) == [
        HEADER,
        "failed: sums %s",
        "and 1 other match not tied to a test name",
    ]


def test_double_percent_is_a_percent_sign_and_not_the_start_of_a_placeholder(
    tmp_path: Path,
) -> None:
    source = (
        "import { it } from 'vitest';\n"
        "it.each([1])('rate 50%%s ok', () => {});\n"
        "it.each([1])('half 50%% of %s', () => {});\n"
    )
    declared = vitest_file(tmp_path, source)
    log = (
        f"FAIL  {VITEST_FILE} > rate 50%s ok\nFAIL  {VITEST_FILE} > rate 50x ok\n"
        f"FAIL  {VITEST_FILE} > half 50% of cats\nFAIL  {VITEST_FILE} > half 50x of cats\n"
    )
    assert told(VITEST_PATTERN, log, declared) == [
        HEADER,
        f"failed: {VITEST_FILE} > rate 50%%s ok",
        f"failed: {VITEST_FILE} > half 50%% of %s",
        "and 2 other matches not tied to a test name",
    ]


def test_a_test_in_a_describe_table_is_a_table_title_too(tmp_path: Path) -> None:
    source = (
        "import { describe, it } from 'vitest';\n"
        "describe.each([1])('group %i', () => {\n  it('fails', () => {});\n});\n"
    )
    declared = vitest_file(tmp_path, source)
    log = f"FAIL  {VITEST_FILE} > group 7 > fails\n"
    assert told(VITEST_PATTERN, log, declared) == [
        HEADER,
        f"failed: {VITEST_FILE} > group %i > fails",
    ]


def test_a_rust_name_that_follows_a_module_path_is_another_test(tmp_path: Path) -> None:
    declared = names(
        tmp_path,
        ("cargo", "test"),
        RUST,
        "tests/h.rs",
        "#[test]\nfn total() {}\nmod inner {\n    #[test]\n    fn deep() {}\n}\n",
    )
    log = (
        "test other::total ... FAILED\ntest total ... FAILED\n"
        "test inner::deep ... FAILED\ntest x::inner::deep ... FAILED\n"
    )
    assert told(RUST_PATTERN, log, declared) == [
        HEADER,
        "failed: total",
        "failed: inner::deep",
        "and 2 other matches not tied to a test name",
    ]


def test_a_shown_line_fits_the_prompts_line_cap(tmp_path: Path) -> None:
    declared = go_names(tmp_path, "TestLong" + "x" * 400, "TestShort")
    log = f"--- FAIL: TestLong{'x' * 400}\n--- FAIL: TestShort\n"
    lines = told(r"^--- FAIL: \w+", log, declared)
    assert [len(line) for line in lines[1:]] == [feedback.FEEDBACK_LINE_CHARS, 17]
    entry = Feedback(attempt=1, check_id="held", lines=tuple(lines))
    assert feedback._bounded(entry).lines == entry.lines


@pytest.mark.parametrize(
    ("named", "tail"),
    [
        (17, []),
        (18, []),
        (19, ["and 2 more not shown"]),
        (21, ["and 4 more not shown"]),
    ],
)
def test_a_report_with_an_unnamed_match_stays_within_the_prompts_lines(
    tmp_path: Path, named: int, tail: list[str]
) -> None:
    declared = go_names(tmp_path, *(f"TestN{n:02d}" for n in range(30)))
    log = "".join(f"--- FAIL: TestN{n:02d}\n" for n in range(named)) + "--- FAIL: Testother\n"
    lines = told(GO_PATTERN, log, declared)
    shown = min(named, 18) if not tail else 17
    assert lines[1 : 1 + shown] == [f"failed: TestN{n:02d}" for n in range(shown)]
    assert lines[1 + shown :] == [*tail, "and 1 other match not tied to a test name"]
    assert len(lines) <= feedback.FEEDBACK_ENTRY_LINES
    entry = Feedback(attempt=1, check_id="held", lines=tuple(lines))
    assert feedback._bounded(entry).lines == entry.lines


def test_a_search_that_runs_out_of_time_says_so_and_keeps_what_it_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(held_out, "NAME_BUDGET_SECONDS", 1.0)
    tables = "".join(f"it.each([1])('x%s y%s z{n:03d}', () => {{}});\n" for n in range(200))
    declared = vitest_file(
        tmp_path, f"import {{ it }} from 'vitest';\nit('plain', () => {{}});\n{tables}"
    )
    heavy = "".join(f"{'x ' * 2040}{n}\n" for n in range(256))
    log = f"FAIL  {VITEST_FILE} > plain\n{heavy}"
    started = time.monotonic()
    lines = told(r"FAIL  .+|x .+", log, declared)
    assert time.monotonic() - started < 5
    assert lines[:2] == [HEADER, f"failed: {VITEST_FILE} > plain"]
    assert lines[-1] == held_out.PARTLY_READ
    assert len(lines) <= feedback.FEEDBACK_ENTRY_LINES


def test_the_worst_case_search_ends_near_its_budget_with_one_fixed_line(
    tmp_path: Path,
) -> None:
    tables = "".join(f"it.each([1])('x%s y%s z{n:03d}', () => {{}});\n" for n in range(200))
    declared = vitest_file(tmp_path, f"import {{ it }} from 'vitest';\n{tables}")
    log = "".join(f"{'x ' * 2040}{n}\n" for n in range(256))
    assert len(log) > (1 << 20) - 100_000
    started = time.monotonic()
    lines = told(r".+", log, declared)
    assert time.monotonic() - started < held_out.NAME_BUDGET_SECONDS + 3
    assert lines[0] == HEADER
    assert lines[-1] == held_out.PARTLY_READ
    assert len(lines) <= feedback.FEEDBACK_ENTRY_LINES


def test_the_bound_on_a_held_line_is_over_five_characters(tmp_path: Path) -> None:
    stored = tmp_path / "held.txt"
    stored.write_text("}\n  " + "x" * 5 + "  \n" + "y" * 6 + "\n\n")
    assert held_out.held_lines({"a": stored}) == frozenset({"y" * 6})


def test_only_the_failed_name_lines_are_dropped_not_the_canned_ones(go: Declared) -> None:
    log = "--- FAIL: TestTotalEmpty\n--- FAIL: TestShoutEmpty\n--- FAIL: Other\n"
    held = frozenset({"TestShoutEmpty", "no test name", "other match not tied"})
    shown = told(r"--- FAIL: \w+", log, go, held)
    assert shown == [HEADER, "failed: TestTotalEmpty", "and 1 other match not tied to a test name"]
    assert told(r"^--- FAIL: \w+", log, None, held) == [HEADER, "no test name could be read"]
