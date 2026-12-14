from datetime import UTC, datetime

import pytest

from relay_domain import notes as rules
from relay_domain.carry import NO_PROTECTED
from relay_domain.events import Actor, ActorKind
from relay_domain.handoff_notes import (
    BRIEF_HEADING,
    AttachedNotes,
    attach,
    brief_with_notes,
    narrow_digest,
    skipped,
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


def test_a_dropped_machine_proposal_stays_as_a_record_and_is_not_proposed_again() -> None:
    held, note = rules.propose(rules.empty("octo-org/example"), "Task api ran out", RUN, NOW)
    assert note is not None
    dropped, _ = rules.drop(held, note.id)
    assert [item.status for item in dropped.notes] == [NoteStatus.DROPPED]
    assert rules.waiting(dropped) == 0
    assert attach(dropped) is None
    again, repeated = rules.propose(dropped, "TASK api ran   out", RUN, NOW)
    assert (again, repeated) == (dropped, None)
    with pytest.raises(NoteRefusedError):
        rules.accept(dropped, note.id, OWNER, NOW)


def test_an_owner_note_is_removed_when_dropped() -> None:
    held = held_with(("tests need docker", NoteKind.INFORM, NoteStatus.ACTIVE))
    assert rules.drop(held, held.notes[0].id)[0].notes == ()


def test_dropped_records_are_capped_and_never_fill_the_stored_limit() -> None:
    held = rules.empty("octo-org/example")
    for number in range(rules.MAX_DROPPED + 20):
        held, note = rules.propose(held, f"note {number}", RUN, NOW)
        assert note is not None
        held, _ = rules.drop(held, note.id)
    assert len(held.notes) == rules.MAX_DROPPED
    assert "note 0" not in [item.text for item in held.notes]


def test_the_owner_can_add_to_a_record_full_of_proposals_and_dropped_notes() -> None:
    held = rules.empty("octo-org/example")
    for number in range(rules.MAX_STORED):
        held, _ = rules.propose(held, f"waiting {number}", RUN, NOW)
    for note in held.notes[: rules.MAX_DROPPED]:
        held, _ = rules.drop(held, note.id)
    assert len(held.notes) == rules.MAX_STORED
    added, _ = rules.add(
        held, "tests need docker", NoteKind.INFORM, NoteStatus.ACTIVE, HAND, NOW, OWNER
    )
    assert len(rules.active(added)) == 1


def test_a_run_prepared_without_notes_holds_none() -> None:
    assert skipped("Octo-Org/Example").repository == "octo-org/example"
    held = held_with(("tests need docker", NoteKind.INFORM, NoteStatus.ACTIVE))
    with pytest.raises(ValueError, match="without notes holds none"):
        AttachedNotes(repository="octo-org/example", skipped=True, notes=held.notes)


def test_the_protected_path_digest_is_the_same_for_no_record_and_for_no_narrow_note() -> None:
    inform = attach(held_with(("tests need docker", NoteKind.INFORM, NoteStatus.ACTIVE)))
    narrow = attach(held_with(("src/billing/**", NoteKind.NARROW, NoteStatus.ACTIVE)))
    assert narrow_digest(None) == narrow_digest(inform) == NO_PROTECTED
    assert narrow_digest(narrow) != NO_PROTECTED
