"""What the owner keeps about one repository between handoffs, and the rules every writer keeps.

A note informs a later brief or narrows it by naming one more protected path. Only the owner or
the controller writes one; a note a machine proposes reaches no prompt until the owner accepts it.
"""

import re
import secrets
from collections.abc import Sequence
from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import Field, TypeAdapter, ValidationError, model_validator

from relay_domain.base import Contract
from relay_domain.credentials import credential_start
from relay_domain.events import Actor, UtcDatetime
from relay_domain.identifiers import RelativeGlob, Repository, RunId

MAX_ACTIVE = 50
MAX_BRIEF_CHARS = 2000
MAX_TEXT = 300
MAX_STORED = 200
_ID = re.compile(r"n-[0-9a-f]{8}")
_GLOB = TypeAdapter(RelativeGlob)
WILDCARDS = "*?"


class NoteKind(StrEnum):
    INFORM = "inform"
    NARROW = "narrow"


class NoteStatus(StrEnum):
    ACTIVE = "active"
    PROPOSED = "proposed"
    DROPPED = "dropped"


class OriginKind(StrEnum):
    OWNER = "owner"
    PROVE = "prove"
    RUN = "run"


class NoteOrigin(Contract):
    kind: OriginKind
    run_id: RunId | None = None


def narrow_problem(text: str) -> str | None:
    """Why `text` is not a protected path a narrow note can hold, or None. A pattern is a
    repository-relative glob whose first segment is named, with no negation."""
    try:
        _GLOB.validate_python(text)
    except ValidationError as error:
        return error.errors()[0]["msg"].removeprefix("Value error, ")
    if text.startswith("!") or "!" in text:
        return "a pattern does not negate"
    if any(char in text.split("/")[0] for char in WILDCARDS):
        return "the first segment names a directory or file"
    return None


class Note(Contract):
    id: str = Field(pattern=_ID.pattern)
    text: str = Field(min_length=1, max_length=MAX_TEXT)
    kind: NoteKind
    status: NoteStatus
    origin: NoteOrigin
    created_at: UtcDatetime
    updated_at: UtcDatetime
    accepted_by: Actor | None = None

    @model_validator(mode="after")
    def _narrow_is_a_path(self) -> "Note":
        if self.kind is NoteKind.NARROW and (problem := narrow_problem(self.text)) is not None:
            raise ValueError(f"a narrow note holds a protected path: {problem}")
        return self


class RepoNotes(Contract):
    """Every note of one repository. `version` counts changes, starting at 0 for no record."""

    schema_version: Literal["1.0"] = "1.0"
    repository: Repository
    version: int = Field(ge=0)
    notes: tuple[Note, ...] = ()


