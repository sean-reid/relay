"""LoopWorker: each attempt is worked with its own run's manifest, evidence directory and month."""

import json
import shutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from scripted import ScriptedSandbox, writes
from slice_support import PLANNED

from relay_controller.crashes import DISK_SHORT_ATTEMPT
from relay_controller.environments import Sandboxes
from relay_controller.scratch_watch import DiskShortError
from relay_controller.worker import Assignment, AttemptHeldError, Planner, Reviewer
from relay_controller.workspace import Workspace
from relay_domain.manifest import RunManifest
from relay_domain.review import ReviewVerdict
from relay_domain.routes import DEFAULT_ROUTES
from relay_domain.splitting import SplitPlan
from relay_gateway.admission import month_scope, task_scope
from relay_gateway.fake_provider import COUNTED_TOKENS, FakeUpstream
from relay_gateway.serve import Serving, run_app, serving
from relay_store.evidence import EVIDENCE_DIRECTORY, FileEvidence
from relay_store.local import LocalStore
from relay_worker.disk_hold import DISK_DETAIL
from relay_worker.loop_worker import SHARED_NOTE, LoopWorker
from relay_worker.request_journal import SUFFIX, AttemptJournals
from relay_worker.sdk_worker import FundsHeldError, MonthClosedError, SdkWorker
from relay_worker.spend import Seeding, tally

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


async def count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


@pytest.fixture
def journaled_gateway(store: LocalStore, monkeypatch: pytest.MonkeyPatch) -> Iterator[Serving]:
    monkeypatch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
    journals = AttemptJournals(lambda run_id: store.scratch.run_directory(run_id) / "evidence")
    with (
        run_app(FakeUpstream().app) as port,
        serving(
            api_base=f"http://127.0.0.1:{port}", count_tokens=count, journal=journals
        ) as handle,
    ):
        yield handle


def worker_for(
    store: LocalStore,
    gateway: Serving,
    commit: Callable[[Path, str], str],
    clock: Any,
    **options: Any,
) -> LoopWorker:
    evidence = FileEvidence(store.scratch)
    seeding = Seeding(
        gateway,
        evidence,
        tally(evidence.read_every(), "2026-11", lambda line: None),
        "2026-11",
        lambda line: None,
        False,
    )
    return LoopWorker(
        store,
        store,
        store.scratch,
        Sandboxes(ScriptedSandbox(writes())),
        lambda: (gateway, seeding),
        commit,
        month_limit_usd=Decimal("50.00"),
        evidence=evidence,
        routes=DEFAULT_ROUTES,
        clock=clock,
        **options,
    )


def assign(store: LocalStore, run_id: str, tree: Path) -> Assignment:
    manifest: RunManifest = store.manifest(store.run(run_id).input_revision)
    task = manifest.tasks[0]
    return Assignment(
        run_id=run_id,
        task=task,
        route_policy=task.route_policy,
        rung=0,
        attempt_id=f"{task.id}-1",
        number=1,
        base_commit="b" * 40,
        tree=tree,
        brief="Add the reach function notes.",
    )


def test_attempts_of_two_runs_get_their_own_budget_directory_and_month(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
) -> None:
    def small(run: dict[str, Any]) -> None:
        run["project_id"] = "small"
        run["tasks"][0]["model_budget_usd"] = "0.50"

    big, little = submit_one(), submit_one(manifest=small)
    months = iter([NOW, NOW.replace(month=12)])
    worker = worker_for(
        store, journaled_gateway, Workspace(tmp_path / "w", NOW).commit_all, lambda: next(months)
    )
    for run_id in (big, little):
        shutil.copytree(tree, tmp_path / run_id, symlinks=True)
        worker.work(assign(store, run_id, tmp_path / run_id))

    for run_id, limit, month in ((big, 10**9, "2026-11"), (little, 5 * 10**8, "2026-12")):
        directory = store.scratch.run_directory(run_id) / EVIDENCE_DIRECTORY
        (record,) = [json.loads(path.read_text()) for path in directory.rglob("*.json")]
        assert record["month"] == month
        (journal,) = directory.rglob(f"*{SUFFIX}")
        header = json.loads(journal.read_text().splitlines()[0])
        assert header["limit"] == limit
        assert journaled_gateway.ledger.allowance(task_scope(run_id, "api")).limit == limit
    assert journaled_gateway.ledger.allowance(month_scope("2026-12")).settled == 0
    assert journaled_gateway.ledger.allowance(month_scope("2026-11")).settled == 0


