"""Runs whose stored record or manifest the loop cannot read, and when it stops retrying them.

The memory lives in `loop/damaged.json`, apart from the loop's state file, so a release that
does not know it ignores it. A run is parked once it was found damaged at one record version
twice, `PARK_AFTER` apart. A change to the stored record, a newer release of the machine, which
drops every entry at the start, and the owner's cancel end the park.
"""

from collections.abc import Callable, Collection
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from relay_controller.loop_state import write_atomically
from relay_domain.events import UtcDatetime
from relay_domain.lifecycle import DAMAGED_CAP
from relay_store.errors import (
    DamagedAdviceError,
    DamagedControlError,
    DamagedManifestError,
    DamagedQuestionError,
    DamagedRecordError,
    DamagedStackRecordError,
    UnknownInputsError,
)

DAMAGED = Path("loop") / "damaged.json"
PARK_AFTER = timedelta(minutes=30)
LAST_EVERY = timedelta(minutes=1)
WAIT_LIMIT = timedelta(hours=2)
WAYS_BACK = (
    "it is tried again when the stored run changes, when you cancel it, when the machine is "
    "released to a newer version, or after a day"
)
WAYS_BACK_KEPT = (
    "it is tried again when the stored run changes, when the machine is released to a newer "
    "version, or after a day"
)
RECORD_REASON = (
    "this run's stored record cannot be read, so the controller stopped retrying it; it is "
    "tried again when the record is repaired, when the machine is released to a newer version, "
    "or after a day"
)
UNREADABLE_REASON = (
    f"this run's stored manifest cannot be read, so the controller stopped retrying it; {WAYS_BACK}"
)
KEPT_REASON = (
    "this run's stored records cannot be read, and cancelling it needs them, so the controller "
    f"stopped retrying it; {WAYS_BACK_KEPT}"
)
CONTROL_REASON = (
    "the request you made for this run cannot be read, so the controller holds the run and "
    "stopped retrying it; it is taken back when the loop next runs after the request reads "
    "again, when the machine is released to a newer version, or after a day"
)
NEWER_REASON = (
    "this run's manifest names something this machine's release does not know, and the release "
    f"may be older than the handoff, so the controller stopped retrying it; {WAYS_BACK}"
)
NEWER_KEPT_REASON = (
    "this run's records name something this machine's release does not know, and the release "
    "may be older than the handoff; cancelling it needs them, so the controller stopped "
    f"retrying it; {WAYS_BACK_KEPT}"
)


class Kind(StrEnum):
    UNREADABLE = "unreadable"
    NEWER = "newer"
    CONTROL = "control"


def damage_kind(error: BaseException) -> Kind | None:
    """What a failed step says about the stored run, when a store read raised it: unreadable, or
    naming something this release does not know. None for any other failure."""
    if isinstance(error, DamagedRecordError):
        return Kind.NEWER if error.newer else Kind.UNREADABLE
    reads = (
        UnknownInputsError,
        DamagedAdviceError,
        DamagedControlError,
        DamagedQuestionError,
        DamagedStackRecordError,
    )
    return Kind.UNREADABLE if isinstance(error, reads) else None


def cancellable(error: BaseException) -> bool:
    """Whether the owner's cancel can still be applied to a run this failure parked: it can when
    the damage is the manifest, which a cancel does not read, and not when it is in the run's own
    records, which it does."""
    return isinstance(error, DamagedManifestError | UnknownInputsError)


def reason_of(kind: Kind, version: int | None, cancel: bool = True) -> str:
    if version is None:
        return RECORD_REASON
    if kind is Kind.CONTROL:
        return CONTROL_REASON
    if kind is Kind.NEWER:
        return NEWER_REASON if cancel else NEWER_KEPT_REASON
    return UNREADABLE_REASON if cancel else KEPT_REASON


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Entry(_Model):
    """One damaged run: the record version it was seen at, None when the record cannot be read,
    when it was first and last found damaged at that version."""

    version: int | None = Field(ge=0)
    since: UtcDatetime
    last: UtcDatetime
    kind: Kind
    release: str
    cancel: bool = True
    told: bool = False


class DamageFile(_Model):
    schema_version: Literal[1] = 1
    runs: dict[str, Entry] = {}


def _ripe(held: Entry) -> bool:
    return held.last - held.since >= PARK_AFTER


class Damage:
    """The damaged runs, held in memory and written whenever they change."""

    def __init__(
        self, path: Path, data: DamageFile, say: Callable[[str], None], release: str
    ) -> None:
        self._path = path
        self._data = data
        self._say = say
        self._release = release
        self.dropped: tuple[str, ...] = ()

    @classmethod
    def open(cls, root: Path, say: Callable[[str], None], release: str = "") -> "Damage":
        """The memory under `root`, as `release` reads it. A file that cannot be read starts it
        empty, and an entry another release made is dropped, so a new release judges again."""
        path = root / DAMAGED
        try:
            data = DamageFile.model_validate_json(path.read_text("utf-8"))
        except FileNotFoundError:
            data = DamageFile()
        except (OSError, ValueError):
            say(f"loop: {DAMAGED.name} cannot be read, so damaged runs are counted from now")
            data = DamageFile()
        mine = {run_id: held for run_id, held in data.runs.items() if held.release == release}
        found = cls(path, data.model_copy(update={"runs": mine}), say, release)
        found.dropped = tuple(run_id for run_id in data.runs if run_id not in mine)
        if found.dropped:
            found._save()
        return found

    def seen(
        self, run_id: str, version: int | None, kind: Kind, now: datetime, cancel: bool = True
    ) -> None:
        """Note the run damaged at `version`. Damage at a version already held keeps its first
        time; the last moves on at most once a minute."""
        held = self._data.runs.get(run_id)
        if held is None or held.version != version or now - held.last > WAIT_LIMIT:
            entry = Entry(
                version=version,
                since=now,
                last=now,
                kind=kind,
                release=self._release,
                cancel=cancel,
            )
            self._set(run_id, entry)
        elif held.kind is not kind or held.cancel != cancel or now - held.last >= LAST_EVERY:
            moved = {"kind": kind, "cancel": cancel, "last": max(now, held.last)}
            self._set(run_id, held.model_copy(update=moved))

    def failed(self, run_id: str, version: int, error: BaseException, now: datetime) -> None:
        """Note a step that failed: damage when it was about reading the stored run, else not."""
        kind = damage_kind(error)
        if kind is None:
            self.cleared(run_id)
        else:
            self.seen(run_id, version, kind, now, cancellable(error))

    def renew(self, now: datetime) -> list[str]:
        """Judge afresh each run parked for a day, so the day the cloud waits is the day the
        machine tries again: the entry starts its 30 minutes over and keeps its told flag. Returns
        the runs renewed."""
        renewed = [
            run_id
            for run_id, held in self._data.runs.items()
            if _ripe(held) and now - held.last >= DAMAGED_CAP
        ]
        for run_id in renewed:
            self._set(
                run_id, self._data.runs[run_id].model_copy(update={"since": now, "last": now})
            )
        return renewed

    def cleared(self, run_id: str) -> None:
        if run_id in self._data.runs:
            self._set(run_id, None)

    def clear_control(self, run_id: str) -> None:
        """Forget the run if it was held for a request that cannot be read."""
        held = self._data.runs.get(run_id)
        if held is not None and held.kind is Kind.CONTROL:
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
