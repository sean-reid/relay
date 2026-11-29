from datetime import UTC, datetime, timedelta

import pytest

from relay_controller.loop_steps import Asked, Choice, RunView, Step, choose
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
