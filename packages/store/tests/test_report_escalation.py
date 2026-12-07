"""The report of a run with an escalation block: the pool's commitments and each task's spend."""

import json
import re
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
import yaml

from bundle_fixture import Bundle, built, file_evidence, submit_stored
from relay_domain.events import Actor, ActorKind
from relay_domain.loading import load_yaml
from relay_domain.states import AttemptState, TaskState
from relay_domain.tasks import AttemptRecord, TaskRecord
from relay_store.evidence import PROVISIONAL_DETAIL
from relay_store.local import LocalStore
from relay_store.report import build, render
from relay_store.summary import summarise

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
TASK = "rust-implementation"
OTHER = "lean-proof"
USD = 10**9


def with_pool(bundle: Bundle, pool: str = "8.00") -> None:
    run = load_yaml(bundle.files["run.yaml"].decode())
    run["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": "4.00"}
    run["budget"]["escalation_model_usd"] = pool
    bundle.files["run.yaml"] = yaml.safe_dump(run, sort_keys=False).encode()


def queued(store: LocalStore, bundle: Bundle, pool: str = "8.00") -> tuple[str, str]:
    with_pool(bundle, pool)
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    return run.run_id, run.input_revision


def task(
    store: LocalStore, run: tuple[str, str], name: str, state: TaskState, rung: int = 1
) -> None:
    store.create(
        TaskRecord(
            schema_version="1.0",
            run_id=run[0],
            task_id=name,
            input_revision=run[1],
            state=state,
            version=0,
            rung=rung,
            updated_at=T0,
        )
    )


def attempt(
    store: LocalStore, run: tuple[str, str], number: int, rung: int, name: str = TASK
) -> None:
    store.create(
        AttemptRecord(
            schema_version="1.0",
            run_id=run[0],
            task_id=name,
            attempt_id=f"{name}-{number}",
            number=number,
            input_revision=run[1],
            state=AttemptState.REJECTED if number < 3 else AttemptState.ACCEPTED,
            version=0,
            holder="local-worker",
            fencing_token=number,
            base_commit="1" * 40,
            route_policy="top-code@1" if rung else "standard-code@1",
            rung=rung,
            updated_at=T0,
        )
    )


def evidence(
    store: LocalStore,
    run: tuple[str, str],
    number: int,
    settled: str,
    *,
    held: int = 0,
    name: str = TASK,
    rung: int | None = None,
    detail: str = "",
) -> None:
    path = store.scratch.run_directory(run[0]) / "evidence" / "ab12" / f"{name}-{number}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    nanos = int(Decimal(settled) * USD)
    body: dict[str, Any] = {
        "run_id": run[0],
        "task_id": name,
        "attempt_id": f"{name}-{number}",
        "model": "m",
        "ledger_nanos": nanos,
        "ledger_usd": settled,
        "held_nanos": held,
        "detail": detail,
    }
    if rung is not None:
        body["rung"] = rung
    path.write_text(json.dumps(body))


def escalated_run(store: LocalStore, bundle: Bundle, pool: str = "8.00") -> tuple[str, str]:
    """Two attempts rejected on the task's own policy and one accepted on the dearer one."""
    run = queued(store, bundle, pool)
    task(store, run, TASK, TaskState.ACCEPTED)
    for number, rung in enumerate((0, 0, 1), 1):
        attempt(store, run, number, rung)
    for number, cost in enumerate(("0.50", "0.25", "1.75"), 1):
        evidence(store, run, number, cost)
    return run


def test_the_report_gives_the_settings_the_pool_and_each_tasks_spend(
    store: LocalStore, bundle: Bundle
) -> None:
    report = built(store, escalated_run(store, bundle)[0])
    assert report["escalation"] == {
        "to": "top-code@1",
        "task_budget_usd": "4.00",
        "max_attempts": 2,
        "pool_usd": "8.00",
        "committed_usd": "1.75",
        "free_usd": "6.25",
        "over_committed": False,
        "can_escalate": True,
    }
    by_id = {item["id"]: item["escalation"] for item in report["tasks"]}
    assert by_id[TASK] == {
        "rung": 1,
        "escalated": True,
        "escalated_on_attempt": 3,
        "rung_0_usd": "0.75",
        "rung_1_usd": "1.75",
    }
    assert by_id[OTHER] == {
        "rung": 0,
        "escalated": False,
        "escalated_on_attempt": None,
        "rung_0_usd": "0.00",
        "rung_1_usd": "0.00",
    }


