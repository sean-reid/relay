"""Errors both stores raise and their callers handle."""

from datetime import datetime


class StoreError(Exception):
    pass


class StoreUnavailableError(StoreError):
    """A deadline passed, a request was throttled, or the store could not be reached."""


class UploadError(StoreError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class IdempotencyConflictError(StoreError):
    pass


class UnknownRunError(StoreError):
    pass


class UnknownAttemptError(StoreError):
    """The run has no such task, or the task has no such attempt."""


class NoBundleError(StoreError):
    """No bundle of the attempt's commit was kept, or the one kept is gone."""


class NoLogError(StoreError):
    """No log of the check was kept, or the check holds out files."""


class InvalidCursorError(StoreError):
    pass


class UnknownUploadError(StoreError):
    pass


class UnknownInputsError(StoreError):
    pass


class TooLargeError(StoreError):
    pass


class NotPublishingError(StoreError):
    pass


class UnknownQuestionError(StoreError):
    pass


class AlreadyAnsweredError(StoreError):
    pass


class DamagedQuestionError(StoreError):
    pass


class UnknownHintError(StoreError):
    pass


class DamagedStackRecordError(StoreError):
    pass


class NotLiveError(StoreError):
    """The run has ended, so nothing can be asked of it."""


class CancellingError(StoreError):
    """The owner already asked for the run to be cancelled, so it cannot be paused or resumed."""


class NotPausedError(StoreError):
    """A resume was asked of a run that is not paused and has no pause waiting."""


class ControlTimeError(StoreError):
    """A change to the store-wide pause is dated before the span it would extend or follow."""


class DamagedControlError(StoreError):
    pass


class DamagedNotesError(StoreError):
    pass


class UncancellableError(StoreError):
    """A cancel was asked of a run whose task, attempt or candidate records do not load, which
    cancelling reads."""


class DamagedOutboxError(StoreError):
    pass


class LoopLockHeldError(StoreError):
    """Another loop holds the store's loop lock, and it has not expired."""

    def __init__(self, host: str, started_at: datetime, expires_at: datetime) -> None:
        super().__init__(
            f"another loop holds the store lock: {host}, started {started_at.isoformat()}, "
            f"expires {expires_at.isoformat()}"
        )
        self.host = host
        self.started_at = started_at
        self.expires_at = expires_at


class LoopLockLostError(StoreError):
    """The loop lock is no longer this holder's: another loop took it after it expired."""


class LoopLockTimeError(StoreError):
    """A call is dated before the lock's last write by more than the clock bound."""


class DamagedLoopLockError(StoreError):
    pass


class LifecycleTimeError(StoreError):
    """A write to the lifecycle record is dated before its last write by more than the bound."""


class LifecycleRaceError(StoreError):
    """Other writers kept changing the lifecycle record; nothing was written and a retry is safe."""


class DamagedLifecycleError(StoreError):
    pass


class DamagedAdviceError(StoreError):
    pass


class DamagedBreakerError(StoreError):
    pass


class DamagedRecordError(StoreError):
    """A stored record or file that does not load. `newer` is true when it names a field or a
    value this release does not know, as a record written by a newer release does."""

    def __init__(self, message: str, *, newer: bool = False) -> None:
        super().__init__(message)
        self.newer = newer


class DamagedManifestError(DamagedRecordError):
    """A manifest that cannot be used: it does not load, or it is not the one its index names."""
