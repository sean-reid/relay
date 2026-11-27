"""The summary a scripted run leaves behind, read back from the store and checked against its report."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from slice_support import (
    GOOD,
    Clock,
    Submit,
    altered,
    init_repo,
    metered,
    scripted,
    submit_local_slice,
    write,
)

from bundle_fixture import built, file_evidence, seam
from relay_controller.local import carry
from relay_controller.scripted import Script, Step
from relay_controller.session import Session
from relay_domain.results import ResultStatus
from relay_domain.states import RunState, TaskState
from relay_domain.summary import RunSummary
from relay_store.errors import StoreUnavailableError
from relay_store.local import LocalStore
from relay_store.summary import summarise


def saved(store: LocalStore, run_id: str) -> RunSummary:
    found = store.summaries([run_id])
    assert run_id in found
    return found[run_id]


def reported_spend(store: LocalStore, run_id: str) -> Decimal:
    report = built(store, run_id)
    costs = [
        Decimal(attempt["evidence"]["ledger_usd"])
        for task in report["tasks"]
        for attempt in task["attempts"]
        if attempt["evidence"]
    ]
    return sum(costs, Decimal(0))


def test_an_accepted_run_is_summarised_with_the_spend_its_report_gives(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice()
    run = carry(*seam(store), run_id, metered(file_evidence(store)), clock)
    assert run.state is RunState.PUBLISHING
    summary = saved(store, run_id)
    assert summary.tasks == {**dict.fromkeys(TaskState, 0), TaskState.ACCEPTED: 3}
    assert summary.attempts == 3
    assert summary.settled_usd == reported_spend(store, run_id) == Decimal("0.0375")
    assert summary.blocker is not None
    assert "publish" in summary.blocker
    assert summary == summarise(store, file_evidence(store), run_id)


def test_a_rejected_attempt_and_its_retry_are_both_counted(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    script = altered(api=(write("src/api.txt", "no such word\n"), *GOOD.tasks["api"]))
    run_id = submit_slice()
    carry(*seam(store), run_id, metered(file_evidence(store), script), clock)
    summary = saved(store, run_id)
    assert summary.tasks[TaskState.ACCEPTED] == 3
    assert summary.attempts == 4
    assert summary.settled_usd == reported_spend(store, run_id) == Decimal("0.05")


def test_a_blocked_task_is_named_with_its_reason(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    blocked = Step(status=ResultStatus.BLOCKED, summary="which spelling of reach?")
    run_id = submit_slice()
    run = carry(*seam(store), run_id, metered(file_evidence(store), altered(api=(blocked,))), clock)
    assert run.state is RunState.NEEDS_INPUT
    summary = saved(store, run_id)
    assert summary.tasks == {
        **dict.fromkeys(TaskState, 0),
        TaskState.BLOCKED: 1,
        TaskState.ACCEPTED: 1,
        TaskState.PENDING: 1,
    }
    assert summary.blocker == (
        "blocked: api, latest reason: the worker needs the owner: which spelling of reach?"
    )
    assert summary.settled_usd == reported_spend(store, run_id)


def test_failed_tasks_and_a_failed_run_say_what_went_wrong(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    crash = Step(crash=True)
    run_id = submit_slice()
    carry(*seam(store), run_id, scripted(altered(api=(crash,) * 3, cli=(crash,) * 3)), clock)
    summary = saved(store, run_id)
    assert summary.tasks[TaskState.FAILED] == 2
    assert summary.tasks[TaskState.CANCELLED] == 1
    assert summary.blocker is not None
    assert summary.blocker.startswith("failed: api, cli, latest reason: infrastructure retries")


def test_a_run_that_failed_with_no_failed_task_gives_the_reason_it_failed(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    def alone(checks: dict[str, object]) -> None:
        checks["checks"][0]["argv"] = ["sh", "-c", "grep -q reach src/api.txt && test ! -e docs"]  # type: ignore[index]

    run_id = submit_slice(acceptance=alone)
    assert carry(*seam(store), run_id, scripted(), clock).state is RunState.FAILED
    summary = saved(store, run_id)
    assert summary.blocker is not None
    assert summary.blocker.startswith("the combined candidate did not pass: api-has-reach failed")


def test_a_summary_that_cannot_be_saved_does_not_fail_the_run(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real = store.save_summary
    refused = {"count": 0}

    def flaky(summary: RunSummary) -> None:
        refused["count"] += 1
        if refused["count"] <= 5:
            raise OSError("the disk at /secret/place is full")
        real(summary)

    monkeypatch.setattr(store, "save_summary", flaky)
    run_id = submit_slice()
    assert carry(*seam(store), run_id, scripted(), clock).state is RunState.PUBLISHING
    printed = capsys.readouterr().err
    assert printed.count("the summary was not saved (OSError)") == 5
    assert "secret" not in printed
    summary = saved(store, run_id)
    assert summary.tasks[TaskState.ACCEPTED] == 3
    assert summary == summarise(store, file_evidence(store), run_id)


def test_each_saved_summary_matches_the_task_records_at_that_move(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = store.save_summary
    seen: list[tuple[RunSummary, dict[TaskState, int], int]] = []

    def spy(summary: RunSummary) -> None:
        records = store.tasks(summary.run_id)
        counts = dict.fromkeys(TaskState, 0)
        for record in records:
            counts[record.state] += 1
        seen.append((summary, counts, sum(record.attempts for record in records)))
        real(summary)

    monkeypatch.setattr(store, "save_summary", spy)
    run_id = submit_slice()
    carry(*seam(store), run_id, metered(file_evidence(store)), clock)
    assert len(seen) > 8
    for summary, counts, attempts in seen:
        assert summary.tasks == counts
        assert summary.attempts == attempts
    assert [s.tasks[TaskState.ACCEPTED] for s, _, _ in seen] == sorted(
        s.tasks[TaskState.ACCEPTED] for s, _, _ in seen
    )
    assert seen[-1][0].tasks[TaskState.ACCEPTED] == 3
    assert any(s.tasks[TaskState.RUNNING] == 1 for s, _, _ in seen)
    spent = [s.settled_usd for s, _, _ in seen]
    assert spent == sorted(spent)
    assert spent[-1] == Decimal("0.0375")


class Counted:
    """A store seen through a counter of the requests made to it."""

    def __init__(self, inner: Any, count: list[int]) -> None:
        self.inner = inner
        self.count = count

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self.inner, name)
        if not callable(attribute):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            self.count[0] += 1
            return attribute(*args, **kwargs)

        return call


def shaped(tasks: int) -> tuple[Any, Any, Script]:
    """A handoff of `tasks` tasks, the first two the slice's, the rest each writing its own file."""
    extra = [f"x{n:02d}" for n in range(tasks - 2)]

    def manifest(run: dict[str, Any]) -> None:
        template = run["tasks"][0]
        made = [
            {
                **template,
                "id": name,
                "writable_paths": [f"extra/{name}.txt"],
                "acceptance_checks": [f"{name}-present"],
            }
            for name in extra
        ]
        run["tasks"] = [*run["tasks"][:2], *made]
        for task in run["tasks"]:
            task["model_budget_usd"] = "0.10"

    def acceptance(checks: dict[str, Any]) -> None:
        extras = [
            {
                **checks["checks"][1],
                "id": f"{name}-present",
                "argv": ["test", "-s", f"extra/{name}.txt"],
            }
            for name in extra
        ]
        checks["checks"] = [*checks["checks"][:2], *extras]

    plan = {name: (write(f"extra/{name}.txt", f"{name}\n"),) for name in extra}
    return manifest, acceptance, altered(**plan)


