"""The loop's side of what the owner asks: the store's switch once a cycle, each run's request as it is visited."""

from collections.abc import Callable, Collection
from dataclasses import replace
from datetime import datetime

from relay_controller.busy import exclusive
from relay_controller.control import DAMAGED, DAMAGED_STORE, STORE_KEY, Wishes, applicable
from relay_controller.held import MONTH_ACTOR, read_store
from relay_controller.loop_state import LoopState
from relay_controller.loop_steps import RunView
from relay_controller.notices import Notifier
from relay_domain.control import StoreControl
from relay_domain.runs import RunRecord
from relay_store.backend import Backend
from relay_store.errors import DamagedControlError
from relay_store.evidence import EvidenceStore


def control_key(run_id: str) -> str:
    """The name a run's control step is backed off under, apart from its other steps."""
    return f"control:{run_id}"


class Owner:
    """Reads the store's switch and each run's request, and applies a run's request.

    A control that cannot be read holds the run, or every run for the store's, and the owner
    hears of it once until it can be read again.
    """

    def __init__(
        self,
        backend: Backend,
        state: LoopState,
        evidence: EvidenceStore,
        notifier: Notifier,
        clock: Callable[[], datetime],
        tell: Callable[[str, str], None],
    ) -> None:
        self.backend = backend
        self.state = state
        self.evidence = evidence
        self.notifier = notifier
        self.clock = clock
        self.tell = tell
        self.store: StoreControl | None = None
        self._told: set[str] = set()

    @property
    def paused(self) -> bool:
        """Whether publishing and every control step wait: the store is paused by anyone but the
        month limit, or its switch cannot be read. The month limit holds carries alone, through
        the caller's hook, and the time it holds still counts out of every deadline."""
        return self.store is None or (self.store.paused and self.store.changed_by != MONTH_ACTOR)

    def begin(self, live: Collection[str]) -> None:
        """Read the store's switch for this cycle, and forget runs that are no longer live."""
        self._told &= {STORE_KEY, *live}
        self.holding()

    def holding(self) -> bool:
        """Read the store's switch again, for a step that must not run during a pause, and say
        whether every run is held."""
        self.store = read_store(self.backend.control)
        self._said(STORE_KEY, self.store is None, DAMAGED_STORE)
        return self.paused

    def view(self, view: RunView, run: RunRecord) -> RunView:
        """`view` with what the owner asked of the run and of the store."""
        try:
            wanted = self.backend.control.control(run.run_id)
        except DamagedControlError:
            self._said(run.run_id, True, DAMAGED)
            return replace(view, control_damaged=True, store_paused=self.paused)
        self._said(run.run_id, False, DAMAGED)
        step = self.state.step(control_key(run.run_id))
        return replace(
            view,
            wanted=None if wanted is None else wanted.wanted,
            control_pending=applicable(wanted, run.state),
            control_not_before=None if step is None else step.not_before,
            store_paused=self.paused,
        )

    def settle(self, run: RunRecord) -> bool:
        """Move the run as asked, under its controller lock, and say whether it moved. A run
        another controller holds raises `RunBusyError`."""
        scratch = self.backend.scratch
        with exclusive(scratch.controller_lock(run.run_id), run.run_id):
            scratch.recover(run.run_id)
            moved = Wishes(
                self.backend.records,
                self.backend.inputs,
                self.backend.control,
                self.evidence,
                self.notifier,
                self.clock,
            ).settle(run.run_id)
        self.state.step_ok(control_key(run.run_id))
        return moved.version != run.version

    def _said(self, key: str, damaged: bool, reason: str) -> None:
        if not damaged:
            self._told.discard(key)
        elif key not in self._told:
            self._told.add(key)
            self.tell(key, reason)
