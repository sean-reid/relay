"""The report relay-lean-test prints, read from logs the real runner wrote in the Lean image,
and the hook in run_check that fails a passed check without a complete one."""

from pathlib import Path

import pytest
from check_support import definition
from evidence_support import noted, refused

from relay_controller import evidence_lean
from relay_controller.check_result import Executed
from relay_controller.checks import run_check
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.environments import LEAN, LEAN_ENVIRONMENTS, SHELL
from relay_domain.tasks import CheckRecord

LOGS = Path(__file__).parent / "evidence_logs"
HONEST = (LOGS / "lean_honest.log").read_text()
EXITS = (LOGS / "lean_exits.log").read_text()
FILES = ["tests/Honest.lean"]


class Replaying:
    isolated = False

    def __init__(self, name: str, tail: str = "") -> None:
        self.name = name
        self.tail = tail
        self.runs: list[tuple[str, ...]] = []

    def execute(self, check: CheckDefinition, tree: Path, log: Path) -> Executed:
        self.runs.append(check.argv)
        log.write_bytes((LOGS / f"{self.name}.log").read_bytes() + self.tail.encode())
        return Executed(CheckOutcome.PASSED, 0, "")


CUT = "\n[relay: log cut after 1048576 bytes]\n"


def lean(*args: str) -> CheckDefinition:
    return definition("relay-lean-test", *args, environment=LEAN)


def test_a_finished_report_naming_the_files_is_complete() -> None:
    assert evidence_lean.incomplete(HONEST, FILES) is None


def test_a_report_the_run_did_not_finish_is_incomplete() -> None:
    note = evidence_lean.incomplete(EXITS, ["tests/Exits.lean"])
    assert note == "relay-lean-test passed with a report that is not finished"


def test_a_log_without_the_report_is_incomplete() -> None:
    assert evidence_lean.incomplete("running\n", FILES) == (
        "relay-lean-test passed without printing its report"
    )


def test_only_the_last_report_line_counts() -> None:
    assert evidence_lean.incomplete(EXITS + HONEST, FILES) is None
    assert evidence_lean.incomplete(HONEST + EXITS, FILES) is not None


def test_a_report_for_other_files_than_the_arguments_is_incomplete() -> None:
    assert "other files" in (evidence_lean.incomplete(HONEST, ["tests/Other.lean"]) or "")
    assert "other files" in (evidence_lean.incomplete(HONEST, [*FILES, "tests/Other.lean"]) or "")


@pytest.mark.parametrize(
    "line",
    [
        'relay-lean-test: {"finished": true, "files": {"tests/Honest.lean": []}}',
        'relay-lean-test: {"finished": true, "files": {"tests/Honest.lean": '
        '[{"name": "a", "passed": false}]}}',
        'relay-lean-test: {"finished": "yes", "files": {"tests/Honest.lean": '
        '[{"name": "a", "passed": true}]}}',
        'relay-lean-test: {"files": {}}',
        "relay-lean-test: not json",
        'relay-lean-test: {"finished": true, "files": []}',
    ],
)
def test_a_report_with_no_test_a_failed_test_or_a_shape_that_is_not_the_runners_is_incomplete(
    line: str,
) -> None:
    assert evidence_lean.incomplete(line + "\n", FILES) is not None


def test_the_files_are_what_follows_the_root_option() -> None:
    assert evidence_lean.named(("-R", "src", "a.lean", "b.lean")) == ["a.lean", "b.lean"]
    assert evidence_lean.named(("a.lean",)) == ["a.lean"]
    assert evidence_lean.named(()) is None
    assert evidence_lean.named(("--help", "a.lean")) is None


def test_the_runner_is_only_the_one_started_directly_in_the_lean_environment() -> None:
    assert evidence_lean.arguments(lean("a.lean")) == ("a.lean",)
    assert evidence_lean.arguments(definition("relay-lean-test", "a.lean")) is None
    assert (
        evidence_lean.arguments(definition("sh", "-c", "relay-lean-test a", environment=LEAN))
        is None
    )
    assert evidence_lean.arguments(definition("lean", "a.lean", environment=LEAN)) is None
    assert definition("relay-lean-test", environment=SHELL).environment == SHELL


