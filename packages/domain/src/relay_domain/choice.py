"""Which one step the controller loop takes for a run, as a function of what is known of it."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from relay_domain.control import Wanted
from relay_domain.publishing import PublishRequest, awaits_owner
from relay_domain.states import CARRIED, RunState


class Step(StrEnum):
    CONTROL = "control"
    CARRY = "carry"
    REQUEST = "request"
    PUBLISH = "publish"
    WAIT = "wait"


class Asked(StrEnum):
    """The publish request a publishing run holds for its current version."""

    NO = "no"
    PENDING = "pending"
    FAILED = "failed"
    HELD = "held"


def asked_of(request: PublishRequest | None) -> Asked:
    """What a publishing run's request for its current version says."""
    if request is None:
        return Asked.NO
    if request.pending:
        return Asked.PENDING
    return Asked.HELD if awaits_owner(request.problem) else Asked.FAILED


@dataclass(frozen=True)
class RunView:
    """Everything the choice reads. A time is the earliest the thing it names may happen.

    `carry_held_until` and `stop_due` are read by `next_work` alone: a hold a hook put on the
    run's carry, and whether a carry would stop the run for its deadline. `default_at` is the
    earliest time a question the run waits on takes its default answer.
    """

    state: RunState
    workable: bool = False
    asked: Asked = Asked.NO
    automatic: bool = False
    reached_publishing: datetime | None = None
    held_here: bool = True
    step_not_before: datetime | None = None
    publish_not_before: datetime | None = None
    idle_until: datetime | None = None
    wanted: Wanted | None = None
    control_pending: bool = False
    control_not_before: datetime | None = None
    control_damaged: bool = False
    store_paused: bool = False
    carry_held_until: datetime | None = None
    stop_due: bool = False
    default_at: datetime | None = None

    @classmethod
    def from_store(
        cls,
        state: RunState,
        *,
        workable: bool,
        asked: Asked,
        automatic: bool,
        reached_publishing: datetime | None,
        publish_not_before: datetime | None,
        wanted: Wanted | None,
        control_pending: bool,
        control_damaged: bool,
        store_paused: bool,
        stop_due: bool,
        default_at: datetime | None,
    ) -> "RunView":
        """A view built from the store's records alone. Every argument is required, so a fact the
        caller forgets to read is an error and not a run with no work.

        What the records cannot show, and which way each default errs:
        - `step_not_before` and `control_not_before`, the loop's backoffs in its state file:
          absent, so a backing-off run reads as work (errs toward work).
        - `idle_until`, a run whose tasks all back off; `enduring.wake()` derives it from the
          records but sits above relay_domain: absent, so the run reads as work (work).
        - `held_here`, whether the run's workspace is on this disk: taken as true, so a publish
          the loop cannot make reads as work (work).
        - `carry_held_until`, a hold the provider or Docker hook puts on carries: absent (work).
        - the cutover, which lives in the loop's state file: an argument of `next_work`, so the
          caller picks it; one set too early reads old runs as work, one too late as none.

        `stop_due` is computed from the run's tasks, questions, events and the store's pause
        spans; a caller that passes false reads a run past its deadline in a month hold as
        waiting (errs toward no work).
        """
        return cls(
            state,
            workable=workable,
            asked=asked,
            automatic=automatic,
            reached_publishing=reached_publishing,
            held_here=True,
            publish_not_before=publish_not_before,
            wanted=wanted,
            control_pending=control_pending,
            control_damaged=control_damaged,
            store_paused=store_paused,
            stop_due=stop_due,
            default_at=default_at,
        )


@dataclass(frozen=True)
class Choice:
    """The step, and for a wait the time it ends when that is known."""

    step: Step
    wake: datetime | None = None


def _later(when: datetime | None, now: datetime) -> bool:
    return when is not None and when > now


def choose(run: RunView, cutover: datetime, now: datetime) -> Choice:
    """The step for `run` at `now`.

    A request the owner made that the run does not yet reflect is applied first, whatever else
    the run needs; a request whose last application failed waits for its own backoff. A run
    whose request cannot be read, a run in a paused store, and a paused run wait. Otherwise a
    run whose steps keep failing waits for its own backoff, whatever it needs. A running run
    is carried every time unless its tasks are all backing off and its deadline is not due.
    A run waiting for input is carried once a question it waits on is due its default answer, and
    otherwise waits for that time or for the owner. A publishing run is asked for only if its policy publishes automatically and it reached
    publishing at or after `cutover`; a request already there is published whoever made it, unless
    it failed in a way only the owner can change.
    """
    if run.control_pending:
        if _later(run.control_not_before, now):
            return Choice(Step.WAIT, run.control_not_before)
        return Choice(Step.CONTROL)
    if run.control_damaged or run.store_paused or run.state is RunState.PAUSED:
        return Choice(Step.WAIT)
    if _later(run.step_not_before, now):
        return Choice(Step.WAIT, run.step_not_before)
    if run.state in CARRIED:
        if _later(run.idle_until, now):
            return Choice(Step.WAIT, run.idle_until)
        return Choice(Step.CARRY)
    if run.state is RunState.NEEDS_INPUT:
        if run.workable or (run.default_at is not None and run.default_at <= now):
            return Choice(Step.CARRY)
        return Choice(Step.WAIT, run.default_at if _later(run.default_at, now) else None)
    if run.state is not RunState.PUBLISHING or not run.held_here:
        return Choice(Step.WAIT)
    if run.asked is Asked.NO:
        due = (
            run.automatic
            and run.reached_publishing is not None
            and run.reached_publishing >= cutover
        )
        return Choice(Step.REQUEST if due else Step.WAIT)
    if run.asked is Asked.HELD:
        return Choice(Step.WAIT)
    if _later(run.publish_not_before, now):
        return Choice(Step.WAIT, run.publish_not_before)
    return Choice(Step.PUBLISH)
