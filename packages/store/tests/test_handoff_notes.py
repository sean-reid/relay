"""Proposing a note from a run or a proof, on the file store and on DynamoDB Local."""

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from relay_domain import notes as rules
from relay_domain.events import Actor, ActorKind
from relay_domain.notes import NoteKind, NoteOrigin, NoteStatus, OriginKind
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_notes import DynamoNotes
from relay_store.handoff_notes import proposal_id, propose_note
from relay_store.local import LocalStore
from relay_store.local_notes import LocalNotes
from relay_store.notes import NoteRecords
from relay_store.records import Records

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
REPO = "octo-org/example"
RUN = "0194f5a0-0000-7000-8000-000000000001"


@pytest.fixture
def notes(records: Records) -> NoteRecords:
    if isinstance(records, LocalStore):
        return LocalNotes(records)
    assert isinstance(records, DynamoRecords)
    return DynamoNotes(records)


def said() -> tuple[list[str], Callable[[str], None]]:
    lines: list[str] = []
    return lines, lines.append


def test_a_proposal_is_stored_unaccepted_with_its_origin(notes: NoteRecords) -> None:
    lines, say = said()
    note = propose_note(
        notes, REPO, "  Task api\nfailed: the build broke ", OriginKind.RUN, RUN, say
    )
    assert note is not None
    assert notes.read(REPO).notes == (note,)
    assert (note.status, note.kind, note.accepted_by) == (
        NoteStatus.PROPOSED,
        NoteKind.INFORM,
        None,
    )
    assert (note.origin.kind, note.origin.run_id) == (OriginKind.RUN, RUN)
    assert note.text == "Task api failed: the build broke"
    assert lines == []


def test_a_long_reason_is_cut_to_the_limit(notes: NoteRecords) -> None:
    note = propose_note(notes, REPO, "x" * 900, OriginKind.RUN, RUN, said()[1])
    assert note is not None
    assert len(note.text) == rules.MAX_TEXT
    assert note.text.endswith("...")


def test_a_note_already_stored_is_not_proposed_again(notes: NoteRecords) -> None:
    actor = Actor(kind=ActorKind.OWNER, id="owner")
    notes.change(
        REPO,
        lambda held: rules.add(
            held,
            "Docker tests need the socket",
            NoteKind.INFORM,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            NOW,
            actor,
        ),
    )
    first = propose_note(notes, REPO, "retry once", OriginKind.PROVE, None, said()[1])
    assert first is not None
    for text in ("docker tests need the socket", "Retry once"):
        assert propose_note(notes, REPO, text, OriginKind.PROVE, None, said()[1]) is None
    assert len(notes.read(REPO).notes) == 2


def test_the_same_id_stores_one_note_however_often_it_is_asked(notes: NoteRecords) -> None:
    note_id = proposal_id(RUN, "api")
    one = propose_note(notes, REPO, "the same", OriginKind.RUN, RUN, said()[1], note_id)
    two = propose_note(notes, REPO, "something else", OriginKind.RUN, RUN, said()[1], note_id)
    assert one is not None
    assert two is not None
    assert two.id == one.id
    assert notes.read(REPO).notes == (one,)


def test_a_credential_is_refused_and_said_not_raised(notes: NoteRecords) -> None:
    lines, say = said()
    found = propose_note(
        notes, REPO, "Task api failed: token ghp_" + "a1" * 18, OriginKind.RUN, RUN, say
    )
    assert found is None
    assert notes.read(REPO).notes == ()
    assert len(lines) == 1
    assert "credential" in lines[0]
    assert "a1a1a1" not in lines[0]


def test_a_full_store_is_said_not_raised(notes: NoteRecords) -> None:
    def fill(held: rules.RepoNotes) -> tuple[rules.RepoNotes, None]:
        for number in range(rules.MAX_STORED):
            held, _ = rules.propose(held, f"note {number}", NoteOrigin(kind=OriginKind.PROVE), NOW)
        return held, None

    notes.change(REPO, fill)
    lines, say = said()
    assert propose_note(notes, REPO, "one more", OriginKind.RUN, RUN, say) is None
    assert len(notes.read(REPO).notes) == rules.MAX_STORED
    assert "holds 200 notes" in lines[0]


def test_no_store_is_no_proposal() -> None:
    assert propose_note(None, REPO, "anything", OriginKind.RUN, RUN, said()[1]) is None


class Slow:
    """Notes whose store does not answer until it is told to."""

    def __init__(self, inner: NoteRecords) -> None:
        self.inner = inner
        self.release = threading.Event()

    def read(self, repository: str) -> rules.RepoNotes:
        return self.inner.read(repository)

    def change[T](
        self, repository: str, edit: Callable[[rules.RepoNotes], tuple[rules.RepoNotes, T]]
    ) -> tuple[rules.RepoNotes, T]:
        self.release.wait(10)
        return self.inner.change(repository, edit)


def test_a_store_that_does_not_answer_holds_a_proposal_for_its_time_and_no_longer(
    notes: NoteRecords,
) -> None:
    slow = Slow(notes)
    lines, say = said()
    started = time.monotonic()
    assert propose_note(slow, REPO, "retry once", OriginKind.RUN, RUN, say, seconds=0.2) is None
    assert time.monotonic() - started < 2
    assert "took over 0.2 seconds" in lines[0]
    slow.release.set()
