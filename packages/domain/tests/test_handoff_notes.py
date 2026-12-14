from datetime import UTC, datetime

import pytest

from relay_domain import notes as rules
from relay_domain.events import Actor, ActorKind
from relay_domain.handoff_notes import (
    BRIEF_HEADING,
    AttachedNotes,
    attach,
    brief_with_notes,
)
from relay_domain.notes import NoteKind, NoteOrigin, NoteRefusedError, NoteStatus, OriginKind

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
HAND = NoteOrigin(kind=OriginKind.OWNER)
RUN = NoteOrigin(kind=OriginKind.RUN, run_id="0194f5a0-0000-7000-8000-000000000001")


def held_with(*items: tuple[str, NoteKind, NoteStatus]) -> rules.RepoNotes:
    held = rules.empty("Octo-Org/Example")
    for text, kind, status in items:
        held, _ = rules.add(
            held, text, kind, status, HAND, NOW, OWNER if status is NoteStatus.ACTIVE else None
        )
    return held


def test_a_repository_with_no_notes_attaches_nothing() -> None:
    assert attach(rules.empty("octo-org/example")) is None


def test_only_active_notes_are_attached_and_proposed_ones_are_counted() -> None:
    attached = attach(
        held_with(
            ("tests need docker", NoteKind.INFORM, NoteStatus.ACTIVE),
            ("src/billing/**", NoteKind.NARROW, NoteStatus.ACTIVE),
            ("retry once", NoteKind.INFORM, NoteStatus.PROPOSED),
        )
    )
    assert attached is not None
    assert [note.text for note in attached.notes] == ["tests need docker", "src/billing/**"]
    assert attached.proposed == 1
    assert attached.repository == "octo-org/example"


def test_a_record_holding_a_proposed_note_does_not_load() -> None:
    held = held_with(("retry once", NoteKind.INFORM, NoteStatus.PROPOSED))
    with pytest.raises(ValueError, match="only active notes"):
        AttachedNotes(repository="octo-org/example", notes=held.notes)


def test_the_brief_gets_the_inform_notes_and_only_those() -> None:
    attached = attach(
        held_with(
            ("tests need docker", NoteKind.INFORM, NoteStatus.ACTIVE),
            ("src/billing/**", NoteKind.NARROW, NoteStatus.ACTIVE),
            ("retry once", NoteKind.INFORM, NoteStatus.PROPOSED),
        )
    )
    assert brief_with_notes("# Goal\n\nDo it.\n", attached) == (
        f"# Goal\n\nDo it.\n\n{BRIEF_HEADING}\n- tests need docker\n"
    )
    only_narrow = attach(held_with(("src/billing/**", NoteKind.NARROW, NoteStatus.ACTIVE)))
    assert brief_with_notes("# Goal\n", only_narrow) == "# Goal\n"
    assert brief_with_notes("# Goal\n", None) == "# Goal\n"


def test_a_proposal_is_stored_proposed_and_a_repeat_changes_nothing() -> None:
    held, note = rules.propose(rules.empty("octo-org/example"), "Task api failed: x", RUN, NOW)
    assert note is not None
    assert (note.status, note.origin) == (NoteStatus.PROPOSED, RUN)
    again, repeated = rules.propose(held, "task API failed:   X", RUN, NOW)
    assert (again, repeated) == (held, None)


def test_a_proposal_is_cut_to_one_line_of_at_most_the_limit() -> None:
    _, note = rules.propose(rules.empty("octo-org/example"), "a\n" + "b " * 400, RUN, NOW)
    assert note is not None
    assert len(note.text) == rules.MAX_TEXT
    assert "\n" not in note.text


def test_a_proposal_with_a_credential_is_refused() -> None:
    with pytest.raises(NoteRefusedError) as error:
        rules.propose(rules.empty("octo-org/example"), "key ghp_" + "a1" * 18, RUN, NOW)
    assert error.value.code == "note_has_credential"
