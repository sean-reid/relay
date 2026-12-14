"""`attachments/notes.json`: the active notes of the repository a run was prepared with.

An inform note goes into every task's brief. A narrow note is one more protected path on every
check, so the checks decide acceptance with it and a task fingerprint covers it.
"""

import hashlib
import json
from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.acceptance import AcceptanceManifest, certainly_covers
from relay_domain.base import Contract
from relay_domain.identifiers import Repository
from relay_domain.loading import explain, load_json
from relay_domain.manifest import RunManifest
from relay_domain.notes import (
    MAX_ACTIVE,
    Note,
    NoteKind,
    NoteStatus,
    RepoNotes,
    active,
    repository_key,
    waiting,
)

NOTES_FILE = "attachments/notes.json"
NOTES_MAX_BYTES = 1 << 18
BRIEF_HEADING = (
    "Notes the owner keeps about this repository. They are settled, so do not ask about them:"
)


class AttachedNotes(Contract):
    """The active notes read at prepare, and how many proposed ones were waiting."""

    schema_version: Literal["1.0"] = "1.0"
    repository: Repository
    notes: tuple[Note, ...] = Field(default=(), max_length=MAX_ACTIVE)
    proposed: int = Field(default=0, ge=0)
    skipped: bool = False

    @model_validator(mode="after")
    def _all_active(self) -> Self:
        if any(note.status is not NoteStatus.ACTIVE for note in self.notes):
            raise ValueError("only active notes are attached to a run")
        if self.skipped and (self.notes or self.proposed):
            raise ValueError("a run prepared without notes holds none")
        return self


def attach(held: RepoNotes) -> AttachedNotes | None:
    """What to record for `held`, or None when a run prepared with it has nothing to say."""
    live = active(held)
    proposed = waiting(held)
    if not live and not proposed:
        return None
    return AttachedNotes(repository=held.repository, notes=live, proposed=proposed)


def skipped(repository: str) -> AttachedNotes:
    """The record of a prepare the owner asked to run without the notes."""
    return AttachedNotes(repository=repository_key(repository), skipped=True)


def narrow_paths(attached: AttachedNotes | None) -> tuple[str, ...]:
    if attached is None:
        return ()
    return tuple(note.text for note in attached.notes if note.kind is NoteKind.NARROW)


def inform_lines(attached: AttachedNotes | None) -> tuple[str, ...]:
    if attached is None:
        return ()
    return tuple(note.text for note in attached.notes if note.kind is NoteKind.INFORM)


def brief_with_notes(brief: str, attached: AttachedNotes | None) -> str:
    """`brief` followed by the inform notes, or as it is when there are none."""
    lines = inform_lines(attached)
    if not lines:
        return brief
    listed = "\n".join(f"- {line}" for line in lines)
    return f"{brief.rstrip()}\n\n{BRIEF_HEADING}\n{listed}\n"


def protect(acceptance: AcceptanceManifest, attached: AttachedNotes | None) -> AcceptanceManifest:
    """`acceptance` with the narrow notes' paths protected by every check."""
    extra = narrow_paths(attached)
    if not extra:
        return acceptance
    checks = tuple(
        check.model_copy(
            update={"protected_paths": tuple(dict.fromkeys((*check.protected_paths, *extra)))}
        )
        for check in acceptance.checks
    )
    return acceptance.model_copy(update={"checks": checks})


def narrow_digest(attached: AttachedNotes | None) -> str:
    """One hash of the protected paths the notes add, the same for none as for no record."""
    text = json.dumps(sorted(narrow_paths(attached)), separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


def notes_problems(data: bytes, repository: str) -> list[str]:
    """Why `data` is not the notes record of `repository` that prepare writes."""
    if len(data) > NOTES_MAX_BYTES:
        return [f"{NOTES_FILE} is over {NOTES_MAX_BYTES} bytes"]
    try:
        record = AttachedNotes.model_validate(load_json(data.decode("utf-8")))
    except ValueError as error:
        return [f"{NOTES_FILE}: {explain(error)}"]
    if record.repository != repository_key(repository):
        return [f"{NOTES_FILE} is for {record.repository}, not {repository}"]
    return []


def overlap_problems(
    manifest: RunManifest, acceptance: AcceptanceManifest, attached: AttachedNotes | None
) -> list[str]:
    """The tasks every writable path of which a narrow note protects, with the notes that do.
    `acceptance` is as the file holds it, before the notes are added."""
    if attached is None:
        return []
    narrow = [note for note in attached.notes if note.kind is NoteKind.NARROW]
    defined = {check.id: check for check in acceptance.checks}
    problems = []
    for task in manifest.tasks:
        own = tuple(
            pattern
            for check_id in task.acceptance_checks
            if check_id in defined
            for pattern in defined[check_id].protected_paths
        )
        everything = (*own, *(note.text for note in narrow))
        if not task.writable_paths or not all(
            any(certainly_covers(pin, path) for pin in everything) for path in task.writable_paths
        ):
            continue
        if all(any(certainly_covers(pin, path) for pin in own) for path in task.writable_paths):
            continue
        blame = [
            f"{note.id} ({note.text})"
            for note in narrow
            if any(certainly_covers(note.text, path) for path in task.writable_paths)
        ]
        problems.append(
            f"note {', '.join(blame)} protects every path task {task.id} may write, so it could "
            "write nothing; drop the note or change the task"
        )
    return problems
