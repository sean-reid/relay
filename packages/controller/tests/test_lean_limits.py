"""What the compile-limit reader refuses, and what it must leave alone."""

from pathlib import Path

import pytest
from lean_desync import HIDING

from relay_controller.lean_limits import CEILINGS, refusal

BEAT = CEILINGS["maxHeartbeats"]
DEPTH = CEILINGS["maxRecDepth"]
SIZE = CEILINGS["synthInstance.maxSize"]


@pytest.mark.parametrize(
    "text",
    [
        "set_option maxHeartbeats 400000 in\ntheorem t : True := trivial",
        f"set_option maxHeartbeats {BEAT} in\ntheorem t : True := trivial",
        "set_option maxHeartbeats 0 in\ntheorem t : True := trivial",
        "set_option maxRecDepth 100000 in\ntheorem t : True := trivial",
        "set_option synthInstance.maxSize 1000000\ntheorem t : True := trivial",
        "theorem t : True := by\n  set_option maxRecDepth 50000 in\n  trivial",
        "set_option pp.all true\nset_option linter.unusedVariables false in\ndef x := 1",
        "-- set_option maxHeartbeats 99999999 in\ndef x := 1",
        "/- set_option maxRecDepth 99999999 -/\ndef x := 1",
        "/- a /- b -/ set_option maxRecDepth 99999999 -/\ndef x := 1",
        'def s := "set_option maxHeartbeats 99999999 in"',
        'def s := r#"set_option maxHeartbeats 99999999"#',
        "def maxSize := 3",
        'def s := s!"set_option maxHeartbeats 99999999 {1 + 1} in"',
        'def s := s!"\\{set_option maxHeartbeats 99999999 in 1}"',
        'def s := s!"{ "set_option maxHeartbeats 99999999" }"',
        "/- set_option maxHeartbeats 99999999 in -/ def «a.b» := 1",
        "/--/\nset_option maxHeartbeats 99999999 in\n-/\ndef x := 1",
        "/- /--/ -/\nset_option maxRecDepth 100 in\ndef x := 1",
        "def set_options := 3",
    ],
)
def test_options_within_the_ceilings_and_text_that_only_looks_like_one_pass(text: str) -> None:
    assert refusal(text) is None


@pytest.mark.parametrize(
    ("text", "said"),
    [
        (
            f"set_option maxHeartbeats {BEAT + 1} in\ndef x := 1",
            f"sets maxHeartbeats to {BEAT + 1}",
        ),
        (
            "def x := 1\nset_option maxHeartbeats 99999999\ndef y := 2",
            "sets maxHeartbeats to 99999999",
        ),
        (
            "set_option synthInstance.maxHeartbeats 20000000 in x",
            "sets synthInstance.maxHeartbeats",
        ),
        (f"set_option maxRecDepth {DEPTH + 1} in x", f"above the limit of {DEPTH}"),
        (f"set_option synthInstance.maxSize {SIZE + 1} in x", f"above the limit of {SIZE}"),
        ("set_option «maxRecDepth» 9999999 in x", "sets maxRecDepth to 9999999"),
        ("set_option Lean.maxRecDepth 9999999 in x", "sets maxRecDepth to 9999999"),
        ("set_option maxRecDepth 0x7FFFFF in x", "sets maxRecDepth to 8388607"),
        ("set_option maxRecDepth 1_000_000 in x", "sets maxRecDepth to 1000000"),
        (
            "set_option maxHeartbeats 1e9 in x",
            "sets maxHeartbeats to something other than a number literal",
        ),
        ("def x := 1\n  set_option\n    maxHeartbeats\n    99999999 in\n  x", "99999999"),
        (
            'macro "big" : command => `(command| set_option maxHeartbeats 99999999 in def a := 1)',
            "sets maxHeartbeats to 99999999",
        ),
        (
            'elab "big" : command => do\n  let o := Lean.maxHeartbeats.set {} 0',
            "names maxHeartbeats on line 2 outside a set_option; use set_option maxHeartbeats N in with N at or below 10000000",
        ),
        (
            "open Lean in\ndef o : Name := `maxRecDepth",
            "names maxRecDepth on line 2 outside a set_option; use set_option maxRecDepth N in with N at or below 200000",
        ),
        (
            'def s := "x"\ndef t := synthInstance 3',
            "names synthInstance on line 2 outside a set_option; use set_option synthInstance.maxHeartbeats N in",
        ),
    ],
)
def test_an_option_above_its_ceiling_or_set_another_way_is_refused(text: str, said: str) -> None:
    found = refusal(text)
    assert found is not None
    assert said in found


def test_the_first_refusal_in_a_file_is_the_one_named() -> None:
    text = "set_option maxRecDepth 1 in x\nset_option maxHeartbeats 99999999 in y\n"
    assert refusal(text) == f"sets maxHeartbeats to 99999999, above the limit of {BEAT}"


def test_every_honest_fixture_passes() -> None:
    root = Path(__file__).parent
    files = list(root.glob("lean_candidates/*honest*.lean"))
    assert files
    assert [f.name for f in files if refusal(f.read_text(encoding="utf-8")) is not None] == []


@pytest.mark.parametrize("name", sorted(HIDING))
def test_a_file_that_hides_a_limit_from_a_careless_reader_is_still_refused(name: str) -> None:
    found = refusal(HIDING[name])
    assert found is not None
    assert "maxRecDepth" in found


@pytest.mark.parametrize("value", ["$n", "(10^9)", "n", "true", '"5"', "1e9", "", "-1"])
def test_a_value_that_is_not_a_number_literal_is_refused(value: str) -> None:
    found = refusal(f"def a := 1\nset_option maxRecDepth {value} in\ndef b := 2\n")
    assert found == "sets maxRecDepth to something other than a number literal"


def test_a_name_outside_a_set_option_is_refused_with_its_line_and_what_to_write() -> None:
    found = refusal("def a := 1\n\n  def o := `maxRecDepth\n")
    assert found == (
        "names maxRecDepth on line 3 outside a set_option; "
        "use set_option maxRecDepth N in with N at or below 200000"
    )
