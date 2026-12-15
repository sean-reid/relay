import itertools
import random

import pytest
from pydantic import TypeAdapter, ValidationError

from relay_domain.identifiers import (
    BranchName,
    RelativeGlob,
    RelativePath,
    Repository,
    glob_covers,
    glob_matches,
    globs_overlap,
    may_write,
)

_path = TypeAdapter(RelativePath)
_glob = TypeAdapter(RelativeGlob)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "/etc/passwd",
        "../x",
        "a/../b",
        "a//b",
        "./a",
        "~/x",
        "C:/x",
        "a\\b",
        "a\x00b",
        "a\nb",
        " a",
        ".git/config",
        "sub/.GIT/hooks/pre-commit",
    ],
)
def test_rejects_paths_that_leave_the_tree(bad: str) -> None:
    with pytest.raises(ValidationError):
        _path.validate_python(bad)
    with pytest.raises(ValidationError):
        _glob.validate_python(bad)


def test_a_plain_path_is_not_a_pattern() -> None:
    assert _glob.validate_python("src/**") == "src/**"
    with pytest.raises(ValidationError):
        _path.validate_python("src/**")


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("src/**", "src/a/b.rs", True),
        ("src/**", "src", False),
        ("src/**", "srcx/a", False),
        ("**", "anything/at/all", True),
        ("**/*.lean", "Formal/Deep/A.lean", True),
        ("**/*.lean", "A.lean", True),
        ("Formal/*.lean", "Formal/Deep/A.lean", False),
        ("challenges/*.json", "challenges/reachability.json", True),
        ("docs/a?.md", "docs/ab.md", True),
        ("docs/a.md", "docs/aXmd", False),
    ],
)
def test_glob_matching(pattern: str, path: str, expected: bool) -> None:
    assert glob_matches(pattern, path) is expected


@pytest.mark.parametrize("bad", ["src/[ab]*", "src/{a,b}", "challenges/r**", "**x/y"])
def test_globs_use_a_grammar_the_guard_can_reason_about(bad: str) -> None:
    with pytest.raises(ValidationError):
        _glob.validate_python(bad)


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        ("challenges/**", True),
        ("challenges", True),
        ("Challenges/*", True),
        ("challenges/r*", True),
        ("challenges/*.json", True),
        ("**", True),
        ("*", True),
        ("**/*.json", True),
        ("challenges/reachability.json", True),
        ("challenge/**", False),
        ("challenges/*.lean", False),
        ("Formal/**", False),
    ],
)
def test_write_access_that_reaches_the_trusted_target(pattern: str, expected: bool) -> None:
    assert glob_covers(pattern, "challenges/reachability.json") is expected


