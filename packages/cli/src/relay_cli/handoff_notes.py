"""Write `attachments/notes.json`: the repository's active notes, read where the run's store is."""

from dataclasses import dataclass
from pathlib import Path

from relay_cli.auth import AuthError, LoginRequiredError
from relay_cli.notes import READ_SECONDS, parsed
from relay_cli.remote import ApiClient, RemoteError
from relay_domain.handoff_notes import (
    NOTES_FILE,
    NOTES_MAX_BYTES,
    AttachedNotes,
    attach,
    unread,
)
from relay_domain.loading import load_json
from relay_domain.notes import RepoNotes, empty
from relay_store.attachment import write_attachment
from relay_store.backend import Backend, file_backend
from relay_store.errors import StoreError


@dataclass(frozen=True)
class NotesFrom:
    """Where the repository's notes are: the API `client`, a file store opened as `backend`, or
    the file store at `root`, which is opened only if it exists. With none of them the notes are
    in a store this command cannot reach, and `blocked` says why."""

    client: ApiClient | None = None
    backend: Backend | None = None
    root: Path | None = None
    blocked: str | None = None


def read_record(source: NotesFrom, repository: str) -> RepoNotes:
    if source.client is not None:
        path = f"/repos/{repository}/notes"
        return parsed(source.client.json("GET", path, tries=1, timeout=READ_SECONDS))
    if source.backend is not None:
        return source.backend.notes.read(repository)
    if source.blocked is not None or source.root is None:
        raise StoreError(source.blocked or "there is no store to read the notes from")
    if not source.root.is_dir():
        return empty(repository)
    return file_backend(source.root).notes.read(repository)


def read_kept(directory: Path) -> AttachedNotes | None:
    """The notes attachment already in the directory, None when it is absent or unreadable."""
    path = directory / NOTES_FILE
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return AttachedNotes.model_validate(load_json(path.read_text("utf-8")))
    except (OSError, ValueError):
        return None


def write_notes(
    directory: Path, source: NotesFrom | None, repository: str
) -> tuple[AttachedNotes | None, list[str]]:
    """Record the notes `repository` has now, or remove a record left by an earlier prepare.
    Notes that cannot be read are recorded as unread and reported as a warning, never a problem.
    Returns what was recorded and the problems that stopped the write."""
    (directory / NOTES_FILE).unlink(missing_ok=True)
    if source is None:
        return None, []
    try:
        attached = attach(read_record(source, repository))
    except (RemoteError, AuthError, LoginRequiredError, StoreError, OSError) as error:
        attached = unread(repository, str(error))
    if attached is None:
        return None, []
    data = (attached.model_dump_json(indent=2) + "\n").encode()
    if len(data) > NOTES_MAX_BYTES:
        return None, [f"the notes record is {len(data)} bytes, over {NOTES_MAX_BYTES}"]
    write_attachment(directory, NOTES_FILE, data)
    return attached, []