def test_a_small_pool_with_most_of_it_spent_reads_as_committed_and_free(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle, "6.00")
    task(store, run, TASK, TaskState.ACCEPTED)
    attempt(store, run, 1, 0)
    attempt(store, run, 2, 1)
    evidence(store, run, 2, "3.50")
    report = built(store, run[0])
    assert (report["escalation"]["committed_usd"], report["escalation"]["free_usd"]) == (
        "3.50",
        "2.50",
    )
    assert report["escalation"]["can_escalate"] is False
    assert (
        "- Escalation pool $6.00: $3.50 committed, $2.50 free. Another escalation needs $4.00."
        in (render(report))
    )


def test_two_escalated_tasks_still_running_commit_a_whole_budget_each(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle, "10.00")
    for name in (TASK, OTHER):
        task(store, run, name, TaskState.RUNNING)
        attempt(store, run, 1, 1, name)
        evidence(store, run, 1, "0.10", name=name)
    escalation = built(store, run[0])["escalation"]
    assert (escalation["committed_usd"], escalation["free_usd"]) == ("8.00", "2.00")
    assert escalation["can_escalate"] is False


def test_held_funds_count_toward_what_a_finished_task_committed(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle, "6.00")
    task(store, run, TASK, TaskState.FAILED)
    attempt(store, run, 1, 1)
    evidence(store, run, 1, "1.00", held=int(1.5 * USD))
    escalation = built(store, run[0])["escalation"]
    assert (escalation["committed_usd"], escalation["free_usd"]) == ("2.50", "3.50")


@pytest.mark.parametrize("why", ["absent", "provisional", "damaged"])
def test_a_spend_that_cannot_be_read_shows_no_free_figure(
    store: LocalStore, bundle: Bundle, why: str
) -> None:
    run = queued(store, bundle)
    task(store, run, TASK, TaskState.FAILED)
    attempt(store, run, 1, 1)
    if why == "provisional":
        evidence(store, run, 1, "0.10", detail=PROVISIONAL_DETAIL)
    if why == "damaged":
        evidence(store, run, 1, "0.10")
        found = store.scratch.run_directory(run[0]) / "evidence" / "ab12" / f"{TASK}-1.json"
        found.write_text(found.read_text().replace('"held_nanos": 0', '"held_nanos": -1'))
    report = built(store, run[0])
    assert report["escalation"]["committed_usd"] is None
    assert report["escalation"]["free_usd"] is None
    text = render(report)
    assert "what it has committed cannot be read. Another escalation needs $4.00." in text
    assert "free" not in text.split("## Tasks")[0]


def test_an_unfinished_task_with_no_evidence_still_commits_its_whole_budget(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle)
    task(store, run, TASK, TaskState.RUNNING)
    attempt(store, run, 1, 1)
    report = built(store, run[0])
    assert (report["escalation"]["committed_usd"], report["escalation"]["free_usd"]) == (
        "4.00",
        "4.00",
    )
    assert report["tasks"][0]["escalation"]["rung_1_usd"] == "0.00"


def test_an_over_committed_pool_never_shows_a_negative_free_figure(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle, "4.00")
    for name in (TASK, OTHER):
        task(store, run, name, TaskState.RUNNING)
        attempt(store, run, 1, 1, name)
    report = built(store, run[0])
    assert report["escalation"]["free_usd"] == "0.00"
    assert report["escalation"]["over_committed"] is True
    assert "$8.00 committed, over the pool, $0.00 free." in render(report)


def test_spend_is_split_by_the_attempt_records_rung_not_the_evidence(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle)
    task(store, run, TASK, TaskState.ACCEPTED)
    attempt(store, run, 1, 0)
    attempt(store, run, 2, 1)
    evidence(store, run, 1, "0.40", rung=1)
    evidence(store, run, 2, "1.60", rung=0)
    found = built(store, run[0])["tasks"][0]["escalation"]
    assert (found["rung_0_usd"], found["rung_1_usd"]) == ("0.40", "1.60")


def test_the_first_attempt_on_the_dearer_policy_is_the_lowest_number_whatever_the_order(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle)
    task(store, run, TASK, TaskState.RUNNING)
    for number, rung in ((1, 0), (2, 0), (3, 1), (4, 1)):
        attempt(store, run, number, rung)

    class Backwards:
        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        def attempts_by_task(self, run_id: str, task_ids: Any) -> Any:
            return {task: tuple(reversed(store.attempts(run_id, task))) for task in task_ids}

    report = build(Backwards(), store, file_evidence(store), run[0])
    assert [a["number"] for a in report["tasks"][0]["attempts"]] == [4, 3, 2, 1]
    assert report["tasks"][0]["escalation"]["escalated_on_attempt"] == 3


