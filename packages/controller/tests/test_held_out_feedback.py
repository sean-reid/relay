"""Feedback on a failed held-out check names only what the controller read from the held-out files."""

import time
from pathlib import Path

import pytest
from check_support import definition

from relay_controller import held_out
from relay_controller.held_out_names import Declared, declared_names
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


@pytest.fixture
def go(tmp_path: Path) -> Declared:
    return names(tmp_path, ("go", "test", "./holdout"), GO, "holdout/api_test.go", GO_SOURCE)


@pytest.fixture
def pytest_names(tmp_path: Path) -> Declared:
    return names(
        tmp_path,
        ("pytest", "checks"),
        SHELL,
        "checks/test_x.py",
        PYTEST_SOURCE,
    )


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


def test_a_failing_go_test_is_shown_by_its_declared_name_in_log_order(go: Declared) -> None:
    log = (
        "=== RUN   TestShoutEmpty\n--- FAIL: TestShoutEmpty (0.00s)\n"
        "=== RUN   TestTotalEmpty\n--- FAIL: TestTotalEmpty (0.00s)\n"
        "    --- FAIL: TestTotalEmpty/sub (0.00s)\nFAIL\n"
    )
    assert told(GO_PATTERN, log, go) == [HEADER, "failed: TestShoutEmpty", "failed: TestTotalEmpty"]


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
        "failed: checks/test_x.py::test_beta",
        "failed: checks/test_x.py::TestGroup::test_gamma",
        "failed: checks/test_x.py::test_alpha",
    ]
    assert told(PYTEST_PATTERN, "FAILED checks/test_x.py::test_beta[1]\n", pytest_names) == [
        HEADER,
        "failed: checks/test_x.py::test_beta",
    ]


def test_a_failing_vitest_test_is_shown_by_its_file_and_its_nested_title(vitest: Declared) -> None:
    log = f"FAIL  {VITEST_FILE} > lib > subtracts\nFAIL  {VITEST_FILE} > lib > adds 5ms\n"
    assert told(VITEST_PATTERN, log, vitest) == [
        HEADER,
        f"failed: {VITEST_FILE} > lib > subtracts",
        f"failed: {VITEST_FILE} > lib > adds",
    ]


def test_a_failing_rust_test_is_shown_by_its_declared_name(rust: Declared) -> None:
    log = "test total_counts_negatives ... FAILED\ntest total_of_nothing ... FAILED\n"
    assert told(RUST_PATTERN, log, rust) == [
        HEADER,
        "failed: total_counts_negatives",
        "failed: total_of_nothing",
    ]


def test_source_lines_printed_in_the_shape_of_the_pattern_show_nothing(go: Declared) -> None:
    printed = "".join(f"--- FAIL: Test{line.encode().hex()}\n" for line in GO_SOURCE.splitlines())
    printed += "--- FAIL: Test secret and more\n--- FAIL: Testfunc\n"
    assert told(GO_PATTERN, printed, go) == [HEADER]


def test_a_name_with_hex_data_behind_it_shows_nothing(go: Declared) -> None:
    log = "--- FAIL: TestTotalEmpty6162\n--- FAIL: TestShoutEmpty_00ff\n--- FAIL: TestTotalNegativeé\n"
    assert told(GO_PATTERN, log, go) == [HEADER]


def test_a_declared_name_glued_to_other_text_is_not_a_whole_name(
    pytest_names: Declared,
) -> None:
    log = (
        "FAILED checks/test_x.py::test_alphabet\n"
        "FAILED checks/test_x.py::xtest_alpha\n"
        "FAILED checks/test_x.py::test_alpha1\n"
    )
    pattern = r"FAILED checks/test_x\.py::\w+"
    assert told(pattern, log, pytest_names) == [HEADER]


def test_a_name_followed_by_a_separator_shows_only_the_declared_name(go: Declared) -> None:
    log = "--- FAIL: TestTotalEmpty/68656c6c6f (0.00s)\n--- FAIL: TestShoutEmpty-secret\n"
    assert told(GO_PATTERN, log, go) == [HEADER, "failed: TestTotalEmpty", "failed: TestShoutEmpty"]


def test_a_longer_declared_name_wins_over_a_declared_prefix(tmp_path: Path) -> None:
    source = (
        'package p\nimport "testing"\nfunc TestA(t *testing.T) {}\nfunc TestAB(t *testing.T) {}\n'
    )
    declared = names(tmp_path, ("go", "test", "./p"), GO, "p/a_test.go", source)
    assert told(GO_PATTERN, "--- FAIL: TestAB\n--- FAIL: TestA (1s)\n", declared) == [
        HEADER,
        "failed: TestAB",
        "failed: TestA",
    ]


def test_the_file_decides_when_a_test_is_named_like_its_file(tmp_path: Path) -> None:
    source = "def test_x(): pass\ndef test_real(): pass\n"
    declared = names(tmp_path, ("pytest", "checks"), SHELL, "checks/test_x.py", source)
    log = "FAILED checks/test_x.py::test_real - assert 0\n"
    assert told(r"FAILED \S+", log, declared) == [HEADER, "failed: checks/test_x.py::test_real"]


def test_thousands_of_matches_cost_one_line_per_declared_name_and_a_count(go: Declared) -> None:
    log = "".join(f"--- FAIL: Test{n}\n" for n in range(5000))
    log += "--- FAIL: TestShoutEmpty\n" * 3000 + "--- FAIL: TestTotalEmpty\n"
    started = time.monotonic()
    text = told(GO_PATTERN, log, go)
    assert text == [HEADER, "failed: TestShoutEmpty", "failed: TestTotalEmpty"]
    assert time.monotonic() - started < 5


def test_more_than_twenty_failing_declared_names_are_counted(tmp_path: Path) -> None:
    source = 'package p\nimport "testing"\n' + "".join(
        f"func TestN{n}(t *testing.T) {{}}\n" for n in range(25)
    )
    declared = names(tmp_path, ("go", "test", "./p"), GO, "p/a_test.go", source)
    log = "".join(f"--- FAIL: TestN{n}\n" for n in range(25))
    lines = told(GO_PATTERN, log, declared)
    assert lines[1:21] == [f"failed: TestN{n}" for n in range(20)]
    assert lines[21:] == ["and 5 more not shown"]


def test_a_very_long_line_cannot_carry_a_name_past_the_line_cap(go: Declared) -> None:
    log = "--- FAIL: Test" + "a" * 100_000 + " TestTotalEmpty\n"
    assert told(r"--- FAIL: .+", log, go) == [HEADER]
    short = "--- FAIL: " + "x" * 3000 + " TestTotalEmpty\n"
    assert told(r"--- FAIL: .+", short, go) == [HEADER, "failed: TestTotalEmpty"]


def test_text_the_process_printed_never_reaches_the_worker(go: Declared) -> None:
    secret = "wanted-secret-value"
    log = f"--- FAIL: TestTotalEmpty {secret}\nTestShoutEmpty {secret}\n{secret}\n"
    text = held_out.limited_feedback("held", r"^.+$", log.encode(), go)
    assert secret not in text
    assert text.split("\n") == [HEADER, "failed: TestTotalEmpty", "failed: TestShoutEmpty"]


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
        "failed: TestShoutEmpty",
        "failed: TestTotalEmpty",
    ]
    other = "--- FAIL: TestTotalNegative\n"
    assert told(GO_PATTERN, other, go) == [HEADER, "failed: TestTotalNegative"]