def test_the_loop_worker_plans_through_its_runs_own_sdk_worker(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
) -> None:
    run_id = submit_one()
    plan = PLANNED.plans["api"].model_dump(mode="json", exclude_none=True, exclude={"budget_usd"})
    evidence = FileEvidence(store.scratch)
    seeding = Seeding(
        journaled_gateway,
        evidence,
        tally(evidence.read_every(), "2026-11", lambda line: None),
        "2026-11",
        lambda line: None,
        False,
    )
    worker = LoopWorker(
        store,
        store,
        store.scratch,
        Sandboxes(ScriptedSandbox(writes(plan))),
        lambda: (journaled_gateway, seeding),
        Workspace(tmp_path / "w", NOW).commit_all,
        month_limit_usd=Decimal("50.00"),
        evidence=evidence,
        routes=DEFAULT_ROUTES,
        clock=lambda: NOW,
    )
    assert isinstance(worker, Planner)
    shutil.copytree(tree, tmp_path / "plan-tree", symlinks=True)
    found = worker.plan(assign(store, run_id, tmp_path / "plan-tree"))
    assert found == SplitPlan.model_validate(plan)
    directory = store.scratch.run_directory(run_id) / EVIDENCE_DIRECTORY
    (record,) = [json.loads(path.read_text()) for path in directory.rglob("*.json")]
    assert record["outcome"] == "planned"


