from typing import Any

import pytest

from bundle_fixture import Bundle
from records_fixture import T0, submit_run
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.stacking import MilestoneRecord, MilestoneState, StackRecord
from relay_domain.tasks import CheckRecord
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_stack import DynamoStack
from relay_store.local import LocalStore
from relay_store.local_stack import LocalStack
from relay_store.records import Records
from relay_store.stack import StackRecords

HEAD, BASE, MERGED = "1" * 40, "2" * 40, "3" * 40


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


def check_record(outcome: CheckOutcome = CheckOutcome.PASSED) -> CheckRecord:
    return CheckRecord(
        check_id="tests",
        version=1,
        adapter=CheckAdapter.COMMAND,
        outcome=outcome,
        commit=MERGED,
    )


def checked(run_id: str, name: str = "core") -> MilestoneRecord:
    return built(run_id, name).model_copy(
        update={"state": MilestoneState.CHECKED, "checks": (check_record(),)}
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
