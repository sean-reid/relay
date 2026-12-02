from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from relay_broker.decide import (
    HOURLY_LIMIT,
    PER_RUN_SECONDS,
    WINDOW_SECONDS,
    Facts,
    Manifest,
    Refusal,
    decide,
)
from relay_domain.events import Actor, ActorKind
from relay_domain.publishing import PublishRequest
from relay_domain.runs import RunRecord
from relay_domain.states import RunState
from relay_store.dynamo_broker import Counters

AT = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
NOW = 1_800_000_000
REPOSITORY = "owner/name"
MANIFEST = "a" * 64


def run_record(**changes: Any) -> RunRecord:
    fields: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": "abcd1234-0001",
        "idempotency_key": "key",
        "project_id": "demo",
        "repository": REPOSITORY,
        "source_commit": "1" * 40,
        "target_branch": "main",
        "input_revision": "b" * 64,
        "manifest_sha256": MANIFEST,
        "budget_total_usd": "5.00",
        "state": RunState.PUBLISHING,
        "version": 7,
        "submitted_at": AT,
        "updated_at": AT,
        "deadline_at": AT,
    }
    return RunRecord.model_validate(fields | changes)


def request(version: int = 7, problem: str | None = None) -> PublishRequest:
    return PublishRequest.model_validate(
        {
            "schema_version": "1.0",
            "run_id": "abcd1234-0001",
            "requested_by": Actor(kind=ActorKind.OWNER, id="owner"),
            "requested_at": AT,
            "run_version": version,
            "problem": problem,
            "attempted_at": None if problem is None else AT,
        }
    )


GOOD = Facts(
    run=run_record(),
    request=request(),
    manifest=Manifest(MANIFEST, REPOSITORY),
    counters=Counters(None, ()),
    allowed=frozenset({REPOSITORY}),
    now=NOW,
)

CASES: list[tuple[str, Facts, Refusal | None]] = [
    ("success", GOOD, None),
    ("a failed request is retried", replace(GOOD, request=request(problem="Boom.")), None),
    ("no run", replace(GOOD, run=None), Refusal.NO_RUN),
    (
        "queued",
        replace(GOOD, run=run_record(state=RunState.QUEUED)),
        Refusal.WRONG_STATE,
    ),
    (
        "finished",
        replace(GOOD, run=run_record(state=RunState.COMPLETED_WITH_PR)),
        Refusal.WRONG_STATE,
    ),
    ("no request", replace(GOOD, request=None), Refusal.NO_REQUEST),
    ("an older request", replace(GOOD, request=request(version=6)), Refusal.STALE_REQUEST),
    ("a newer request", replace(GOOD, request=request(version=8)), Refusal.STALE_REQUEST),
    ("no manifest", replace(GOOD, manifest=None), Refusal.MANIFEST_HASH),
    (
        "another manifest",
        replace(GOOD, manifest=Manifest("c" * 64, REPOSITORY)),
        Refusal.MANIFEST_HASH,
    ),
    (
        "another repository in the manifest",
        replace(GOOD, manifest=Manifest(MANIFEST, "owner/other")),
        Refusal.MANIFEST_REPOSITORY,
    ),
    (
        "not listed",
        replace(GOOD, allowed=frozenset({"owner/other"})),
        Refusal.REPOSITORY_NOT_LISTED,
    ),
    ("nothing listed", replace(GOOD, allowed=frozenset()), Refusal.REPOSITORY_NOT_LISTED),
    (
        "the case differs",
        replace(GOOD, allowed=frozenset({"Owner/Name"})),
        Refusal.REPOSITORY_NOT_LISTED,
    ),
    ("list unreadable", replace(GOOD, allowed=None), Refusal.REPOSITORIES_UNREADABLE),
    ("counters unreadable", replace(GOOD, counters=None), Refusal.COUNTER_UNREADABLE),
    (
        "a token a minute ago",
        replace(GOOD, counters=Counters(NOW - 60, ())),
        Refusal.RUN_LIMIT,
    ),
    (
        "a token just under the window ago",
        replace(GOOD, counters=Counters(NOW - PER_RUN_SECONDS + 1, ())),
        Refusal.RUN_LIMIT,
    ),
    (
        "a token the window ago",
        replace(GOOD, counters=Counters(NOW - PER_RUN_SECONDS, ())),
        None,
    ),
    (
        "the hour is full",
        replace(GOOD, counters=Counters(None, (NOW - 5,) * HOURLY_LIMIT)),
        Refusal.HOURLY_LIMIT,
    ),
    (
        "the hour has one slot left",
        replace(GOOD, counters=Counters(None, (NOW - 5,) * (HOURLY_LIMIT - 1))),
        None,
    ),
    (
        "the full hour's oldest token has aged out",
        replace(
            GOOD,
            counters=Counters(None, (NOW - WINDOW_SECONDS, *(NOW - 5,) * (HOURLY_LIMIT - 1))),
        ),
        None,
    ),
]


@pytest.mark.parametrize(("name", "facts", "expected"), CASES, ids=[case[0] for case in CASES])
def test_the_decision(name: str, facts: Facts, expected: Refusal | None) -> None:
    assert decide(facts) is expected


def test_every_refusal_the_decision_makes_is_in_the_table() -> None:
    made = {expected for _, _, expected in CASES if expected is not None}
    assert made == {
        Refusal.NO_RUN,
        Refusal.WRONG_STATE,
        Refusal.NO_REQUEST,
        Refusal.STALE_REQUEST,
        Refusal.MANIFEST_HASH,
        Refusal.MANIFEST_REPOSITORY,
        Refusal.REPOSITORY_NOT_LISTED,
        Refusal.REPOSITORIES_UNREADABLE,
        Refusal.COUNTER_UNREADABLE,
        Refusal.RUN_LIMIT,
        Refusal.HOURLY_LIMIT,
    }


def test_the_first_failing_rule_decides() -> None:
    nothing = Facts(None, None, None, None, frozenset(), NOW)
    assert decide(nothing) is Refusal.NO_RUN
    queued = replace(GOOD, run=run_record(state=RunState.QUEUED), request=None, manifest=None)
    assert decide(queued) is Refusal.WRONG_STATE
    unlisted = replace(GOOD, allowed=frozenset(), counters=None)
    assert decide(unlisted) is Refusal.REPOSITORY_NOT_LISTED


def test_the_limits_are_the_named_constants() -> None:
    assert (PER_RUN_SECONDS, HOURLY_LIMIT, WINDOW_SECONDS) == (600, 10, 3600)


@pytest.mark.parametrize(
    ("counters", "expected"),
    [
        (Counters(NOW + 61, ()), None),
        (Counters(NOW + 10**9, ()), None),
        (Counters(NOW + 60, ()), Refusal.RUN_LIMIT),
        (Counters(None, (NOW + 61,) * HOURLY_LIMIT), None),
        (Counters(None, (NOW + 10**9,) * 500), None),
        (Counters(None, (NOW + 60,) * HOURLY_LIMIT), Refusal.HOURLY_LIMIT),
        (Counters(None, (NOW + 10**9,) * 500 + (NOW,) * HOURLY_LIMIT), Refusal.HOURLY_LIMIT),
    ],
)
def test_a_time_in_the_future_is_not_trusted(counters: Counters, expected: Refusal | None) -> None:
    assert decide(replace(GOOD, counters=counters)) is expected
