"""The session's running summary against a fresh rebuild: after run moves, after a failed first read,
with provisional evidence, and in the requests it makes."""

from collections.abc import Callable, Iterator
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
    stop_at,
    submit_local_slice,
    write,
)

from bundle_fixture import built, file_evidence, seam
from relay_controller.local import _Session, carry
from relay_controller.scripted import Script, ScriptedWorker, Step
from relay_controller.session import Session
from relay_controller.worker import Assignment
from relay_domain.evidence import Evidence
from relay_domain.results import TaskResult
from relay_domain.states import RunState
from relay_domain.summary import RunSummary
from relay_store.errors import StoreUnavailableError
from relay_store.evidence import PROVISIONAL_DETAIL, FileEvidence
from relay_store.local import LocalStore
from relay_store.summary import summarise


def report_spend(store: LocalStore, run_id: str) -> Decimal:
    report = built(store, run_id)
    return sum(
        (
            Decimal(attempt["evidence"]["ledger_usd"])
            for task in report["tasks"]
            for attempt in task["attempts"]
            if attempt["evidence"]
        ),
        Decimal(0),
    )


def watch_run_moves(
    monkeypatch: pytest.MonkeyPatch, store: LocalStore, evidence: Any
) -> list[RunSummary]:
    """Check the saved summary after each run move against a fresh rebuild and the report."""
    seen: list[RunSummary] = []
    move = Session._move_run

    def checked(self: Session, *args: Any, **kwargs: Any) -> Any:
        moved = move(self, *args, **kwargs)
        stored = store.summaries([self.run_id])[self.run_id]
        assert stored == summarise(store, evidence, self.run_id)
        assert stored.settled_usd == report_spend(store, self.run_id)
        seen.append(stored)
        return moved

    monkeypatch.setattr(Session, "_move_run", checked)
    return seen


