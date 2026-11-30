import itertools
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.stacking import (
    MILESTONE_TRANSITIONS,
    PROBLEM_LENGTH,
    IllegalMilestoneMoveError,
    MilestoneRecord,
    MilestoneState,
    StackRecord,
    integration_branch,
    milestone_branch,
    run_prefix,
    validate_move,
)
from relay_domain.tasks import CheckRecord

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
HEAD, BASE, MERGED = "1" * 40, "2" * 40, "3" * 40
PULL = {"number": 7, "url": "https://github.com/OWNER/REPO/pull/7"}
S = MilestoneState


def check(outcome: CheckOutcome = CheckOutcome.PASSED, commit: str = MERGED) -> dict[str, Any]:
    return {
        "check_id": "tests",
        "version": 1,
        "adapter": CheckAdapter.COMMAND,
        "outcome": outcome,
        "commit": commit,
    }


def fields(state: MilestoneState) -> dict[str, Any]:
    """The smallest correct field set for each state."""
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": "run-0001",
        "milestone_id": "core",
        "state": state,
        "version": 0,
        "updated_at": T0,
    }
    if state is S.PENDING:
        return data
    data |= {"head": HEAD, "base": BASE, "merged_head": MERGED}
    if state is S.FAILED:
        return data | {"checks": [check(CheckOutcome.FAILED)], "problem": "the tests failed"}
    if state is not S.BUILT:
        data["checks"] = [check()]
    if state in (S.PUBLISHED, S.MERGED):
        data |= {"branch": "relay/core", "pull_request": PULL}
    if state is S.MERGED:
        data["merged_at"] = T0
    return data


def test_every_state_has_a_row_and_targets_exist() -> None:
    assert set(MILESTONE_TRANSITIONS) == set(MilestoneState)
    for targets in MILESTONE_TRANSITIONS.values():
        assert targets <= set(MilestoneState)


LEGAL = {
    (S.PENDING, S.BUILT),
    (S.PENDING, S.FAILED),
    (S.BUILT, S.CHECKED),
    (S.BUILT, S.FAILED),
    (S.BUILT, S.PENDING),
    (S.CHECKED, S.PUBLISHED),
    (S.CHECKED, S.PENDING),
    (S.CHECKED, S.FAILED),
    (S.PUBLISHED, S.MERGED),
    (S.PUBLISHED, S.FAILED),
    (S.PUBLISHED, S.PENDING),
    (S.FAILED, S.PENDING),
}


@pytest.mark.parametrize(("current", "target"), sorted(LEGAL))
def test_a_legal_move_is_accepted(current: MilestoneState, target: MilestoneState) -> None:
    validate_move(current, target)


@pytest.mark.parametrize(
    ("current", "target"),
    [pair for pair in itertools.product(S, S) if pair not in LEGAL],
)
def test_every_other_move_is_refused(current: MilestoneState, target: MilestoneState) -> None:
    with pytest.raises(IllegalMilestoneMoveError, match=f"from {current.value} to {target.value}"):
        validate_move(current, target)


def test_a_merged_milestone_never_moves() -> None:
    assert MILESTONE_TRANSITIONS[S.MERGED] == frozenset()


@pytest.mark.parametrize("state", list(S))
def test_each_state_loads_with_its_own_fields_and_round_trips(state: MilestoneState) -> None:
    record = MilestoneRecord.model_validate(fields(state))
    assert MilestoneRecord.model_validate_json(record.model_dump_json()) == record


def _change(state: MilestoneState, **changes: Any) -> dict[str, Any]:
    return fields(state) | changes