def requests_per_save(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    tasks: int,
) -> tuple[list[int], list[int]]:
    count = [0]
    saves: list[int] = []
    learns: list[int] = []
    save, learn = Session._summarise, Session._learn

    def counting_save(self: Session, rebuild: bool = False) -> None:
        again = rebuild or not self.tally.started
        before = count[0]
        save(self, rebuild)
        if not again:
            saves.append(count[0] - before)

    def counting_learn(self: Session, attempt: Any) -> None:
        before = count[0]
        learn(self, attempt)
        learns.append(count[0] - before)

    patch = pytest.MonkeyPatch()
    patch.setattr(Session, "_summarise", counting_save)
    patch.setattr(Session, "_learn", counting_learn)
    manifest, acceptance, script = shaped(tasks)
    run_id = submit_slice(manifest=manifest, acceptance=acceptance)
    evidence = Counted(file_evidence(store), count)
    run = carry(
        Counted(store, count),
        store,
        store.scratch,
        run_id,
        metered(file_evidence(store), script),
        clock,
        evidence=evidence,
    )
    patch.undo()
    assert run.state is RunState.PUBLISHING
    assert saved(store, run_id) == summarise(store, file_evidence(store), run_id)
    assert saved(store, run_id).tasks[TaskState.ACCEPTED] == tasks
    return saves, learns


def test_a_save_costs_the_same_however_many_tasks_the_run_has(tmp_path: Path, clock: Clock) -> None:
    found = {}
    for tasks in (2, 12):
        store = LocalStore(tmp_path / f"store-{tasks}")
        directory = tmp_path / f"project-{tasks}"
        project = init_repo(directory)
        found[tasks] = requests_per_save(
            store,
            lambda manifest=None, acceptance=None, store=store, project=project: submit_local_slice(
                project, store, manifest, acceptance
            ),
            clock,
            tasks,
        )
    (small_saves, small_learns), (large_saves, large_learns) = found[2], found[12]
    assert len(large_saves) > 3 * len(small_saves)
    assert set(small_saves) == set(large_saves) == {1}
    assert set(small_learns) == set(large_learns) <= {0, 1}
    assert 1 in large_learns


def test_evidence_that_cannot_be_read_leaves_the_counts_and_the_last_spend(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Unavailable(Counted):
        def __getattr__(self, name: str) -> Any:
            if name in ("read_one", "read_all"):
                raise StoreUnavailableError("the bucket relay-secret-bucket did not answer")
            return super().__getattr__(name)

    run_id = submit_slice()
    run = carry(
        *seam(store),
        run_id,
        metered(file_evidence(store)),
        clock,
        evidence=Unavailable(file_evidence(store), [0]),
    )
    assert run.state is RunState.PUBLISHING
    summary = saved(store, run_id)
    assert summary.tasks[TaskState.ACCEPTED] == 3
    assert summary.settled_usd == Decimal("0")
    printed = capsys.readouterr().err
    assert "StoreUnavailableError" in printed
    assert "secret" not in printed
