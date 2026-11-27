"""What an S3 failure means to the stores that call it."""

import contextlib
from collections.abc import Iterator

from boto3.exceptions import S3UploadFailedError
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    HTTPClientError,
    IncompleteReadError,
    SSLError,
)
from botocore.exceptions import ConnectionError as BotoConnectionError

from relay_store.errors import StoreError, StoreUnavailableError

_ABSENT = {"NoSuchKey", "404", "NotFound"}
_TRANSIENT = {
    "SlowDown",
    "Throttling",
    "ThrottlingException",
    "RequestLimitExceeded",
    "RequestThrottled",
    "ServiceUnavailable",
    "InternalError",
    "RequestTimeout",
}
_NETWORK = (BotoConnectionError, HTTPClientError, IncompleteReadError)


class ObjectMissingError(StoreError):
    pass


class PreconditionError(StoreError):
    pass


class ConflictError(StoreError):
    pass


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _status(error: ClientError) -> int:
    return int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))


def transient(error: Exception) -> bool:
    """Whether the same request may succeed later: throttling, a server error, or no connection."""
    if isinstance(error, ClientError):
        return _code(error) in _TRANSIENT or (_status(error) >= 500 and _status(error) != 501)
    return isinstance(error, _NETWORK) and not isinstance(error, SSLError)


def translate(error: Exception) -> StoreError | None:
    """The StoreError an S3 failure becomes, or None for an exception that is not S3's."""
    if isinstance(error, ClientError):
        code = _code(error)
        if code in _ABSENT:
            return ObjectMissingError(f"S3 has no such object ({code})")
        if _status(error) == 412 or code == "PreconditionFailed":
            return PreconditionError(f"S3 refused a conditional request ({code})")
        if _status(error) == 409 or code == "ConditionalRequestConflict":
            return ConflictError(f"S3 reported a conflicting request ({code})")
        if transient(error):
            return StoreUnavailableError(f"S3 is not answering: {code or _status(error)}")
        return StoreError(f"S3 refused the request: {code or _status(error)}")
    if isinstance(error, S3UploadFailedError):
        cause = error.__context__
        code = _code(cause) if isinstance(cause, ClientError) else "unknown"
        if isinstance(cause, ClientError) and transient(cause):
            return StoreUnavailableError(f"S3 is not answering: {code}")
        return StoreError(f"S3 refused the upload: {code}")
    if transient(error):
        return StoreUnavailableError(f"S3 could not be read: {type(error).__name__}")
    if isinstance(error, BotoCoreError):
        return StoreError(f"S3 could not be read: {type(error).__name__}")
    return None


@contextlib.contextmanager
def mapped() -> Iterator[None]:
    """Let a StoreError through and turn any other S3 failure into one."""
    try:
        yield
    except StoreError:
        raise
    except Exception as error:
        translated = translate(error)
        if translated is None:
            raise
        raise translated from error
