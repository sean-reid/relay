"""`attachments/notes.json`: the active notes of the repository a run was prepared with.

An inform note goes into every task's brief. A narrow note is one more protected path on every
check, so the checks decide acceptance with it and a task fingerprint covers it.
"""

from typing import Literal, Self

from pydantic import Field, model_validator

from relay_domain.acceptance import AcceptanceManifest
from relay_domain.base import Contract
from relay_domain.identifiers import Repository
from relay_domain.notes import MAX_ACTIVE, Note, NoteKind, NoteStatus, RepoNotes, active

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

    @model_validator(mode="after")
    def _all_active(self) -> Self:
        if any(note.status is not NoteStatus.ACTIVE for note in self.notes):
            raise ValueError("only active notes are attached to a run")
        return self


def attach(held: RepoNotes) -> AttachedNotes | None:
    """What to record for `held`, or None when a run prepared with it has nothing to say."""
    live = active(held)
    proposed = len(held.notes) - len(live)
    if not live and not proposed:
        return None
    return AttachedNotes(repository=held.repository, notes=live, proposed=proposed)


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
