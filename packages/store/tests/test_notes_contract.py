import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from botocore.exceptions import EndpointConnectionError

from relay_domain import notes as rules
from relay_domain.events import Actor, ActorKind
from relay_domain.notes import (
    NoteKind,
    NoteOrigin,
    NoteRefusedError,
    NoteStatus,
    OriginKind,
    RepoNotes,
)
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_notes import DynamoNotes
from relay_store.errors import DamagedNotesError
from relay_store.local import LocalStore
from relay_store.local_notes import LocalNotes
from relay_store.notes import NoteRecords
from relay_store.records import Records

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
REPO = "octo-org/example"


@pytest.fixture
def notes(records: Records) -> NoteRecords:
    if isinstance(records, LocalStore):
        return LocalNotes(records)
    assert isinstance(records, DynamoRecords)
    return DynamoNotes(records)


def add(notes: NoteRecords, text: str, repository: str = REPO) -> str:
    return notes.change(
        repository,
        lambda held: rules.add(
            held,
            text,
            NoteKind.INFORM,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            NOW,
            OWNER,
        ),
    )[1].id


def damage(records: Records, repository: str, text: str = "{not json") -> None:
    if isinstance(records, LocalStore):
        (records.root / "repos" / repository.replace("/", "__") / "notes.json").write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get(f"REPO#{repository}", "NOTES", 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def test_a_repository_with_no_notes_reads_as_empty_at_version_zero(notes: NoteRecords) -> None:
    held = notes.read(REPO)
    assert (held.repository, held.version, held.notes) == (REPO, 0, ())


def test_a_change_is_stored_and_read_back_whole(notes: NoteRecords) -> None:
    first = add(notes, "docker tests need the socket")
    second = add(notes, "never touch the vendored tree")
    held = notes.read(REPO)
    assert [note.id for note in held.notes] == [first, second]
    assert held.version == 2
    changed, note = notes.change(REPO, lambda held: rules.drop(held, first))
    assert changed == notes.read(REPO)
    assert (note.id, changed.version, [item.id for item in changed.notes]) == (first, 3, [second])


def test_notes_are_kept_per_repository_and_without_regard_to_case(notes: NoteRecords) -> None:
    add(notes, "one", "Octo-Org/Example")
    add(notes, "other", "octo-org/other")
    assert [note.text for note in notes.read("OCTO-ORG/EXAMPLE").notes] == ["one"]
    assert [note.text for note in notes.read("octo-org/other").notes] == ["other"]
    assert notes.read("octo-org/elsewhere").notes == ()


def test_a_refused_change_stores_nothing(notes: NoteRecords) -> None:
    add(notes, "kept")
    with pytest.raises(NoteRefusedError):
        notes.change(REPO, lambda held: rules.drop(held, "n-00000000"))
    assert notes.read(REPO).version == 1


def test_an_edit_that_returns_what_it_was_given_stores_nothing(notes: NoteRecords) -> None:
    note_id = add(notes, "kept")
    held = notes.read(REPO)
    changed, _ = notes.change(REPO, lambda held: rules.accept(held, note_id, OWNER, NOW))
    assert changed == held
    assert notes.read(REPO).version == 1


def test_writers_racing_each_lose_nothing(notes: NoteRecords) -> None:
    start = threading.Barrier(6)
    failures: list[BaseException] = []

    def work(number: int) -> None:
        start.wait()
        try:
            add(notes, f"note {number}")
        except BaseException as error:
            failures.append(error)

    threads = [threading.Thread(target=work, args=(number,)) for number in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    held = notes.read(REPO)
    assert held.version == 6
    assert sorted(note.text for note in held.notes) == [f"note {n}" for n in range(6)]


def test_a_damaged_record_is_refused_by_every_call_and_never_overwritten(
    notes: NoteRecords, records: Records
) -> None:
    add(notes, "kept")
    damage(records, REPO)
    with pytest.raises(DamagedNotesError):
        notes.read(REPO)
    with pytest.raises(DamagedNotesError):
        add(notes, "second")
    with pytest.raises(DamagedNotesError):
        notes.read(REPO)
    assert notes.read("octo-org/other").notes == ()


def test_a_record_of_another_repository_is_damaged(
    notes: NoteRecords, records: Records, tmp_path: Path
) -> None:
    add(notes, "kept")
    stored = notes.read(REPO).model_dump_json().replace(REPO, "octo-org/other")
    damage(records, REPO, stored)
    with pytest.raises(DamagedNotesError):
        notes.read(REPO)


def test_a_stored_narrow_note_that_is_not_a_path_makes_the_record_damaged(
    notes: NoteRecords, records: Records
) -> None:
    notes.change(
        REPO,
        lambda held: rules.add(
            held,
            "src/billing/**",
            NoteKind.NARROW,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            NOW,
            OWNER,
        ),
    )
    damage(records, REPO, notes.read(REPO).model_dump_json().replace("src/billing/**", "src/./x"))
    with pytest.raises(DamagedNotesError):
        notes.read(REPO)
    with pytest.raises(DamagedNotesError):
        add(notes, "second")


def test_an_add_run_again_on_a_newer_record_lands_once(notes: NoteRecords) -> None:
    note_id = rules.new_id()

    def put_once(held: RepoNotes) -> tuple[RepoNotes, rules.Note]:
        return rules.add(
            held,
            "one",
            NoteKind.INFORM,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            NOW,
            OWNER,
            note_id,
        )

    first = notes.change(REPO, put_once)[1]
    again = notes.change(REPO, put_once)[1]
    assert again == first
    assert [note.id for note in notes.read(REPO).notes] == [note_id]
    assert notes.read(REPO).version == 1


def test_a_version_attribute_that_differs_from_the_record_is_damaged(
    notes: NoteRecords, records: Records
) -> None:
    add(notes, "kept")
    if isinstance(records, LocalStore):
        pytest.skip("the file store has no separate version")
    assert isinstance(records, DynamoRecords)
    item = records._get(f"REPO#{REPO}", "NOTES", 1e12)
    assert item is not None
    item["version"] = {"N": "7"}
    records.client.put_item(TableName=records.table_name, Item=item)
    with pytest.raises(DamagedNotesError):
        notes.read(REPO)


class LostReply:
    """A client whose first transaction lands, is overwritten by a rival, and then reports no reply."""

    def __init__(self, client: Any, rival: Callable[[], None]) -> None:
        self._client = client
        self._rival = rival
        self.lost = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)

    def transact_write_items(self, **arguments: Any) -> Any:
        sent = self._client.transact_write_items(**arguments)
        if not self.lost:
            self.lost = True
            self._rival()
            raise EndpointConnectionError(endpoint_url="http://dynamodb")
        return sent


def test_a_write_that_landed_and_was_overwritten_before_the_reply_is_not_added_twice(
    dynamo: DynamoRecords,
) -> None:
    rival = DynamoNotes(dynamo)

    def rival_adds() -> None:
        add(rival, "rival")

    flaky = LostReply(dynamo.client, rival_adds)
    mine = DynamoNotes(DynamoRecords(dynamo.table_name, cast(Any, flaky)))
    note_id = rules.new_id()
    changed, note = mine.change(
        REPO,
        lambda held: rules.add(
            held,
            "mine",
            NoteKind.INFORM,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            NOW,
            OWNER,
            note_id,
        ),
    )
    assert flaky.lost
    stored = rival.read(REPO)
    assert sorted(item.text for item in stored.notes) == ["mine", "rival"]
    assert note.id == note_id
    assert changed.version == stored.version