def test_a_month_that_closes_during_a_plan_holds_the_attempt_and_is_told(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def closed(self: SdkWorker, assignment: Assignment) -> SplitPlan:
        raise MonthClosedError("the limit for 2026-11 is reached")

    monkeypatch.setattr(SdkWorker, "plan", closed)
    told: list[str] = []
    worker = worker_for(
        store,
        journaled_gateway,
        Workspace(tmp_path / "w", NOW).commit_all,
        lambda: NOW,
        month_closed=told.append,
    )
    with pytest.raises(AttemptHeldError, match="limit for 2026-11"):
        worker.plan(assign(store, submit_one(), tree))
    assert told == ["2026-11"]


@pytest.mark.parametrize("settled_short", [True, False])
def test_a_month_refusal_the_settled_spend_does_not_explain_is_held_softly_and_not_told_as_closed(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    settled_short: bool,
) -> None:
    def closed(self: SdkWorker, assignment: Assignment) -> SplitPlan:
        raise MonthClosedError("the limit for 2026-11 is reached", settled_short)

    monkeypatch.setattr(SdkWorker, "plan", closed)
    told: list[str] = []
    soft: list[str] = []
    worker = worker_for(
        store,
        journaled_gateway,
        Workspace(tmp_path / "w", NOW).commit_all,
        lambda: NOW,
        month_closed=told.append,
        month_soft=soft.append,
    )
    run_id = submit_one()
    with pytest.raises(AttemptHeldError) as held:
        worker.plan(assign(store, run_id, tree))
    assert (SHARED_NOTE in str(held.value)) is (not settled_short)
    assert told == (["2026-11"] if settled_short else [])
    assert soft == ([] if settled_short else [run_id])


def test_funds_a_sibling_holds_make_the_run_wait_before_it_asks_again(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def held(self: SdkWorker, assignment: Assignment) -> SplitPlan:
        raise FundsHeldError("the model budget ran out")

    monkeypatch.setattr(SdkWorker, "plan", held)
    told: list[str] = []
    soft: list[str] = []
    worker = worker_for(
        store,
        journaled_gateway,
        Workspace(tmp_path / "w", NOW).commit_all,
        lambda: NOW,
        month_closed=told.append,
        month_soft=soft.append,
    )
    run_id = submit_one()
    with pytest.raises(FundsHeldError):
        worker.plan(assign(store, run_id, tree))
    assert (told, soft) == ([], [run_id])


def test_the_loop_worker_reviews_through_its_runs_own_sdk_worker(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    given: list[Assignment] = []

    def reviewed(self: SdkWorker, assignment: Assignment) -> ReviewVerdict:
        given.append(assignment)
        return ReviewVerdict(verdict="approve")

    monkeypatch.setattr(SdkWorker, "review", reviewed)
    worker = worker_for(
        store, journaled_gateway, Workspace(tmp_path / "w", NOW).commit_all, lambda: NOW
    )
    assert isinstance(worker, Reviewer)
    found = worker.review(assign(store, submit_one(), tree))
    assert found.approved
    assert len(given) == 1


def test_a_month_that_closes_during_a_review_holds_the_attempt_and_is_told(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def closed(self: SdkWorker, assignment: Assignment) -> ReviewVerdict:
        raise MonthClosedError("the limit for 2026-11 is reached")

    monkeypatch.setattr(SdkWorker, "review", closed)
    told: list[str] = []
    worker = worker_for(
        store,
        journaled_gateway,
        Workspace(tmp_path / "w", NOW).commit_all,
        lambda: NOW,
        month_closed=told.append,
    )
    with pytest.raises(AttemptHeldError, match="limit for 2026-11"):
        worker.review(assign(store, submit_one(), tree))
    assert told == ["2026-11"]


def test_a_host_cut_during_a_review_holds_the_attempt(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def crashed(self: SdkWorker, assignment: Assignment) -> ReviewVerdict:
        raise RuntimeError("the session was cut")

    monkeypatch.setattr(SdkWorker, "review", crashed)
    worker = worker_for(
        store,
        journaled_gateway,
        Workspace(tmp_path / "w", NOW).commit_all,
        lambda: NOW,
        host_stopped=lambda: True,
    )
    with pytest.raises(AttemptHeldError, match="host stopped"):
        worker.review(assign(store, submit_one(), tree))


def test_the_loop_worker_writes_the_live_status_to_the_store(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
) -> None:
    run_id = submit_one()
    worker = worker_for(
        store, journaled_gateway, Workspace(tmp_path / "w", NOW).commit_all, lambda: NOW
    )
    worker.work(assign(store, run_id, tree))
    assert [status.task_id for status in store.live(run_id)] == ["api"]


@pytest.mark.parametrize(("unknown", "said"), [(True, DISK_SHORT_ATTEMPT), (False, DISK_DETAIL)])
def test_an_attempt_on_a_short_disk_is_held_with_what_is_known_of_the_cause(
    store: LocalStore,
    submit_one: Callable[..., str],
    journaled_gateway: Serving,
    tmp_path: Path,
    tree: Path,
    monkeypatch: pytest.MonkeyPatch,
    unknown: bool,
    said: str,
) -> None:
    def short(self: SdkWorker, assignment: Assignment) -> SplitPlan:
        raise DiskShortError("no space left on device", unattributed=unknown)

    monkeypatch.setattr(SdkWorker, "work", short)
    worker = worker_for(
        store,
        journaled_gateway,
        Workspace(tmp_path / "w", NOW).commit_all,
        lambda: NOW,
        disk_full=lambda error: True,
    )
    run_id = submit_one()
    with pytest.raises(AttemptHeldError) as held:
        worker.work(assign(store, run_id, tree))
    assert str(held.value) == said
