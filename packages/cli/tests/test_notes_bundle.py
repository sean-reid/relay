"""What prepare, review and the store's input checks do with a bundle's notes record."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_remote import runner

from relay_cli.handoff_notes import NotesFrom
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_cli.review import build
from relay_domain import notes as rules
from relay_domain.bundle import INDEX_FILE, BundleIndex
from relay_domain.events import Actor, ActorKind
from relay_domain.handoff_notes import NOTES_FILE, NOTES_MAX_BYTES
from relay_domain.loading import load_json
from relay_domain.notes import NoteKind, NoteOrigin, NoteStatus, OriginKind
from relay_store.backend import Backend, file_backend
from relay_store.verify import input_problems
from repo_fixture import Repo

REPO = "OWNER/REPO"
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)


@pytest.fixture
def backend(tmp_path: Path) -> Backend:
    return file_backend(tmp_path / "store")


def put(backend: Backend, text: str, kind: NoteKind = NoteKind.INFORM) -> str:
    return backend.notes.change(
        REPO,
        lambda held: rules.add(
            held,
            text,
            kind,
            NoteStatus.ACTIVE,
            NoteOrigin(kind=OriginKind.OWNER),
            NOW,
            Actor(kind=ActorKind.OWNER, id="owner"),
        ),
    )[1].id


def checked(handoff: Path, replacement: bytes | None = None) -> list[str]:
    index = BundleIndex.model_validate(load_json((handoff / INDEX_FILE).read_text()))

    def read(name: str) -> bytes:
        if name == NOTES_FILE and replacement is not None:
            return replacement
        return (handoff / name).read_bytes()

    return input_problems(index, read)[1]


def record(handoff: Path) -> dict[str, object]:
    found: dict[str, object] = json.loads((handoff / NOTES_FILE).read_text())
    return found


def test_a_notes_record_prepare_wrote_has_no_problem(
    backend: Backend, repo: Repo, handoff: Path
) -> None:
    put(backend, "tests need docker")
    assert prepare(handoff, repo.root, notes_from=NotesFrom(backend=backend)).ready
    assert checked(handoff) == []


def test_the_store_refuses_a_notes_record_that_is_not_a_clean_one(
    backend: Backend, repo: Repo, handoff: Path
) -> None:
    put(backend, "tests need docker")
    assert prepare(handoff, repo.root, notes_from=NotesFrom(backend=backend)).ready
    good = record(handoff)

    def refused(change: dict[str, object]) -> list[str]:
        return checked(handoff, json.dumps({**good, **change}).encode())

    assert any(NOTES_FILE in item for item in checked(handoff, b"{not json"))
    other = refused({"repository": "someone/else"})
    assert other == [f"{NOTES_FILE} is for someone/else, not {REPO}"]
    notes = good["notes"]
    assert isinstance(notes, list)
    proposed = [{**notes[0], "status": "proposed", "accepted_by": None}]
    assert any("only active notes" in item for item in refused({"notes": proposed}))
    assert checked(handoff, b" " * (NOTES_MAX_BYTES + 1)) == [
        f"{NOTES_FILE} is over {NOTES_MAX_BYTES} bytes"
    ]


def test_review_refuses_a_notes_record_edited_after_prepare(
    backend: Backend, repo: Repo, handoff: Path
) -> None:
    put(backend, "tests need docker")
    assert prepare(handoff, repo.root, notes_from=NotesFrom(backend=backend)).ready
    changed = record(handoff) | {"proposed": 7}
    (handoff / NOTES_FILE).write_text(json.dumps(changed))
    shown = build(handoff, repo.root)
    assert shown["status"] == "not_current"
    assert any(NOTES_FILE in item for item in shown["reasons"])


def test_a_narrow_note_over_every_path_a_task_may_write_is_refused_with_its_id(
    backend: Backend, repo: Repo, handoff: Path
) -> None:
    note_id = put(backend, "src/**", NoteKind.NARROW)
    result = prepare(handoff, repo.root, notes_from=NotesFrom(backend=backend))
    assert not result.ready
    assert result.problems == [
        f"note {note_id} (src/**) protects every path task rust-implementation may write, "
        "so it could write nothing; drop the note or change the task"
    ]


def test_a_narrow_note_over_part_of_what_a_task_may_write_is_accepted(
    backend: Backend, repo: Repo, handoff: Path
) -> None:
    put(backend, "src/billing/**", NoteKind.NARROW)
    assert prepare(handoff, repo.root, notes_from=NotesFrom(backend=backend)).ready


def damaged_store(tmp_path: Path) -> Path:
    root = tmp_path / "store"
    (root / "repos" / "owner__repo").mkdir(parents=True)
    (root / "repos" / "owner__repo" / "notes.json").write_text("{x")
    return root


def test_notes_that_cannot_be_read_stop_prepare_and_say_how_to_go_on(
    repo: Repo, handoff: Path, tmp_path: Path
) -> None:
    result = prepare(handoff, repo.root, notes_from=NotesFrom(root=damaged_store(tmp_path)))
    assert not result.ready
    assert len(result.problems) == 1
    assert result.problems[0].startswith(f"the notes of {REPO} could not be read: ")
    assert result.problems[0].endswith("or pass --without-notes to prepare without them")
    assert not (handoff / NOTES_FILE).exists()


def test_without_notes_prepares_records_the_choice_and_review_says_so(
    repo: Repo, handoff: Path, tmp_path: Path
) -> None:
    root = damaged_store(tmp_path)
    done = runner.invoke(
        app,
        [
            "prepare",
            str(handoff),
            "--repo",
            str(repo.root),
            "--store",
            str(root),
            "--without-notes",
        ],
    )
    assert done.exit_code == 0, done.output
    assert record(handoff)["skipped"] is True
    shown = runner.invoke(
        app, ["review", str(handoff), "--repo", str(repo.root), "--store", str(root)]
    ).output
    assert "NOTES" in shown
    assert "No notes apply to this run: the handoff was prepared with --without-notes" in shown
    assert checked(handoff) == []


def test_prepare_reads_no_store_that_is_not_there_and_makes_none(
    repo: Repo, handoff: Path, tmp_path: Path
) -> None:
    root = tmp_path / "absent"
    assert prepare(handoff, repo.root, notes_from=NotesFrom(root=root)).ready
    assert not root.exists()
    assert not (handoff / NOTES_FILE).exists()


def test_prepare_refuses_with_an_api_that_cannot_be_reached_and_goes_on_with_the_flag(
    repo: Repo, handoff: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("RELAY_API_URL", "http://127.0.0.1:9")
    done = runner.invoke(app, ["prepare", str(handoff), "--repo", str(repo.root)])
    assert done.exit_code == 1, done.output
    assert "could not be read" in done.output
    flagged = runner.invoke(
        app, ["prepare", str(handoff), "--repo", str(repo.root), "--without-notes"]
    )
    assert flagged.exit_code == 0, flagged.output


def test_prepare_refuses_when_the_login_is_missing_too(
    repo: Repo, handoff: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in (
        ("RELAY_API_URL", "http://127.0.0.1:9"),
        ("RELAY_AUTH_URL", "http://127.0.0.1:9"),
        ("RELAY_AUTH_ISSUER", "http://127.0.0.1:9"),
        ("RELAY_CLI_CLIENT_ID", "relay-cli"),
    ):
        monkeypatch.setenv(name, value)
    done = runner.invoke(app, ["prepare", str(handoff), "--repo", str(repo.root)])
    assert done.exit_code == 1, done.output
    assert "could not be read" in done.output
