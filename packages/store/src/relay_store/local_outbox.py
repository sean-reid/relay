"""What was sent, on local disk, under `outbox/` at the store root.

A delivery is `outbox/<sha256 of its key, hex>.json` and the cutover is `outbox/cutover.json`.
Each is replaced atomically under `outbox.lock` at the root, the one lock every writer takes.
Neither is a run's file, so journal recovery, the evidence walk, and the run listing never see
them.
"""

import contextlib
import hashlib
from collections.abc import Collection, Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import BaseModel

from relay_domain.outbox import Cutover, Delivery, Outcome
from relay_store.errors import DamagedOutboxError
from relay_store.fsio import dump, replace
from relay_store.outbox import require_key
from relay_store.outbox_rules import decide
from relay_store.scratch import run_lock

if TYPE_CHECKING:
    from relay_store.local import LocalStore

DIRECTORY = "outbox"
LOCK = "outbox.lock"
CUTOVER = "cutover.json"


class LocalOutbox:
    def __init__(self, store: "LocalStore") -> None:
        self._store = store

    def get(self, key: str) -> Delivery | None:
        return _read_delivery(self._path(key), key)

    def known(self, keys: Collection[str]) -> dict[str, Delivery]:
        found = {key: _read_delivery(self._path(key), key) for key in set(keys)}
        return {key: delivery for key, delivery in found.items() if delivery is not None}

    def record(self, key: str, kind: str, outcome: Outcome, at: datetime) -> Delivery:
        path = self._path(key)
        with self._locked():
            decided = decide(key, kind, _read_delivery(path, key), outcome, at)
            if decided.changed:
                replace(path, dump(decided.delivery))
        return decided.delivery

    def cutover(self) -> datetime | None:
        held = _read(self._directory / CUTOVER, Cutover)
        return None if held is None else held.at

    def set_cutover(self, at: datetime) -> datetime:
        path = self._directory / CUTOVER
        with self._locked():
            held = _read(path, Cutover)
            if held is not None:
                return held.at
            replace(path, dump(Cutover(schema_version="1.0", at=at)))
        return at

    @property
    def _directory(self) -> Path:
        return self._store.root / DIRECTORY

    def _path(self, key: str) -> Path:
        return self._directory / f"{hashlib.sha256(require_key(key).encode()).hexdigest()}.json"

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        self._directory.mkdir(parents=True, exist_ok=True)
        with run_lock(self._store.root, LOCK):
            yield


def _read_delivery(path: Path, key: str) -> Delivery | None:
    held = _read(path, Delivery)
    if held is not None and held.key != key:
        raise _damaged(path)
    return held


def _read[M: BaseModel](path: Path, model: type[M]) -> M | None:
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _damaged(path) from error
    try:
        return model.model_validate_json(data.decode("utf-8"))
    except ValueError as error:
        raise _damaged(path) from error


def _damaged(path: Path) -> DamagedOutboxError:
    return DamagedOutboxError(f"{path} is damaged and cannot be read")
