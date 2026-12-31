import json
import os
from datetime import UTC, datetime

import pytest

from bundle_fixture import HELD_OUT, Bundle, built, submit_stored
from relay_domain.events import Actor, ActorKind
from relay_domain.states import AttemptState, TaskState
from relay_domain.tasks import AttemptRecord, CandidateRecord, Integration, TaskRecord
from relay_store.local import LocalStore
from relay_store.report import render, status

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CARRY = "uv run relay run ID --month-limit-usd AMOUNT"
OWNER = Actor(kind=ActorKind.OWNER, id="owner")


def test_the_report_is_the_same_every_time_it_is_built(store: LocalStore, bundle: Bundle) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    report = built(store, run.run_id)
    assert json.dumps(built(store, run.run_id)) == json.dumps(report)
    assert render(built(store, run.run_id)) == render(report)

    assert report["run"]["state"] == "queued"
    assert [task["id"] for task in report["tasks"]] == [
        "rust-implementation",
        "lean-proof",
        "documentation",
    ]
    assert [file["path"] for file in report["inputs"]["files"]] == sorted(
        set(bundle.files) - {HELD_OUT}
    )
    assert report["inputs"]["held_out_files"] == 1
    assert [event["new_state"] for event in report["events"]] == ["queued"]


def test_the_report_reads_in_the_owners_time_zone(store: LocalStore, bundle: Bundle) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    text = render(built(store, run.run_id))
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
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    lines = status(built(store, run.run_id)).splitlines()
    assert lines[0] == "0 of 3 tasks done, $0.00 of $20.00, next: wait"
    assert lines[1] == f"run        {run.run_id}"
    assert lines[2] == "state      queued (version 1)"
    assert lines[-1] == "  documentation  not started  after rust-implementation, lean-proof"


def test_a_run_with_no_task_records_shows_its_tasks_as_not_started(
    store: LocalStore, bundle: Bundle
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    report = built(store, run.run_id)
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


def test_free_text_cannot_break_a_table_row_or_the_status_layout(
    store: LocalStore, bundle: Bundle
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    task = TaskRecord(
        schema_version="1.0",
        run_id=run.run_id,
        task_id="rust-implementation",
        input_revision=run.input_revision,
        state=TaskState.BLOCKED,
        version=0,
        blocker="which of a | b?\nthe second",
        updated_at=T0,
    )
    store.create(task)
    store.create(
        AttemptRecord(
            schema_version="1.0",
            run_id=run.run_id,
            task_id=task.task_id,
            attempt_id="rust-implementation-1",
            number=1,
            input_revision=run.input_revision,
            state=AttemptState.CLAIMED,
            version=0,
            holder="local-worker",
            fencing_token=1,
            base_commit="1" * 40,
            detail="needs a | b\nand more",
            updated_at=T0,
        )
    )
    report = built(store, run.run_id)
    assert "| needs a \\| b and more |" in render(report)
    assert "    which of a | b? the second\n" in status(report)


def _attempt(
    store: LocalStore,
    run_id: str,
    input_revision: str,
    number: int,
    route_policy: str | None = None,
    rung: int = 0,
) -> None:
    task = "rust-implementation"
    if number == 1:
        store.create(
            TaskRecord(
                schema_version="1.0",
                run_id=run_id,
                task_id=task,
                input_revision=input_revision,
                state=TaskState.RUNNING,
                version=0,
                updated_at=T0,
            )
        )
    store.create(
        AttemptRecord(
            schema_version="1.0",
            run_id=run_id,
            task_id=task,
            attempt_id=f"{task}-{number}",
            number=number,
            input_revision=input_revision,
            state=AttemptState.CLAIMED,
            version=0,
            holder="local-worker",
            fencing_token=number,
            base_commit="1" * 40,
            route_policy=route_policy,
            rung=rung,
            updated_at=T0,
        )
    )


def _evidence(store: LocalStore, run_id: str, name: str, content: object) -> None:
    path = store.scratch.run_directory(run_id) / "evidence" / "ab12" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))


def _file(number: int, **fields: object) -> dict[str, object]:
    return {
        "run_id": "ignored",
        "task_id": "rust-implementation",
        "attempt_id": f"rust-implementation-{number}",
        "model": "claude-sonnet-5-5",
        "effort": "medium",
        "turns": 3,
        "requests": 2,
        "input_tokens": 9048,
        "output_tokens": 84,
        "ledger_usd": "0.023444",
        **fields,
    }


def _two_attempts(store: LocalStore, bundle: Bundle) -> str:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    _attempt(store, run.run_id, run.input_revision, 1)
    _attempt(store, run.run_id, run.input_revision, 2)
    return run.run_id


