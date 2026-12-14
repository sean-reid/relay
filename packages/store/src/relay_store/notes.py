"""What the owner keeps about each repository, and the contract both stores keep."""

from collections.abc import Callable
from typing import Protocol

from relay_domain.notes import RepoNotes


class NoteRecords(Protocol):
    """A repository's notes as one record, replaced whole by each change.

    `read` returns the record, or an empty one at version 0 when nothing was ever written. A
    stored record that does not load raises `DamagedNotesError` from every call and is never
    overwritten. `change` hands the record to `edit`, which returns the record to store and
    anything else the caller wants back; it is stored only if the record held at that moment is
    the one `edit` read, and `edit` runs again on the newer record otherwise. An `edit` that
    raises stores nothing, and one that returns the record it was given stores nothing.
    Repository names are compared without regard to case.
    """

    def read(self, repository: str) -> RepoNotes: ...

    def change[T](
        self, repository: str, edit: Callable[[RepoNotes], tuple[RepoNotes, T]]
    ) -> tuple[RepoNotes, T]: ...
