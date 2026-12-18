"""A Lean held-out check names its failed tests from the held-out file's `test` declarations."""

import json
import sys
from pathlib import Path

import pytest
from check_support import definition

sys.path.insert(0, str(Path(__file__).parents[3] / "images" / "lean" / "relay-lean"))

import run_tests

from relay_controller import held_out
from relay_controller.expected_lean import names_in
from relay_controller.held_out_names import Declared, declared_names
from relay_domain.environments import LEAN, LEAN_CORE, SHELL

PATTERN = r'(?<=^relay-lean-test: test fail )"(?:[^"\\]|\\.)*"'
HEADER = "held-out check held failed"
LANDING = "tests/Held.lean"
SOURCE = r"""import RelayTest
import Project.Basic

open RelayTest

-- test "commented out" := pure ()
/- test "also commented" := pure ()
   /- nested -/ test "still commented" := pure () -/

test "doubles" := do
  expectEq (double 2) 4

namespace Extra
test "doubles again" := expectEq (double 3) 6
test "says \"hi\" to Ünï" := pure ()
test "state" in MetaM := pure ()
end Extra

def note : String := "test \"inside a string\" := 1"
test "ends with a gap \
      line" := pure ()
"""


def report(*tests: tuple[str, bool]) -> str:
    """What relay-lean-test prints for one file: a line for each test, then the report."""
    files = {LANDING: [{"name": name, "passed": passed} for name, passed in tests]}
    lines = run_tests.lines_of_tests(files)
    return "\n".join([*lines, "relay-lean-test: " + json.dumps({"finished": True, "files": files})])


@pytest.fixture
def lean(tmp_path: Path) -> Declared:
    stored = tmp_path / "stored"
    stored.write_text(SOURCE)
    found = declared_names(
        definition("relay-lean-test", LANDING, environment=LEAN), {LANDING: stored}
    )
    assert found is not None
    return found


def told(log: str, declared: Declared | None, held: frozenset[str] = frozenset()) -> list[str]:
    return held_out.limited_feedback("held", PATTERN, log.encode(), declared, held).split("\n")


def test_the_declared_names_are_read_in_order_whatever_the_comments_and_strings_hold() -> None:
    assert names_in(SOURCE) == [
        "doubles",
        "doubles again",
        'says "hi" to Ünï',
        "state",
        "ends with a gap line",
    ]


def test_a_newline_in_a_name_is_read_as_the_runner_records_it() -> None:
    assert names_in('test "a\\nb" := pure ()\n') == ["a b"]


def test_a_test_that_is_not_a_declaration_is_not_a_name() -> None:
    source = (
        'def mytest := 1\nx.test "a" := 2\ntest "b" 3\ntest "c" := pure ()\ntest "bad\\q" := 1\n'
    )
    assert names_in(source) == ["c"]


def test_the_failed_tests_of_the_report_are_shown_by_name(lean: Declared) -> None:
    log = report(("doubles", True), ("doubles again", False), ("state", False))
    assert told(log, lean) == [HEADER, "failed: doubles again", "failed: state"]


def test_a_name_with_quotes_and_other_characters_is_found_as_the_report_encodes_it(
    lean: Declared,
) -> None:
    log = report(('says "hi" to Ünï', False), ("doubles", True))
    assert '\\"hi\\"' in log
    assert told(log, lean) == [HEADER, 'failed: says "hi" to Ünï']


def test_a_name_with_a_line_break_is_found_as_recorded(lean: Declared) -> None:
    assert told(report(("ends with a gap line", False)), lean)[1:] == [
        "failed: ends with a gap line"
    ]


def test_a_match_that_names_no_declared_test_is_only_counted(lean: Declared) -> None:
    log = report(("invented by the worker", False), ("doubles", False))
    assert told(log, lean) == [
        HEADER,
        "failed: doubles",
        "and 1 other match not tied to a test name",
    ]


def test_a_declared_name_the_pattern_does_not_match_is_not_shown(lean: Declared) -> None:
    log = report(("doubles", True), ("state", True))
    assert told(log, lean) == [HEADER]


def test_a_shown_line_that_holds_a_held_out_line_is_dropped(lean: Declared) -> None:
    log = report(("doubles", False), ("state", False))
    held = frozenset({"failed: doubles"})
    assert told(log, lean, held) == [HEADER, "failed: state"]


def test_a_lean_check_without_a_declared_name_reads_none(tmp_path: Path) -> None:
    stored = tmp_path / "stored"
    stored.write_text("def x := 1\n")
    found = declared_names(
        definition("relay-lean-test", LANDING, environment=LEAN_CORE), {LANDING: stored}
    )
    assert found is None


def test_a_lean_file_is_read_only_for_the_lean_runner(tmp_path: Path) -> None:
    stored = tmp_path / "stored"
    stored.write_text(SOURCE)
    other = definition("sh", "-c", "relay-lean-test tests/Held.lean", environment=LEAN)
    assert declared_names(other, {LANDING: stored}) is None
    shell = definition("relay-lean-test", LANDING, environment=SHELL)
    assert declared_names(shell, {LANDING: stored}) is None
    assert told(report(("doubles", False)), None)[1:] == ["no test name could be read"]


def test_a_late_failure_among_a_hundred_tests_is_still_named(tmp_path: Path) -> None:
    names = [f"case number {n:03d}" for n in range(100)]
    source = "".join(f'test "{name}" := pure ()\n' for name in names)
    stored = tmp_path / "stored"
    stored.write_text(source)
    declared = declared_names(
        definition("relay-lean-test", LANDING, environment=LEAN), {LANDING: stored}
    )
    log = report(*((name, name != names[97]) for name in names))
    assert len(log.splitlines()[-1]) > held_out.MAX_LINE_CHARS
    assert told(log, declared) == [HEADER, "failed: case number 097"]


def test_a_test_named_like_the_report_is_shown_only_when_it_fails(tmp_path: Path) -> None:
    stored = tmp_path / "stored"
    stored.write_text('test "name" := pure ()\ntest "fail" := pure ()\ntest "b" := pure ()\n')
    declared = declared_names(
        definition("relay-lean-test", LANDING, environment=LEAN), {LANDING: stored}
    )
    assert told(report(("name", True), ("fail", True), ("b", False)), declared) == [
        HEADER,
        "failed: b",
    ]
    assert told(report(("name", False), ("b", True)), declared)[1:] == ["failed: name"]


def test_a_character_literal_and_an_interpolated_string_do_not_hide_a_test() -> None:
    source = (
        "def q := '\"'\ndef e := '\\''\ndef x' := 1\n"
        'def s := s!"a {f "x"} {"}"} b"\n'
        'test "after" := pure ()\n'
        "-- '\n"
        'test "last" := pure ()\n'
    )
    assert names_in(source) == ["after", "last"]
