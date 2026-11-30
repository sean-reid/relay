"""Which one step the controller loop takes for a run, as a function of what is stored."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from relay_controller.session import CARRIED
from relay_domain.control import Wanted
from relay_domain.states import RunState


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


@dataclass(frozen=True)
class RunView:
    """Everything the choice reads. A time is the earliest the thing it names may happen."""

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
    A publishing run is asked for only if its policy publishes automatically and it reached
    publishing at or after `cutover`; a request already there is published whoever made it.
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
        return Choice(Step.CARRY if run.workable else Step.WAIT)
    if run.state is not RunState.PUBLISHING or not run.held_here:
        return Choice(Step.WAIT)
    if run.asked is Asked.NO:
        due = (
            run.automatic
            and run.reached_publishing is not None
            and run.reached_publishing >= cutover
        )
        return Choice(Step.REQUEST if due else Step.WAIT)
    if _later(run.publish_not_before, now):
        return Choice(Step.WAIT, run.publish_not_before)
    return Choice(Step.PUBLISH)
