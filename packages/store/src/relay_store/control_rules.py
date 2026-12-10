"""What both stores decide the same way about the owner's requests to pause, resume, or cancel."""

from datetime import datetime

from relay_domain.control import RunControl, StoreControl, Wanted
from relay_domain.events import Actor, ActorKind
from relay_domain.states import RunState, is_terminal
from relay_store.control import Decided
from relay_store.errors import (
    CancellingError,
    ControlTimeError,
    DamagedRecordError,
    NotLiveError,
    NotPausedError,
    UncancellableError,
)
from relay_store.records import Records


def ensure_cancellable(records: Records, run_id: str) -> None:
    """Refuse a new cancel while a record that applying it reads does not load."""
    try:
        for task in records.tasks(run_id):
            records.attempts(run_id, task.task_id)
        records.candidate(run_id)
    except DamagedRecordError as error:
        raise UncancellableError(f"run {run_id} cannot be cancelled: {error}") from error


def decide_run(
    run_id: str,
    state: RunState,
    held: RunControl | None,
    wanted: Wanted,
    actor: Actor,
    at: datetime,
) -> Decided[RunControl]:
    """The control after `wanted` is asked of a run in `state`, given the control `held`.

    The run's version plays no part: it changes with every move, and the rule is idempotent
    instead. An unknown run is the store's to refuse before it calls this. Asking for what is
    held changes nothing, except a resume, which also needs the run to be paused. Nothing is
    asked of an ended run but a repeated cancel of one that ended cancelled. A pause of a run
    that is paused with nothing held is recorded, since there is no control to return.
    """
    wanting = None if held is None else held.wanted
    if (
        wanted is Wanted.CANCELLED
        and held is not None
        and wanting is wanted
        and (state is RunState.CANCELLED or not is_terminal(state))
    ):
        return Decided(held, False)
    if is_terminal(state):
        raise NotLiveError(f"run {run_id} is {state.value}")
    if wanting is Wanted.CANCELLED:
        raise CancellingError(f"run {run_id} is being cancelled")
    if (
        held is not None
        and wanted is wanting
        and (wanted is Wanted.PAUSED or state is RunState.PAUSED)
    ):
        return Decided(held, False)
    if wanted is Wanted.RUNNING and state is not RunState.PAUSED and wanting is not Wanted.PAUSED:
        raise NotPausedError(f"run {run_id} is {state.value}, not paused")
    return Decided(
        RunControl(
            schema_version="1.0",
            run_id=run_id,
            wanted=wanted,
            requested_by=actor,
            requested_at=at,
            version=0 if held is None else held.version + 1,
        ),
        True,
    )


def decide_store(
    held: StoreControl, paused: bool, actor: Actor, at: datetime
) -> Decided[StoreControl]:
    """The store control after the switch is set to `paused`, given the control `held`.

    A store that was never written is held as `NEVER_PAUSED`, so its first pause is version 1.
    Setting the state it is in changes nothing, except that an owner's pause of a store a
    controller paused takes the pause over: same spans, the owner as `changed_by`.
    """
    if held.paused == paused:
        if (
            paused
            and actor.kind is ActorKind.OWNER
            and held.changed_by.kind is ActorKind.CONTROLLER
        ):
            return Decided(
                held.model_copy(
                    update={"changed_by": actor, "changed_at": at, "version": held.version + 1}
                ),
                True,
            )
        return Decided(held, False)
    if paused:
        ended = held.spans[-1][1] if held.spans else None
        if ended is not None and at < ended:
            raise ControlTimeError(f"the store was resumed at {ended}, after {at}")
        spans = (*held.spans, (at, None))
    else:
        start = held.spans[-1][0]
        if at < start:
            raise ControlTimeError(f"the store was paused at {start}, after {at}")
        spans = (*held.spans[:-1], (start, at))
    return Decided(
        StoreControl(
            schema_version="1.0",
            paused=paused,
            changed_by=actor,
            changed_at=at,
            spans=spans,
            version=held.version + 1,
        ),
        True,
    )
