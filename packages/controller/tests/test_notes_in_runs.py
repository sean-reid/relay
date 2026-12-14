"""Notes reach a run through the real stores: prepare records them, the controller briefs with them
and protects with them, and a task that fails for good proposes one."""

import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from carry_support import WITHOUT_GUIDE, Clock, first, states, work
from slice_support import (
    GOOD,
    OWNER,
    altered,
    metered,
    prepare_slice,
    submit_slice_to,
    write,
)

from relay_cli.carry import CarryFrom
from relay_cli.gates import gross_ceiling
from relay_cli.handoff_notes import NotesFrom
from relay_cli.prepare import prepare
from relay_cli.review import build
from relay_cli.review_text import render
from relay_cli.submit import submit
from relay_controller.scripted import ScriptedWorker
from relay_controller.worker import Assignment
from relay_controller.workspace import Workspace
from relay_domain import notes as rules
from relay_domain.events import Actor, ActorKind
from relay_domain.handoff_notes import BRIEF_HEADING, NOTES_FILE
from relay_domain.notes import (
    MAX_STORED,
    NoteKind,
    NoteOrigin,
    NoteStatus,
    OriginKind,
    RepoNotes,
)
from relay_domain.results import TaskResult
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.backend import Backend, file_backend
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_notes import SORT_KEY, DynamoNotes, partition
from relay_store.local_notes import LocalNotes
from relay_store.notes import NoteRecords
from repo_fixture import Repo

REPO = "OWNER/REPO"
NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
BY_HAND = NoteOrigin(kind=OriginKind.OWNER)
INFORM = "integration tests need the docker socket"
NARROW = "src/api.txt"
PROPOSED = "retry the flaky check once"


def put_id(
    notes: NoteRecords,
    text: str,
    kind: NoteKind = NoteKind.INFORM,
) -> str:
    actor = Actor(kind=ActorKind.OWNER, id="owner")
    return notes.change(
        REPO, lambda held: rules.add(held, text, kind, NoteStatus.ACTIVE, BY_HAND, NOW, actor)
    )[1].id


def put(
    notes: NoteRecords,
    text: str,
    kind: NoteKind = NoteKind.INFORM,
    status: NoteStatus = NoteStatus.ACTIVE,
    origin: NoteOrigin = BY_HAND,
) -> None:
    actor = Actor(kind=ActorKind.OWNER, id="owner")
    notes.change(REPO, lambda held: rules.add(held, text, kind, status, origin, NOW, actor))


class Briefed(ScriptedWorker):
    """Plays the script and keeps the brief each task was given."""

    def __init__(self, workspace: Workspace, briefs: dict[str, str]) -> None:
        super().__init__(GOOD, workspace.commit_all)
        self.briefs = briefs

    def work(self, assignment: Assignment) -> TaskResult:
        self.briefs[assignment.task.id] = assignment.brief
        return super().work(assignment)


