"""The owner's controls on local disk.

A run's control is `runs/<run id>/control.json`, replaced atomically under the run's lock, the
one every writer of that run takes. The store switch is `control.json` at the root, replaced
under `control.lock` there. Neither is named `pending.json`, so journal recovery never reads
them, and neither carries an event, so they bypass the journal.
"""

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from relay_domain.control import NEVER_PAUSED, RunControl, StoreControl, Wanted
from relay_domain.events import Actor
from relay_store import journal
from relay_store.control import Decided
from relay_store.control_rules import decide_run, decide_store, ensure_cancellable
from relay_store.errors import DamagedControlError
from relay_store.fsio import dump, replace
from relay_store.scratch import run_lock

if TYPE_CHECKING:
    from relay_store.local import LocalStore

FILE = "control.json"
STORE_LOCK = "control.lock"


class LocalControl:
    def __init__(self, store: "LocalStore") -> None:
        self._store = store

    def control(self, run_id: str) -> RunControl | None:
        return _read_run(self._store._run_directory(run_id) / FILE)

    def request(
        self, run_id: str, wanted: Wanted, actor: Actor, at: datetime
    ) -> Decided[RunControl]:
        directory = self._store._run_directory(run_id)
        with run_lock(directory):
            journal.recover(directory)
            held = _read_run(directory / FILE)
            decided = decide_run(run_id, self._store.run(run_id).state, held, wanted, actor, at)
            if decided.changed:
                if wanted is Wanted.CANCELLED:
                    ensure_cancellable(self._store, run_id)
                replace(directory / FILE, dump(decided.control))
        return decided

    def store_control(self) -> StoreControl:
        return _read_store(self._store.root / FILE)

    def set_store(
        self, paused: bool, actor: Actor, at: datetime, if_version: int | None = None
    ) -> Decided[StoreControl]:
        root = self._store.root
        root.mkdir(parents=True, exist_ok=True)
        with run_lock(root, STORE_LOCK):
            held = _read_store(root / FILE)
            if if_version is not None and held.version != if_version:
                return Decided(held, False)
            decided = decide_store(held, paused, actor, at)
            if decided.changed:
                replace(root / FILE, dump(decided.control))
        return decided


def _read_run(path: Path) -> RunControl | None:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _damaged(path) from error
    try:
        record = RunControl.model_validate_json(data.decode("utf-8"))
    except ValueError as error:
        raise _damaged(path) from error
    if record.run_id != path.parent.name:
        raise _damaged(path)
    return record


def _read_store(path: Path) -> StoreControl:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return NEVER_PAUSED
    except OSError as error:
        raise _damaged(path) from error
    try:
        return StoreControl.model_validate_json(data.decode("utf-8"))
    except ValueError as error:
        raise _damaged(path) from error


def _damaged(path: Path) -> DamagedControlError:
    return DamagedControlError(f"{path} is damaged and cannot be read")
