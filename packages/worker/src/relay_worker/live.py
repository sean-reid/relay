"""Tells the store what a running attempt is doing, from a thread beside it."""

import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime
from typing import Self

from relay_domain.progress import (
    REPEAT_EVERY,
    WRITE_EVERY,
    Diffstat,
    LiveStatus,
    LiveStep,
    ToolCall,
)
from relay_gateway.serve import Progress

SAMPLE_SECONDS = 1.0
# The most an ending attempt waits for its last write; the thread is a daemon and may finish later.
FINISH_SECONDS = 5.0
LOG = logging.getLogger("relay_worker")


class LiveWatch:
    """The record of one attempt. `tick` writes when something changed and `WRITE_EVERY` has
    passed, or when `REPEAT_EVERY` has, and `finish` writes the last one. `look`, asked once a
    `WRITE_EVERY`, says what has changed and what was last done. No failure to read or write
    reaches the attempt, and only the first is logged."""

    def __init__(
        self,
        save: Callable[[LiveStatus], None],
        read: Callable[[], Progress],
        *,
        run_id: str,
        task_id: str,
        attempt: int,
        step: LiveStep,
        clock: Callable[[], datetime],
        monotonic: Callable[[], float] = time.monotonic,
        look: Callable[[], tuple[Diffstat | None, tuple[ToolCall, ...]]] | None = None,
    ) -> None:
        self._look = look
        self._looked_at: float | None = None
        self._save = save
        self._read = read
        self._clock = clock
        self._monotonic = monotonic
        self._status = LiveStatus(
            schema_version="1.0",
            run_id=run_id,
            task_id=task_id,
            attempt=attempt,
            step=step,
            started_at=clock(),
            at=clock(),
            requests=0,
            spent_nanos=0,
        )
        self._written: LiveStatus | None = None
        self._tried_at: float | None = None
        self._complained = False

    def tick(self) -> None:
        try:
            self._sample()
            self._activity()
            if self._due():
                self._write()
        except Exception as error:
            self._complain(error)

    def finish(self) -> None:
        try:
            self._sample()
        except Exception as error:
            self._complain(error)
        try:
            self._status = self._status.model_copy(
                update={"step": LiveStep.FINISHED, "calling": False, "diff": None, "calls": ()}
            )
            self._write()
        except Exception as error:
            self._complain(error)

    def _sample(self) -> None:
        """`last_request_at` is when a call was last seen to start or to end."""
        held, found = self._status, self._read()
        moved = found.requests > held.requests or (held.calling and not found.calling)
        self._status = held.model_copy(
            update={
                "requests": found.requests,
                "spent_nanos": found.nanos,
                "calling": found.calling,
                "last_request_at": self._clock() if moved else held.last_request_at,
            }
        )

    def _activity(self) -> None:
        if self._look is None:
            return
        now = self._monotonic()
        if self._looked_at is not None and now - self._looked_at < WRITE_EVERY.total_seconds():
            return
        self._looked_at = now
        try:
            diff, calls = self._look()
        except Exception as error:
            self._complain(error)
            return
        self._status = self._status.model_copy(update={"diff": diff, "calls": calls})

    def _due(self) -> bool:
        if self._tried_at is None:
            return True
        since = self._monotonic() - self._tried_at
        if since >= REPEAT_EVERY.total_seconds():
            return True
        written = self._written
        return since >= WRITE_EVERY.total_seconds() and (
            written is None or written != self._status.model_copy(update={"at": written.at})
        )

    def _write(self) -> None:
        self._tried_at = self._monotonic()
        status = self._status.model_copy(update={"at": self._clock()})
        self._save(status)
        self._written = status

    def _complain(self, error: Exception) -> None:
        if not self._complained:
            self._complained = True
            LOG.warning("the live status was not written: %s", type(error).__name__)


class Following:
    """Runs a watch in a thread from `start` to `stop`, which has it write `finished`. With no
    watch both do nothing. `stop` is safe however far `start` got."""

    def __init__(self, watch: LiveWatch | None, sample_seconds: float | None = None) -> None:
        self._watch = watch
        self._sample_seconds = SAMPLE_SECONDS if sample_seconds is None else sample_seconds
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._follow, name="live-status", daemon=True)

    def start(self) -> None:
        if self._watch is None:
            return
        try:
            self._thread.start()
        except RuntimeError as error:
            LOG.warning("the live status was not written: %s", type(error).__name__)

    def stop(self) -> None:
        if self._stop.is_set():
            return
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(FINISH_SECONDS)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()

    def _follow(self) -> None:
        assert self._watch is not None
        self._watch.tick()
        while not self._stop.wait(self._sample_seconds):
            self._watch.tick()
        self._watch.finish()
