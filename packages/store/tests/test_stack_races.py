from typing import Any

import pytest
from reply_fixture import DropsTheRequest, LandsThenCancels, LosesTheReply, NeverReplies

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_domain.events import StaleVersionError
from relay_domain.stacking import MilestoneState
from relay_store.dynamo import DynamoRecords
from relay_store.dynamo_stack import DynamoStack
from relay_store.errors import StoreUnavailableError
from relay_store.stack import ABSENT
from stack_fixture import built, checked, stack_of


@pytest.fixture
def run(dynamo: DynamoRecords, bundle: Bundle) -> str:
    return submit_run(dynamo, bundle)


def over(dynamo: DynamoRecords, client: Any, deadline_seconds: float = 10.0) -> DynamoStack:
    return DynamoStack(DynamoRecords(dynamo.table_name, client, deadline_seconds=deadline_seconds))


def stored_token(dynamo: DynamoRecords, run: str, sort_key: str) -> tuple[int, str]:
    got = dynamo.client.get_item(
        TableName=dynamo.table_name,
        Key={"pk": {"S": f"RUN#{run}"}, "sk": {"S": sort_key}},
        ConsistentRead=True,
    )["Item"]
    return int(got["version"]["N"]), got["token"]["S"]


class Counting:
    """Counts the transactions that reach the table."""

    def __init__(self, client: Any) -> None:
        self.client = client
        self.reached = 0

    def transact_write_items(self, **request: Any) -> Any:
        self.reached += 1
        return self.client.transact_write_items(**request)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.client, name)


def test_a_first_milestone_whose_reply_was_lost_is_saved_once(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    counted = Counting(dynamodb)
    saved = over(dynamo, LosesTheReply(counted)).save_milestone(built(run), None)
    assert saved.version == 0
    assert counted.reached == 1
    assert DynamoStack(dynamo).milestone(run, "core") == saved


def test_a_milestone_over_a_held_version_whose_reply_was_lost_is_saved_once(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    plain = DynamoStack(dynamo)
    first = plain.save_milestone(built(run), None)
    counted = Counting(dynamodb)
    saved = over(dynamo, LosesTheReply(counted)).save_milestone(checked(run), first.version)
    assert (saved.version, saved.state) == (1, MilestoneState.CHECKED)
    assert counted.reached == 1
    assert plain.milestone(run, "core") == saved
    assert plain.save_milestone(built(run), saved.version).version == 2


def test_a_first_stack_whose_reply_was_lost_is_saved_once(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    counted = Counting(dynamodb)
    saved = over(dynamo, LosesTheReply(counted)).save_stack(stack_of(run), None)
    assert saved.version == 0
    assert counted.reached == 1
    assert DynamoStack(dynamo).stack(run) == saved


def test_a_stack_over_a_held_version_whose_reply_was_lost_is_saved_once(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    plain = DynamoStack(dynamo)
    first = plain.save_stack(stack_of(run), None)
    counted = Counting(dynamodb)
    saved = over(dynamo, LosesTheReply(counted)).save_stack(stack_of(run), first.version)
    assert saved.version == 1
    assert counted.reached == 1
    assert plain.stack(run) == saved


def test_a_first_save_whose_request_was_lost_is_retried_and_lands(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    counted = Counting(dynamodb)
    saved = over(dynamo, DropsTheRequest(counted)).save_stack(stack_of(run), None)
    assert saved.version == 0
    assert counted.reached == 1
    assert DynamoStack(dynamo).stack(run) == saved


def test_a_save_over_a_held_version_whose_request_was_lost_is_retried_and_lands(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    plain = DynamoStack(dynamo)
    first = plain.save_milestone(built(run), None)
    counted = Counting(dynamodb)
    saved = over(dynamo, DropsTheRequest(counted)).save_milestone(checked(run), first.version)
    assert saved.version == 1
    assert counted.reached == 1
    assert plain.milestone(run, "core") == saved


def test_a_first_save_that_is_never_confirmed_says_so_and_is_not_stored(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    counted = Counting(dynamodb)
    with pytest.raises(StoreUnavailableError):
        over(dynamo, NeverReplies(counted), 0.0).save_stack(stack_of(run), None)
    assert counted.reached == 0
    assert DynamoStack(dynamo).stack(run) is None


def test_a_save_over_a_held_version_that_is_never_confirmed_leaves_the_stored_record(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    plain = DynamoStack(dynamo)
    first = plain.save_milestone(built(run), None)
    before = stored_token(dynamo, run, "MILESTONE#core")
    counted = Counting(dynamodb)
    with pytest.raises(StoreUnavailableError):
        over(dynamo, NeverReplies(counted), 0.0).save_milestone(checked(run), first.version)
    assert counted.reached == 0
    assert stored_token(dynamo, run, "MILESTONE#core") == before
    assert plain.milestone(run, "core") == first


def test_a_first_save_that_landed_before_a_cancel_returns_the_saved_record(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    saved = over(dynamo, LandsThenCancels(dynamodb)).save_stack(stack_of(run), None)
    assert saved.version == 0
    assert DynamoStack(dynamo).stack(run) == saved


def test_a_save_over_a_held_version_that_landed_before_a_cancel_returns_the_saved_record(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    plain = DynamoStack(dynamo)
    first = plain.save_milestone(built(run), None)
    saved = over(dynamo, LandsThenCancels(dynamodb)).save_milestone(checked(run), first.version)
    assert saved.version == 1
    assert plain.milestone(run, "core") == saved


def test_a_first_save_cancelled_while_another_writer_created_the_record_is_stale(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    plain = DynamoStack(dynamo)
    other = LandsThenCancels(dynamodb, lambda: plain.save_stack(stack_of(run), None))
    with pytest.raises(StaleVersionError) as raised:
        over(dynamo, other).save_stack(stack_of(run), None)
    assert (raised.value.expected, raised.value.actual) == (ABSENT, 0)
    stored = plain.stack(run)
    assert stored is not None
    assert stored.version == 0


def test_a_save_over_a_held_version_cancelled_while_another_writer_saved_is_stale(
    dynamo: DynamoRecords, dynamodb: Any, run: str
) -> None:
    plain = DynamoStack(dynamo)
    first = plain.save_milestone(built(run), None)
    winner = {}

    def other_writes() -> None:
        winner["saved"] = plain.save_milestone(built(run), first.version)

    with pytest.raises(StaleVersionError) as raised:
        over(dynamo, LandsThenCancels(dynamodb, other_writes)).save_milestone(
            checked(run), first.version
        )
    assert (raised.value.expected, raised.value.actual) == (0, 1)
    assert plain.milestone(run, "core") == winner["saved"]
