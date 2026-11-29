import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from bundle_fixture import Bundle
from records_fixture import T0, submit_run
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.events import StaleVersionError
from relay_domain.stacking import MilestoneRecord, MilestoneState, PullRequestRef, StackRecord
from relay_domain.states import TaskState
from relay_domain.summary import RunSummary
from relay_domain.tasks import CheckRecord
from relay_store.backend import Backend, file_backend
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_stack import DynamoStack
from relay_store.errors import DamagedStackRecordError, UnknownRunError
from relay_store.local import LocalStore
from relay_store.local_stack import LocalStack
from relay_store.records import Records
from relay_store.stack import ABSENT, StackRecords

HEAD, BASE, MERGED = "1" * 40, "2" * 40, "3" * 40
UNKNOWN_RUN = "0194f5a0-0000-7000-8000-000000000009"


def milestone(run_id: str, name: str = "core", **changes: Any) -> MilestoneRecord:
    return MilestoneRecord(
        schema_version="1.0",
        run_id=run_id,
        milestone_id=name,
        state=MilestoneState.PENDING,
        version=0,
        updated_at=T0,
    ).model_copy(update=changes)


def built(run_id: str, name: str = "core") -> MilestoneRecord:
    return milestone(
        run_id, name, state=MilestoneState.BUILT, head=HEAD, base=BASE, merged_head=MERGED
    )


def checked(run_id: str, name: str = "core") -> MilestoneRecord:
    passed = CheckRecord(
        check_id="tests",
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=CheckOutcome.PASSED,
        commit=MERGED,
    )
    return built(run_id, name).model_copy(
        update={"state": MilestoneState.CHECKED, "checks": (passed,)}
    )


def stack_of(run_id: str, **changes: Any) -> StackRecord:
    return StackRecord(
        schema_version="1.0",
        run_id=run_id,
        version=0,
        updated_at=T0,
        integration_branch=f"relay/{run_id}",
    ).model_copy(update=changes)


@pytest.fixture
def stack(records: Records) -> StackRecords:
    if isinstance(records, LocalStore):
        return LocalStack(records)
    assert isinstance(records, DynamoRecords)
    return DynamoStack(records)


@pytest.fixture
def run_id(records: Records, bundle: Bundle) -> str:
    return submit_run(records, bundle)


def test_a_milestone_is_created_and_read_back_equal(stack: StackRecords, run_id: str) -> None:
    assert stack.milestone(run_id, "core") is None
    saved = stack.save_milestone(built(run_id), None)
    assert saved == built(run_id)
    assert saved.version == 0
    assert stack.milestone(run_id, "core") == saved
    assert stack.milestones(run_id) == (saved,)


def test_a_second_create_is_stale_and_changes_nothing(stack: StackRecords, run_id: str) -> None:
    first = stack.save_milestone(built(run_id), None)
    with pytest.raises(StaleVersionError) as raised:
        stack.save_milestone(milestone(run_id), None)
    assert (raised.value.expected, raised.value.actual) == (ABSENT, 0)
    assert stack.milestone(run_id, "core") == first


def test_a_milestone_saves_at_the_version_it_read_and_not_at_another(
    stack: StackRecords, run_id: str
) -> None:
    first = stack.save_milestone(built(run_id), None)
    second = stack.save_milestone(checked(run_id), first.version)
    assert second.version == 1
    assert second.state is MilestoneState.CHECKED
    assert stack.milestone(run_id, "core") == second

    with pytest.raises(StaleVersionError) as raised:
        stack.save_milestone(milestone(run_id), first.version)
    assert (raised.value.expected, raised.value.actual) == (0, 1)
    assert stack.milestone(run_id, "core") == second


def test_the_version_on_the_record_passed_in_is_ignored(stack: StackRecords, run_id: str) -> None:
    saved = stack.save_milestone(built(run_id).model_copy(update={"version": 41}), None)
    assert saved.version == 0
    again = stack.save_milestone(checked(run_id).model_copy(update={"version": 99}), 0)
    assert again.version == 1


def test_saving_over_a_milestone_that_is_not_there_is_stale(
    stack: StackRecords, run_id: str
) -> None:
    with pytest.raises(StaleVersionError) as raised:
        stack.save_milestone(built(run_id), 0)
    assert (raised.value.expected, raised.value.actual) == (0, ABSENT)
    assert stack.milestones(run_id) == ()


