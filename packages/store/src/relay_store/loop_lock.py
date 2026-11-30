"""The store-wide loop lock: at most one loop works a store, whichever machine it runs on."""

import os
import re
import socket
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

HOST = r"^[A-Za-z0-9_-]{1,63}$"
CLOCK_SKEW = timedelta(seconds=30)
MACHINE_VARIABLE = "RELAY_HOST_ID"
BOOT_VARIABLE = "RELAY_BOOT_ID"


class Holder(BaseModel):
    """One loop process: a random id made at its start, the short host name, and the start.

    `machine` and `boot` name the machine and its boot, both or neither. A holder whose machine
    is the taker's and whose boot differs belongs to a boot that is over.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[0-9a-f]{32}$")
    host: str = Field(pattern=HOST)
    started_at: AwareDatetime
    machine: str | None = Field(default=None, pattern=HOST)
    boot: str | None = Field(default=None, pattern=HOST)

    @model_validator(mode="after")
    def _both_or_neither(self) -> "Holder":
        if (self.machine is None) != (self.boot is None):
            raise ValueError("machine and boot are both set or both absent")
        return self


class Held(BaseModel):
    """The lock as stored: who holds it, when it was last written, and when it expires."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.0"]
    holder: Holder
    written_at: AwareDatetime
    expires_at: AwareDatetime
    version: int = Field(ge=0)


def new_holder(started_at: datetime) -> Holder:
    """A holder for this process. Two processes on one machine are two holders."""
    host = re.sub(r"[^A-Za-z0-9_-]", "-", socket.gethostname().split(".")[0])[:63]
    return Holder(
        id=uuid4().hex,
        host=host or "unknown",
        started_at=started_at,
        machine=os.environ.get(MACHINE_VARIABLE) or None,
        boot=os.environ.get(BOOT_VARIABLE) or None,
    )


class LoopLock(Protocol):
    """One lock record per store, in either backend.

    `take` succeeds when nothing is held, when the held lock has expired (`expires_at` is not
    after `at`), or when `holder` already holds it, or when the holder stored is of the same
    machine and an earlier boot; otherwise it raises `LoopLockHeldError` naming the holder's
    host and start and the lock's expiry. The local file store also takes a lock held by this
    host at once when the caller passes `exclusive`, which says it holds the scratch lock that
    proves no other loop process is alive here; the table ignores it. `renew` extends the
    expiry of a lock `held` still holds, and raises `LoopLockLostError` when the stored lock is
    another holder's or gone, whatever the clocks say. `release` gives the lock up and changes nothing when it was taken over or
    is already gone. `at` is the caller's clock: a call dated more than `CLOCK_SKEW` before
    the record's last write raises `LoopLockTimeError`, so a host with a slow clock cannot take
    a live lock. Expiry is only ever compared with `at`. A stored lock that does not load
    raises `DamagedLoopLockError` from every call and is never overwritten.
    """

    def take(
        self, holder: Holder, at: datetime, ttl: timedelta, exclusive: bool = False
    ) -> Held: ...

    def renew(self, held: Held, at: datetime, ttl: timedelta) -> Held: ...

    def release(self, held: Held) -> None: ...
