import time

import pytest

from relay_controller.cargo_glob import is_literal, matches, segment_matches


@pytest.mark.parametrize(
    ("pattern", "path", "fits"),
    [
        ("crates/*", "crates/a", True),
        ("crates/*", "crates/a/b", False),
        ("crates/*", "crates", False),
        ("crates/**", "crates/a/b/c", True),
        ("crates/**", "crates", True),
        ("**/x", "x", True),
        ("**/x", "a/b/x", True),
        ("**/x", "a/b/y", False),
        ("a/**/z", "a/z", True),
        ("a/**/z", "a/b/c/z", True),
        ("a/b?", "a/bc", True),
        ("a/b?", "a/b", False),
        ("a/b[0-9]", "a/b7", True),
        ("a/b[0-9]", "a/bx", False),
        ("a/b[!0-9]", "a/bx", True),
        ("a/b[!0-9]", "a/b7", False),
        ("a/b[xyz]", "a/by", True),
        ("lib-*", "lib-core", True),
        ("lib-*", "core-lib-x", False),
        ("*-*-*", "a-b-c", True),
        ("*-*-*", "a-b", False),
        ("a/b[", "a/b[", True),
        ("exact/dir", "exact/dir", True),
        ("exact/dir", "exact/dirx", False),
    ],
)
def test_a_path_fits_a_pattern_the_way_cargos_globs_say(
    pattern: str, path: str, fits: bool
) -> None:
    assert matches(pattern, path) is fits


def test_a_star_stays_inside_one_segment() -> None:
    assert not matches("a*", "a/b")
    assert segment_matches("a*c", "abbbbc")


def test_what_is_literal() -> None:
    assert is_literal("crates/a-b")
    assert not any(is_literal(p) for p in ("a/*", "a?", "a[b]"))


def test_sixty_double_stars_and_a_long_path_end_at_once() -> None:
    pattern = "/".join(["**"] * 60 + ["no"])
    started = time.monotonic()
    assert not matches(pattern, "/".join(["d"] * 200))
    assert time.monotonic() - started < 2


def test_a_run_of_stars_and_a_near_match_end_at_once() -> None:
    started = time.monotonic()
    assert not segment_matches("*a" * 120 + "*b", "a" * 250)
    assert time.monotonic() - started < 2