def test_an_attempt_shows_what_its_evidence_file_says(store: LocalStore, bundle: Bundle) -> None:
    run_id = _two_attempts(store, bundle)
    _evidence(store, run_id, "second-3f.json", _file(2, model="other-model", ledger_usd="1.50"))
    _evidence(store, run_id, "first-9a.json", _file(1))
    report = built(store, run_id)

    first, second = report["tasks"][0]["attempts"]
    assert first["evidence"] == {
        "model": "claude-sonnet-5-5",
        "effort": "medium",
        "turns": 3,
        "requests": 2,
        "input_tokens": 9048,
        "output_tokens": 84,
        "subject_replaced": None,
        "ledger_usd": "0.023444",
    }
    assert second["evidence"]["model"] == "other-model"
    text = render(report)
    assert "| Attempt | State | Base | Candidate | Checks | Why | Model | Effort | Turns " in text
    assert (
        "| rust-implementation-1 | claimed | `1111111111111111111111111111111111111111` "
        "|  |  |  | claude-sonnet-5-5 | medium | 3 | 2 | 9048 | 84 | $0.023444 |  |"
    ) in text
    assert "| other-model | medium | 3 | 2 | 9048 | 84 | $1.50 |  |" in text


def test_a_replaced_subject_shows_in_the_report(store: LocalStore, bundle: Bundle) -> None:
    run_id = _two_attempts(store, bundle)
    _evidence(store, run_id, "first.json", _file(1, subject_replaced=True))
    _evidence(store, run_id, "second.json", _file(2, subject_replaced="yes"))
    first, second = built(store, run_id)["tasks"][0]["attempts"]
    assert first["evidence"]["subject_replaced"] is True
    assert second["evidence"]["subject_replaced"] is None
    text = render(built(store, run_id))
    assert "| Cost | Subject replaced |" in text
    assert "| $0.023444 | yes |" in text


def test_a_run_with_no_evidence_reports_as_before(store: LocalStore, bundle: Bundle) -> None:
    run_id = _two_attempts(store, bundle)
    report = built(store, run_id)
    assert [a["evidence"] for a in report["tasks"][0]["attempts"]] == [None, None]
    text = render(report)
    assert "| Attempt | State | Base | Candidate | Checks | Why |\n" in text
    assert "| Model |" not in text


def test_damaged_evidence_leaves_those_cells_empty(store: LocalStore, bundle: Bundle) -> None:
    run_id = _two_attempts(store, bundle)
    directory = store.scratch.run_directory(run_id) / "evidence"
    _evidence(store, run_id, "first.json", "{not json")
    _evidence(store, run_id, "list.json", "[1, 2]")
    _evidence(store, run_id, "dup.json", '{"task_id": "x", "task_id": "y"}')
    (directory / "ab12" / "binary.json").write_bytes(b"\xff\xfe")
    (directory / "folder.json").mkdir()
    os.mkfifo(directory / "ab12" / "pipe.json")
    (directory / "ab12" / "link.json").symlink_to(directory / "ab12" / "strangers.json")
    (directory / "ab12" / "huge.json").write_text(" " * ((1 << 20) + 1))
    _evidence(store, run_id, "strangers.json", _file(1, task_id="elsewhere"))
    damaged = _file(2, model=["x"], effort=None, turns=True, requests=-1.5, ledger_usd="9" * 40)
    _evidence(store, run_id, "second.json", damaged)
    report = built(store, run_id)

    first, second = report["tasks"][0]["attempts"]
    assert first["evidence"] is None
    assert second["evidence"] == {
        "model": None,
        "effort": None,
        "turns": None,
        "requests": None,
        "input_tokens": 9048,
        "output_tokens": 84,
        "subject_replaced": None,
        "ledger_usd": None,
    }
    text = render(report)
    assert "| rust-implementation-1 | claimed |" in text
    assert "|  |  |  |  |  |  |  |  |\n" in text
    json.dumps(report)


def test_evidence_text_cannot_break_a_table_row(store: LocalStore, bundle: Bundle) -> None:
    run_id = _two_attempts(store, bundle)
    _evidence(store, run_id, "first.json", _file(1, model="a | b\nc"))
    assert "| a \\| b c | medium |" in render(built(store, run_id))


