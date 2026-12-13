"""The file a statement is evaluated from and how the compiler's messages become results."""

import pytest

from relay_controller.vet_lean import doc_sentence, eval_text, read_eval, signature
from relay_domain.acceptance import StatementInstance
from relay_domain.vetting import InstanceResult, VettedStatement

STATEMENT = """import Mathlib

/-- The sum of the first
n odd numbers is n squared. -/
@[simp] theorem odd_sum (n : Nat) :
    (List.range n).foldl (fun acc i => acc + (2 * i + 1)) 0 = n * n := by
  sorry
"""
HEADS = [StatementInstance(args="5"), StatementInstance(args="0", expect=False)]
OUTPUT = """Trusted/Target.lean:5:15: warning: declaration uses `sorry`
relay-eval 0 true
Trusted/Target.lean:13:7: error(lean.synthInstanceFailed): failed to synthesize instance of type class
  Decidable (∀ (f : Nat → Nat), f 0 = f 0)

Hint: Type class instance resolution failures can be inspected with the `set_option trace.Meta.synthInstance true` command.
"""


def test_the_doc_comment_above_the_theorem_is_its_source_on_one_line() -> None:
    assert doc_sentence(STATEMENT, "odd_sum") == "The sum of the first n odd numbers is n squared."
    assert doc_sentence(STATEMENT, "Foo.odd_sum") == doc_sentence(STATEMENT, "odd_sum")


def test_a_theorem_with_no_doc_comment_has_no_source() -> None:
    assert doc_sentence("theorem t : True := by\n  sorry\n", "t") is None
    assert doc_sentence("/-- Another. -/\ntheorem u : True := by\n  sorry\n", "t") is None


def test_the_signature_runs_from_the_keyword_to_the_proof() -> None:
    assert signature(STATEMENT, "odd_sum") == (
        "theorem odd_sum (n : Nat) : (List.range n).foldl (fun acc i => acc + (2 * i + 1)) 0 = n * n"
    )


def test_each_instance_is_one_line_after_the_statement_and_the_first_is_found() -> None:
    text, first = eval_text(STATEMENT, "odd_sum", HEADS)
    lines = text.splitlines()
    assert lines[first - 1].startswith('#eval IO.println ("relay-eval 0 "')
    assert "type_of% (odd_sum 5)" in lines[first - 1]
    assert "type_of% (odd_sum 0)" in lines[first]
    assert lines[first - 2] == ""
    assert text.endswith("\n")
    assert len(lines) == first + 1


def test_a_printed_result_an_undecidable_proposition_and_a_missing_result() -> None:
    instances = [StatementInstance(args=a) for a in ("5", "3", "1")]
    found = read_eval(OUTPUT, instances, 12, "ran out of time")
    assert [(r.result, r.detail[:30]) for r in found] == [
        ("true", ""),
        ("undecidable", "failed to synthesize instance "),
        ("error", "ran out of time"),
    ]


def test_a_statement_that_does_not_compile_fails_each_instance_that_has_no_result() -> None:
    output = "Trusted/Target.lean:3:10: error: unknown identifier 'foo'\n"
    found = read_eval(output, HEADS, 6, "")
    assert {r.result for r in found} == {"error"}
    assert found[0].detail == "the statement does not compile: unknown identifier 'foo'"


def test_a_parse_error_the_next_command_reports_belongs_to_the_line_before() -> None:
    output = "relay-eval 1 true\nTrusted/Target.lean:7:0: error: unexpected token '#eval'; expected ')'\n"
    found = read_eval(output, HEADS, 6, "")
    assert [r.result for r in found] == ["error", "true"]


def test_a_result_the_owner_did_not_expect_disagrees() -> None:
    assert InstanceResult(args="5", expect=True, result="false").disagrees
    assert InstanceResult(args="5", expect=False, result="true").disagrees
    assert not InstanceResult(args="5", expect=False, result="false").disagrees
    assert not InstanceResult(args="5", expect=True, result="error").disagrees


def test_a_statement_that_was_not_evaluated_holds_only_errors() -> None:
    held = InstanceResult(args="1", expect=True, result="true")
    with pytest.raises(ValueError, match="only errors"):
        VettedStatement(task="t", evaluated=False, instances=(held,))
