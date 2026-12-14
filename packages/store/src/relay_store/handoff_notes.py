"""The notes a run was prepared with, read back from its inputs, and notes proposed from a run."""

import hashlib
import threading
from collections.abc import Callable
from datetime import UTC, datetime

from relay_domain.handoff_notes import NOTES_FILE, AttachedNotes
from relay_domain.loading import load_json
from relay_domain.notes import Note, NoteOrigin, OriginKind, propose
from relay_store.inputs import Inputs
from relay_store.notes import NoteRecords

PROPOSAL_SECONDS = 5.0


def read_attached(inputs: Inputs, revision: str) -> AttachedNotes | None:
    """The notes attached to the run's inputs, or None when it was prepared without any."""
    if all(entry.path != NOTES_FILE for entry in inputs.index(revision).files):
        return None
    text = inputs.input_file(revision, NOTES_FILE).read_text("utf-8")
    return AttachedNotes.model_validate(load_json(text))


def proposal_id(*parts: str) -> str:
    """The id a proposal made from `parts` always gets, so asking again stores nothing new."""
    return "n-" + hashlib.sha256("\n".join(parts).encode()).hexdigest()[:8]


def propose_note(
    notes: NoteRecords | None,
    repository: str,
    text: str,
    kind: OriginKind,
    run_id: str | None,
    say: Callable[[str], None],
    note_id: str | None = None,
    seconds: float = PROPOSAL_SECONDS,
) -> Note | None:
    """Store `text` as a proposed note of `repository` and return it. None when `notes` is None,
    a note of that text is already there, or anything stops the write, which is only said. The
    write is given `seconds`; one still running then is left to finish on its own."""
    if notes is None:
        return None
    origin = NoteOrigin(kind=kind, run_id=run_id)
    outcome: list[Note | Exception | None] = []

    def write() -> None:
        try:
            _, note = notes.change(
                repository, lambda held: propose(held, text, origin, datetime.now(UTC), note_id)
            )
            outcome.append(note)
        except Exception as error:
            outcome.append(error)

    worker = threading.Thread(target=write, daemon=True)
    worker.start()
    worker.join(seconds)
    if not outcome:
        say(f"a note was not proposed for {repository}: the store took over {seconds:g} seconds")
        return None
    found = outcome[0]
    if isinstance(found, Exception):
        say(f"a note was not proposed for {repository}: {type(found).__name__}: {found}")
        return None
    return found