DISAGREEMENTS = [
    (_change(S.PENDING, head=HEAD), "pending and has no build facts"),
    (_change(S.PENDING, base=BASE), "pending and has no build facts"),
    (_change(S.PENDING, merged_head=MERGED), "pending and has no build facts"),
    (_change(S.PENDING, checks=[check()]), "pending and has no build facts"),
    (_change(S.PENDING, branch="relay/core"), "pending and has no branch"),
    (_change(S.PENDING, pull_request=PULL), "pending and has no branch"),
    (_change(S.PENDING, merged_at=T0), "pending and has no merge time"),
    (_change(S.BUILT, merged_head=None), "built and records head, base, and merged_head"),
    (_change(S.BUILT, head=None), "built and records head, base, and merged_head"),
    (_change(S.BUILT, checks=[check()]), "built and has no checks"),
    (_change(S.BUILT, branch="relay/core"), "built and has no branch"),
    (_change(S.BUILT, merged_at=T0), "built and has no merge time"),
    (_change(S.CHECKED, checks=[]), "checked and records checks that all passed"),
    (
        _change(S.CHECKED, checks=[check(), check(CheckOutcome.FAILED)]),
        "checked and records checks that all passed",
    ),
    (_change(S.CHECKED, merged_head=None), "checked and records head, base, and merged_head"),
    (_change(S.CHECKED, checks=[check(commit=HEAD)]), "check that ran on another commit"),
    (_change(S.CHECKED, branch="relay/core"), "checked and has no branch"),
    (_change(S.PUBLISHED, pull_request=None), "published and records its branch and pull"),
    (_change(S.PUBLISHED, branch=None), "published and records its branch and pull"),
    (_change(S.PUBLISHED, merged_at=T0), "published and has no merge time"),
    (_change(S.PUBLISHED, checks=[]), "published and records checks that all passed"),
    (_change(S.MERGED, merged_at=None), "merged and records when it merged"),
    (_change(S.MERGED, merged_head=None), "merged and records head, base, and merged_head"),
    (_change(S.MERGED, pull_request=None), "merged and records its branch and pull"),
    (_change(S.MERGED, problem="late"), "merged and has no problem"),
    (_change(S.MERGED, checks=[check(CheckOutcome.NOT_RUN)]), "records checks that all passed"),
    (_change(S.FAILED, checks=[], problem=None), "failed and records a problem or a check"),
    (_change(S.FAILED, checks=[check()], problem=None), "failed and records a problem or a check"),
    (_change(S.FAILED, merged_head=None), "failed and records all or none of head"),
    (_change(S.FAILED, head=None), "failed and records all or none of head"),
    (_change(S.FAILED, base=None), "failed and records all or none of head"),
    (_change(S.FAILED, branch="relay/core"), "failed and records its branch and pull request"),
    (_change(S.FAILED, pull_request=PULL), "failed and records its branch and pull request"),
    (_change(S.FAILED, merged_at=T0), "failed and has no merge time"),
]


FACTS = {"head": HEAD, "base": BASE, "merged_head": MERGED}
PUSHED = {"branch": "relay/core", "pull_request": PULL}


def _failed(**changes: Any) -> dict[str, Any]:
    return fields(S.PENDING) | {"state": S.FAILED} | changes


FAILED_ACCEPTED = [
    _failed(problem="the merge conflicted"),
    _failed(problem="the push was refused", **FACTS),
    _failed(checks=[], problem="x", **FACTS),
    _failed(checks=[check(CheckOutcome.FAILED)], **FACTS),
    _failed(checks=[check(CheckOutcome.NOT_RUN)], **FACTS),
    _failed(checks=[check(), check(CheckOutcome.FAILED)], **FACTS),
    _failed(checks=[check(CheckOutcome.FAILED)], problem="the tests failed", **FACTS),
    _failed(problem="the pull request was closed", **FACTS, **PUSHED),
    _failed(checks=[check(CheckOutcome.FAILED)], **FACTS, **PUSHED),
    _failed(checks=[check()], problem="closed by hand", **FACTS, **PUSHED),
]


@pytest.mark.parametrize("data", FAILED_ACCEPTED)
def test_a_failed_milestone_needs_a_reason_and_keeps_what_it_has(data: dict[str, Any]) -> None:
    record = MilestoneRecord.model_validate(data)
    assert MilestoneRecord.model_validate_json(record.model_dump_json()) == record


FAILED_REFUSED = [
    _failed(),
    _failed(checks=[check()], **FACTS),
    _failed(checks=[check(CheckOutcome.FAILED)]),
    _failed(checks=[check(CheckOutcome.FAILED)], **FACTS | {"merged_head": None}),
    _failed(problem="x", head=HEAD),
    _failed(problem="x", **FACTS | {"base": None}),
    _failed(problem="x", checks=[check(commit=HEAD)], **FACTS),
    _failed(problem="x", branch="relay/core"),
    _failed(problem="x", pull_request=PULL),
    _failed(problem="the push was refused", **PUSHED),
    _failed(problem="x", **PUSHED, head=HEAD, base=BASE),
    _failed(problem="x", merged_at=T0),
]


@pytest.mark.parametrize("data", FAILED_REFUSED)
def test_a_failed_milestone_with_no_reason_or_broken_facts_is_refused(
    data: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError):
        MilestoneRecord.model_validate(data)


