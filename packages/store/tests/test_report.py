import json
from datetime import UTC, datetime

from bundle_fixture import Bundle
from relay_domain.events import Actor, ActorKind
from relay_store.local import LocalStore
from relay_store.report import build, render, status

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")


def test_the_report_is_the_same_every_time_it_is_built(store: LocalStore, bundle: Bundle) -> None:
    run = store.submit(bundle.store_in(store), "key-1", OWNER, T0).run
    report = build(store, run.run_id)
    assert json.dumps(build(store, run.run_id)) == json.dumps(report)
    assert render(build(store, run.run_id)) == render(report)

    assert report["run"]["state"] == "queued"
    assert [task["id"] for task in report["tasks"]] == [
        "rust-implementation",
        "lean-proof",
        "documentation",
    ]
    assert [file["path"] for file in report["inputs"]["files"]] == sorted(bundle.files)
    assert [event["new_state"] for event in report["events"]] == ["queued"]


def test_the_report_reads_in_the_owners_time_zone(store: LocalStore, bundle: Bundle) -> None:
    run = store.submit(bundle.store_in(store), "key-1", OWNER, T0).run
    text = render(build(store, run.run_id))
    assert text.startswith(f"# Run {run.run_id}\n")
    assert "- State: queued (version 1)" in text
    assert "- Gross ceiling $20.00" in text
    assert "- Submitted 2026-11-25 04:00 PST" in text
    assert "- Deadline 2026-11-28 04:00 PST" in text
    assert (
        "| documentation | not started | documentation | rust-implementation, lean-proof |" in text
    )
    assert f"| `brief.md` | {len(bundle.files['brief.md'])} |" in text
    assert (
        "| 2026-11-25 04:00 PST | owner owner | ready | queued "
        "| the owner submitted this exact revision |"
    ) in text


def test_status_is_the_short_form(store: LocalStore, bundle: Bundle) -> None:
    run = store.submit(bundle.store_in(store), "key-1", OWNER, T0).run
    lines = status(build(store, run.run_id[:8])).splitlines()
    assert lines[0] == f"run        {run.run_id}"
    assert lines[1] == "state      queued (version 1)"
    assert lines[-1] == "  documentation  not started  after rust-implementation, lean-proof"


def test_a_run_with_no_task_records_shows_its_tasks_as_not_started(
    store: LocalStore, bundle: Bundle
) -> None:
    run = store.submit(bundle.store_in(store), "key-1", OWNER, T0).run
    report = build(store, run.run_id)
    assert report["candidate"] is None
    assert [task["record"] for task in report["tasks"]] == [None, None, None]
    assert [task["attempts"] for task in report["tasks"]] == [[], [], []]

    text = render(report)
    assert "| rust-implementation | not started | " in text
    assert "## Attempts" not in text
    assert "## Candidate" not in text
    short = status(report)
    assert "  lean-proof  not started" in short
    assert "attempts" not in short
    assert "candidate" not in short
