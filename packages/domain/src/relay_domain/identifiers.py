"""Identifier and path types shared by every contract."""

import re
from typing import Annotated

from pydantic import AfterValidator, StringConstraints

Slug = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
VersionedRef = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}@[a-z0-9][a-z0-9.-]{0,62}$")
]
Repository = Annotated[
    str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$")
]
CommitId = Annotated[str, StringConstraints(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
BranchName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")]


def _check_relative(value: str) -> str:
    if not value or value != value.strip():
        raise ValueError("path is empty or padded with whitespace")
    if "\x00" in value or "\\" in value:
        raise ValueError("path contains a NUL or a backslash")
    if value.startswith(("/", "~")) or re.match(r"^[A-Za-z]:", value):
        raise ValueError("path is not relative")
    segments = value.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise ValueError("path has an empty, '.', or '..' segment")
    return value


def _check_plain(value: str) -> str:
    if any(char in value for char in "*?["):
        raise ValueError("path is a single file, not a pattern")
    return value


RelativeGlob = Annotated[str, AfterValidator(_check_relative)]
RelativePath = Annotated[str, AfterValidator(_check_relative), AfterValidator(_check_plain)]


def glob_matches(pattern: str, path: str) -> bool:
    """Match a path against a glob where `**` spans directories and `*` stays inside one."""
    parts: list[str] = []
    for segment in pattern.split("/"):
        if segment == "**":
            parts.append("(?:[^/]+/)*")
            continue
        piece = re.escape(segment).replace(r"\*", "[^/]*").replace(r"\?", "[^/]")
        parts.append(piece + "/")
    regex = "".join(parts)
    if pattern.endswith("**"):
        regex += ".*"
    else:
        regex = regex.removesuffix("/")
    return re.fullmatch(regex, path) is not None