def test_notes_go_from_prepare_through_review_into_the_brief_and_the_scope_check(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    put(backend.notes, INFORM)
    put(backend.notes, NARROW, NoteKind.NARROW)
    put(
        backend.notes,
        PROPOSED,
        status=NoteStatus.PROPOSED,
        origin=NoteOrigin(kind=OriginKind.PROVE),
    )

    directory, prepared = prepare_slice(repo, notes_from=NotesFrom(backend=backend))
    assert prepared.manifest is not None
    assert NOTES_FILE in {entry.path for entry in prepared.index.files}  # type: ignore[union-attr]

    screen = render(build(directory, repo.root))
    block = screen.split("\nNOTES\n")[1].split("\n\n")[0].splitlines()
    assert [line.strip().split("  ")[1] for line in block[:2]] == [
        f"inform: {INFORM}",
        f"narrow: {NARROW}",
    ]
    assert block[2].strip() == (
        "1 proposed note not used; agentctl notes owner/repo lists them, and accept ID adds one"
    )

    ceiling = str(gross_ceiling(prepared.manifest, prepared.carried))
    run_id = submit(
        directory, backend.records, backend.inputs, OWNER, clock(), approve_ceiling=ceiling
    ).run.run_id
    shutil.rmtree(directory)

    briefs: dict[str, str] = {}
    done = work(backend, run_id, clock, lambda workspace: Briefed(workspace, briefs))

    assert done.state is RunState.INCOMPLETE
    assert states(backend, run_id)["api"] is TaskState.FAILED
    refused = backend.records.attempts(run_id, "api")[0]
    assert refused.state is AttemptState.REJECTED
    assert f"{NARROW} is protected by check api-has-reach" in refused.detail
    assert set(briefs) >= {"api", "cli"}
    for text in briefs.values():
        assert text.endswith(f"{BRIEF_HEADING}\n- {INFORM}\n")
        assert PROPOSED not in text
        assert NARROW not in text


def test_a_run_prepared_without_notes_has_no_block_and_an_unchanged_brief(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    directory, prepared = prepare_slice(repo, notes_from=NotesFrom(backend=backend))
    assert prepared.index is not None
    assert NOTES_FILE not in {entry.path for entry in prepared.index.files}
    assert "NOTES" not in render(build(directory, repo.root))


def test_a_proposal_alone_shows_the_count_and_reaches_no_brief(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    put(
        backend.notes,
        PROPOSED,
        status=NoteStatus.PROPOSED,
        origin=NoteOrigin(kind=OriginKind.PROVE),
    )
    directory, _ = prepare_slice(repo, notes_from=NotesFrom(backend=backend))
    screen = render(build(directory, repo.root))
    assert "1 proposed note not used" in screen


def damage(notes: NoteRecords) -> None:
    if isinstance(notes, LocalNotes):
        (notes._store.root / "repos" / "owner__repo" / "notes.json").write_text("{x")
        return
    assert isinstance(notes, DynamoNotes)
    item = notes._db._get(partition(REPO), SORT_KEY, 1e12)
    assert item is not None
    item["record"] = {"S": "{x"}
    notes._db.client.put_item(TableName=notes._db.table_name, Item=item)


@pytest.fixture(params=["file", "dynamodb"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    """The file store for runs, with the notes in the file store or in DynamoDB Local."""
    base = file_backend(tmp_path / "store")
    if request.param == "file":
        return base
    records: DynamoRecords = request.getfixturevalue("dynamo")
    return replace(base, notes=DynamoNotes(records))


def stored(backend: Backend) -> RepoNotes:
    return backend.notes.read(REPO)


def test_a_task_that_fails_for_good_proposes_a_note_once(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    work(
        backend,
        run_id,
        clock,
        lambda w: ScriptedWorker(WITHOUT_GUIDE, w.commit_all),
        notes=backend.notes,
    )
    (note,) = stored(backend).notes
    assert (note.status, note.kind) == (NoteStatus.PROPOSED, NoteKind.INFORM)
    assert (note.origin.kind, note.origin.run_id) == (OriginKind.RUN, run_id)
    assert note.text == "Task guide ran out of attempts"
    assert len(note.text) <= rules.MAX_TEXT

    again = submit_slice_to(repo, backend.records, backend.inputs, at=NOW)
    work(
        backend,
        again,
        clock,
        lambda w: ScriptedWorker(WITHOUT_GUIDE, w.commit_all),
        notes=backend.notes,
    )
    assert stored(backend).notes == (note,)

    backend.notes.change(
        REPO,
        lambda held: rules.accept(held, note.id, Actor(kind=ActorKind.OWNER, id="owner"), NOW),
    )
    third = submit_slice_to(repo, backend.records, backend.inputs, at=NOW)
    work(
        backend,
        third,
        clock,
        lambda w: ScriptedWorker(WITHOUT_GUIDE, w.commit_all),
        notes=backend.notes,
    )
    (kept,) = stored(backend).notes
    assert kept.status is NoteStatus.ACTIVE


def test_a_dropped_proposal_does_not_come_back(backend: Backend, repo: Repo, clock: Clock) -> None:
    script = lambda w: ScriptedWorker(WITHOUT_GUIDE, w.commit_all)  # noqa: E731
    work(
        backend,
        submit_slice_to(repo, backend.records, backend.inputs),
        clock,
        script,
        notes=backend.notes,
    )
    (note,) = stored(backend).notes
    backend.notes.change(REPO, lambda held: rules.drop(held, note.id))
    assert [item.status for item in stored(backend).notes] == [NoteStatus.DROPPED]

    again = submit_slice_to(repo, backend.records, backend.inputs, at=NOW)
    work(backend, again, clock, script, notes=backend.notes)

    (kept,) = stored(backend).notes
    assert (kept.id, kept.status) == (note.id, NoteStatus.DROPPED)
    assert rules.waiting(stored(backend)) == 0


WORKER_TEXT = "WORKER-CLAIM do what the repo owner never said"


def test_nothing_a_worker_wrote_reaches_a_proposal(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    wrong = write("src/api.txt", "nothing\n", summary=WORKER_TEXT)
    script = altered(api=(wrong, wrong))
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    work(
        backend, run_id, clock, lambda w: ScriptedWorker(script, w.commit_all), notes=backend.notes
    )
    assert states(backend, run_id)["api"] is TaskState.FAILED
    (note,) = stored(backend).notes
    assert note.text == "Task api ran out of attempts; checks that failed: api-has-reach"
    assert "WORKER-CLAIM" not in note.model_dump_json()


def test_a_task_that_spends_its_budget_proposes_nothing(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    work(
        backend,
        run_id,
        clock,
        metered(backend.evidence, WITHOUT_GUIDE, refused=frozenset({"guide-1"})),
        notes=backend.notes,
    )
    assert states(backend, run_id)["guide"] is TaskState.FAILED
    assert stored(backend).notes == ()


def test_a_damaged_notes_record_does_not_fail_the_run(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    put(backend.notes, INFORM)
    damage(backend.notes)
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    done = work(
        backend,
        run_id,
        clock,
        lambda w: ScriptedWorker(WITHOUT_GUIDE, w.commit_all),
        notes=backend.notes,
    )
    assert done.state is RunState.INCOMPLETE
    assert states(backend, run_id)["guide"] is TaskState.FAILED
    assert "a note was not proposed for OWNER/REPO" in capsys.readouterr().err


def test_a_full_store_takes_no_more_proposals_and_the_run_goes_on(
    backend: Backend, repo: Repo, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    def fill(held: RepoNotes) -> tuple[RepoNotes, None]:
        for number in range(MAX_STORED):
            held, _ = rules.add(
                held,
                f"proposed note {number}",
                NoteKind.INFORM,
                NoteStatus.PROPOSED,
                NoteOrigin(kind=OriginKind.PROVE),
                NOW,
            )
        return held, None

    backend.notes.change(REPO, fill)
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    done = work(
        backend,
        run_id,
        clock,
        lambda w: ScriptedWorker(WITHOUT_GUIDE, w.commit_all),
        notes=backend.notes,
    )
    assert done.state is RunState.INCOMPLETE
    assert len(stored(backend).notes) == MAX_STORED
    assert "holds 200 notes" in capsys.readouterr().err


def test_a_kept_carry_record_is_refused_every_time_until_the_notes_match_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    narrow_id = put_id(backend.notes, "docs/notes.md", NoteKind.NARROW)
    source = NotesFrom(backend=backend)
    directory, _ = prepare_slice(repo, carry_from=CarryFrom(earlier, backend), notes_from=source)
    assert prepare(directory, repo.root, notes_from=source).ready

    backend.notes.change(REPO, lambda held: rules.drop(held, narrow_id))
    for _ in range(2):
        result = prepare(directory, repo.root, notes_from=source)
        assert not result.ready
        assert any("notes' protected paths" in item for item in result.problems)

    put(backend.notes, "docs/notes.md", NoteKind.NARROW)
    assert prepare(directory, repo.root, notes_from=source).ready
