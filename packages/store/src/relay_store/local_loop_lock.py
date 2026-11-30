"""The loop lock on local disk: `loop-lock.json` at the store root.

The record is replaced atomically under `loop-lock.lock`, held only for the read, the decision,
and the write. The file is not a run's, so journal recovery and the run listing never see it.
It is separate from the scratch directory's `worker.lock`, which excludes one machine only.
"""

from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from relay_store.errors import DamagedLoopLockError
from relay_store.fsio import replace
from relay_store.loop_lock import Held, Holder
from relay_store.loop_lock_rules import decide
from relay_store.scratch import run_lock

if TYPE_CHECKING:
    from relay_store.local import LocalStore

FILE = "loop-lock.json"
LOCK = "loop-lock.lock"


class LocalLoopLock:
    def __init__(self, store: "LocalStore") -> None:
        self._store = store

    def take(
        self, holder: Holder, at: datetime, ttl: timedelta, exclusive: bool = False
    ) -> Held:
        return self._write(holder, at, ttl, renewing=False, exclusive=exclusive)

    def renew(self, held: Held, at: datetime, ttl: timedelta) -> Held:
        return self._write(held.holder, at, ttl, renewing=True)

    def release(self, held: Held) -> None:
        root = self._store.root
        if not (root / FILE).exists():
            return
        with run_lock(root, LOCK):
            stored = _read(root / FILE)
            if stored is not None and stored.holder.id == held.holder.id:
                (root / FILE).unlink()

    def _write(
        self,
        holder: Holder,
        at: datetime,
        ttl: timedelta,
        *,
        renewing: bool,
        exclusive: bool = False,
    ) -> Held:
        root = self._store.root
        root.mkdir(parents=True, exist_ok=True)
        path = root / FILE
        with run_lock(root, LOCK):
            decided = decide(_read(path), holder, at, ttl, renewing, exclusive)
            replace(path, (decided.model_dump_json(indent=2) + "\n").encode())
        return decided


def _read(path: Path) -> Held | None:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _damaged(path) from error
    try:
        return Held.model_validate_json(data.decode("utf-8"))
    except ValueError as error:
        raise _damaged(path) from error


def _damaged(path: Path) -> DamagedLoopLockError:
    return DamagedLoopLockError(f"{path} is damaged and cannot be read")