@pytest.mark.parametrize(("data", "message"), DISAGREEMENTS)
def test_a_field_that_disagrees_with_the_state_is_refused(
    data: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        MilestoneRecord.model_validate(data)


@pytest.mark.parametrize("state", [S.PENDING, S.BUILT, S.CHECKED, S.PUBLISHED, S.FAILED])
def test_a_problem_may_ride_on_any_unmerged_state(state: MilestoneState) -> None:
    assert MilestoneRecord.model_validate(_change(state, problem="the push was refused")).problem


@pytest.mark.parametrize("problem", ["", "x" * (PROBLEM_LENGTH + 1)])
def test_a_problem_is_one_bounded_sentence(problem: str) -> None:
    with pytest.raises(ValidationError):
        MilestoneRecord.model_validate(_change(S.PENDING, problem=problem))
    with pytest.raises(ValidationError):
        StackRecord.model_validate(stack(problem=problem))


def test_the_problem_field_says_it_never_holds_worker_output() -> None:
    for model in (MilestoneRecord, StackRecord):
        description = model.model_json_schema()["properties"]["problem"]["description"]
        assert "never carries worker output" in description


@pytest.mark.parametrize(
    "changes",
    [{"surprise": 1}, {"schema_version": "2.0"}, {"version": -1}, {"milestone_id": "Core Part"}],
)
def test_a_record_with_an_unknown_key_or_a_bad_value_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        MilestoneRecord.model_validate(_change(S.PENDING, **changes))


def test_a_pull_request_is_a_positive_number_and_an_https_url() -> None:
    for bad in ({"number": 0, "url": PULL["url"]}, {"number": 1, "url": "http://x/1"}):
        with pytest.raises(ValidationError):
            MilestoneRecord.model_validate(_change(S.PUBLISHED, pull_request=bad))


def stack(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": "run-0001",
        "version": 0,
        "updated_at": T0,
        "integration_branch": "relay/run-0001",
    }
    return data | changes


def test_a_stack_record_before_the_first_milestone_has_only_its_branch() -> None:
    record = StackRecord.model_validate(stack())
    assert (record.integration_head, record.index_pull_request, record.index_body_sha256) == (
        None,
        None,
        None,
    )
    assert StackRecord.model_validate_json(record.model_dump_json()) == record


def test_a_stack_record_with_an_index_round_trips() -> None:
    record = StackRecord.model_validate(
        stack(integration_head=MERGED, index_pull_request=PULL, index_body_sha256="a" * 64)
    )
    assert StackRecord.model_validate_json(record.model_dump_json()) == record


@pytest.mark.parametrize(
    "changes",
    [
        {"index_pull_request": PULL},
        {"index_body_sha256": "a" * 64},
    ],
)
def test_the_index_pull_request_and_its_body_hash_come_together(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError, match="recorded together"):
        StackRecord.model_validate(stack(**changes))


@pytest.mark.parametrize(
    "changes", [{"integration_head": "abc"}, {"index_body_sha256": "xyz"}, {"surprise": 1}]
)
def test_a_stack_record_with_a_bad_value_is_refused(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        StackRecord.model_validate(stack(**changes))


def test_the_check_record_type_is_the_one_the_tasks_use() -> None:
    record = MilestoneRecord.model_validate(fields(S.CHECKED))
    assert all(isinstance(item, CheckRecord) for item in record.checks)


RUN = "0194f5a0-0000-7000-8000-000000000009"


def test_a_run_names_its_integration_and_milestone_branches() -> None:
    assert run_prefix(RUN) == "relay/run-0194f5a0"
    assert integration_branch(RUN) == "relay/run-0194f5a0/integration"
    assert milestone_branch(RUN, "core") == "relay/run-0194f5a0/m/core"


@pytest.mark.parametrize("run_id", [RUN, "run-0001", "a" * 8, "9-------", "Zz0-" * 20])
def test_the_branch_names_are_valid_for_every_legal_run_id_and_slug(run_id: str) -> None:
    longest = "a" + "-" * 62
    for slug in ("core", "0", longest, "x" * 63):
        record = MilestoneRecord.model_validate(
            _change(S.PUBLISHED, run_id=run_id, branch=milestone_branch(run_id, slug))
        )
        assert record.branch == f"relay/run-{run_id[:8]}/m/{slug}"
    StackRecord.model_validate(stack(run_id=run_id, integration_branch=integration_branch(run_id)))


@pytest.mark.parametrize(
    "run_id", ["", "short", "-" * 8, "run_0001x", "run-0001/..", "a b c d e f"]
)
def test_a_run_id_that_is_not_one_names_no_branch(run_id: str) -> None:
    with pytest.raises(ValueError, match="not a run id"):
        integration_branch(run_id)
    with pytest.raises(ValueError, match="not a run id"):
        milestone_branch(run_id, "core")


@pytest.mark.parametrize("slug", ["", "Core", "a/b", "-a", "x" * 64, "a b", "..", "a\n"])
def test_a_milestone_id_that_is_not_a_slug_names_no_branch(slug: str) -> None:
    with pytest.raises(ValueError, match="not a milestone id"):
        milestone_branch(RUN, slug)