def test_the_stack_record_follows_the_same_rule(stack: StackRecords, run_id: str) -> None:
    assert stack.stack(run_id) is None
    first = stack.save_stack(stack_of(run_id), None)
    assert (first.version, stack.stack(run_id)) == (0, first)
    with pytest.raises(StaleVersionError):
        stack.save_stack(stack_of(run_id), None)
    moved = stack.save_stack(stack_of(run_id, integration_head=MERGED), 0)
    assert (moved.version, moved.integration_head) == (1, MERGED)
    with pytest.raises(StaleVersionError) as raised:
        stack.save_stack(stack_of(run_id), 0)
    assert (raised.value.expected, raised.value.actual) == (0, 1)
    with pytest.raises(StaleVersionError) as missing:
        stack.save_stack(stack_of(run_id), 5)
    assert (missing.value.expected, missing.value.actual) == (5, 1)
    assert stack.stack(run_id) == moved


def test_milestones_come_back_ordered_by_id_whatever_the_save_order(
    stack: StackRecords, run_id: str
) -> None:
    for name in ("m-10", "alpha", "m-2", "zeta", "m-1"):
        stack.save_milestone(milestone(run_id, name), None)
    assert [item.milestone_id for item in stack.milestones(run_id)] == [
        "alpha",
        "m-1",
        "m-10",
        "m-2",
        "zeta",
    ]


def test_sixty_milestones_are_read_back_in_one_call(stack: StackRecords, run_id: str) -> None:
    names = [f"step-{number:02d}" for number in range(60)]
    for name in reversed(names):
        stack.save_milestone(milestone(run_id, name), None)
    assert [item.milestone_id for item in stack.milestones(run_id)] == names


def test_a_query_that_pages_still_returns_every_milestone(
    dynamodb: Any, table: str, bundle: Bundle
) -> None:
    paging = DynamoRecords(table, dynamodb, page_size=7)
    run = submit_run(paging, bundle)
    names = [f"step-{number:02d}" for number in range(60)]
    for name in names:
        DynamoStack(paging).save_milestone(milestone(run, name), None)
    found = DynamoStack(paging).milestones(run)
    assert [item.milestone_id for item in found] == names