def ran(
    check: CheckDefinition, name: str, tmp_path: Path, tail: str = ""
) -> tuple[Replaying, CheckRecord, Path]:
    tree = tmp_path / "tree"
    tree.mkdir()
    runner = Replaying(name, tail)
    record = run_check(check, tree, "c" * 40, tmp_path / "run", "evidence", runner)
    assert record.output is not None
    return runner, record, tmp_path / "run" / record.output


def test_a_passed_check_with_a_finished_report_is_left_as_it_is(tmp_path: Path) -> None:
    runner, record, log = ran(lean(*FILES), "lean_honest", tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert runner.runs == [("relay-lean-test", *FILES)]
    assert log.read_bytes() == (LOGS / "lean_honest.log").read_bytes()
    assert noted(log) is None


def test_a_passed_check_whose_report_is_not_finished_fails_and_the_log_says_why(
    tmp_path: Path,
) -> None:
    runner, record, log = ran(lean("tests/Exits.lean"), "lean_exits", tmp_path)
    assert record.outcome is CheckOutcome.FAILED
    assert record.exit_status == 0
    assert runner.runs == [("relay-lean-test", "tests/Exits.lean")]
    assert refused(log)
    assert noted(log) == "relay-lean-test passed with a report that is not finished"
    assert record.detail == (
        "check unit failed: its test report is incomplete, relay-lean-test passed with a "
        "report that is not finished; code it runs may have exited 0 before the tests did"
    )


def test_a_passed_check_with_no_report_line_fails(tmp_path: Path) -> None:
    _, record, log = ran(lean(*FILES), "go_without_v", tmp_path)
    assert record.outcome is CheckOutcome.FAILED
    assert noted(log) == "relay-lean-test passed without printing its report"


def test_the_warn_mode_notes_the_report_and_keeps_the_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("RELAY_EVIDENCE", "warn")
    _, record, log = ran(lean("tests/Exits.lean"), "lean_exits", tmp_path)
    assert record.outcome is CheckOutcome.PASSED
    assert not refused(log)
    assert noted(log) == "relay-lean-test passed with a report that is not finished"


def test_a_check_that_is_not_the_runner_is_not_read(tmp_path: Path) -> None:
    _, record, _ = ran(definition("true", environment=LEAN), "lean_exits", tmp_path)
    assert record.outcome is CheckOutcome.PASSED


def test_a_log_cut_at_the_cap_fails_the_check_even_with_a_finished_report_before_the_cut(
    tmp_path: Path,
) -> None:
    _, record, log = ran(lean(*FILES), "lean_honest", tmp_path, CUT)
    assert record.outcome is CheckOutcome.FAILED
    assert noted(log) == "the log of relay-lean-test is missing or was cut"


@pytest.mark.parametrize("args", [("--help", "a.lean"), ("-R", "src")])
def test_arguments_the_reader_cannot_parse_fail_the_check(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    _, record, _ = ran(lean(*args), "lean_honest", tmp_path)
    assert record.outcome is CheckOutcome.FAILED


def test_the_files_are_keyed_as_the_runner_keys_them() -> None:
    assert evidence_lean.named(("./tests/../a.lean", "a.lean", "./b.lean")) == ["a.lean", "b.lean"]


def test_timing_lines_around_the_report_leave_the_last_report_line_in_charge() -> None:
    timing = (
        "relay-lean-test: timing compile Lib/Defs.lean 0.62s\n"
        "relay-lean-test: timing compile Honest.lean 1.20s\n"
        "relay-lean-test: timing total 1.90s\n"
    )
    assert evidence_lean.incomplete(timing + HONEST + timing, FILES) is None
    assert evidence_lean.incomplete(timing + EXITS + timing, FILES) is not None
    assert evidence_lean.incomplete(timing, FILES) == (
        "relay-lean-test passed without printing its report"
    )


FLAGGED = (
    'relay-lean-test: {"finished": true, "files": {}, "flagged": '
    '[{"path": "Lib/B.lean", "reason": "sorry"}, {"path": "Lib/A.lean", "reason": "axiom"}]}'
)


def line(listed: str) -> str:
    return 'relay-lean-test: {"finished": true, "files": {}, "flagged": ' + listed + "}"


def test_only_the_flagged_sources_the_attempt_touched_are_named() -> None:
    both = ("Lib/A.lean", "Lib/B.lean")
    assert evidence_lean.flagged(FLAGGED, both) == (
        "Lib/A.lean declares an axiom, Lib/B.lean uses sorry"
    )
    assert evidence_lean.flagged(FLAGGED, ("Lib/B.lean",)) == "Lib/B.lean uses sorry"
    assert evidence_lean.flagged(FLAGGED, ()) is None
    assert evidence_lean.flagged(FLAGGED, ("src/C.lean",)) is None


def test_the_forgery_and_instance_reasons_each_read_as_their_own_message() -> None:
    listed = '[{"path": "Lib/A.lean", "reason": "forgery"}, {"path": "Lib/B.lean", "reason": "instance"}]'
    both = ("Lib/A.lean", "Lib/B.lean")
    assert evidence_lean.flagged(line(listed), both) == (
        "Lib/A.lean hooks syntax it does not declare (a macro, elaborator or parser on a "
        "built-in or the test library's syntax) or declares a RelayTest name, "
        "Lib/B.lean declares an instance for a type it does not define"
    )
    assert evidence_lean.flagged(line(listed), ("Lib/C.lean",)) is None


def test_flagged_paths_are_placed_under_the_root_the_runner_was_given() -> None:
    assert (
        evidence_lean.flagged(FLAGGED, ("lean/Lib/B.lean",), "lean/")
        == "lean/Lib/B.lean uses sorry"
    )
    assert evidence_lean.flagged(FLAGGED, ("Lib/B.lean",), "lean") is None
    assert evidence_lean.root(["-R", "lean", "tests/A.lean"]) == "lean"
    assert evidence_lean.root(["tests/A.lean"]) == "."
    assert evidence_lean.flagged(FLAGGED, ("lean/Lib/B.lean",), "/work/lean") == (
        "lean/Lib/B.lean uses sorry"
    )
    assert evidence_lean.flagged(FLAGGED, ("Lib/B.lean",), "/work") == "Lib/B.lean uses sorry"
    for base in ("/abs", "/workshop", "..", "../up"):
        with pytest.raises(ValueError, match="flagged"):
            evidence_lean.flagged(FLAGGED, ("Lib/B.lean",), base)


@pytest.mark.parametrize("text", [HONEST, line('"x"'), line("null"), line("{}"), "no report"])
def test_a_report_without_a_list_of_flagged_sources_cannot_be_read(text: str) -> None:
    with pytest.raises(ValueError, match="flagged"):
        evidence_lean.flagged(text, ("Lib/A.lean",))


def test_a_malformed_item_is_skipped_and_an_unknown_reason_still_flags() -> None:
    listed = (
        '[1, {"path": 3}, {"path": "Lib/A.lean", "reason": ["x"]}, '
        '{"path": "Lib/B.lean", "reason": "new"}, {"reason": "sorry"}]'
    )
    both = ("Lib/A.lean", "Lib/B.lean")
    assert (
        evidence_lean.flagged(line(listed), both) == "Lib/A.lean is flagged, Lib/B.lean is flagged"
    )


def test_a_passed_check_whose_report_has_no_flagged_list_fails_once_flagged_sources_are_judged(
    tmp_path: Path,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    record = run_check(
        lean(*FILES),
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        Replaying("lean_honest"),
        touched=(),
    )
    assert record.outcome is CheckOutcome.FAILED
    assert "does not list the sources it flagged" in record.detail


@pytest.mark.parametrize("name", LEAN_ENVIRONMENTS)
def test_the_runner_is_recognised_in_every_lean_environment(name: str) -> None:
    check = definition("relay-lean-test", "tests/A.lean", environment=name)
    assert evidence_lean.arguments(check) == ("tests/A.lean",)
    assert evidence_lean.arguments(definition("relay-lean-test", environment=SHELL)) is None