class NoteRefusedError(ValueError):
    """A write the rules refuse. `code` names the rule and the message says what to change."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def repository_key(repository: str) -> str:
    """The name notes are kept under: GitHub treats owner and name without regard to case."""
    return repository.casefold()


def new_id() -> str:
    return f"n-{secrets.token_hex(4)}"


def empty(repository: str) -> RepoNotes:
    return RepoNotes(repository=repository_key(repository), version=0)


def active(held: RepoNotes) -> tuple[Note, ...]:
    return tuple(note for note in held.notes if note.status is NoteStatus.ACTIVE)


def waiting(held: RepoNotes) -> int:
    """How many notes are proposed and not yet accepted or dropped."""
    return sum(1 for note in held.notes if note.status is NoteStatus.PROPOSED)


def brief_text(notes: Sequence[Note]) -> str:
    """The active notes that would go into a brief, one per line."""
    return "\n".join(
        note.text
        for note in notes
        if note.status is NoteStatus.ACTIVE and note.kind is NoteKind.INFORM
    )


def fit(text: str) -> str:
    """`text` on one line, cut to the longest a note may be."""
    one = " ".join(text.split())
    return one if len(one) <= MAX_TEXT else one[: MAX_TEXT - 3].rstrip() + "..."


def check_text(text: str, kind: NoteKind) -> str:
    """The text trimmed, or a refusal naming the problem."""
    cleaned = text.strip()
    if not cleaned:
        raise NoteRefusedError("empty_note", "A note needs some text.")
    if len(cleaned) > MAX_TEXT:
        raise NoteRefusedError(
            "note_too_long", f"A note is at most {MAX_TEXT} characters; this one is {len(cleaned)}."
        )
    if len(cleaned.splitlines()) != 1 or not cleaned.isprintable():
        raise NoteRefusedError("note_not_one_line", "A note is one line of text.")
    found = credential_start(cleaned)
    if found is not None:
        raise NoteRefusedError(
            "note_has_credential",
            f"The text has something that looks like a credential, starting {found!r}. "
            "Notes never hold secrets, so say where to find it instead.",
        )
    if kind is NoteKind.NARROW and narrow_problem(cleaned) is not None:
        raise NoteRefusedError(
            "note_not_a_path",
            f"A narrow note is a repository-relative path or pattern such as src/billing/**: {narrow_problem(cleaned)}.",
        )
    return cleaned


def _find(held: RepoNotes, note_id: str) -> Note:
    for note in held.notes:
        if note.id == note_id and note.status is not NoteStatus.DROPPED:
            return note
    raise NoteRefusedError("unknown_note", f"No note {note_id} for {held.repository}.")


def _check_room(held: RepoNotes, notes: tuple[Note, ...]) -> None:
    now = RepoNotes(repository=held.repository, version=held.version, notes=notes)
    if len(notes) > MAX_STORED:
        raise NoteRefusedError(
            "too_many_notes", f"{held.repository} holds {MAX_STORED} notes; drop some first."
        )
    if len(active(now)) > MAX_ACTIVE:
        raise NoteRefusedError(
            "too_many_active",
            f"{held.repository} has {MAX_ACTIVE} active notes already; drop one first.",
        )
    used = len(brief_text(active(now)))
    if used > MAX_BRIEF_CHARS:
        raise NoteRefusedError(
            "brief_too_long",
            f"The active notes would put {used} characters into a brief, over {MAX_BRIEF_CHARS}; "
            "drop or shorten one first.",
        )


def _stored(held: RepoNotes, notes: tuple[Note, ...]) -> RepoNotes:
    _check_room(held, notes)
    return held.model_copy(update={"notes": notes, "version": held.version + 1})


def _replaced(held: RepoNotes, note: Note) -> tuple[Note, ...]:
    return tuple(note if item.id == note.id else item for item in held.notes)


def add(
    held: RepoNotes,
    text: str,
    kind: NoteKind,
    status: NoteStatus,
    origin: NoteOrigin,
    now: datetime,
    accepted_by: Actor | None = None,
    note_id: str | None = None,
) -> tuple[RepoNotes, Note]:
    """`held` with one more note, and that note. An active note is accepted by `accepted_by`.

    A caller that may be run again on a newer record passes the same `note_id` each time, and a
    note with that id already held is returned as it is.
    """
    if note_id is not None:
        for held_note in held.notes:
            if held_note.id == note_id:
                return held, held_note
    if status is NoteStatus.ACTIVE and accepted_by is None:
        raise NoteRefusedError("not_accepted", "An active note needs someone who accepted it.")
    note = Note(
        id=note_id or new_id(),
        text=check_text(text, kind),
        kind=kind,
        status=status,
        origin=origin,
        created_at=now,
        updated_at=now,
        accepted_by=accepted_by if status is NoteStatus.ACTIVE else None,
    )
    return _stored(held, (*held.notes, note)), note


def edit(held: RepoNotes, note_id: str, text: str, now: datetime) -> tuple[RepoNotes, Note]:
    note = _find(held, note_id)
    changed = note.model_copy(update={"text": check_text(text, note.kind), "updated_at": now})
    return _stored(held, _replaced(held, changed)), changed


def accept(held: RepoNotes, note_id: str, actor: Actor, now: datetime) -> tuple[RepoNotes, Note]:
    note = _find(held, note_id)
    if note.status is NoteStatus.ACTIVE:
        return held, note
    changed = note.model_copy(
        update={"status": NoteStatus.ACTIVE, "accepted_by": actor, "updated_at": now}
    )
    return _stored(held, _replaced(held, changed)), changed


def drop(held: RepoNotes, note_id: str) -> tuple[RepoNotes, Note]:
    """`held` without the note. A note a machine proposed stays as a dropped record, so the same
    text is not proposed again."""
    note = _find(held, note_id)
    if note.origin.kind is OriginKind.OWNER:
        kept = tuple(item for item in held.notes if item.id != note_id)
    else:
        gone = note.model_copy(update={"status": NoteStatus.DROPPED, "accepted_by": None})
        kept = _replaced(held, gone)
    return held.model_copy(update={"notes": kept, "version": held.version + 1}), note


def propose(
    held: RepoNotes, text: str, origin: NoteOrigin, now: datetime, note_id: str | None = None
) -> tuple[RepoNotes, Note | None]:
    """`held` with `text` as a proposed inform note, and that note; `held` itself and None when a
    note of the same text is already there, active, proposed or dropped. A full record gives up
    its oldest dropped note to make room."""
    cleaned = check_text(fit(text), NoteKind.INFORM)
    wanted = cleaned.casefold()
    if any(item.kind is NoteKind.INFORM and item.text.casefold() == wanted for item in held.notes):
        return held, None
    if len(held.notes) >= MAX_STORED:
        oldest = next((item for item in held.notes if item.status is NoteStatus.DROPPED), None)
        if oldest is not None:
            held = held.model_copy(
                update={"notes": tuple(item for item in held.notes if item.id != oldest.id)}
            )
    return add(held, cleaned, NoteKind.INFORM, NoteStatus.PROPOSED, origin, now, None, note_id)