@pytest.mark.parametrize("bad", ["OWNER/..", "OWNER/.", "OWNER/repo.git", "OWNER", "a/b/c", "-x/y"])
def test_repository_is_an_owner_and_a_name(bad: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(Repository).validate_python(bad)


@pytest.mark.parametrize("bad", ["a..b", "a//b", "x/.", "a/.b", "a.lock", "a/", "-a", "a b"])
def test_branch_is_a_valid_ref_name(bad: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(BranchName).validate_python(bad)
    assert TypeAdapter(BranchName).validate_python("release/1.2-x") == "release/1.2-x"


@pytest.mark.parametrize(
    "bad", ["caf\u00e9/x", "a\u200cb", "a\u2028b", ".git./x", ".git /x", "GIT~1/x"]
)
def test_paths_are_ascii_and_stay_out_of_git(bad: str) -> None:
    with pytest.raises(ValidationError):
        _glob.validate_python(bad)


def test_a_wildcard_grant_still_cannot_write_a_git_directory() -> None:
    assert may_write(("**",), "src/lib.rs")
    assert may_write(("src",), "src/deep/lib.rs")
    assert not may_write(("**",), ".git/hooks/pre-commit")
    assert not may_write(("*/**",), "vendor/.GIT/config")
    assert not may_write((".g?t/**",), ".git/config")
    assert not may_write(("docs/**",), "src/lib.rs")


def test_a_decomposed_spelling_is_the_same_path() -> None:
    composed, decomposed = "caf\u00e9", "cafe\u0301"
    assert composed != decomposed
    assert glob_covers(f"{composed}/**", f"{decomposed}/menu.txt")
    assert glob_covers(f"{decomposed}/**", f"{composed}/menu.txt")
    assert may_write((f"{composed}/**",), f"{decomposed}/menu.txt")


@pytest.mark.parametrize(
    ("pin", "pattern", "meet"),
    [
        ("**/conftest.py", "src/**", True),
        ("**/conftest.py", "src/*.py", True),
        ("**/conftest.py", "src/*/x/**", True),
        ("**/conftest.py", "src", True),
        ("**/conftest.py", "src/conftest.py", True),
        ("**/conftest.py", "src/a.txt", False),
        ("**/conftest.py", "src/conftest.py.bak", False),
        ("**/conftest.py", "**/*.md", False),
        ("pyproject.toml", "src/**", False),
        ("pyproject.toml", "**", True),
        ("tests/**", "src/**", False),
        ("tests/**", "tests", True),
        ("src/a", "src/*/b", True),
        ("a/**/b", "a/b", True),
        ("SRC/Conftest.py", "src/**", True),
    ],
)
def test_two_globs_overlap_when_one_path_can_match_both(pin: str, pattern: str, meet: bool) -> None:
    assert globs_overlap(pin, pattern) is meet
    assert globs_overlap(pattern, pin) is meet


def _word(rng: random.Random) -> str:
    word = "".join(rng.choice("ab*?") for _ in range(rng.randint(1, 3)))
    if len(word) > 1 and rng.random() < 0.3:
        at = rng.randint(1, len(word) - 1)
        word = word[:at] + "." + word[at:]
    return word


def _random_glob(rng: random.Random) -> str:
    return "/".join(rng.choice(["**", _word(rng)]) for _ in range(rng.randint(1, 3)))


def _paths(*globs: str) -> list[str]:
    """Paths made of names the globs can match: each word with its wildcards filled in."""
    names = ["a", "b", "ab"]
    for word in (part for glob in globs for part in glob.split("/") if part != "**"):
        for fill in ("", "a", "b"):
            name = word.replace("*", fill).replace("?", "a")
            if name and name not in names:
                names.append(name)
    return [
        "/".join(parts)
        for depth in (1, 2, 3, 4)
        for parts in itertools.product(names[:9], repeat=depth)
    ]


def _reaches(glob: str, path: str) -> bool:
    """A glob reaches what it matches, and what is under that unless its last segment is a file."""
    if "." in glob.split("/")[-1][1:]:
        return glob_matches(glob, path)
    return glob_covers(glob, path)


def test_globs_overlap_agrees_with_the_paths_both_globs_reach() -> None:
    rng = random.Random(228)
    seen: set[bool] = set()
    places: set[str] = set()
    dotted = False
    for _ in range(150):
        one, other = _random_glob(rng), _random_glob(rng)
        witness = any(_reaches(one, path) and _reaches(other, path) for path in _paths(one, other))
        assert globs_overlap(one, other) is witness, (one, other)
        seen.add(witness)
        dotted = dotted or "." in one + other
        for glob in (one, other):
            parts = glob.split("/")
            places.update(place for place, at in (("start", 0), ("end", -1)) if parts[at] == "**")
            places.update(["middle"] if "**" in parts[1:-1] else [])
    assert seen == {True, False}
    assert dotted
    assert places == {"start", "middle", "end"}


def test_a_very_long_segment_or_glob_does_not_exhaust_the_stack() -> None:
    assert globs_overlap("a" * 2000 + "*", "*" + "b" * 2000)
    assert not globs_overlap("a" * 2000, "a" * 1999 + "b")
    assert globs_overlap("/".join(["x"] * 3000), "**/x")
