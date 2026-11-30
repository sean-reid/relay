from datetime import UTC, datetime, timedelta

import pytest

from relay_controller.loop_steps import Asked, Choice, RunView, Step, choose
from relay_domain.control import Wanted
from relay_domain.states import RunState

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CUTOVER = NOW - timedelta(hours=1)
BEFORE = CUTOVER - timedelta(minutes=1)
AFTER = CUTOVER + timedelta(minutes=1)
SOON = NOW + timedelta(minutes=5)
PAST = NOW - timedelta(minutes=5)


def view(state: RunState, **fields: object) -> RunView:
    return RunView(state, **fields)  # type: ignore[arg-type]


CASES = [
    ("queued is carried", view(RunState.QUEUED), Choice(Step.CARRY)),
    ("running is carried", view(RunState.RUNNING), Choice(Step.CARRY)),
    ("verifying is carried", view(RunState.VERIFYING), Choice(Step.CARRY)),
    (
        "running with its tasks backing off waits for the first",
        view(RunState.RUNNING, idle_until=SOON),
        Choice(Step.WAIT, SOON),
    ),
    (
        "running whose idle time has passed is carried",
        view(RunState.RUNNING, idle_until=PAST),
        Choice(Step.CARRY),
    ),
    (
        "running whose step failed waits for its own backoff",
        view(RunState.RUNNING, step_not_before=SOON),
        Choice(Step.WAIT, SOON),
    ),
    (
        "running whose backoff has passed is carried",
        view(RunState.RUNNING, step_not_before=PAST),
        Choice(Step.CARRY),
    ),
    (
        "needs_input and workable is carried",
        view(RunState.NEEDS_INPUT, workable=True),
        Choice(Step.CARRY),
    ),
    ("needs_input unanswered waits", view(RunState.NEEDS_INPUT), Choice(Step.WAIT)),
    (
        "needs_input and workable but backing off waits",
        view(RunState.NEEDS_INPUT, workable=True, step_not_before=SOON),
        Choice(Step.WAIT, SOON),
    ),
    ("paused waits", view(RunState.PAUSED), Choice(Step.WAIT)),
    (
        "a pending pause is applied to a running run",
        view(RunState.RUNNING, wanted=Wanted.PAUSED, control_pending=True),
        Choice(Step.CONTROL),
    ),
    (
        "a pending resume is applied to a paused run",
        view(RunState.PAUSED, wanted=Wanted.RUNNING, control_pending=True),
        Choice(Step.CONTROL),
    ),
    (
        "a pending cancel is applied to a waiting run",
        view(RunState.NEEDS_INPUT, wanted=Wanted.CANCELLED, control_pending=True),
        Choice(Step.CONTROL),
    ),
    (
        "a pending request goes ahead of the run's step backoff",
        view(RunState.RUNNING, control_pending=True, step_not_before=SOON),
        Choice(Step.CONTROL),
    ),
    (
        "a pending request whose last try failed waits for its own backoff",
        view(RunState.RUNNING, control_pending=True, control_not_before=SOON),
        Choice(Step.WAIT, SOON),
    ),
    (
        "a pending request whose own backoff has passed is applied",
        view(RunState.RUNNING, control_pending=True, control_not_before=PAST),
        Choice(Step.CONTROL),
    ),
    (
        "a request already applied is not applied again",
        view(RunState.PAUSED, wanted=Wanted.PAUSED),
        Choice(Step.WAIT),
    ),
    (
        "a run in a paused store is not carried",
        view(RunState.RUNNING, store_paused=True),
        Choice(Step.WAIT),
    ),
    (
        "a queued run in a paused store waits",
        view(RunState.QUEUED, store_paused=True),
        Choice(Step.WAIT),
    ),
    (
        "a workable needs_input run in a paused store waits",
        view(RunState.NEEDS_INPUT, workable=True, store_paused=True),
        Choice(Step.WAIT),
    ),
    (
        "no request is filed in a paused store",
        view(RunState.PUBLISHING, automatic=True, reached_publishing=AFTER, store_paused=True),
        Choice(Step.WAIT),
    ),
    (
        "nothing is published in a paused store",
        view(RunState.PUBLISHING, asked=Asked.PENDING, store_paused=True),
        Choice(Step.WAIT),
    ),
    (
        "a pending cancel is applied in a paused store",
        view(RunState.RUNNING, wanted=Wanted.CANCELLED, control_pending=True, store_paused=True),
        Choice(Step.CONTROL),
    ),
    (
        "a pending pause is applied in a paused store",
        view(RunState.QUEUED, wanted=Wanted.PAUSED, control_pending=True, store_paused=True),
        Choice(Step.CONTROL),
    ),
    (
        "a run whose request cannot be read waits",
        view(RunState.RUNNING, control_damaged=True),
        Choice(Step.WAIT),
    ),
    ("ready waits", view(RunState.READY), Choice(Step.WAIT)),
    (
        "automatic, after the cutover, no request: ask",
        view(RunState.PUBLISHING, automatic=True, reached_publishing=AFTER),
        Choice(Step.REQUEST),
    ),
    (
        "automatic, at the cutover exactly: ask",
        view(RunState.PUBLISHING, automatic=True, reached_publishing=CUTOVER),
        Choice(Step.REQUEST),
    ),
    (
        "automatic, before the cutover: leave alone",
        view(RunState.PUBLISHING, automatic=True, reached_publishing=BEFORE),
        Choice(Step.WAIT),
    ),
    (
        "automatic with no known time of reaching publishing: leave alone",
        view(RunState.PUBLISHING, automatic=True),
        Choice(Step.WAIT),
    ),
    (
        "on request, no request, after the cutover: wait for the owner",
        view(RunState.PUBLISHING, automatic=False, reached_publishing=AFTER),
        Choice(Step.WAIT),
    ),
    (
        "no request and the repository is elsewhere: no request",
        view(RunState.PUBLISHING, automatic=True, reached_publishing=AFTER, held_here=False),
        Choice(Step.WAIT),
    ),
    (
        "the owner's request on an old run is published",
        view(RunState.PUBLISHING, asked=Asked.PENDING, reached_publishing=BEFORE),
        Choice(Step.PUBLISH),
    ),
    (
        "the owner's request on an on_request run is published",
        view(RunState.PUBLISHING, asked=Asked.PENDING, automatic=False),
        Choice(Step.PUBLISH),
    ),
    (
        "a pending request whose repository is elsewhere waits",
        view(RunState.PUBLISHING, asked=Asked.PENDING, held_here=False),
        Choice(Step.WAIT),
    ),
    (
        "a failed request whose backoff has passed is tried again",
        view(RunState.PUBLISHING, asked=Asked.FAILED, publish_not_before=PAST),
        Choice(Step.PUBLISH),
    ),
    (
        "a failed request inside its backoff waits",
        view(RunState.PUBLISHING, asked=Asked.FAILED, publish_not_before=SOON),
        Choice(Step.WAIT, SOON),
    ),
    (
        "a pending request inside the run's step backoff waits",
        view(RunState.PUBLISHING, asked=Asked.PENDING, step_not_before=SOON),
        Choice(Step.WAIT, SOON),
    ),
]


@pytest.mark.parametrize(("name", "run", "expected"), CASES, ids=[case[0] for case in CASES])
def test_the_step_for_a_run(name: str, run: RunView, expected: Choice) -> None:
    assert choose(run, CUTOVER, NOW) == expected


@pytest.mark.parametrize(
    "state",
    [
        RunState.DRAFT,
        RunState.PREFLIGHT,
        RunState.MERGED,
        RunState.COMPLETED_WITH_PR,
        RunState.INCOMPLETE,
        RunState.FAILED,
        RunState.CANCELLED,
    ],
)
def test_every_other_state_waits(state: RunState) -> None:
    assert choose(view(state), CUTOVER, NOW).step is Step.WAIT
