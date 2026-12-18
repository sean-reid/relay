"""The lifecycle record on local disk: `lifecycle.json` at the store root.

The record is replaced atomically under `lifecycle.lock`, held for the read, the decision, and
the write. Run listing and journal recovery never see the file.
"""

from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from relay_domain.lifecycle import Alert, Beat, LifecycleRecord, Sleep
from relay_domain.running_release import RunningRelease
from relay_domain.running_slots import RunningSlots
from relay_domain.start_request import StartRequest
from relay_store.errors import DamagedLifecycleError
from relay_store.fsio import replace
from relay_store.lifecycle_rules import decide, require_near
from relay_store.scratch import run_lock

if TYPE_CHECKING:
    from relay_store.local import LocalStore

FILE = "lifecycle.json"
LOCK = "lifecycle.lock"
START_FILE = "lifecycle-start.json"
RELEASE_FILE = "lifecycle-release.json"
SLOTS_FILE = "lifecycle-slots.json"


class LocalLifecycle:
    def __init__(self, store: "LocalStore") -> None:
        self._store = store

    def read(self) -> LifecycleRecord | None:
        return _read(self._store.root / FILE)

    def sleep(self, sleep: Sleep, at: datetime) -> LifecycleRecord:
        require_near(sleep, at)
        return self._write(at, sleep=sleep)

    def woke(self, at: datetime) -> LifecycleRecord:
        return self._write(at, restart=True, sleep=None, beat=None)

    def beat(self, beat: Beat) -> LifecycleRecord:
        return self._write(beat.at, beat=beat)

    def alerted(self, alert: Alert) -> LifecycleRecord:
        return self._write(alert.at, alert=alert)

    def quiet(self, at: datetime) -> LifecycleRecord:
        return self._write(at, alert=None)

    def start_requested(self, at: datetime) -> None:
        root = self._store.root
        root.mkdir(parents=True, exist_ok=True)
        made = StartRequest(schema_version="1.0", requested_at=at)
        replace(root / START_FILE, (made.model_dump_json(indent=2) + "\n").encode())

    def requested_start(self) -> StartRequest | None:
        try:
            return StartRequest.model_validate_json((self._store.root / START_FILE).read_bytes())
        except (OSError, ValueError):
            return None

    def running(self, running: RunningRelease) -> None:
        root = self._store.root
        root.mkdir(parents=True, exist_ok=True)
        replace(root / RELEASE_FILE, (running.model_dump_json(indent=2) + "\n").encode())

    def running_release(self) -> RunningRelease | None:
        try:
            return RunningRelease.model_validate_json(
                (self._store.root / RELEASE_FILE).read_bytes()
            )
        except (OSError, ValueError):
            return None

    def running_slots(self, running: RunningSlots) -> None:
        root = self._store.root
        root.mkdir(parents=True, exist_ok=True)
        replace(root / SLOTS_FILE, (running.model_dump_json(indent=2) + "\n").encode())

    def slots(self) -> RunningSlots | None:
        try:
            return RunningSlots.model_validate_json((self._store.root / SLOTS_FILE).read_bytes())
        except (OSError, ValueError):
            return None

    def _write(self, at: datetime, **parts: Any) -> LifecycleRecord:
        root = self._store.root
        root.mkdir(parents=True, exist_ok=True)
        path = root / FILE
        with run_lock(root, LOCK):
            decided = decide(_read(path), at, **parts)
            replace(path, (decided.model_dump_json(indent=2) + "\n").encode())
        return decided


def _read(path: Path) -> LifecycleRecord | None:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _damaged(path) from error
    try:
        return LifecycleRecord.model_validate_json(data.decode("utf-8"))
    except ValueError as error:
        raise _damaged(path) from error


def _damaged(path: Path) -> DamagedLifecycleError:
    return DamagedLifecycleError(f"{path} is damaged and cannot be read")
