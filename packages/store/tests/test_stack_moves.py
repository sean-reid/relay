from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import CheckOutcome
from relay_domain.events import StaleVersionError
from relay_domain.stacking import (
    IllegalMilestoneMoveError,
    MilestoneRecord,
    MilestoneState,
    PullRequestRef,
    milestone_branch,
)
from relay_store.stack import StackRecords, move_milestone
from stack_fixture import BASE, HEAD, MERGED, check_record, milestone

S = MilestoneState
LATER = datetime(2026, 11, 26, 9, 30, tzinfo=UTC)
PULL = PullRequestRef(number=12, url="https://github.com/OWNER/REPO/pull/12")
FACTS: dict[str, Any] = {"head": HEAD, "base": BASE, "merged_head": MERGED}


def at(step: int) -> datetime:
    return LATER + timedelta(minutes=step)


def create(stack: StackRecords, run_id: str) -> MilestoneRecord:
    return stack.save_milestone(milestone(run_id), None)


def publish(stack: StackRecords, run_id: str) -> MilestoneRecord:
    pending = create(stack, run_id)
    record = move_milestone(stack, pending, S.BUILT, at(1), **FACTS)
    record = move_milestone(stack, record, S.CHECKED, at(2), checks=(check_record(),))
    branch = milestone_branch(run_id, "core")
    return move_milestone(stack, record, S.PUBLISHED, at(3), branch=branch, pull_request=PULL)


def test_a_legal_move_saves_the_new_state_and_returns_what_it_saved(
    stack: StackRecords, run_id: str
) -> None:
    pending = create(stack, run_id)
    built = move_milestone(stack, pending, S.BUILT, at(1), **FACTS)
    assert (built.state, built.version, built.updated_at) == (S.BUILT, 1, at(1))
    assert built.head == HEAD
    assert stack.milestone(run_id, "core") == built


def test_the_path_a_controller_takes_ends_merged(stack: StackRecords, run_id: str) -> None:
    published = publish(stack, run_id)
    assert (published.state, published.version) == (S.PUBLISHED, 3)
    merged = move_milestone(stack, published, S.MERGED, at(4), merged_at=at(4))
    assert (merged.state, merged.version, merged.merged_at) == (S.MERGED, 4, at(4))
    assert merged.pull_request == PULL
    assert stack.milestone(run_id, "core") == merged
    with pytest.raises(IllegalMilestoneMoveError):
        move_milestone(stack, merged, S.FAILED, at(5), problem="late")


def test_an_illegal_move_writes_nothing(stack: StackRecords, run_id: str) -> None:
    pending = create(stack, run_id)
    with pytest.raises(IllegalMilestoneMoveError, match="from pending to published"):
        move_milestone(stack, pending, S.PUBLISHED, at(1), **FACTS)
    assert stack.milestone(run_id, "core") == pending


@pytest.mark.parametrize(
    "changes",
    [
        {"head": HEAD},
        {**FACTS, "checks": (check_record(),)},
        {**FACTS, "branch": "relay/core"},
        {"surprise": 1},
    ],
)
def test_an_invalid_combination_writes_nothing(
    stack: StackRecords, run_id: str, changes: dict[str, Any]
) -> None:
    pending = create(stack, run_id)
    with pytest.raises(ValidationError):
        move_milestone(stack, pending, S.BUILT, at(1), **changes)
    assert stack.milestone(run_id, "core") == pending


def test_a_move_that_fails_validation_is_not_saved_even_with_a_legal_target(
    stack: StackRecords, run_id: str
) -> None:
    pending = create(stack, run_id)
    with pytest.raises(ValueError, match="records a problem or a check"):
        move_milestone(stack, pending, S.FAILED, at(1))
    assert stack.milestone(run_id, "core") == pending


def test_a_move_from_a_stale_record_raises_and_leaves_the_winner(
    stack: StackRecords, run_id: str
) -> None:
    pending = create(stack, run_id)
    winner = move_milestone(stack, pending, S.BUILT, at(1), **FACTS)
    with pytest.raises(StaleVersionError) as raised:
        move_milestone(stack, pending, S.FAILED, at(2), problem="the merge conflicted")
    assert (raised.value.expected, raised.value.actual) == (0, 1)
    assert stack.milestone(run_id, "core") == winner


def test_pending_fails_with_only_a_problem(stack: StackRecords, run_id: str) -> None:
    failed = move_milestone(
        stack, create(stack, run_id), S.FAILED, at(1), problem="the merge conflicted"
    )
    assert failed.state is S.FAILED
    assert (failed.head, failed.checks, failed.branch) == (None, (), None)
    assert stack.milestone(run_id, "core") == failed


def test_built_fails_with_a_failing_check(stack: StackRecords, run_id: str) -> None:
    built = move_milestone(stack, create(stack, run_id), S.BUILT, at(1), **FACTS)
    failing = (check_record(CheckOutcome.FAILED),)
    failed = move_milestone(stack, built, S.FAILED, at(2), checks=failing)
    assert failed.checks == failing
    assert stack.milestone(run_id, "core") == failed


def test_checked_fails_with_a_problem_and_keeps_its_checks(
    stack: StackRecords, run_id: str
) -> None:
    built = move_milestone(stack, create(stack, run_id), S.BUILT, at(1), **FACTS)
    checked = move_milestone(stack, built, S.CHECKED, at(2), checks=(check_record(),))
    failed = move_milestone(stack, checked, S.FAILED, at(3), problem="the push was refused")
    assert (failed.problem, failed.merged_head, len(failed.checks)) == (
        "the push was refused",
        MERGED,
        1,
    )
    assert stack.milestone(run_id, "core") == failed


def test_published_fails_keeping_its_branch_and_pull_request(
    stack: StackRecords, run_id: str
) -> None:
    published = publish(stack, run_id)
    failed = move_milestone(
        stack, published, S.FAILED, at(4), problem="the pull request was closed"
    )
    assert (failed.branch, failed.pull_request) == (published.branch, PULL)
    assert stack.milestone(run_id, "core") == failed


def test_published_returns_to_pending_and_drops_everything_it_recorded(
    stack: StackRecords, run_id: str
) -> None:
    published = publish(stack, run_id)
    blank: dict[str, Any] = {
        "head": None,
        "base": None,
        "merged_head": None,
        "checks": (),
        "branch": None,
        "pull_request": None,
    }
    pending = move_milestone(stack, published, S.PENDING, at(4), **blank)
    assert (pending.state, pending.pull_request, pending.branch) == (S.PENDING, None, None)
    assert stack.milestone(run_id, "core") == pending
    rebuilt = move_milestone(stack, pending, S.BUILT, at(5), **FACTS)
    assert rebuilt.pull_request is None


def test_returning_to_pending_with_a_pull_request_left_on_is_refused(
    stack: StackRecords, run_id: str
) -> None:
    published = publish(stack, run_id)
    with pytest.raises(ValueError, match="pending and has no build facts"):
        move_milestone(stack, published, S.PENDING, at(4))
    assert stack.milestone(run_id, "core") == published
