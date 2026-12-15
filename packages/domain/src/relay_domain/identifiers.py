"""Identifier and path types shared by every contract."""

import re
import unicodedata
from typing import Annotated

from pydantic import AfterValidator, StringConstraints

RUN_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9-]{7,}$"
RunId = Annotated[str, StringConstraints(pattern=RUN_ID_PATTERN)]
SLUG_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
Slug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN)]
VersionedRef = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}@[a-z0-9][a-z0-9.-]{0,62}$")
]
CommitId = Annotated[str, StringConstraints(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


def _check_repository(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", value):
        raise ValueError("repository is OWNER/NAME")
    name = value.split("/")[1]
    if name in (".", "..") or name.casefold().endswith(".git"):
        raise ValueError("repository name is not '.', '..', or a .git path")
    return value


def _check_branch(value: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}", value):
        raise ValueError("branch has characters a ref name cannot hold")
    for component in value.split("/"):
        if not component or component.startswith(".") or component.endswith((".", ".lock")):
            raise ValueError("branch has an empty, dotted, or .lock component")
    if ".." in value:
        raise ValueError("branch contains '..'")
    return value


def _check_relative(value: str) -> str:
    if not value or value != value.strip():
        raise ValueError("path is empty or padded with whitespace")
    if "\\" in value or not all(32 <= ord(char) < 127 for char in value):
        raise ValueError("path is printable ASCII without backslashes")
    if value.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", value):
        raise ValueError("path is not relative")
    segments = value.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError("path has an empty, '.', or '..' segment")
    if any(_is_git_dir(segment) for segment in segments):
        raise ValueError("path reaches into .git")
    return value


def _is_git_dir(segment: str) -> bool:
    return segment.rstrip(". ").casefold() in (".git", "git~1")


def reaches_git(path: str) -> bool:
    """Whether a concrete path lies in a git directory, under any spelling a filesystem accepts."""
    return any(_is_git_dir(segment) for segment in path.split("/"))


def _check_plain(value: str) -> str:
    if any(char in value for char in "*?[]{}"):
        raise ValueError("path is a single file, not a pattern")
    return value


def _check_glob(value: str) -> str:
    if any(char in value for char in "[]{}"):
        raise ValueError("pattern uses only '*', '?', and a whole-segment '**'")
    if any("**" in segment and segment != "**" for segment in value.split("/")):
        raise ValueError("'**' stands alone as a path segment")
    return value


Repository = Annotated[str, AfterValidator(_check_repository)]
BranchName = Annotated[str, AfterValidator(_check_branch)]
RelativeGlob = Annotated[str, AfterValidator(_check_relative), AfterValidator(_check_glob)]
RelativePath = Annotated[str, AfterValidator(_check_relative), AfterValidator(_check_plain)]


def _segment_regex(segment: str) -> str:
    return re.escape(segment).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")


def glob_matches(pattern: str, path: str) -> bool:
    """Match a path against a glob where `**` spans directories and `*` stays inside one."""
    segments = pattern.split("/")
    parts: list[str] = []
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        if segment == "**":
            parts.append(".+" if last else "(?:[^/]+/)*")
        else:
            parts.append(_segment_regex(segment) + ("" if last else "/"))
    return re.fullmatch("".join(parts), path) is not None


def fold(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold()


def glob_covers(pattern: str, path: str) -> bool:
    """Whether write access to `pattern` reaches `path`, on a case-insensitive filesystem too.

    A pattern that names a directory covers everything under it.
    """
    pattern, path = fold(pattern), fold(path)
    segments = path.split("/")
    return any(
        glob_matches(pattern, "/".join(segments[:count])) for count in range(1, len(segments) + 1)
    )


def _segments_overlap(left: str, right: str) -> bool:
    """Whether one path segment can match both `left` and `right`, where `*` and `?` are wildcards."""
    seen: dict[tuple[int, int], bool] = {}

    def meet(i: int, j: int) -> bool:
        if (i, j) not in seen:
            if i == len(left) and j == len(right):
                found = True
            elif i < len(left) and left[i] == "*":
                found = meet(i + 1, j) or (j < len(right) and meet(i, j + 1))
            elif j < len(right) and right[j] == "*":
                found = meet(i, j + 1) or (i < len(left) and meet(i + 1, j))
            else:
                found = (
                    i < len(left)
                    and j < len(right)
                    and (left[i] == right[j] or "?" in (left[i], right[j]))
                    and meet(i + 1, j + 1)
                )
            seen[(i, j)] = found
        return seen[(i, j)]

    return meet(0, 0)


def _globs_meet(left: list[str], right: list[str]) -> bool:
    seen: dict[tuple[int, int], bool] = {}

    def spans(side: list[str], at: int, other: list[str], beside: int, flip: bool) -> bool:
        if at == len(side) - 1:
            return beside < len(other)
        if flip:
            return meet(beside, at + 1) or (beside < len(other) and meet(beside + 1, at))
        return meet(at + 1, beside) or (beside < len(other) and meet(at, beside + 1))

    def meet(i: int, j: int) -> bool:
        if (i, j) not in seen:
            if i == len(left) and j == len(right):
                found = True
            elif i < len(left) and left[i] == "**":
                found = spans(left, i, right, j, False)
            elif j < len(right) and right[j] == "**":
                found = spans(right, j, left, i, True)
            else:
                found = (
                    i < len(left)
                    and j < len(right)
                    and _segments_overlap(left[i], right[j])
                    and meet(i + 1, j + 1)
                )
            seen[(i, j)] = found
        return seen[(i, j)]

    return meet(0, 0)


def _reaching(glob: str) -> list[list[str]]:
    segments = fold(glob).split("/")
    return [segments] if "." in segments[-1][1:] else [segments, [*segments, "**"]]


def globs_overlap(pin: str, pattern: str) -> bool:
    """Whether some path can match both globs, each reaching what is under a directory it names.
    A last segment with a dot inside it is taken for a file, which has nothing under it."""
    return any(_globs_meet(a, b) for a in _reaching(pin) for b in _reaching(pattern))


RESERVED_PATHS = (
    ".github",
    ".github/**",
    ".githooks",
    ".githooks/**",
    "CHANGELOG.md",
    ".release-please-manifest.json",
    "release-please-config.json",
    ".claude",
    ".claude/**",
    "CLAUDE.md",
    "**/CLAUDE.md",
    "CLAUDE.local.md",
    "AGENTS.md",
    "**/AGENTS.md",
)


def is_reserved(path: str) -> bool:
    """Whether `path` is one no candidate may add, edit, or delete."""
    return any(glob_covers(pattern, path) for pattern in RESERVED_PATHS)


def may_write(patterns: tuple[str, ...], path: str) -> bool:
    """Whether a task holding `patterns` may write `path`.

    A wildcard can match a git directory, so that is refused here and not in the pattern.
    """
    return not reaches_git(path) and any(glob_covers(pattern, path) for pattern in patterns)
