"""The negation of a statement is built from its signature, whatever kinds of binder it has."""

import pytest

from relay_controller.lean_negation import NegationError, negate


def declared(negation_text: str) -> str:
    """The negated theorem's header, on one line, as the trusted file gives it."""
    start = negation_text.index("theorem")
    return " ".join(negation_text[start : negation_text.index(":=")].split())


def test_explicit_binders_and_a_hypothesis_are_quantified_inside_the_negation() -> None:
    text = "theorem t (x : Nat) (h : x > 0) : x + 1 > 1 := by\n  sorry\n"
    found = negate(text, "t")
    assert found.theorem == "t_negation"
    assert declared(found.statement) == (
        "theorem t_negation : ¬ ∀ (x : Nat) (h : x > 0), x + 1 > 1"
    )
    assert found.statement.endswith(":= by\n  sorry\n")


def test_implicit_strict_implicit_and_instance_binders_are_kept_as_written() -> None:
    text = (
        "theorem t {S : Type} [Inhabited S] ⦃n : Nat⦄ (a b : S) (h : a = b) :\n"
        "    b = a := by\n  sorry\n"
    )
    assert declared(negate(text, "t").statement) == (
        "theorem t_negation : ¬ ∀ {S : Type} [Inhabited S] ⦃n : Nat⦄ (a b : S) (h : a = b), b = a"
    )


def test_a_colon_inside_a_binder_is_not_the_start_of_the_statement() -> None:
    text = "theorem t (f : Nat → Nat) (h : ∀ x : Nat, f x = x) : f 0 = 0 := sorry"
    assert declared(negate(text, "t").statement) == (
        "theorem t_negation : ¬ ∀ (f : Nat → Nat) (h : ∀ x : Nat, f x = x), f 0 = 0"
    )


def test_a_theorem_without_binders_is_negated_whole() -> None:
    found = negate("theorem t : 1 + 1 = 2 := by\n  sorry\n", "t")
    assert declared(found.statement) == "theorem t_negation : ¬ (1 + 1 = 2)"


def test_the_negation_keeps_the_rest_of_the_file_and_replaces_the_doc_comment() -> None:
    text = (
        "import Foo\n\ndef f (n : Nat) : Nat := n\n\n/-- Fixes n. -/\n"
        "theorem t (n : Nat) : f n = n := by\n  sorry\n\ntheorem other : True := trivial\n"
    )
    found = negate(text, "t").statement
    assert found.startswith("import Foo\n\ndef f (n : Nat) : Nat := n\n\n")
    assert "Fixes n." not in found
    assert "/-- The negation of `t`. -/\ntheorem t_negation" in found
    assert "theorem t (" not in found
    assert found.endswith("theorem other : True := trivial\n")


def test_a_namespaced_theorem_is_negated_under_its_full_name() -> None:
    text = (
        "namespace Shapes\n\ntheorem succ_pos' (n : Nat) : 0 < n + 1 := by\n  sorry\n\nend Shapes\n"
    )
    found = negate(text, "Shapes.succ_pos'")
    assert found.theorem == "Shapes.succ_pos'_negation"
    assert "theorem succ_pos'_negation : ¬ ∀ (n : Nat), 0 < n + 1" in found.statement
    assert found.statement.rstrip().endswith("end Shapes")


def test_modifiers_and_attributes_stay_on_the_negation() -> None:
    text = "@[simp] private theorem t (n : Nat) : n = n := sorry"
    assert "@[simp] private theorem t_negation" in negate(text, "t").statement


def test_the_elaboration_text_compares_the_original_with_the_quantified_form() -> None:
    text = "theorem t {S : Type} (a : S) : a = a := by\n  sorry\n"
    elaboration = negate(text, "t").elaboration
    assert "theorem t {S : Type} (a : S) : a = a := by sorry" in elaboration
    assert "theorem t_negation : ¬ ∀ {S : Type} (a : S), a = a := by sorry" in elaboration
    assert "example := (rfl : (type_of% @t) = (∀ {S : Type} (a : S), a = a))" in elaboration
    assert elaboration.rstrip().endswith(":= by\n  sorry")


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("theorem other : True := trivial\n", "is not declared"),
        ("theorem t (n : Nat) := sorry\n", "no statement"),
        ("theorem t (n : Nat) : n = n\n", "no `:=`"),
        ("theorem t (n : Nat) -- the number\n    : n = n := sorry\n", "comment"),
    ],
)
def test_a_signature_that_cannot_be_negated_is_refused_with_the_reason(text: str, why: str) -> None:
    with pytest.raises(NegationError, match=why):
        negate(text, "t")
