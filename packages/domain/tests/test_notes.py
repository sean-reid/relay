from datetime import UTC, datetime

import pytest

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

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
BY_HAND = NoteOrigin(kind=OriginKind.OWNER)
FROM_RUN = NoteOrigin(kind=OriginKind.RUN, run_id="0194f5a0-0000-7000-8000-000000000001")


def put(
    held: RepoNotes,
    text: str,
    kind: NoteKind = NoteKind.INFORM,
    status: NoteStatus = NoteStatus.ACTIVE,
    origin: NoteOrigin = BY_HAND,
) -> RepoNotes:
    return rules.add(held, text, kind, status, origin, NOW, OWNER)[0]


def refusal(error: pytest.ExceptionInfo[NoteRefusedError]) -> str:
    return error.value.code


def test_an_added_note_is_stored_with_its_origin_and_who_accepted_it() -> None:
    held, note = rules.add(
        rules.empty("Octo-Org/Example"),
        "  integration tests need the docker socket  ",
        NoteKind.INFORM,
        NoteStatus.ACTIVE,
        BY_HAND,
        NOW,
        OWNER,
    )
    assert held.repository == "octo-org/example"
    assert held.version == 1
    assert held.notes == (note,)
    assert note.text == "integration tests need the docker socket"
    assert (note.created_at, note.updated_at, note.accepted_by) == (NOW, NOW, OWNER)
    assert (note.id[:2], len(note.id)) == ("n-", 10)


def test_a_proposed_note_has_no_one_who_accepted_it_until_the_owner_does() -> None:
    held = put(rules.empty("octo-org/example"), "build with make -j1", status=NoteStatus.PROPOSED)
    (proposed,) = held.notes
    assert proposed.accepted_by is None
    assert rules.brief_text(held.notes) == ""
    accepted, note = rules.accept(held, proposed.id, OWNER, NOW)
    assert (note.status, note.accepted_by) == (NoteStatus.ACTIVE, OWNER)
    assert rules.brief_text(accepted.notes) == "build with make -j1"
    again, same = rules.accept(accepted, proposed.id, Actor(kind=ActorKind.OWNER, id="x"), NOW)
    assert (again, same) == (accepted, note)


def test_an_active_note_needs_someone_who_accepted_it() -> None:
    with pytest.raises(NoteRefusedError) as error:
        rules.add(
            rules.empty("octo-org/example"),
            "x",
            NoteKind.INFORM,
            NoteStatus.ACTIVE,
            BY_HAND,
            NOW,
        )
    assert refusal(error) == "not_accepted"


def test_edit_changes_the_text_and_the_time_and_drop_removes_the_note() -> None:
    held = put(rules.empty("octo-org/example"), "one")
    (note,) = held.notes
    later = datetime(2026, 12, 14, tzinfo=UTC)
    edited, changed = rules.edit(held, note.id, "two", later)
    assert (changed.text, changed.created_at, changed.updated_at) == ("two", NOW, later)
    assert edited.version == 2
    dropped, gone = rules.drop(edited, note.id)
    assert (dropped.notes, gone.id, dropped.version) == ((), note.id, 3)
    with pytest.raises(NoteRefusedError) as error:
        rules.drop(dropped, note.id)
    assert refusal(error) == "unknown_note"


def test_a_note_that_is_empty_long_or_several_lines_is_refused() -> None:
    held = rules.empty("octo-org/example")
    for text, code in (
        ("   ", "empty_note"),
        ("x" * (rules.MAX_TEXT + 1), "note_too_long"),
        ("one\ntwo", "note_not_one_line"),
        ("one\rtwo", "note_not_one_line"),
        ("one\u2028two", "note_not_one_line"),
    ):
        with pytest.raises(NoteRefusedError) as error:
            put(held, text)
        assert refusal(error) == code
    assert len(put(held, "x" * rules.MAX_TEXT).notes) == 1


@pytest.mark.parametrize(
    "text",
    [
        "deploy with ghp_abcdefghijklmnopqrstuvwxyz0123456789",
        "clone https://user:hunter2@example.com/octo-org/example.git",
        "call https://api.example.com/v1?access_token=abc123",
        "send Authorization: Bearer abcdefghijklmnop1234",
        "use AKIAABCDEFGHIJKLMNOP for the bucket",
    ],
)
def test_text_that_looks_like_a_credential_is_refused_and_says_where(text: str) -> None:
    with pytest.raises(NoteRefusedError) as error:
        put(rules.empty("octo-org/example"), text)
    assert refusal(error) == "note_has_credential"
    assert "starting" in str(error.value)
    assert text not in str(error.value)


