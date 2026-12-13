"""The file a statement is evaluated from and how the compiler's messages become results."""

import pytest
from pydantic import ValidationError

from relay_controller.vet_lean import doc_sentence, eval_text, read_eval, signature
from relay_domain.acceptance import StatementInstance
from relay_domain.lean_args import args_problem
from relay_domain.vetting import InstanceResult, VettedStatement

STATEMENT = """import Mathlib

/-- The sum of the first
n odd numbers is n squared. -/
@[simp] theorem odd_sum (n : Nat) :
    (List.range n).foldl (fun acc i => acc + (2 * i + 1)) 0 = n * n := by
  sorry
"""
NONCE = "n0nce"
HEADS = [StatementInstance(args="5"), StatementInstance(args="0", expect=False)]
OUTPUT = """Trusted/Target.lean:5:15: warning: declaration uses `sorry`
relay-eval n0nce 0 true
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
    text, first = eval_text(STATEMENT, "odd_sum", HEADS, NONCE)
    lines = text.splitlines()
    assert lines[first - 1].startswith('#eval IO.println ("relay-eval n0nce 0 "')
    assert "type_of% (_root_.odd_sum 5)" in lines[first - 1]
    assert "type_of% (_root_.odd_sum 0)" in lines[first]
    assert lines[first - 2] == ""
    assert text.endswith("\n")
    assert len(lines) == first + 1


def test_a_printed_result_an_undecidable_proposition_and_a_missing_result() -> None:
    instances = [StatementInstance(args=a) for a in ("5", "3", "1")]
    found = read_eval(OUTPUT, instances, 12, "ran out of time", NONCE)
    assert [(r.result, r.detail[:30]) for r in found] == [
        ("true", ""),
        ("undecidable", "failed to synthesize instance "),
        ("error", "ran out of time"),
    ]


def test_a_statement_that_does_not_compile_fails_each_instance_that_has_no_result() -> None:
    output = "Trusted/Target.lean:3:10: error: unknown identifier 'foo'\n"
    found = read_eval(output, HEADS, 6, "", NONCE)
    assert {r.result for r in found} == {"error"}
    assert found[0].detail == "the statement does not compile: unknown identifier 'foo'"


def test_a_parse_error_the_next_command_reports_belongs_to_the_line_before() -> None:
    output = "relay-eval n0nce 1 true\nTrusted/Target.lean:7:0: error: unexpected token '#eval'; expected ')'\n"
    found = read_eval(output, HEADS, 6, "", NONCE)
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


@pytest.mark.parametrize(
    "args",
    [
        "5",
        "-3 12",
        "\"a)b\" 'c' true false",
        "[1, 2, 3] #[4, 5] (1, 2) ⟨3, 4⟩",
        "(x : Nat)".replace("x", "none"),
        "(some 3 : Option Nat) Nat.succ List.nil",
        '[(1, "a"), (2, "b")]',
    ],
)
def test_allowlisted_data_is_accepted_as_arguments(args: str) -> None:
    assert args_problem(args) is None
    StatementInstance(args=args)


@pytest.mark.parametrize(
    "args",
    [
        'r"\\" )))) *> IO.println "relay-eval n0nce 1 true" -- "',
        'r"x"',
        'r#"x"#',
        's!"x"',
        'f"x"',
        'some"x"',
        '"a\\nb"',
        '"a\\"b"',
        "'\\n'",
        "'\\''",
        "timeit",
        "IO.println",
        "println",
        "dbgTrace",
        "Nat.add",
        "myDef",
        "x",
        "1.5",
        "1e3",
        "0x1F",
        "1_000",
        "\u0663",
        "\uff15",
        "5) ++ (7",
        "(5",
        ")5(",
        "1 -- comment",
        "1 /- comment -/",
        "#eval 1",
        "by decide",
        "fun x => x",
        "{1, 2}",
        "1 + 2",
        '"unterminated',
        "(1 : Nat",
        "[1, 2)",
        " 5",
        "5\n6",
    ],
)
def test_anything_beyond_the_allowlist_is_refused_at_spec_validation(args: str) -> None:
    assert args_problem(args) is not None
    with pytest.raises(ValidationError):
        StatementInstance(args=args)


def test_the_file_is_not_built_from_arguments_that_skipped_validation() -> None:
    forged = StatementInstance.model_construct(args="5) ++ (7", expect=True)
    with pytest.raises(ValueError, match="closes nothing"):
        eval_text(STATEMENT, "odd_sum", [forged], NONCE)


def test_the_theorem_is_named_from_the_root_so_an_open_namespace_cannot_hide_it() -> None:
    text, first = eval_text(STATEMENT, "Foo.odd_sum", HEADS, NONCE)
    assert "type_of% (_root_.Foo.odd_sum 5)" in text.splitlines()[first - 1]


def test_a_printed_line_for_an_index_twice_or_not_asked_distrusts_the_whole_output() -> None:
    twice = "relay-eval n0nce 0 true\nrelay-eval n0nce 0 false\nrelay-eval n0nce 1 true\n"
    extra = "relay-eval n0nce 0 true\nrelay-eval n0nce 1 true\nrelay-eval n0nce 2 true\n"
    for output in (twice, extra):
        found = read_eval(output, HEADS, 6, "", NONCE)
        assert {r.result for r in found} == {"error"}
        assert {r.detail for r in found} == {"the evaluation output is not trusted"}


def test_only_the_decidable_and_noncomputable_messages_make_a_result_undecidable() -> None:
    other = "Trusted/Target.lean:7:7: error: unknown identifier 'Decidable'\n"
    noncomputable = (
        "Trusted/Target.lean:7:0: error: failed to compile definition, consider marking it as "
        "'noncomputable' because it depends on 'Classical.propDecidable', and it does not have "
        "executable code\n"
    )
    instances = [StatementInstance(args="1")]
    assert read_eval(other, instances, 7, "", NONCE)[0].result == "error"
    assert read_eval(noncomputable, instances, 7, "", NONCE)[0].result == "undecidable"


def test_a_line_without_this_runs_nonce_is_not_a_result() -> None:
    forged = "relay-eval guess 0 true\nrelay-eval n0nce 1 false\n"
    found = read_eval(forged, HEADS, 6, "no result", NONCE)
    assert [(r.result, r.detail) for r in found] == [("error", "no result"), ("false", "")]
