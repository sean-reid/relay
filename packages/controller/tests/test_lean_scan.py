import pytest

from relay_controller.lean_scan import has_live_sorry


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
