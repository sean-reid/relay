"""A repository's notes in the DynamoDB table: the item `NOTES` under the partition key
`REPO#<owner>/<name>`, lower case.

The item holds the record as JSON beside its `version` and the `token` of the write that stored
it. A change is one transaction, compare-and-set on the version. A reply lost on the way is told
from a conflict by the token.
"""

import time
from collections.abc import Callable
from typing import TYPE_CHECKING
from uuid import uuid4

from relay_domain.notes import RepoNotes, empty, repository_key
from relay_store.dynamo_io import NOT_THERE, pause
from relay_store.dynamo_items import Item, n, s
from relay_store.errors import DamagedNotesError, StoreUnavailableError

if TYPE_CHECKING:
    from relay_store.dynamo import DynamoRecords

SORT_KEY = "NOTES"
HELD = "#version = :version"


def partition(repository: str) -> str:
    return f"REPO#{repository_key(repository)}"


class DynamoNotes:
    def __init__(self, records: "DynamoRecords") -> None:
        self._db = records

    def read(self, repository: str) -> RepoNotes:
        item = self._db._get(partition(repository), SORT_KEY, self._db._deadline())
        return empty(repository) if item is None else _record(item, repository)

    def change[T](
        self, repository: str, edit: Callable[[RepoNotes], tuple[RepoNotes, T]]
    ) -> tuple[RepoNotes, T]:
        db = self._db
        pk = partition(repository)
        deadline = db._deadline()
        token = uuid4().hex
        turn = 0
        while True:
            item = db._get(pk, SORT_KEY, deadline)
            held = empty(repository) if item is None else _record(item, repository)
            changed, result = edit(held)
            if changed.version == held.version:
                return changed, result
            fresh: Item = {
                "pk": s(pk),
                "sk": s(SORT_KEY),
                "record": s(changed.model_dump_json()),
                "version": n(changed.version),
                "token": s(token),
            }
            write = (
                db._put(fresh, NOT_THERE)
                if item is None
                else db._put(fresh, HELD, {":version": item["version"]})
            )
            if not db._transact([write], deadline) or db._token(pk, SORT_KEY, deadline) == token:
                return changed, result
            if time.monotonic() >= deadline:
                raise StoreUnavailableError(
                    f"the notes of {repository} were not confirmed; they may have been written"
                )
            pause(turn)
            turn += 1


def _record(item: Item, repository: str) -> RepoNotes:
    try:
        stamped = int(item["version"]["N"])
        record = RepoNotes.model_validate_json(item["record"]["S"])
    except (KeyError, ValueError, TypeError):
        raise _damaged(repository) from None
    if record.repository != repository_key(repository) or record.version != stamped:
        raise _damaged(repository)
    return record


def _damaged(repository: str) -> DamagedNotesError:
    return DamagedNotesError(f"the notes of {repository} are damaged and cannot be read")
