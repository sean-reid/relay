"""The files of a handoff bundle other than the two manifests."""

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from relay_domain.base import Contract
from relay_domain.identifiers import CommitId, RelativePath, Repository, Sha256, Slug
from relay_domain.loading import explain, load_json

RUN_FILE = "run.yaml"
BRIEF_FILE = "brief.md"
ACCEPTANCE_FILE = "acceptance.json"
CONTEXT_FILE = "context.json"
DECISIONS_FILE = "decisions.jsonl"
SOURCE_FILE = "source.json"
SOURCE_BUNDLE_FILE = "source.bundle"
INDEX_FILE = "bundle.json"
ATTACHMENTS_DIR = "attachments"


# A path as git reports it. Unlike a path the platform acts on, it may hold any characters.
GitPath = Annotated[str, StringConstraints(min_length=1)]


class Submodule(Contract):
    path: GitPath
    commit: CommitId
    url: str = Field(min_length=1)


class SourceRecord(Contract):
    """`source.json`: where the source came from and how to recover it."""

    schema_version: Literal["1.0"]
    repository: Repository
    commit: CommitId
    base_commit: CommitId
    checkpoint: bool
    captured_paths: tuple[GitPath, ...]
    excluded_paths: tuple[GitPath, ...]
    submodules: tuple[Submodule, ...]
    lfs_paths: tuple[GitPath, ...]
    source_bundle: RelativePath
    source_bundle_sha256: Sha256

    @model_validator(mode="after")
    def _checkpoint_is_a_new_commit(self) -> Self:
        if self.checkpoint == (self.commit == self.base_commit):
            raise ValueError(
                "a checkpoint commit differs from its base, and only a checkpoint does"
            )
        if self.captured_paths and not self.checkpoint:
            raise ValueError("captured paths belong to a checkpoint")
        return self


class ContextEntry(Contract):
    path: RelativePath
    sha256: Sha256
    symbols: tuple[str, ...] = ()
    note: str = ""


class ContextManifest(Contract):
    """`context.json`: the source files each task should start from, pinned by content."""

    schema_version: Literal["1.0"]
    tasks: dict[Slug, tuple[ContextEntry, ...]]


class DecisionStatus(StrEnum):
    DECIDED = "decided"
    OPEN = "open"


class Decision(Contract):
    """One line of `decisions.jsonl`."""

    id: Slug
    summary: str = Field(min_length=1)
    status: DecisionStatus
    evidence: str = ""


def parse_decisions(text: str) -> tuple[tuple[Decision, ...], list[str]]:
    """Read `decisions.jsonl`, returning the decisions and every reason the file is not valid."""
    found: list[Decision] = []
    problems: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            found.append(Decision.model_validate(load_json(line)))
        except ValueError as error:
            problems.append(f"{DECISIONS_FILE} line {number}: {explain(error)}")
    ids = [decision.id for decision in found]
    problems += [
        f"{DECISIONS_FILE}: decision {name} appears twice"
        for name in sorted(set(ids))
        if ids.count(name) > 1
    ]
    return tuple(found), problems


class BundleFile(Contract):
    path: RelativePath
    sha256: Sha256
    size: int = Field(ge=0)


class BundleIndex(Contract):
    """`bundle.json`: every file of the bundle and the two hashes that identify a submission."""

    schema_version: Literal["1.0"]
    manifest_sha256: Sha256
    content_sha256: Sha256
    files: tuple[BundleFile, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        paths = [entry.path for entry in self.files]
        if paths != sorted(set(paths)):
            raise ValueError("bundle files are listed once each, sorted by path")
        if self.content_sha256 != content_hash(self.files):
            raise ValueError("the content hash does not match the listed files")
        return self


def content_hash(files: tuple[BundleFile, ...]) -> str:
    """Hash of the bundle's bytes: every file's path, size, and sha256, in path order."""
    listing = [[entry.path, entry.size, entry.sha256] for entry in sorted(files, key=_path)]
    return hashlib.sha256(json.dumps(listing, separators=(",", ":")).encode()).hexdigest()


def _path(entry: BundleFile) -> str:
    return entry.path
