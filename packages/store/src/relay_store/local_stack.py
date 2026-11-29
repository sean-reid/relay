"""The milestone and stack records of a run on local disk, under `runs/<run id>/stack/`.

Files are `stack.json` and `milestones/<milestone id>.json`. A save is one atomic replace
under the run's lock, which holds the version check and the write together. The records carry
no event, so they bypass the journal.
"""

from pathlib import Path
from typing import TYPE_CHECKING

from relay_domain.stacking import MilestoneRecord, StackRecord
from relay_store.errors import DamagedStackRecordError
from relay_store.fsio import dump, replace, sync
from relay_store.scratch import run_lock
from relay_store.stack import next_version, require_slug, stale

if TYPE_CHECKING:
    from relay_store.local import LocalStore

DIRECTORY = "stack"
STACK_FILE = "stack.json"
MILESTONES = "milestones"


class LocalStack:
    def __init__(self, store: "LocalStore") -> None:
        self._store = store

    def milestone(self, run_id: str, milestone_id: str) -> MilestoneRecord | None:
        require_slug(milestone_id)
        return _read_milestone(self._directory(run_id) / MILESTONES / f"{milestone_id}.json")

    def milestones(self, run_id: str) -> tuple[MilestoneRecord, ...]:
        found = [
            _read_milestone(path)
            for path in sorted((self._directory(run_id) / MILESTONES).glob("*.json"))
        ]
        return tuple(record for record in found if record is not None)

    def save_milestone(
        self, record: MilestoneRecord, expected_version: int | None
    ) -> MilestoneRecord:
        require_slug(record.milestone_id)
        path = self._directory(record.run_id) / MILESTONES / f"{record.milestone_id}.json"
        saved = record.model_copy(update={"version": next_version(expected_version)})
        with run_lock(self._store._run_directory(record.run_id)):
            held = _read_milestone(path)
            _require_version(held, expected_version)
            _write(path, saved)
        return saved

    def stack(self, run_id: str) -> StackRecord | None:
        return _read_stack(self._directory(run_id) / STACK_FILE)

    def save_stack(self, record: StackRecord, expected_version: int | None) -> StackRecord:
        path = self._directory(record.run_id) / STACK_FILE
        saved = record.model_copy(update={"version": next_version(expected_version)})
        with run_lock(self._store._run_directory(record.run_id)):
            held = _read_stack(path)
            _require_version(held, expected_version)
            _write(path, saved)
        return saved

    def _directory(self, run_id: str) -> Path:
        return self._store._run_directory(run_id) / DIRECTORY


def _read_milestone(path: Path) -> MilestoneRecord | None:
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _damaged(path) from error
    try:
        record = MilestoneRecord.model_validate_json(text)
    except ValueError as error:
        raise _damaged(path) from error
    if record.milestone_id != path.stem or record.run_id != path.parents[2].name:
        raise _damaged(path)
    return record


def _read_stack(path: Path) -> StackRecord | None:
    try:
        text = path.read_text("utf-8")
    except FileNotFoundError:
        return None
    except OSError as error:
        raise _damaged(path) from error
    try:
        record = StackRecord.model_validate_json(text)
    except ValueError as error:
        raise _damaged(path) from error
    if record.run_id != path.parents[1].name:
        raise _damaged(path)
    return record


def _require_version(held: MilestoneRecord | StackRecord | None, expected: int | None) -> None:
    actual = None if held is None else held.version
    if actual != expected:
        raise stale(expected, actual)


def _damaged(path: Path) -> DamagedStackRecordError:
    return DamagedStackRecordError(f"{path} is damaged and cannot be read")


def _write(path: Path, record: MilestoneRecord | StackRecord) -> None:
    for directory in reversed([parent for parent in path.parents[:2] if not parent.exists()]):
        directory.mkdir()
        sync(directory.parent)
    replace(path, dump(record))
