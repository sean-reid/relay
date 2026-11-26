import pytest
from pydantic import TypeAdapter, ValidationError

from relay_domain.identifiers import RelativeGlob, RelativePath, glob_matches

_path = TypeAdapter(RelativePath)
_glob = TypeAdapter(RelativeGlob)


@pytest.mark.parametrize(
    "bad",
    ["", "/etc/passwd", "../x", "a/../b", "a//b", "./a", "~/x", "C:/x", "a\\b", "a\x00b", " a"],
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
