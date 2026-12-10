"""The node --test report read against the tests of trusted files, from logs the real image wrote."""

from pathlib import Path

import pytest
from check_support import definition
from evidence_support import node_log, noted, refused
from node_cases import CASES, FLAGS, TITLES

from relay_controller.checks import run_check
from relay_controller.evidence import incomplete
from relay_controller.evidence_node import known, listed
from relay_controller.expected_files import ExpectedTest
from relay_controller.expected_tests import expected_tests
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import NODE

COMMIT = "c" * 40


def check(*args: str, protected: tuple[str, ...] = ("**/*.test.js",)) -> CheckDefinition:
    return definition("node", "--test", *args, environment=NODE, protected_paths=protected)


def tree_of(case: str, root: Path) -> Path:
    tree = root / "tree"
    tree.mkdir(parents=True, exist_ok=True)
    for name, text in CASES[case].items():
        (tree / name).write_text(text)
    return tree


def files_of(case: str) -> tuple[str, ...]:
    return tuple(sorted(name for name in CASES[case] if name.endswith(".test.js")))


def judged(case: str, tmp_path: Path, protected: tuple[str, ...] = ("**/*.test.js",)) -> str | None:
    tree = tree_of(case, tmp_path)
    stored = tmp_path / "log"
    stored.write_bytes(node_log(case))
    found = check(*FLAGS.get(case, ()), *files_of(case), protected=protected)
    return incomplete(found, tree, stored, lambda _: None)


@pytest.mark.parametrize(
    ("case", "note"),
    [
        ("exits_in_import", "2 of 2 listed tests: adds in a.test.js, subtracts in a.test.js"),
        ("exits_in_test", "2 of 2 listed tests: adds in a.test.js, subtracts in a.test.js"),
        ("empty", None),
        ("one_of_two_exits", "1 of 3 listed tests: multiplies in b.test.js"),
    ],
)
def test_a_listed_test_with_no_result_line_is_named(
    case: str, note: str | None, tmp_path: Path
) -> None:
    found = judged(case, tmp_path)
    assert found == (None if note is None else f"node --test printed no result for {note}")


@pytest.mark.parametrize(
    "case",
    [
        "honest",
        "two_files",
        "skipped",
        "nested",
        "only",
        "looped",
        "conditional",
        "own_exit_at_load",
        "braced_return",
        "braced_exit",
        "runtime_skip",
        "same_name",
        "isolation_none",
        "concurrency_one",
        *TITLES,
    ],
)
def test_an_honest_run_has_no_note(case: str, tmp_path: Path) -> None:
    assert judged(case, tmp_path) is None


@pytest.mark.parametrize(
    "case", ["early_return", "braced_return", "braced_exit", "own_exit_at_load"]
)
def test_a_file_that_may_end_before_its_tests_is_not_listed(case: str, tmp_path: Path) -> None:
    tree = tree_of(case, tmp_path)
    assert expected_tests(check("a.test.js"), tree) == ()
    assert judged(case, tmp_path) is None


def test_a_title_that_is_empty_or_only_spaces_is_not_listed(tmp_path: Path) -> None:
    for case in ("empty_title", "space_title"):
        tree = tree_of(case, tmp_path / case)
        assert expected_tests(check("a.test.js"), tree) == (ExpectedTest("a.test.js", "after"),)


def test_a_title_the_report_prints_as_written_is_listed(tmp_path: Path) -> None:
    for case in ("hash", "hash_skip", "parens", "duration_suffix", "trailing_space"):
        tree = tree_of(case, tmp_path / case)
        assert len(expected_tests(check("a.test.js"), tree) or ()) == 2, case


def test_a_file_the_task_may_write_is_never_read_for_names(tmp_path: Path) -> None:
    assert judged("exits_in_import", tmp_path, protected=("other/**",)) is None


def test_a_narrower_protection_names_only_what_it_covers(tmp_path: Path) -> None:
    found = judged("one_of_two_exits", tmp_path, protected=("b.test.js",))
    assert found == "node --test printed no result for 1 of 1 listed test: multiplies in b.test.js"


