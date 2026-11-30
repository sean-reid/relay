"""Applying what the owner asked of a run: pause it, resume it, or cancel it and keep its accepted work."""

import contextlib
from collections.abc import Callable
from datetime import datetime

from relay_controller.closing import accept_integrated, cancel_tasks, close_questions
from relay_controller.held import MONTH_ACTOR, deadline_with, hold_spans, read_store
from relay_controller.notices import Notice, Notifier
from relay_domain.control import RunControl, Wanted, pending
from relay_domain.events import Actor, ActorKind
from relay_domain.runs import RunRecord
from relay_domain.states import RUN_TRANSITIONS, AttemptState, RunState, is_terminal
from relay_store.control import ControlRecords
from relay_store.errors import DamagedControlError
from relay_store.evidence import EvidenceStore
from relay_store.inputs import Inputs
from relay_store.records import Records
from relay_store.summary import refresh

PAUSED = "the owner asked to pause the run"
RESUMED = "the owner asked to resume the run; the time it was paused does not count"
CANCEL_BLOCKER = "the owner cancelled the run"
CANCEL_ATTEMPT = "the owner cancelled the run, so the result was not used"
CANCEL_CLOSED = (
    "The controller closed this question because the owner cancelled the run. "
    "The owner did not answer it."
)
DAMAGED_STORE = "the store's pause switch cannot be read, so the controller holds every run"
DAMAGED = "the owner's request for this run cannot be read, so the controller holds the run"
CONTROLLER = Actor(kind=ActorKind.CONTROLLER, id="local")
CLOSER = Actor(kind=ActorKind.CONTROLLER, id="cancel")
STORE_KEY = ""


def applicable(wanted: RunControl | None, state: RunState) -> bool:
    """Whether the controller has to and can move the run as asked now.

    A pause stays pending on a run in a state paused cannot be entered from, until it reaches one.
    """
    if wanted is None or not pending(wanted, state):
        return False
    return wanted.wanted is not Wanted.PAUSED or RunState.PAUSED in RUN_TRANSITIONS[state]


class Wishes:
    """What the owner has asked, read from the control records and carried out on a run.

    A control that cannot be read holds the run, since guessing it is not paused could start
    work the owner stopped. The owner hears of it once through the notifier.
    """

    def __init__(
        self,
        records: Records,
        inputs: Inputs,
        control: ControlRecords | None,
        evidence: EvidenceStore,
        notifier: Notifier,
        clock: Callable[[], datetime],
    ) -> None:
        self.records = records
        self.inputs = inputs
        self.control = control
        self.evidence = evidence
        self.notifier = notifier
        self.clock = clock
        self._told: set[str] = set()

    def settle(self, run_id: str) -> RunRecord:
        """Move the run as the owner asked if it is not moved that way yet; the stored run after.

        The caller holds the run's controller lock. Cancel needs the records only: no workspace,
        container or worker. A repeat finishes what a crash left, and then changes nothing.
        """
        run = self.records.run(run_id)
        wanted = self._wanted(run_id)
        if wanted is None or not applicable(wanted, run.state):
            return run
        if wanted.wanted is Wanted.PAUSED:
            return self._pause(run, wanted)
        if wanted.wanted is Wanted.RUNNING:
            return self._resume(run, wanted)
        return self._cancel(run, wanted)

    def blocked(self, run: RunRecord) -> bool:
        """Whether no attempt may start now: the store is paused, the run is asked to pause or
        cancel, or a control cannot be read. A store paused for the month limit is not: the loop's
        hook holds those carries, so checks that use no model go on."""
        store = read_store(self.control)
        if store is None:
            self.tell_store()
            return True
        if store.paused and store.changed_by != MONTH_ACTOR:
            return True
        try:
            wanted = self._read(run.run_id)
        except DamagedControlError:
            self._tell(run.run_id, DAMAGED)
            return True
        return (
            wanted is not None
            and wanted.wanted is not Wanted.RUNNING
            and applicable(wanted, run.state)
        )

    def tell_store(self) -> None:
        """Say once that the store's pause switch cannot be read."""
        self._tell(STORE_KEY, DAMAGED_STORE)

    def cancelling(self, run_id: str) -> bool:
        """Whether the owner has asked to cancel the run."""
        wanted = self._wanted(run_id)
        return wanted is not None and wanted.wanted is Wanted.CANCELLED

    def _read(self, run_id: str) -> RunControl | None:
        return None if self.control is None else self.control.control(run_id)

    def _wanted(self, run_id: str) -> RunControl | None:
        try:
            return self._read(run_id)
        except DamagedControlError:
            self._tell(run_id, DAMAGED)
            return None

    def _tell(self, key: str, reason: str) -> None:
        if key in self._told:
            return
        self._told.add(key)
        with contextlib.suppress(Exception):
            self.notifier.notify(Notice(key, "", reason, 1, self.clock()))

    def _pause(self, run: RunRecord, wanted: RunControl) -> RunRecord:
        moved = self.records.advance(
            run, RunState.PAUSED, actor=wanted.requested_by, at=self.clock(), rationale=PAUSED
        )
        refresh(self.records, self.evidence, run.run_id)
        return moved

    def _resume(self, run: RunRecord, wanted: RunControl) -> RunRecord:
        now = self.clock()
        hours = self.inputs.manifest(run.input_revision).execution.deadline_hours
        held = hold_spans(self.records, run.run_id, read_store(self.control), now)
        deadline = deadline_with(
            run.submitted_at, hours, self.records.questions(run.run_id), now, held
        )
        moved = self.records.advance(
            run.model_copy(update={"deadline_at": deadline}),
            RunState.QUEUED,
            actor=wanted.requested_by,
            at=now,
            rationale=RESUMED,
        )
        refresh(self.records, self.evidence, run.run_id)
        return moved

    def _cancel(self, run: RunRecord, wanted: RunControl) -> RunRecord:
        """Cancel open attempts and tasks, close their questions, then end the run.

        Each step skips what an earlier call finished, so a call after a crash picks up there.
        """
        run_id = run.run_id
        for task in self.records.tasks(run_id):
            for attempt in self.records.attempts(run_id, task.task_id):
                if not is_terminal(attempt.state):
                    self.records.advance(
                        attempt,
                        AttemptState.CANCELLED,
                        actor=CONTROLLER,
                        at=self.clock(),
                        rationale=CANCEL_ATTEMPT,
                    )
        accept_integrated(self.records, run_id, CONTROLLER, self.clock)
        cancel_tasks(self.records, run_id, CANCEL_BLOCKER, CONTROLLER, self.clock)
        close_questions(self.records, run_id, CANCEL_BLOCKER, CANCEL_CLOSED, CLOSER, self.clock)
        moved = self.records.advance(
            self.records.run(run_id),
            RunState.CANCELLED,
            actor=wanted.requested_by,
            at=self.clock(),
            rationale=CANCEL_BLOCKER,
        )
        refresh(self.records, self.evidence, run_id)
        return moved