def test_two_runs_do_not_see_each_others_records(
    records: Records, stack: StackRecords, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    mine = stack.save_milestone(built(run_id), None)
    stack.save_stack(stack_of(run_id), None)
    assert stack.milestones(other) == ()
    assert stack.milestone(other, "core") is None
    assert stack.stack(other) is None
    theirs = stack.save_milestone(milestone(other), None)
    assert stack.milestone(run_id, "core") == mine
    assert stack.milestones(other) == (theirs,)


@pytest.mark.parametrize(
    "milestone_id", ["", "Core", "a/b", "../x", "-a", "a b", "x" * 64, "a\x00b", "é", ".."]
)
def test_an_id_that_is_not_a_slug_is_refused_before_anything_is_touched(
    stack: StackRecords, run_id: str, milestone_id: str
) -> None:
    with pytest.raises(ValueError, match="not a milestone id"):
        stack.milestone(run_id, milestone_id)
    forged = milestone(run_id).model_copy(update={"milestone_id": milestone_id})
    with pytest.raises(ValueError, match="not a milestone id"):
        stack.save_milestone(forged, None)
    assert stack.milestones(run_id) == ()


def test_the_file_store_makes_no_directory_for_a_refused_id(tmp_path: Path, bundle: Bundle) -> None:
    store = LocalStore(tmp_path / "store")
    run = submit_run(store, bundle)
    with pytest.raises(ValueError, match="not a milestone id"):
        LocalStack(store).milestone(run, "../x")
    forged = milestone(run).model_copy(update={"milestone_id": "../x"})
    with pytest.raises(ValueError, match="not a milestone id"):
        LocalStack(store).save_milestone(forged, None)
    assert not (store.root / "runs" / run / "stack").exists()
    assert not (store.root / "runs" / "stack").exists()


@pytest.mark.parametrize(
    "call",
    [
        lambda stack: stack.milestone(UNKNOWN_RUN, "core"),
        lambda stack: stack.milestones(UNKNOWN_RUN),
        lambda stack: stack.save_milestone(milestone(UNKNOWN_RUN), None),
        lambda stack: stack.stack(UNKNOWN_RUN),
        lambda stack: stack.save_stack(stack_of(UNKNOWN_RUN), None),
    ],
)
def test_a_run_the_store_does_not_have_is_refused(
    stack: StackRecords, call: Callable[[StackRecords], object]
) -> None:
    with pytest.raises(UnknownRunError):
        call(stack)


def damage(records: Records, run_id: str, sort_key: str, text: str = "{not json") -> None:
    """Overwrite a stored stack record with `text`, which by default does not load."""
    if isinstance(records, LocalStore):
        directory = records._run_directory(run_id) / "stack"
        name = "stack.json" if sort_key == "STACK" else f"milestones/{sort_key.split('#')[1]}.json"
        (directory / name).write_text(text)
        return
    assert isinstance(records, DynamoRecords)
    item = records._get(f"RUN#{run_id}", sort_key, 1e12)
    assert item is not None
    item["record"] = {"S": text}
    records.client.put_item(TableName=records.table_name, Item=item)


def test_a_milestone_that_does_not_load_is_an_error_naming_it_not_a_miss(
    records: Records, stack: StackRecords, run_id: str
) -> None:
    stack.save_milestone(built(run_id), None)
    stack.save_milestone(built(run_id, "later"), None)
    damage(records, run_id, "MILESTONE#core")
    with pytest.raises(DamagedStackRecordError, match="core") as one:
        stack.milestone(run_id, "core")
    assert "damaged" in str(one.value)
    with pytest.raises(DamagedStackRecordError, match="core"):
        stack.milestones(run_id)
    assert stack.milestone(run_id, "later") is not None


def test_a_stack_record_that_does_not_load_is_an_error(
    records: Records, stack: StackRecords, run_id: str
) -> None:
    stack.save_stack(stack_of(run_id), None)
    damage(records, run_id, "STACK")
    with pytest.raises(DamagedStackRecordError, match="damaged"):
        stack.stack(run_id)


def test_a_record_that_loads_but_belongs_elsewhere_is_damaged(
    records: Records, stack: StackRecords, bundle: Bundle, run_id: str
) -> None:
    other = submit_run(records, bundle, key="key-2")
    stack.save_milestone(built(run_id), None)
    damage(records, run_id, "MILESTONE#core", built(other).model_dump_json())
    with pytest.raises(DamagedStackRecordError):
        stack.milestone(run_id, "core")


def test_saving_a_record_changes_nothing_else_about_the_run(
    records: Records, stack: StackRecords, run_id: str
) -> None:
    summary = RunSummary(
        schema_version="1.0",
        run_id=run_id,
        tasks=dict.fromkeys(TaskState, 0),
        attempts=0,
        settled_usd="0.00",
        updated_at=T0,
    )
    records.save_summary(summary)
    before = (records.run(run_id), records.events(run_id), records.summaries([run_id]))
    listing = records.runs()

    stack.save_milestone(built(run_id), None)
    stack.save_milestone(checked(run_id), 0)
    stack.save_stack(stack_of(run_id), None)

    assert (records.run(run_id), records.events(run_id), records.summaries([run_id])) == before
    assert records.runs() == listing
    assert records.tasks(run_id) == ()


def test_the_backend_carries_the_stack_beside_the_records(tmp_path: Path, bundle: Bundle) -> None:
    backend = file_backend(tmp_path / "store")
    run = submit_run(backend.records, bundle)
    saved = backend.stack.save_milestone(built(run), None)
    assert backend.stack.milestones(run) == (saved,)
    assert file_backend(tmp_path / "store").stack.milestone(run, "core") == saved


def test_the_cloud_backend_carries_the_stack_beside_the_records(
    cloud: Backend, bundle: Bundle
) -> None:
    run = submit_run(cloud.records, bundle)
    saved = cloud.stack.save_milestone(built(run), None)
    stored = cloud.stack.save_stack(stack_of(run), None)
    assert cloud.stack.milestones(run) == (saved,)
    assert cloud.stack.stack(run) == stored


def test_a_milestone_called_pending_survives_recovery_of_the_run(
    tmp_path: Path, bundle: Bundle
) -> None:
    store = LocalStore(tmp_path / "store")
    run = submit_run(store, bundle)
    saved = LocalStack(store).save_milestone(milestone(run, "pending"), None)
    store.scratch.recover(run)
    assert LocalStack(store).milestone(run, "pending") == saved


def _race(first: Callable[[], object], second: Callable[[], object]) -> list[object]:
    start = threading.Barrier(2)
    outcomes: list[object] = []

    def run(action: Callable[[], object]) -> None:
        start.wait()
        try:
            outcomes.append(action())
        except StaleVersionError as error:
            outcomes.append(error)

    threads = [threading.Thread(target=run, args=(action,)) for action in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes


def _one_winner(outcomes: list[object]) -> MilestoneRecord:
    winners = [item for item in outcomes if isinstance(item, MilestoneRecord)]
    assert len(winners) == 1
    assert sum(isinstance(item, StaleVersionError) for item in outcomes) == 1
    return winners[0]


def test_two_creates_at_once_on_dynamodb_leave_one_winner(
    dynamo: DynamoRecords, rival_dynamodb: Any, table: str, bundle: Bundle
) -> None:
    rival = DynamoRecords(table, rival_dynamodb)
    run = submit_run(dynamo, bundle)
    outcomes = _race(
        lambda: DynamoStack(dynamo).save_milestone(built(run), None),
        lambda: DynamoStack(rival).save_milestone(checked(run), None),
    )
    winner = _one_winner(outcomes)
    assert DynamoStack(dynamo).milestone(run, "core") == winner


def test_two_updates_at_once_on_dynamodb_leave_one_winner(
    dynamo: DynamoRecords, rival_dynamodb: Any, table: str, bundle: Bundle
) -> None:
    rival = DynamoRecords(table, rival_dynamodb)
    run = submit_run(dynamo, bundle)
    DynamoStack(dynamo).save_milestone(built(run), None)
    outcomes = _race(
        lambda: DynamoStack(dynamo).save_milestone(checked(run), 0),
        lambda: DynamoStack(rival).save_milestone(
            built(run).model_copy(update={"problem": "the push was refused"}), 0
        ),
    )
    winner = _one_winner(outcomes)
    assert winner.version == 1
    assert DynamoStack(dynamo).milestone(run, "core") == winner


def test_two_creates_at_once_on_the_file_store_leave_one_winner(
    tmp_path: Path, bundle: Bundle
) -> None:
    store = LocalStore(tmp_path / "store")
    rival = LocalStore(store.root)
    run = submit_run(store, bundle)
    outcomes = _race(
        lambda: LocalStack(store).save_milestone(built(run), None),
        lambda: LocalStack(rival).save_milestone(checked(run), None),
    )
    assert LocalStack(store).milestone(run, "core") == _one_winner(outcomes)


def test_two_updates_at_once_on_the_file_store_leave_one_winner(
    tmp_path: Path, bundle: Bundle
) -> None:
    store = LocalStore(tmp_path / "store")
    rival = LocalStore(store.root)
    run = submit_run(store, bundle)
    LocalStack(store).save_milestone(built(run), None)
    outcomes = _race(
        lambda: LocalStack(store).save_milestone(checked(run), 0),
        lambda: LocalStack(rival).save_milestone(built(run, "core"), 0),
    )
    winner = _one_winner(outcomes)
    assert winner.version == 1
    assert LocalStack(store).milestone(run, "core") == winner


def test_many_writers_to_one_milestone_count_one_version_each(
    tmp_path: Path, bundle: Bundle
) -> None:
    store = LocalStore(tmp_path / "store")
    run = submit_run(store, bundle)
    stack = LocalStack(store)
    first = stack.save_milestone(built(run), None)
    outcomes: list[object] = []

    def bump() -> None:
        try:
            outcomes.append(stack.save_milestone(first.model_copy(), 0))
        except StaleVersionError as error:
            outcomes.append(error)

    threads = [threading.Thread(target=bump) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(isinstance(item, MilestoneRecord) for item in outcomes) == 1
    stored = stack.milestone(run, "core")
    assert stored is not None
    assert stored.version == 1


def test_a_pull_request_reference_survives_the_round_trip(stack: StackRecords, run_id: str) -> None:
    published = checked(run_id).model_copy(
        update={
            "state": MilestoneState.PUBLISHED,
            "branch": "relay/core",
            "pull_request": PullRequestRef(number=12, url="https://github.com/OWNER/REPO/pull/12"),
            "updated_at": datetime(2026, 11, 26, 9, 30, tzinfo=UTC) + timedelta(seconds=1),
        }
    )
    saved = stack.save_milestone(published, None)
    assert stack.milestone(run_id, "core") == saved