def test_an_attempt_is_reported_under_the_policy_it_ran_on(
    store: LocalStore, bundle: Bundle
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    _attempt(store, run.run_id, run.input_revision, 1)
    _attempt(store, run.run_id, run.input_revision, 2, "top-code@1", 1)
    report = built(store, run.run_id)
    (task,) = [item for item in report["tasks"] if item["attempts"]]
    own = {item["number"]: (item["route_policy"], item["rung"]) for item in task["attempts"]}
    assert own == {1: (task["route_policy"], 0), 2: ("top-code@1", 1)}
    assert task["record"]["rung"] == 0
    text = render(report)
    assert "| Why | Route policy |" in text
    assert "| top-code@1 |" in text
    assert "Rung" not in text


def test_the_rung_stays_off_the_report_table_while_every_attempt_is_on_rung_zero(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = _two_attempts(store, bundle)
    report = built(store, run_id)
    assert "Rung" not in render(report)
    assert all(
        attempt["rung"] == 0 and attempt["route_policy"]
        for task in report["tasks"]
        for attempt in task["attempts"]
    )


def _candidate(run_id: str, *, integrated: bool, moved: bool = True) -> CandidateRecord:
    steps = (
        (
            Integration(
                task_id="rust-implementation",
                attempt_id="rust-implementation-1",
                candidate_commit="2" * 40,
                head="3" * 40 if moved else "1" * 40,
            ),
        )
        if integrated
        else ()
    )
    return CandidateRecord(
        schema_version="1.0",
        run_id=run_id,
        base_commit="1" * 40,
        head="3" * 40 if integrated and moved else "1" * 40,
        integrated=steps,
    )


def test_a_candidate_with_nothing_integrated_says_so(store: LocalStore, bundle: Bundle) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    store.save_candidate(_candidate(run.run_id, integrated=False))
    report = built(store, run.run_id)

    text = render(report)
    assert f"- Nothing has been integrated yet; the source commit is `{'1' * 40}`\n" in text
    assert "on top of" not in text
    assert "Head `" not in text
    assert "change     nothing added yet\n" in status(report)
    assert "\nbudget     $" in status(report)
    assert "1" * 40 not in status(report).split("change     ")[1]


def test_a_candidate_with_an_integrated_task_reads_as_before(
    store: LocalStore, bundle: Bundle
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    store.save_candidate(_candidate(run.run_id, integrated=True))
    report = built(store, run.run_id)

    lines = render(report).splitlines()
    assert f"- Head `{'3' * 40}` on top of `{'1' * 40}`" in lines
    assert f"- Integrated rust-implementation from `{'2' * 40}`, giving `{'3' * 40}`" in lines
    assert "Nothing has been integrated yet" not in "\n".join(lines)
    assert f"change     {'3' * 40}\n" in status(report)


def test_integrated_work_that_changed_nothing_names_the_source_once(
    store: LocalStore, bundle: Bundle
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    store.save_candidate(_candidate(run.run_id, integrated=True, moved=False))
    report = built(store, run.run_id)

    lines = render(report).splitlines()
    source = "1" * 40
    assert (
        f"- The integrated work changed nothing; the head is still the source commit `{source}`"
        in lines
    )
    assert f"- Integrated rust-implementation from `{'2' * 40}`, giving `{source}`" in lines
    assert "on top of" not in "\n".join(lines)
    assert "change     no change from the source\n" in status(report)
    assert f"change     {source}" not in status(report)


def test_the_first_line_of_status_counts_tasks_and_spend(store: LocalStore, bundle: Bundle) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    _attempt(store, run.run_id, run.input_revision, 1)
    _attempt(store, run.run_id, run.input_revision, 2)
    _evidence(store, run.run_id, "first.json", _file(1, ledger_usd="1.0901"))
    _evidence(store, run.run_id, "second.json", _file(2, ledger_usd="0.005"))
    report = built(store, run.run_id)
    head = "0 of 3 tasks done, $1.10 of $20.00, next: "
    assert status(report).splitlines()[0] == head + "wait"
    report["breaker"] = {"spent_usd": "0.25"}
    assert status(report).startswith("0 of 3 tasks done, $1.35 of $20.00, ")
    del report["breaker"]
    report["tasks"][0]["record"]["state"] = "accepted"
    assert status(report).startswith("1 of 3 tasks done, ")


@pytest.mark.parametrize(
    ("state", "remote", "local"),
    [
        ("queued", "wait", CARRY),
        ("running", "wait", f"wait, or if no worker is running: {CARRY}"),
        ("verifying", "wait", f"wait, or if no worker is running: {CARRY}"),
        ("publishing", "uv run relay publish ID", "uv run relay publish ID --as owner"),
        ("paused", "uv run relay resume ID", "uv run relay resume ID"),
        ("needs_input", "uv run relay questions ID", "uv run relay questions ID"),
        ("completed_with_pr", "review the pull request", "review the pull request"),
        ("merged", "nothing, it is merged", "nothing, it is merged"),
        ("failed", "uv run relay report ID", "uv run relay report ID"),
    ],
)
def test_the_first_line_of_status_says_what_comes_next(
    store: LocalStore, bundle: Bundle, state: str, remote: str, local: str
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    report = built(store, run.run_id)
    report["run"]["state"] = state
    for here, expected in ((False, remote), (True, local)):
        first = status(report, local=here).splitlines()[0]
        assert first.split(", next: ")[1] == expected.replace("ID", run.run_id)
