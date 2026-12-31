"""Notes `prove` proposes for the repository when the environment, not the check, is at fault."""

from collections.abc import Callable, Sequence
from pathlib import Path

from relay_domain.commandline import relay_command
from relay_domain.notes import OriginKind
from relay_store.backend import open_backend
from relay_store.handoff_notes import propose_note
from relay_store.notes import NoteRecords


def _notes(store: Path | None) -> NoteRecords:
    return open_backend(store).notes


def propose_all(
    repository: str,
    lines: Sequence[str],
    store: Path | None,
    say: Callable[[str], None],
    open_notes: Callable[[Path | None], NoteRecords] = _notes,
) -> None:
    """Propose each distinct line as a note of `repository` and say which were stored. Opening
    the store or writing a note never fails the command; the reason is said and prove goes on."""
    wanted = list(dict.fromkeys(lines))
    if not wanted:
        return
    try:
        notes = open_notes(store)
    except Exception as error:
        say(f"notes were not proposed for {repository}: {type(error).__name__}: {error}")
        return
    for line in wanted:
        found = propose_note(notes, repository, line, OriginKind.PROVE, None, say)
        if found is not None:
            say(
                f"proposed note {found.id}; {relay_command('notes')} {repository} accept {found.id}"
            )
