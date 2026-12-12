import pytest
from lean_desync import SORRY

from relay_controller.lean_scan import has_live_sorry, live_tokens


@pytest.mark.parametrize(
    ("text", "live"),
    [
        ("theorem t : True := by\n  sorry\n", True),
        ("theorem t : True := by sorry", True),
        ("theorem t : True := trivial", False),
        ("-- sorry\ntheorem t : True := trivial", False),
        ("/-- a doc comment holding sorry -/\ntheorem t : True := trivial", False),
        ("/- a /- b -/ sorry -/\ntheorem t : True := trivial", False),
        ("/- a /- b -/ still a comment -/ sorry", True),
        ('def s := "sorry"', False),
        ('def s := "-- sorry"\ntheorem t : True := by sorry', True),
        ('def s := "/- not a comment"\ntheorem t : True := by sorry', True),
        ('def s := "a \\" sorry"', False),
        ("def c := '\"'\ntheorem t : True := by sorry", True),
        ("def sorryAx := 1", False),
        ("def x := sorry'", False),
    ],
)
def test_only_a_sorry_outside_comments_and_strings_counts(text: str, live: bool) -> None:
    assert has_live_sorry(text) is live


def test_a_raw_string_hides_what_it_holds() -> None:
    assert not has_live_sorry('def s := r#"a " sorry"#')
    assert has_live_sorry('def s := r#"a " sorry"#\ntheorem t : True := by sorry')


@pytest.mark.parametrize("name", sorted(SORRY))
def test_a_sorry_hidden_by_a_misread_comment_or_string_is_found(name: str) -> None:
    assert has_live_sorry(SORRY[name])


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("def «a b» := 1", ["def", "«a b»", ":", "=", "1"]),
        ('def «"» := 1', ["def", '«"»', ":", "=", "1"]),
        ("/--/ x -/ y", ["y"]),
        ("/-!/ x -/ y", ["y"]),
        ("/-/ x -/ y", ["y"]),
        ("/- /--/ -/ y", ["y"]),
        ('s!"a {x + 1} b" y', ["s!", "x", "+", "1", "y"]),
        ('s!"a {f {x := 1}} b" y', ["s!", "f", "{", "x", ":", "=", "1", "}", "y"]),
        ('s!"a \\{x} b" y', ["s!", "y"]),
        ('m!"{ /- " -/ x }" y', ["m!", "x", "y"]),
        ("def c := '\"' y", ["def", "c", ":", "=", "y"]),
        ('def s := r#"a " b"# y', ["def", "s", ":", "=", "y"]),
    ],
)
def test_the_live_tokens_follow_how_lean_reads_the_text(text: str, tokens: list[str]) -> None:
    assert [token for token, _ in live_tokens(text)] == tokens
