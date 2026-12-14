"""The paid asks of one owner on one UTC day, on local disk: `asks/<owner digest>-<day>.json`.

The count and the cost are replaced atomically under `asks/lock`, held only for the read and the
write. The files are not a run's, so journal recovery and the run listing never see them.
"""

import hashlib
import json
from pathlib import Path
from typing import TYPE_CHECKING

from relay_store.errors import StoreError
from relay_store.fsio import replace
from relay_store.scratch import run_lock

if TYPE_CHECKING:
    from relay_store.local import LocalStore

DIRECTORY = "asks"


def _path(store: "LocalStore", owner: str, day: str) -> Path:
    directory = store.root / DIRECTORY
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{hashlib.sha256(owner.encode()).hexdigest()[:32]}-{day}.json"


def _read(path: Path) -> dict[str, int]:
    try:
        found = json.loads(path.read_text("utf-8"))
        return {"calls": int(found["calls"]), "cost_nanos": int(found["cost_nanos"])}
    except FileNotFoundError:
        return {"calls": 0, "cost_nanos": 0}
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise StoreError(f"the ask count {path.name} is damaged") from error


def _write(path: Path, found: dict[str, int]) -> None:
    replace(path, (json.dumps(found, sort_keys=True) + "\n").encode())


def take(store: "LocalStore", owner: str, day: str, limit: int) -> int | None:
    path = _path(store, owner, day)
    with run_lock(path.parent, "lock"):
        found = _read(path)
        if found["calls"] >= limit:
            return None
        found["calls"] += 1
        _write(path, found)
        return found["calls"]


def add_cost(store: "LocalStore", owner: str, day: str, cost_nanos: int) -> None:
    path = _path(store, owner, day)
    with run_lock(path.parent, "lock"):
        found = _read(path)
        found["cost_nanos"] += cost_nanos
        _write(path, found)