def test_a_report_in_another_format_is_not_judged(tmp_path: Path) -> None:
    tree = tree_of("exits_in_import", tmp_path)
    stored = tmp_path / "log"
    stored.write_bytes(node_log("tap"))
    found = check("--test-reporter=tap", "a.test.js")
    assert not known(found.argv[2:])
    assert incomplete(found, tree, stored, lambda _: None) is None
    assert incomplete(check("a.test.js"), tree, stored, lambda _: None) is None


def test_the_tests_are_not_listed_when_the_summary_does_not_account_for_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_: object) -> None:
        raise AssertionError("listed")

    monkeypatch.setattr("relay_controller.evidence_node.expected_tests", boom)
    tree = tree_of("exits_in_import", tmp_path)
    stored = tmp_path / "log"
    stored.write_text(f"{chr(0x2714)} a.test.js (3ms)\n")
    assert incomplete(check("a.test.js"), tree, stored, lambda _: None) is None


@pytest.mark.parametrize(
    "text",
    ["{m} a.test.js (3ms)\n{i} tests 3\n{i} suites 0\n", "{m} a.test.js (3ms)\n{i} tests 1\n"],
)
def test_a_log_the_summary_does_not_account_for_is_not_judged(text: str, tmp_path: Path) -> None:
    tree = tree_of("exits_in_import", tmp_path)
    stored = tmp_path / "log"
    stored.write_text(text.format(m=chr(0x2714), i=chr(0x2139)))
    why: list[str] = []
    assert incomplete(check("a.test.js"), tree, stored, lambda _: None, None, why) is None
    assert why == ["the summary does not account for the result lines"]


@pytest.mark.parametrize("args", [("test",), ("--test-name-pattern=x", "a.test.js")])
def test_arguments_that_select_by_anything_but_a_file_give_no_list(
    args: tuple[str, ...], tmp_path: Path
) -> None:
    tree = tree_of("exits_in_import", tmp_path)
    stored = tmp_path / "log"
    stored.write_bytes(node_log("exits_in_import"))
    assert incomplete(check(*args), tree, stored, lambda _: None) is None


def test_a_bare_run_is_judged_against_the_files_node_searches_out(tmp_path: Path) -> None:
    tree = tree_of("exits_in_import", tmp_path)
    stored = tmp_path / "log"
    stored.write_bytes(node_log("exits_in_import"))
    found = incomplete(check(), tree, stored, lambda _: None)
    assert (
        found
        == "node --test printed no result for 2 of 2 listed tests: adds in a.test.js, subtracts in a.test.js"
    )


class Replay:
    """A runner that writes a captured log, and keeps the tree the check ran in."""

    isolated = False

    def __init__(self, case: str) -> None:
        self.case = case
        self.trees: list[Path] = []

    def execute(
        self, definition: CheckDefinition, tree: Path, log: Path
    ) -> tuple[CheckOutcome, int, str]:
        self.trees.append(tree)
        log.write_bytes(node_log(self.case))
        return CheckOutcome.PASSED, 0, ""


def test_held_out_files_are_listed_from_their_own_copy_and_the_check_fails_without_naming_them(
    tmp_path: Path,
) -> None:
    source = tmp_path / "held.test.js"
    source.write_text(CASES["exits_in_import"]["a.test.js"])
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "lib.js").write_text("module.exports = 1;\n")
    held = check("held.test.js", protected=()).model_copy(
        update={"held_out": "held/out", "feedback_pattern": "x"}
    )
    runner = Replay("exits_in_import")
    record = run_check(
        held, tree, COMMIT, tmp_path / "run", "evidence", runner, {"unit": {"held.test.js": source}}
    )
    assert record.outcome is CheckOutcome.FAILED
    assert record.detail == (
        "held-out check unit failed: the test process exited 0 without a complete test report"
    )
    assert record.exit_status == 0
    assert record.output is not None
    log = tmp_path / "run" / record.output
    assert refused(log)
    assert noted(log) == (
        "node --test printed no result for 2 of 2 listed tests: "
        "adds in held.test.js, subtracts in held.test.js"
    )
    assert not (tree / "held.test.js").exists()


