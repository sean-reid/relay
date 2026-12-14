import pytest

from relay_domain.lean_source import sorry_theorems, strip_comments

SORRY = "theorem t : 1 = 1 := by\n  sorry\n"


@pytest.mark.parametrize(
    ("source", "names"),
    [
        (SORRY, ["t"]),
        ("namespace Foo\n  theorem t : 1 = 1 := by\n    sorry\nend Foo\n", ["t"]),
        ("section\n  theorem t : 1 = 1 := sorry\nend\n", ["t"]),
        (
            "mutual\n  theorem a : 1 = 1 := sorry\n  theorem b : 2 = 2 := sorry\nend\n",
            ["a", "b"],
        ),
        ("theorem t : let x := 1; x = 1 := by sorry\n", ["t"]),
        ("theorem t : 1 = 1 := by\n  sorry\nwhere\n  helper : Nat := 1\n", ["t"]),
        ("theorem t : 1 = 1 := by\n  trivial\nwhere\n  helper : Nat := sorry\n", ["t"]),
        ("/- note -/ theorem t : 1 = 1 := sorry\n", ["t"]),
        ("-- note\ntheorem t : 1 = 1 := sorry\n", ["t"]),
        ("lemma t : 1 = 1 := by sorry\n", ["t"]),
        ("@[simp] protected theorem t : 1 = 1 := sorry\n", ["t"]),
        ("@[simp]\ntheorem t : 1 = 1 := sorry\n", ["t"]),
        ("theorem t : 1 = 1 := by\n  have _ : 2 = 2 := by\n    rfl\n  sorry\n", ["t"]),
        ("theorem t : 1 = 1 := by\n  have c := 'x'\n  sorry\n", ["t"]),
        ("theorem t : '\"' = '\"' := by\n  sorry\n", ["t"]),
        ('theorem t : r#"a"b"# = r#"a"b"# := by\n  sorry\n', ["t"]),
        ("theorem t : 1 = 1 := by\n  rfl\n\ntheorem u : 2 = 2 := sorry\n", ["u"]),
        ("theorem Foo.bar : 1 = 1 := sorry\n", ["Foo.bar"]),
    ],
)
def test_a_public_theorem_that_uses_sorry_is_found(source: str, names: list[str]) -> None:
    assert sorry_theorems(source) == names


@pytest.mark.parametrize(
    "source",
    [
        "theorem t : 1 = 1 := rfl\n-- sorry\n",
        "theorem t : 1 = 1 := rfl\n/- sorry -/\n",
        "theorem t : 1 = 1 := rfl /- a /- nested sorry -/ still a comment -/\n",
        'theorem t : "sorry" = "sorry" := rfl\n',
        'theorem t : r#"sorry"# = r#"sorry"# := rfl\n',
        "theorem t : '\"' = '\"' := by\n  rfl\n-- sorry\n",
        "/- theorem t : 1 = 1 := sorry -/\n",
        "theorem t : 1 = 1 := by\n  sorry_not_a_word\n",
        "private theorem t : 1 = 1 := sorry\n",
        "theorem _helper : 1 = 1 := sorry\n",
        "theorem Foo._bar : 1 = 1 := sorry\n",
        "def t : Nat := 1\n-- theorem u : 1 = 1 := sorry\n",
        "theorem t : 1 = 1 := rfl\n\ndef s : Nat := sorry\n",
        "-- nothing here\n",
    ],
)
def test_text_that_is_not_a_public_theorem_using_sorry_is_not_counted(source: str) -> None:
    assert sorry_theorems(source) == []


def test_comments_and_literals_are_blanked_and_lines_are_kept() -> None:
    source = 'a /- b\n c -/ d -- e\n"f" \'g\' r#"h"# x\'\n'
    shown = strip_comments(source)
    assert shown.count("\n") == source.count("\n")
    assert shown.split() == ["a", "d", "x'"]


def test_a_prime_after_a_name_is_not_a_character_literal() -> None:
    assert strip_comments("theorem t' : 1 = 1 := sorry") == "theorem t' : 1 = 1 := sorry"