def test_the_report_reads_each_tasks_attempts_once(store: LocalStore, bundle: Bundle) -> None:
    run = escalated_run(store, bundle)
    calls: list[str] = []

    class Counting:
        def __getattr__(self, name: str) -> Any:
            return getattr(store, name)

        def attempts_by_task(self, run_id: str, task_ids: Any) -> Any:
            calls.extend(task_ids)
            return store.attempts_by_task(run_id, task_ids)

    build(Counting(), store, file_evidence(store), run[0])
    assert sorted(calls) == sorted(set(calls))


def test_the_markdown_shows_the_run_section_and_the_task_table(
    store: LocalStore, bundle: Bundle
) -> None:
    text = render(built(store, escalated_run(store, bundle)[0]))
    assert "- Escalation to `top-code@1`: up to 2 attempts, $4.00 a task\n" in text
    assert (
        "- Escalation pool $8.00: $1.75 committed, $6.25 free. Another escalation needs $4.00.\n"
        in text
    )
    assert (
        "| Task | State | Kind | Depends on | Environment | Route policy | Model budget | Checks "
        "| Escalated | Spent before escalation | Spent after escalation |\n"
    ) in text
    row = next(line for line in text.splitlines() if line.startswith(f"| {TASK} |"))
    assert row.endswith("| first ran on top-code@1 as attempt 3 | $0.75 | $1.75 |")
    other = next(line for line in text.splitlines() if line.startswith(f"| {OTHER} |"))
    assert other.endswith("| no | $0.00 | $0.00 |")
    assert "rung" not in text.lower()


def test_a_task_moved_up_with_no_attempt_there_yet_says_so(
    store: LocalStore, bundle: Bundle
) -> None:
    run = queued(store, bundle)
    task(store, run, TASK, TaskState.READY)
    attempt(store, run, 1, 0)
    report = built(store, run[0])
    found = report["tasks"][0]["escalation"]
    assert (found["escalated"], found["escalated_on_attempt"]) == (True, None)
    assert "| moved to top-code@1, not run yet |" in render(report)


def test_spend_on_both_policies_adds_up_to_what_the_run_summary_settles(
    store: LocalStore, bundle: Bundle
) -> None:
    run = escalated_run(store, bundle)
    evidence(store, run, 2, "0.0000000011")
    report = built(store, run[0])
    summary = summarise(store, file_evidence(store), run[0])
    split = [item["escalation"] for item in report["tasks"]]
    assert split[0]["rung_0_usd"] == "0.500000002"
    total = sum(Decimal(found[name]) for found in split for name in ("rung_0_usd", "rung_1_usd"))
    assert total == summary.settled_usd


def test_a_run_without_the_block_reports_without_any_of_it(
    store: LocalStore, bundle: Bundle
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    report = built(store, run.run_id)
    assert "escalation" not in report
    assert all("escalation" not in item for item in report["tasks"])
    text = render(report)
    assert "scalat" not in text
    assert (
        "| Task | State | Kind | Depends on | Environment | Route policy | Model budget | Checks |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
    ) in text


def cells(line: str) -> int:
    return len(re.findall(r"(?<!\\)\|", line)) - 1


def tables(text: str) -> list[list[str]]:
    found: list[list[str]] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.startswith("|"):
            current.append(line)
        elif current:
            found.append(current)
            current = []
    return found + ([current] if current else [])


def test_a_task_the_older_api_gave_no_escalation_entry_gets_empty_cells(
    store: LocalStore, bundle: Bundle
) -> None:
    report = built(store, escalated_run(store, bundle)[0])
    for item in report["tasks"]:
        del item["escalation"]
    text = render(report)
    assert "Escalation pool $8.00" in text
    for table in tables(text):
        assert len({cells(line) for line in table}) == 1, table


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("metered", [False, True])
@pytest.mark.parametrize("on_dearer", [False, True])
def test_every_table_row_has_as_many_cells_as_its_header(
    store: LocalStore, bundle: Bundle, pooled: bool, metered: bool, on_dearer: bool
) -> None:
    run = queued(store, bundle) if pooled else None
    if run is None:
        run_record = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
        run = (run_record.run_id, run_record.input_revision)
    for number, rung in enumerate((0, 1 if on_dearer else 0), 1):
        attempt(store, run, number, rung)
        if metered:
            evidence(store, run, number, "0.10")
    text = render(built(store, run[0]))
    assert ("| Why | Route policy |" in text) is on_dearer
    assert ("| Model |" in text) is metered
    assert ("Escalated" in text) is pooled
    for table in tables(text):
        assert len({cells(line) for line in table}) == 1, table
