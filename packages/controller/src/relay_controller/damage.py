"""Runs whose stored record or manifest the loop cannot read, and when it stops retrying them.

The memory lives in `loop/damaged.json`, apart from the loop's state file, so a release that
does not know it ignores it. A run is parked once it was found damaged at one record version
twice, `PARK_AFTER` apart; a change to the stored record ends the park.
"""

import json
from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from relay_controller.loop_state import write_atomically
from relay_domain.events import UtcDatetime
from relay_store.errors import (
    DamagedAdviceError,
    DamagedControlError,
    DamagedQuestionError,
    DamagedStackRecordError,
    UnknownInputsError,
)

DAMAGED = Path("loop") / "damaged.json"
PARK_AFTER = timedelta(minutes=30)
LAST_EVERY = timedelta(minutes=1)
WAIT_LIMIT = timedelta(hours=2)
NEWER = frozenset({"extra_forbidden", "enum", "literal_error", "union_tag_invalid"})
UNREADABLE_REASON = (
    "this run's stored record or manifest cannot be read, so the controller stopped retrying it "
    "until the stored run changes"
)
NEWER_REASON = (
    "this run's manifest names something this machine's release does not know, and the release "
    "may be older than the handoff, so the controller stopped retrying it until the stored run "
    "changes"
)


class Kind(StrEnum):
    UNREADABLE = "unreadable"
    NEWER = "newer"


def damage_kind(error: BaseException) -> Kind | None:
    """What a failed step says about the stored run: unreadable, or naming something this
    release does not know. None when the failure is not about reading the stored run."""
    if isinstance(error, ValidationError):
        found = {each["type"] for each in error.errors()}
        return Kind.NEWER if found & NEWER else Kind.UNREADABLE
    reads = (
        json.JSONDecodeError,
        UnicodeDecodeError,
        UnknownInputsError,
        DamagedAdviceError,
        DamagedControlError,
        DamagedQuestionError,
        DamagedStackRecordError,
    )
    return Kind.UNREADABLE if isinstance(error, reads) else None


def reason_of(kind: Kind) -> str:
    return NEWER_REASON if kind is Kind.NEWER else UNREADABLE_REASON


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Entry(_Model):
    """One damaged run: the record version it was seen at, None when the record cannot be read,
    when it was first and last found damaged at that version."""

    version: int | None = Field(ge=0)
    since: UtcDatetime
    last: UtcDatetime
    kind: Kind
    told: bool = False


class DamageFile(_Model):
    schema_version: Literal[1] = 1
    runs: dict[str, Entry] = {}


def _ripe(held: Entry) -> bool:
    return held.last - held.since >= PARK_AFTER


class Damage:
    """The damaged runs, held in memory and written whenever they change."""

    def __init__(self, path: Path, data: DamageFile, say: Callable[[str], None]) -> None:
        self._path = path
        self._data = data
        self._say = say

    @classmethod
    def open(cls, root: Path, say: Callable[[str], None]) -> "Damage":
        """The memory under `root`. A file that cannot be read starts it empty."""
        path = root / DAMAGED
        try:
            data = DamageFile.model_validate_json(path.read_text("utf-8"))
        except FileNotFoundError:
            data = DamageFile()
        except (OSError, ValueError):
            say(f"loop: {DAMAGED.name} cannot be read, so damaged runs are counted from now")
            data = DamageFile()
        return cls(path, data, say)

    def seen(self, run_id: str, version: int | None, kind: Kind, now: datetime) -> None:
        """Note the run damaged at `version`. Damage at a version already held keeps its first
        time; the last moves on at most once a minute."""
        held = self._data.runs.get(run_id)
        if held is None or held.version != version:
            self._set(run_id, Entry(version=version, since=now, last=now, kind=kind))
        elif held.kind is not kind or now - held.last >= LAST_EVERY:
            self._set(run_id, held.model_copy(update={"kind": kind, "last": max(now, held.last)}))

    def failed(self, run_id: str, version: int, error: BaseException, now: datetime) -> None:
        """Note a step that failed: damage when it was about reading the stored run, else not."""
        kind = damage_kind(error)
        if kind is None:
            self.cleared(run_id)
        else:
            self.seen(run_id, version, kind, now)

    def cleared(self, run_id: str) -> None:
        if run_id in self._data.runs:
            self._set(run_id, None)

    def keep(self, run_ids: Collection[str]) -> None:
        """Forget every run not in `run_ids`."""
        kept = {run_id: held for run_id, held in self._data.runs.items() if run_id in run_ids}
        if kept != self._data.runs:
            self._data = self._data.model_copy(update={"runs": kept})
            self._save()

    def parked(self, run_id: str, version: int | None) -> Entry | None:
        """The entry for the run when it is parked at `version`."""
        held = self._data.runs.get(run_id)
        return held if held is not None and held.version == version and _ripe(held) else None

    def ripe(self) -> dict[str, Entry]:
        """Every run parked, at the version it was seen at."""
        return {run_id: held for run_id, held in self._data.runs.items() if _ripe(held)}

    def waiting(self, now: datetime) -> bool:
        """Whether a run is damaged, not yet parked, and was found so within `WAIT_LIMIT`."""
        return any(
            not _ripe(held) and now - held.last <= WAIT_LIMIT for held in self._data.runs.values()
        )

    def untold(self) -> dict[str, Entry]:
        return {run_id: held for run_id, held in self.ripe().items() if not held.told}

    def told(self, run_id: str) -> None:
        held = self._data.runs.get(run_id)
        if held is not None and not held.told:
            self._set(run_id, held.model_copy(update={"told": True}))

    def _set(self, run_id: str, entry: Entry | None) -> None:
        runs = {key: value for key, value in self._data.runs.items() if key != run_id}
        if entry is not None:
            runs[run_id] = entry
        self._data = self._data.model_copy(update={"runs": runs})
        self._save()

    def _save(self) -> None:
        try:
            write_atomically(self._path, self._data.model_dump_json(indent=2) + "\n")
        except OSError as error:
            self._say(f"loop: {DAMAGED.name} was not saved ({type(error).__name__})")