def test_a_run_at_rest_equals_a_fresh_rebuild_after_every_run_move(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = altered(
        api=(write("src/api.txt", "no such word\n"), *GOOD.tasks["api"]),
        cli=(Step(crash=True), *GOOD.tasks["cli"]),
    )
    evidence = file_evidence(store)
    seen = watch_run_moves(monkeypatch, store, evidence)
    run_id = submit_slice()
    run = carry(*seam(store), run_id, metered(evidence, script), clock)
    assert run.state is RunState.PUBLISHING
    assert [summary.attempts for summary in seen][-1] == 5
    assert len(seen) >= 3
    final = store.summaries([run_id])[run_id]
    assert final == summarise(store, evidence, run_id)
    assert final.settled_usd == report_spend(store, run_id) == Decimal("0.0500")


class Flaky:
    """An evidence store that can be told to stop answering, then to answer again."""

    def __init__(self, inner: FileEvidence) -> None:
        self.inner = inner
        self.down = False

    def __getattr__(self, name: str) -> Any:
        if self.down and name == "read_all":
            raise StoreUnavailableError("the bucket relay-secret did not answer")
        return getattr(self.inner, name)


def test_a_resumed_session_whose_first_read_fails_never_saves_less_than_the_stored_spend(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = file_evidence(store)
    run_id = submit_slice()
    with monkeypatch.context() as stopped:
        stop_at(stopped, "_judge")
        with pytest.raises(KeyboardInterrupt):
            carry(*seam(store), run_id, metered(evidence), clock)
    stored = store.summaries([run_id])[run_id]
    assert stored.settled_usd == Decimal("0.0125")

    flaky = Flaky(evidence)
    flaky.down = True

    real = store.save_summary
    spent: list[tuple[Decimal, bool]] = []

    def spy(summary: RunSummary) -> None:
        spent.append((summary.settled_usd, flaky.down))
        real(summary)

    monkeypatch.setattr(store, "save_summary", spy)
    seen = watch_run_moves(monkeypatch, store, evidence)
    again = metered(evidence, altered(api=(Step(), *GOOD.tasks["api"])))
    run = carry(
        *seam(store),
        run_id,
        lambda workspace: _unlock(again(workspace), flaky),
        clock,
        evidence=flaky,
    )
    assert run.state is RunState.PUBLISHING
    assert spent
    assert min(cost for cost, _ in spent) >= stored.settled_usd
    assert {cost for cost, down in spent if down} == {Decimal("0.0125")}
    final = store.summaries([run_id])[run_id]
    assert final == summarise(store, evidence, run_id)
    assert final.settled_usd == report_spend(store, run_id)
    assert seen


def _unlock(worker: Any, flaky: Flaky) -> Any:
    """The same worker, which brings the evidence store back the first time it is asked to work."""
    real = worker.work

    def work(assignment: Assignment) -> TaskResult:
        flaky.down = False
        return real(assignment)  # type: ignore[no-any-return]

    worker.work = work
    return worker


class Provisional(ScriptedWorker):
    """Leaves a provisional record when it returns, as an attempt does before it has settled."""

    def __init__(self, evidence: FileEvidence, script: Script, workspace: Any) -> None:
        super().__init__(script, workspace.commit_all)
        self.evidence = evidence

    def work(self, assignment: Assignment) -> TaskResult:
        result = super().work(assignment)
        item = Evidence(
            run_id=assignment.run_id,
            task_id=assignment.task.id,
            attempt_id=assignment.attempt_id,
            number=assignment.number,
            model="sonnet",
            effort="medium",
            max_output_tokens=1000,
            max_turns=5,
            outcome="candidate",
            detail=PROVISIONAL_DETAIL,
            held_nanos=50_000_000,
            held_usd="0.05",
        )
        self.evidence.write(
            assignment.run_id,
            assignment.task.id,
            assignment.attempt_id,
            item.model_dump_json().encode(),
        )
        return result


def test_an_attempt_that_settles_after_it_was_submitted_is_counted_at_the_next_run_move(
    store: LocalStore, submit_slice: Submit, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    evidence = file_evidence(store)
    seen = watch_run_moves(monkeypatch, store, evidence)
    judge = _Session._judge

    def settle_late(self: _Session, record: Any, attempt: Any, *args: Any) -> Any:
        final = Evidence(
            run_id=attempt.run_id,
            task_id=attempt.task_id,
            attempt_id=attempt.attempt_id,
            number=attempt.number,
            model="sonnet",
            effort="medium",
            max_output_tokens=1000,
            max_turns=5,
            outcome="candidate",
            ledger_nanos=12_500_000,
            ledger_usd="0.0125",
        )
        evidence.write(
            attempt.run_id, attempt.task_id, attempt.attempt_id, final.model_dump_json().encode()
        )
        return judge(self, record, attempt, *args)

    monkeypatch.setattr(_Session, "_judge", settle_late)
    run_id = submit_slice()
    run = carry(
        *seam(store), run_id, lambda w: Provisional(evidence, GOOD, w), clock, evidence=evidence
    )
    assert run.state is RunState.PUBLISHING
    assert seen[-1].settled_usd == Decimal("0.0375")
    assert seen[-1] == summarise(store, evidence, run_id)


class Counted:
    """A store seen through a counter of every call made to it and every item a call yields."""

    def __init__(self, inner: Any, count: list[int]) -> None:
        self.inner = inner
        self.count = count

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self.inner, name)
        if not callable(attribute):
            return attribute

        def call(*args: Any, **kwargs: Any) -> Any:
            self.count[0] += 1
            result = attribute(*args, **kwargs)
            return self._counted(result) if isinstance(result, Iterator) else result

        return call

    def _counted(self, items: Iterator[Any]) -> Iterator[Any]:
        for item in items:
            self.count[0] += 1
            yield item


def shaped(tasks: int) -> tuple[Callable[..., None], Callable[..., None], Script]:
    """A handoff of `tasks` tasks: the slice's api and cli, then tasks that each write a file.
    The api check fails once cli's file is in the tree, so the combined candidate cannot pass."""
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
            task["model_budget_usd"] = "0.35"
        run["budget"] |= {"total_usd": "7.00", "model_usd": "5.50"}

    def acceptance(checks: dict[str, Any]) -> None:
        checks["checks"][0]["argv"] = [
            "sh",
            "-c",
            "grep -q reach src/api.txt && test ! -e cli/main.txt",
        ]
        more = [
            {
                **checks["checks"][1],
                "id": f"{name}-present",
                "argv": ["test", "-s", f"extra/{name}.txt"],
            }
            for name in extra
        ]
        checks["checks"] = [*checks["checks"][:2], *more]

    plan = {name: (write(f"extra/{name}.txt", f"{name}\n"),) for name in extra}
    return manifest, acceptance, altered(**plan)


def requests_by_move(tmp_path: Path, clock: Clock, tasks: int) -> tuple[list[int], list[int], int]:
    store = LocalStore(tmp_path / f"store-{tasks}")
    repo = init_repo(tmp_path / f"project-{tasks}")
    manifest, acceptance, script = shaped(tasks)
    run_id = submit_local_slice(repo, store, manifest, acceptance)
    count = [0]
    task_moves: list[int] = []
    run_moves: list[int] = []
    save = Session._summarise

    def counting(self: Session, rebuild: bool = False, rationale: str | None = None) -> None:
        run_move = rebuild or not self.tally.started
        before = count[0]
        save(self, rebuild, rationale)
        (run_moves if run_move else task_moves).append(count[0] - before)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Session, "_summarise", counting)
        run = carry(
            Counted(store, count),
            store,
            store.scratch,
            run_id,
            metered(file_evidence(store), script),
            clock,
            evidence=Counted(file_evidence(store), count),
        )
    assert run.state is RunState.FAILED
    assert store.summaries([run_id])[run_id] == summarise(store, file_evidence(store), run_id)
    attempts = sum(task.attempts for task in store.tasks(run_id))
    return task_moves, run_moves, attempts


def test_requests_per_move_are_fixed_for_a_task_move_and_bounded_for_a_run_move(
    tmp_path: Path, clock: Clock
) -> None:
    for tasks in (2, 12):
        task_moves, run_moves, attempts = requests_by_move(tmp_path, clock, tasks)
        assert len(task_moves) > 2 * tasks
        assert set(task_moves) == {1}, "a task move is one request: the save"
        assert len(run_moves) >= 4
        # a run move reads the run, the tasks, each task's attempts, the evidence listing and
        # each object in it, then writes the summary
        for moved in run_moves:
            assert 1 <= moved <= 4 + tasks + 1 + attempts + 1
