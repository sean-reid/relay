"""What the controller loop keeps between its runs: its cutover and what it is backing off."""

import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from relay_controller.enduring import backoff
from relay_controller.session import ControllerError
from relay_domain.events import UtcDatetime

LOOP = Path("loop")
STATE = LOOP / "state.json"
HEARTBEAT = LOOP / "heartbeat.json"
STARTING = "start"


class StateError(ControllerError):
    pass


def ran_before(root: Path) -> bool:
    """Whether a loop got past its start here: a heartbeat is there that is not a start-up one,
    or a start-up one written over such a heartbeat."""
    try:
        found = json.loads((root / HEARTBEAT).read_text("utf-8"))
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return True
    if not isinstance(found, dict):
        return True
    return found.get("step") != STARTING or found.get("resumed") is True


def may_beat_early(root: Path) -> bool:
    """Whether a start-up heartbeat may be written under `root`: it never hides the evidence
    that the loop ran here before the cutover was lost."""
    return (root / STATE).exists() or not ran_before(root)


def write_atomically(path: Path, text: str) -> None:
    """Write beside `path`, flush to disk, then rename over it: a reader sees all or none."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(name)
        raise
    with contextlib.suppress(OSError):
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Failures(_Model):
    """Consecutive failures of a run's steps, and the earliest the next try may start."""

    count: int = Field(ge=1)
    not_before: UtcDatetime


class PublishFailures(Failures):
    """Failures of one publish request, named by when it was made; a new request starts fresh."""

    request_at: UtcDatetime
    stuck: bool = False


class RunMemory(_Model):
    step: Failures | None = None
    publish: PublishFailures | None = None


class StateFile(_Model):
    schema_version: Literal[1] = 1
    cutover_at: UtcDatetime
    runs: dict[str, RunMemory] = {}


def _retrying_stuck(data: StateFile, now: datetime) -> StateFile:
    runs = {
        run_id: (
            held.model_copy(update={"publish": held.publish.model_copy(update={"not_before": now})})
            if held.publish is not None and held.publish.stuck and held.publish.not_before > now
            else held
        )
        for run_id, held in data.runs.items()
    }
    return data.model_copy(update={"runs": runs})


@dataclass(frozen=True)
class PublishFailed:
    count: int
    not_before: datetime
    newly_stuck: bool


class LoopState:
    """The state file, held in memory and written whenever it changes."""

    def __init__(
        self, path: Path, data: StateFile, say: Callable[[str], None] = lambda line: None
    ) -> None:
        self._path = path
        self._data = data
        self._say = say
        self._dirty = False
        self._failing = False

    @classmethod
    def open(
        cls,
        root: Path,
        now: datetime,
        latest_publishing: Callable[[], datetime | None] = lambda: None,
        say: Callable[[str], None] = lambda line: None,
    ) -> "LoopState":
        """The state under `root`. The first start there sets the cutover.

        The cutover is `now`, or one microsecond past the latest time a run in the store entered
        publishing when the clock is behind that, so every run already waiting is older than it.
        A state file that is there but cannot be read refuses, as does one that is gone where
        the loop has run before: a new cutover would publish every run already waiting. Failing to
        write the first file refuses too; later writes that fail are kept in memory.

        A start tries every stuck publish at once, since its cause may have been fixed.
        """
        path = root / STATE
        try:
            text = path.read_text("utf-8")
        except FileNotFoundError:
            if ran_before(root):
                raise StateError(
                    f"{path} is missing, but the loop has run here before; restore it, "
                    "or the cutover would move and old runs would be published"
                ) from None
            latest = latest_publishing()
            cutover = now if latest is None else max(now, latest + timedelta(microseconds=1))
            state = cls(path, StateFile(cutover_at=cutover), say)
            state._save(strict=True)
            return state
        except (OSError, ValueError) as error:
            reason = getattr(error, "strerror", None) or type(error).__name__
            raise StateError(f"{path} cannot be read ({reason}); fix or restore it") from None
        try:
            data = StateFile.model_validate_json(text)
        except (ValidationError, json.JSONDecodeError):
            raise StateError(f"{path} is not a loop state file; fix or restore it") from None
        return cls(path, _retrying_stuck(data, now), say)

    @property
    def cutover_at(self) -> datetime:
        return self._data.cutover_at

    def step(self, run_id: str) -> Failures | None:
        return self._memory(run_id).step

    def publish(self, run_id: str) -> PublishFailures | None:
        return self._memory(run_id).publish

    def step_failed(self, run_id: str, now: datetime) -> Failures:
        held = self.step(run_id)
        count = 1 if held is None else held.count + 1
        failures = Failures(count=count, not_before=now + backoff(count))
        self._set(run_id, step=failures)
        return failures

    def step_ok(self, run_id: str) -> None:
        if self.step(run_id) is not None:
            self._set(run_id, step=None)

    def publish_failed(
        self,
        run_id: str,
        request_at: datetime,
        now: datetime,
        delay: Callable[[int], timedelta],
        stuck: bool,
    ) -> PublishFailed:
        """Count one more failure of the request; `delay` says how long to wait after `count`."""
        held = self.publish(run_id)
        same = held if held is not None and held.request_at == request_at else None
        count = 1 if same is None else same.count + 1
        failures = PublishFailures(
            count=count, not_before=now + delay(count), request_at=request_at, stuck=stuck
        )
        self._set(run_id, publish=failures)
        return PublishFailed(count, failures.not_before, stuck and not (same and same.stuck))

    def publish_ok(self, run_id: str) -> None:
        if self.publish(run_id) is not None:
            self._set(run_id, publish=None)

    def keep(self, run_ids: Collection[str]) -> None:
        """Forget every run not in `run_ids`."""
        kept = {run_id: held for run_id, held in self._data.runs.items() if run_id in run_ids}
        if kept != self._data.runs:
            self._data = self._data.model_copy(update={"runs": kept})
            self._save()

    def _memory(self, run_id: str) -> RunMemory:
        return self._data.runs.get(run_id, RunMemory())

    def _set(self, run_id: str, **changes: Failures | PublishFailures | None) -> None:
        held = self._memory(run_id).model_copy(update=changes)
        runs = {key: value for key, value in self._data.runs.items() if key != run_id}
        if held.step is not None or held.publish is not None:
            runs[run_id] = held
        self._data = self._data.model_copy(update={"runs": runs})
        self._save()

    def retry(self) -> None:
        """Write again if the last write failed, so the file catches up once writes work."""
        if self._dirty:
            self._save()

    def _save(self, strict: bool = False) -> None:
        try:
            write_atomically(self._path, self._data.model_dump_json(indent=2) + "\n")
        except OSError as error:
            if strict:
                raise
            self._dirty = True
            if not self._failing:
                self._failing = True
                self._say(
                    f"loop: {STATE.name} was not saved ({type(error).__name__}); kept in memory"
                )
        else:
            self._dirty = False
            self._failing = False