def test_a_narrow_note_is_one_relative_path_or_pattern() -> None:
    held = rules.empty("octo-org/example")
    assert put(held, "src/billing/**", NoteKind.NARROW).notes[0].kind is NoteKind.NARROW
    assert put(held, "migrations/*.sql", NoteKind.NARROW).version == 1
    for text in (
        "/etc/passwd",
        "../outside",
        "src/../x",
        ".",
        "src/./x",
        ".git",
        "src/.git/hooks",
        "!src/**",
        "*/x",
        "**",
        "src/[ab]",
        "src/billing/",
    ):
        with pytest.raises(NoteRefusedError) as error:
            put(held, text, NoteKind.NARROW)
        assert refusal(error) == "note_not_a_path"


def test_the_fifty_first_active_note_is_refused_but_proposed_ones_do_not_count() -> None:
    held = rules.empty("octo-org/example")
    for number in range(rules.MAX_ACTIVE):
        held = put(held, f"note {number}")
    with pytest.raises(NoteRefusedError) as error:
        put(held, "one too many")
    assert refusal(error) == "too_many_active"
    held = put(held, "waiting", status=NoteStatus.PROPOSED, origin=FROM_RUN)
    with pytest.raises(NoteRefusedError) as error:
        rules.accept(held, held.notes[-1].id, OWNER, NOW)
    assert refusal(error) == "too_many_active"
    dropped, _ = rules.drop(held, held.notes[0].id)
    assert len(rules.active(rules.accept(dropped, dropped.notes[-1].id, OWNER, NOW)[0])) == 50


def test_active_text_for_a_brief_is_capped_at_two_thousand_characters() -> None:
    held = rules.empty("octo-org/example")
    for _ in range(6):
        held = put(held, "x" * 300)
    assert len(rules.brief_text(held.notes)) == 6 * 300 + 5
    with pytest.raises(NoteRefusedError) as error:
        put(held, "y" * 300)
    assert refusal(error) == "brief_too_long"
    assert "2000" in str(error.value)
    assert len(put(held, "y" * 100).notes) == 7


def test_a_protected_path_does_not_count_against_the_brief() -> None:
    held = rules.empty("octo-org/example")
    for _ in range(6):
        held = put(held, "x" * 300)
    assert len(put(held, "src/billing/**", NoteKind.NARROW).notes) == 7


def test_an_edit_that_would_pass_the_brief_cap_is_refused_and_shortening_is_not() -> None:
    held = rules.empty("octo-org/example")
    for _ in range(6):
        held = put(held, "x" * 300)
    held = put(held, "short")
    last = held.notes[-1]
    with pytest.raises(NoteRefusedError) as error:
        rules.edit(held, last.id, "y" * 300, NOW)
    assert refusal(error) == "brief_too_long"
    assert rules.edit(held, last.id, "shorter", NOW)[1].text == "shorter"


def test_an_edit_that_adds_a_credential_is_refused() -> None:
    held = put(rules.empty("octo-org/example"), "one")
    with pytest.raises(NoteRefusedError) as error:
        rules.edit(held, held.notes[0].id, "ghp_abcdefghijklmnopqrstuvwxyz0123456789", NOW)
    assert refusal(error) == "note_has_credential"


def test_a_repository_holds_at_most_two_hundred_notes_proposed_ones_included() -> None:
    held = rules.empty("octo-org/example")
    for number in range(rules.MAX_STORED):
        held = put(held, f"p{number}", status=NoteStatus.PROPOSED, origin=FROM_RUN)
    with pytest.raises(NoteRefusedError) as error:
        put(held, "one more", status=NoteStatus.PROPOSED, origin=FROM_RUN)
    assert refusal(error) == "too_many_notes"


def test_a_stored_narrow_note_that_breaks_the_path_rules_does_not_load() -> None:
    held = put(rules.empty("octo-org/example"), "src/billing/**", NoteKind.NARROW)
    stored = held.model_dump_json()
    assert RepoNotes.model_validate_json(stored) == held
    for bad in ("src/./x", ".git", "!src", "*/x", "../x"):
        with pytest.raises(ValueError, match="protected path"):
            RepoNotes.model_validate_json(stored.replace("src/billing/**", bad))
