"""Errors both stores raise and their callers handle."""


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


class DamagedStackRecordError(StoreError):
    pass
