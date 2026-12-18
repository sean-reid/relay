"""The store-wide lifecycle record: the loop's sleep, its heartbeat, and the last alert."""

from datetime import datetime
from typing import Protocol

from relay_domain.lifecycle import Alert, Beat, LifecycleRecord, Sleep
from relay_domain.running_release import RunningRelease
from relay_domain.running_slots import RunningSlots
from relay_domain.start_request import StartRequest

BEAT_TRIES = 3
WRITE_TRIES = 10


class LifecycleRecords(Protocol):
    """One record per store, in either backend, written by the loop and by the starter.

    `read` returns the record, or None when nothing was written. Each write sets or clears one
    part, keeps the other two, and returns the record stored: `sleep` and `woke` the sleep,
    `beat` the heartbeat, `alerted` and `quiet` the alert. The first write is version 0 and
    each next one adds one. A write is a compare-and-set on the write before it, so a part
    another writer changed meanwhile is kept, and a reply lost on the way is told from a
    conflict by the token the write carries.

    `beat` is the call made every 60 seconds. A caller that has read or written this record
    already costs the table one conditional write and no read; a lost race re-reads and tries
    again, at most `BEAT_TRIES` tries in all, then raises `LifecycleRaceError`, which the loop
    may ignore. The other writes try at most `WRITE_TRIES` times.

    A write dated more than `CLOCK_SKEW` before the record's `written_at` raises
    `LifecycleTimeError`, after one re-read when the decision rested on a cached record;
    `written_at` does not move back. `woke` is the loop's start: it clears the sleep and the
    beat, sets `written_at` to its own time whatever it was, and is never refused for a clock.
    `sleep` raises `LifecycleTimeError` for a `Sleep` dated more than `CLOCK_SKEW` from `at`.
    A stored record that does not load raises `DamagedLifecycleError` from every call and is
    never overwritten. Deleting `lifecycle.json` or the `LIFECYCLE` / `LIFECYCLE` item is always
    safe: the loop writes the record again.

    `start_requested` stores the time EC2 accepted a start, in an item of its own that no other
    call reads or writes; `requested_start` returns it, None when there is none or it does not
    load. The lifecycle function writes it and the API reads it.

    `running` stores the release the loop runs, with its host and the time it began, in an item
    of its own like that one; `running_release` returns it, None when there is none or it does
    not load. The loop writes it and `relay-cloud update` reads it.

    `running_slots` stores the steps the loop has in slots, in an item of its own, replacing the
    last; `slots` returns it, None when there is none or it does not load. The loop writes it
    and the lifecycle function reads it.
    """

    def read(self) -> LifecycleRecord | None: ...

    def sleep(self, sleep: Sleep, at: datetime) -> LifecycleRecord: ...

    def woke(self, at: datetime) -> LifecycleRecord: ...

    def beat(self, beat: Beat) -> LifecycleRecord: ...

    def alerted(self, alert: Alert) -> LifecycleRecord: ...

    def quiet(self, at: datetime) -> LifecycleRecord: ...

    def start_requested(self, at: datetime) -> None: ...

    def requested_start(self) -> StartRequest | None: ...

    def running(self, running: RunningRelease) -> None: ...

    def running_release(self) -> RunningRelease | None: ...

    def running_slots(self, running: RunningSlots) -> None: ...

    def slots(self) -> RunningSlots | None: ...
