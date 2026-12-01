"""The store-wide lifecycle record: the loop's sleep, its heartbeat, and the last alert."""

from datetime import datetime
from typing import Protocol

from relay_domain.lifecycle import Alert, Beat, LifecycleRecord, Sleep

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
    `LifecycleTimeError`; `written_at` never moves back. A stored record that does not load
    raises `DamagedLifecycleError` from every call and is never overwritten.
    """

    def read(self) -> LifecycleRecord | None: ...

    def sleep(self, sleep: Sleep, at: datetime) -> LifecycleRecord: ...

    def woke(self, at: datetime) -> LifecycleRecord: ...

    def beat(self, beat: Beat) -> LifecycleRecord: ...

    def alerted(self, alert: Alert) -> LifecycleRecord: ...

    def quiet(self, at: datetime) -> LifecycleRecord: ...
