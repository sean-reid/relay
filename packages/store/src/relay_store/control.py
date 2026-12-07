"""What the owner wants of a run and of the whole store, and the contract both stores keep."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from relay_domain.control import RunControl, StoreControl, Wanted
from relay_domain.events import Actor


@dataclass(frozen=True)
class Decided[C: (RunControl, StoreControl)]:
    """The control as stored after a call, and whether the call changed it."""

    control: C
    changed: bool


class ControlRecords(Protocol):
    """The owner's requests. Nothing here moves a run; the controller does that later.

    A run's control is stored under the run and replaced by each change. `request` reads the
    run's state and the stored control and decides by `decide_run`, with no version from the
    caller: asking again for what is already wanted returns the stored control unchanged, which
    is also what makes a double send harmless. A change is stored only while the run is still in
    the state the decision read. An unknown run raises `UnknownRunError`, an ended run
    `NotLiveError`, a pause or resume after a cancel `CancellingError`, and a resume of a run
    that is neither paused nor waiting to be `NotPausedError`.

    The store-wide switch is one record. `store_control` returns it, or the unpaused default
    at version 0 when nothing was ever written, without writing. `set_store` opens a span at
    `at` to pause and closes the open one at `at` to resume; `at` before the last span's
    start or end raises `ControlTimeError`. Setting the state it is already in changes nothing.

    A stored control that does not load raises `DamagedControlError` from every call that reads
    it, and is never overwritten.
    """

    def control(self, run_id: str) -> RunControl | None: ...

    def request(
        self, run_id: str, wanted: Wanted, actor: Actor, at: datetime
    ) -> Decided[RunControl]: ...

    def store_control(self) -> StoreControl: ...

    def set_store(
        self, paused: bool, actor: Actor, at: datetime, if_version: int | None = None
    ) -> Decided[StoreControl]: ...
