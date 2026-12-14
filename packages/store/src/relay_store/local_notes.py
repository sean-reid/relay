"""A repository's notes on local disk: `repos/<owner>__<name>/notes.json`, replaced atomically
under `notes.lock` in the same directory."""

from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

from relay_domain.notes import RepoNotes, empty, repository_key
from relay_store.errors import DamagedNotesError
from relay_store.fsio import dump, replace
from relay_store.scratch import run_lock

if TYPE_CHECKING:
    from relay_store.local import LocalStore

FILE = "notes.json"
LOCK = "notes.lock"


class LocalNotes:
    def __init__(self, store: "LocalStore") -> None:
        self._store = store

    def _directory(self, repository: str) -> Path:
        return self._store.root / "repos" / repository_key(repository).replace("/", "__")

    def read(self, repository: str) -> RepoNotes:
        return _read(self._directory(repository) / FILE, repository)

    def change[T](
        self, repository: str, edit: Callable[[RepoNotes], tuple[RepoNotes, T]]
    ) -> tuple[RepoNotes, T]:
        directory = self._directory(repository)
        directory.mkdir(parents=True, exist_ok=True)
        with run_lock(directory, LOCK):
            held = _read(directory / FILE, repository)
            changed, result = edit(held)
            if changed.version != held.version:
                replace(directory / FILE, dump(changed))
        return changed, result


def _read(path: Path, repository: str) -> RepoNotes:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return empty(repository)
    except OSError as error:
        raise _damaged(path) from error
    try:
        record = RepoNotes.model_validate_json(data.decode("utf-8"))
    except ValueError as error:
        raise _damaged(path) from error
    if record.repository != repository_key(repository):
        raise _damaged(path)
    return record


def _damaged(path: Path) -> DamagedNotesError:
    return DamagedNotesError(f"{path} is damaged and cannot be read")
