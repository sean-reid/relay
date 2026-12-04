"""The report of a run with an escalation block: the pool, each task's rung, and spend on each rung."""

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
from relay_store.local import LocalStore
from relay_store.report import render
from relay_store.summary import summarise

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")
TASK = "rust-implementation"


def with_pool(bundle: Bundle, pool: str = "8.00") -> None:
    run = load_yaml(bundle.files["run.yaml"].decode())
    run["execution"]["escalation"] = {"to": "top-code@1", "task_budget_usd": "4.00"}
    run["budget"]["escalation_model_usd"] = pool
    bundle.files["run.yaml"] = yaml.safe_dump(run, sort_keys=False).encode()


def attempt(store: LocalStore, run_id: str, revision: str, number: int, rung: int) -> None:
    store.create(
        AttemptRecord(
            schema_version="1.0",
            run_id=run_id,
            task_id=TASK,
            attempt_id=f"{TASK}-{number}",
            number=number,
            input_revision=revision,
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


def evidence(store: LocalStore, run_id: str, number: int, cost: str | None) -> None:
    path = store.scratch.run_directory(run_id) / "evidence" / "ab12" / f"{number}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    body: dict[str, Any] = {"task_id": TASK, "attempt_id": f"{TASK}-{number}", "model": "m"}
    if cost is not None:
        body["ledger_usd"] = cost
    path.write_text(json.dumps(body))


def escalated_run(
    store: LocalStore, bundle: Bundle, rungs: tuple[int, ...] = (0, 0, 1), task_rung: int = 1
) -> str:
    """Two attempts rejected on rung 0, one accepted on rung 1, with their settled costs."""
    with_pool(bundle)
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    store.create(
        TaskRecord(
            schema_version="1.0",
            run_id=run.run_id,
            task_id=TASK,
            input_revision=run.input_revision,
            state=TaskState.ACCEPTED,
            version=0,
            rung=task_rung,
            updated_at=T0,
        )
    )
    costs = ("0.50", "0.25", "1.75")
    for number, rung in enumerate(rungs, 1):
        attempt(store, run.run_id, run.input_revision, number, rung)
        evidence(store, run.run_id, number, costs[number - 1])
    return run.run_id


def test_the_report_gives_the_settings_the_pool_and_each_tasks_rung_and_spend(
    store: LocalStore, bundle: Bundle
) -> None:
    report = built(store, escalated_run(store, bundle))
    assert report["escalation"] == {
        "to": "top-code@1",
        "task_budget_usd": "4.00",
        "max_attempts": 2,
        "pool_usd": "8.00",
        "spent_usd": "1.75",
        "left_usd": "6.25",
    }
    by_id = {task["id"]: task["escalation"] for task in report["tasks"]}
    assert by_id[TASK] == {
        "rung": 1,
        "escalated": True,
        "escalated_on_attempt": 3,
        "rung_0_usd": "0.75",
        "rung_1_usd": "1.75",
    }
    assert by_id["lean-proof"] == {
        "rung": 0,
        "escalated": False,
        "escalated_on_attempt": None,
        "rung_0_usd": "0.00",
        "rung_1_usd": "0.00",
    }


def test_the_markdown_shows_the_run_section_and_the_task_table(
    store: LocalStore, bundle: Bundle
) -> None:
    text = render(built(store, escalated_run(store, bundle)))
    assert "- Escalation to `top-code@1`: 2 attempts, $4.00 a task\n" in text
    assert "- Escalation pool $8.00: $1.75 spent on rung 1, $6.25 left\n" in text
    assert (
        "| Task | State | Kind | Depends on | Environment | Route policy | Model budget | Checks "
        "| Rung | Escalated | Spent on rung 0 | Spent on rung 1 |\n"
    ) in text
    row = next(line for line in text.splitlines() if line.startswith(f"| {TASK} |"))
    assert row.endswith("| 1 | yes, attempt 3 | $0.75 | $1.75 |")
    other = next(line for line in text.splitlines() if line.startswith("| lean-proof |"))
    assert other.endswith("| 0 | no | $0.00 | $0.00 |")


def test_spend_on_both_rungs_adds_up_to_what_the_run_summary_settles(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = escalated_run(store, bundle)
    evidence(store, run_id, 2, "0.0000000011")
    report = built(store, run_id)
    summary = summarise(store, file_evidence(store), run_id)
    split = [task["escalation"] for task in report["tasks"]]
    assert split[0]["rung_0_usd"] == "0.500000002"
    total = sum(Decimal(found[name]) for found in split for name in ("rung_0_usd", "rung_1_usd"))
    assert total == summary.settled_usd


def test_a_task_moved_to_rung_1_with_no_attempt_there_yet_says_so_without_an_attempt(
    store: LocalStore, bundle: Bundle
) -> None:
    run_id = escalated_run(store, bundle, rungs=(0, 0), task_rung=1)
    report = built(store, run_id)
    found = {task["id"]: task["escalation"] for task in report["tasks"]}[TASK]
    assert found["escalated"] is True
    assert found["escalated_on_attempt"] is None
    assert "| yes | $" in render(report)


def test_a_run_without_the_block_reports_without_any_of_it(
    store: LocalStore, bundle: Bundle
) -> None:
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    report = built(store, run.run_id)
    assert "escalation" not in report
    assert all("escalation" not in task for task in report["tasks"])
    text = render(report)
    assert "scalat" not in text
    assert (
        "| Task | State | Kind | Depends on | Environment | Route policy | Model budget | Checks |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
    ) in text


def test_a_task_the_older_api_gave_no_escalation_entry_gets_empty_cells(
    store: LocalStore, bundle: Bundle
) -> None:
    report = built(store, escalated_run(store, bundle))
    for task in report["tasks"]:
        del task["escalation"]
    text = render(report)
    assert "Escalation pool $8.00" in text
    for table in tables(text):
        assert len({cells(line) for line in table}) == 1, table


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


@pytest.mark.parametrize("pooled", [False, True])
@pytest.mark.parametrize("metered", [False, True])
@pytest.mark.parametrize("on_rung_1", [False, True])
def test_every_table_row_has_as_many_cells_as_its_header(
    store: LocalStore, bundle: Bundle, pooled: bool, metered: bool, on_rung_1: bool
) -> None:
    if pooled:
        with_pool(bundle)
    run = submit_stored(store, bundle.store_in(store), "key-1", OWNER, T0).run
    for number, rung in enumerate((0, 1 if on_rung_1 else 0), 1):
        attempt(store, run.run_id, run.input_revision, number, rung)
        if metered:
            evidence(store, run.run_id, number, "0.10")
    text = render(built(store, run.run_id))
    assert ("Rung |" in text) is (pooled or on_rung_1)
    assert ("| Model |" in text) is metered
    assert ("Escalated" in text) is pooled
    for table in tables(text):
        assert len({cells(line) for line in table}) == 1, table
