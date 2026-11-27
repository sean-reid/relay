"""Errors both stores raise and their callers handle."""


class StoreError(Exception):
    pass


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