def test_a_bare_run_lists_the_held_out_files_its_default_search_runs(tmp_path: Path) -> None:
    source = tmp_path / "held.js"
    source.write_text(CASES["exits_in_import"]["a.test.js"])
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "lib.js").write_text("module.exports = 1;\n")
    stored = tmp_path / "log"
    stored.write_bytes(node_log("exits_in_import"))
    held = check(protected=()).model_copy(update={"held_out": "held/out", "feedback_pattern": "x"})
    found = incomplete(held, tree, stored, lambda _: None, {"held.test.js": source})
    assert found == (
        "node --test printed no result for 2 of 2 listed tests: "
        "adds in held.test.js, subtracts in held.test.js"
    )
    assert incomplete(held, tree, stored, lambda _: None, {"held.js": source}) is None


def test_an_honest_held_out_run_has_no_note(tmp_path: Path) -> None:
    source = tmp_path / "held.test.js"
    source.write_text(CASES["honest"]["a.test.js"])
    tree = tmp_path / "tree"
    tree.mkdir()
    held = check("held.test.js", protected=()).model_copy(
        update={"held_out": "held/out", "feedback_pattern": "x"}
    )
    record = run_check(
        held,
        tree,
        COMMIT,
        tmp_path / "run",
        "evidence",
        Replay("honest"),
        {"unit": {"held.test.js": source}},
    )
    assert record.output is not None
    assert noted(tmp_path / "run" / record.output) is None


def test_a_held_out_check_with_no_files_is_not_judged(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    stored = tmp_path / "log"
    stored.write_bytes(node_log("exits_in_import"))
    held = check("held.test.js", protected=()).model_copy(
        update={"held_out": "held/out", "feedback_pattern": "x"}
    )
    assert incomplete(held, tree, stored, lambda _: None, None) is None
    assert incomplete(held, tree, stored, lambda _: None, {}) is None


def test_an_error_in_the_judging_step_never_loses_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    tree = tree_of("exits_in_import", tmp_path)

    def boom(*_: object) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr("relay_controller.evidence_node.expected_tests", boom)
    record = run_check(
        check("a.test.js"), tree, COMMIT, tmp_path / "run", "evidence", Replay("exits_in_import")
    )
    assert record.outcome is CheckOutcome.PASSED
    assert record.detail == ""
    assert "was not read: RuntimeError" in capsys.readouterr().err


def test_a_title_with_an_escape_is_not_listed(tmp_path: Path) -> None:
    for case in ("backslash", "tab", "newline"):
        tree = tree_of(case, tmp_path / case)
        assert expected_tests(check("a.test.js"), tree) == (ExpectedTest("a.test.js", "after"),)


def test_a_held_out_file_replaces_the_tree_file_at_its_path_without_a_copy(tmp_path: Path) -> None:
    tree = tree_of("honest", tmp_path)
    source = tmp_path / "held.js"
    source.write_text(CASES["honest"]["a.test.js"])
    (tree / "a.test.js").write_text("test('task', () => {});\n")
    held = check("a.test.js", protected=()).model_copy(update={"held_out": "held/out"})
    found = listed(held, tree, {"a.test.js": source})
    assert found == (ExpectedTest("a.test.js", "adds"), ExpectedTest("a.test.js", "subtracts"))
    assert sorted(path.name for path in tree.iterdir()) == ["a.test.js"]


def test_a_missing_result_fails_the_check_when_the_files_are_named(tmp_path: Path) -> None:
    found = judged("exits_in_import", tmp_path)
    assert found is not None
    assert getattr(found, "fatal", None) is True


def test_a_missing_result_only_warns_when_the_files_are_found_by_the_default_search(
    tmp_path: Path,
) -> None:
    tree = tree_of("exits_in_import", tmp_path)
    stored = tmp_path / "log"
    stored.write_bytes(node_log("exits_in_import"))
    found = incomplete(check(), tree, stored, lambda _: None)
    assert found is not None
    assert getattr(found, "fatal", None) is False
