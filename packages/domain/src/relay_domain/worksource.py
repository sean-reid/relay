"""Where a handoff's work came from, and the issues its pull request closes."""

import re
from typing import Annotated

from pydantic import AfterValidator, Field, PositiveInt

MAX_SOURCE = 200
MAX_CLOSES = 20
_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}"
ISSUE_URL = re.compile(
    rf"https://github\.com/(?P<repo>{_NAME})/issues/(?P<number>[1-9][0-9]{{0,8}})"
)
ISSUE_REF = re.compile(rf"(?P<repo>{_NAME})#(?P<number>[1-9][0-9]{{0,8}})")
PAPER_SECTION = re.compile(r"(?P<file>[A-Za-z0-9._/-]+\.tex)#(?P<label>[A-Za-z][A-Za-z0-9:._-]*)")


def source_problem(text: str) -> str | None:
    """Why `text` is not a source, or None. A source is a GitHub issue (a URL or OWNER/NAME#N) or
    a paper section (FILE.tex#LABEL), at most `MAX_SOURCE` characters."""
    if len(text) > MAX_SOURCE:
        return f"is {len(text)} characters, over the limit of {MAX_SOURCE}"
    paper = PAPER_SECTION.fullmatch(text)
    if paper:
        parts = paper["file"].split("/")
        if paper["file"].startswith("/") or any(part in ("", "..") for part in parts):
            return "names a paper file outside the repository or with an empty path segment"
        return None
    if ISSUE_URL.fullmatch(text) or ISSUE_REF.fullmatch(text):
        return None
    return "is not a GitHub issue (a URL or OWNER/NAME#N) or a paper section (FILE.tex#LABEL)"


def paper_file(text: str) -> str | None:
    """The file of a paper section source, or None for an issue."""
    found = PAPER_SECTION.fullmatch(text)
    return found["file"] if found else None


def issue_of(text: str) -> tuple[str, int] | None:
    """The repository and number of an issue source, or None for a paper section."""
    found = ISSUE_URL.fullmatch(text) or ISSUE_REF.fullmatch(text)
    return (found["repo"], int(found["number"])) if found else None


def source_line(text: str) -> str:
    """The pull request line for a source that passed `source_problem`."""
    issue = issue_of(text)
    if issue:
        return f"Source: https://github.com/{issue[0]}/issues/{issue[1]}"
    paper = PAPER_SECTION.fullmatch(text)
    return f"Source: {paper['file']}, section {paper['label']}" if paper else ""


def _source(value: str) -> str:
    if problem := source_problem(value):
        raise ValueError(f"source {problem}")
    return value


def _closes(value: tuple[int, ...]) -> tuple[int, ...]:
    if len(set(value)) != len(value):
        raise ValueError("closes lists an issue twice")
    return value


WorkSource = Annotated[str, AfterValidator(_source)]
Closes = Annotated[tuple[PositiveInt, ...], Field(max_length=MAX_CLOSES), AfterValidator(_closes)]
