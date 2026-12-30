"""The error envelope, and the one place a failure becomes a response.

A response or a log line never carries a bucket or table name, a presigned URL, or a trace:
store errors are mapped by type to fixed messages, and the log names only the exception class.
"""

import logging
from collections.abc import Mapping
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from relay_domain.events import StaleVersionError
from relay_store.bundles import BundleDamagedError
from relay_store.errors import (
    AlreadyAnsweredError,
    CancellingError,
    ControlTimeError,
    DamagedControlError,
    DamagedNotesError,
    DamagedQuestionError,
    DamagedRecordError,
    IdempotencyConflictError,
    InvalidCursorError,
    NoBundleError,
    NoLogError,
    NotLiveError,
    NotPausedError,
    NotPublishingError,
    StoreError,
    StoreUnavailableError,
    TooLargeError,
    UncancellableError,
    UnknownAttemptError,
    UnknownInputsError,
    UnknownQuestionError,
    UnknownRunError,
    UnknownUploadError,
    UploadError,
)

LOG = logging.getLogger("relay_api")
RETRY_AFTER_SECONDS = 5
_ROUTE_ERRORS = {
    404: ("not_found", "There is no such route."),
    405: ("method_not_allowed", "That method is not allowed on this route."),
}


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        problems: list[str] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.message = message
        self.problems = problems
        self.headers = headers


def respond(error: ApiError) -> JSONResponse:
    body: dict[str, Any] = {"code": error.code, "message": error.message}
    if error.problems is not None:
        body["problems"] = error.problems
    return JSONResponse({"error": body}, error.status, error.headers)


def from_store(error: Exception) -> ApiError:
    """The response a store failure becomes. Only an unavailable store is worth retrying."""
    if isinstance(error, UnknownRunError):
        return ApiError(404, "unknown_run", "No run has that id.")
    if isinstance(error, UnknownAttemptError):
        return ApiError(404, "unknown_attempt", "That run has no such task or attempt.")
    if isinstance(error, NoBundleError):
        return ApiError(404, "no_bundle", "No bundle of that attempt's commit is kept.")
    if isinstance(error, NoLogError):
        return ApiError(404, "no_log", "No log of that check is kept.")
    if isinstance(error, BundleDamagedError):
        return ApiError(409, "damaged_bundle", "The kept bundle is not the one that was stored.")
    if isinstance(error, UnknownUploadError):
        return ApiError(404, "unknown_upload", "No upload has that id.")
    if isinstance(error, UnknownInputsError):
        return ApiError(404, "unknown_upload", "No kept inputs have that content hash.")
    if isinstance(error, IdempotencyConflictError):
        return ApiError(
            409, "idempotency_conflict", "That key already queued a run with other contents."
        )
    if isinstance(error, StaleVersionError):
        return ApiError(409, "stale_version", "The record moved since it was read.")
    if isinstance(error, NotPublishingError):
        return ApiError(409, "not_publishing", "The run is not waiting to be published.")
    if isinstance(error, TooLargeError):
        return ApiError(413, "too_large", "A file is larger than a single upload can carry.")
    if isinstance(error, UnknownQuestionError):
        return ApiError(404, "unknown_question", "That run has no such question.")
    if isinstance(error, AlreadyAnsweredError):
        return ApiError(409, "already_answered", "The question was answered already.")
    if isinstance(error, DamagedQuestionError):
        return ApiError(
            409, "damaged_question", "That question is stored in a form the API cannot read."
        )
    if isinstance(error, NotLiveError):
        return ApiError(409, "run_finished", "The run has ended, so nothing can be asked of it.")
    if isinstance(error, CancellingError):
        return ApiError(409, "cancelling", "The run is already being cancelled.")
    if isinstance(error, NotPausedError):
        return ApiError(409, "not_paused", "The run is not paused and has no pause waiting.")
    if isinstance(error, ControlTimeError):
        return ApiError(
            409,
            "clock",
            "The store's last pause or resume is dated after now; a clock is out of step.",
        )
    if isinstance(error, UncancellableError):
        return ApiError(
            409,
            "damaged_records",
            "The cancel was not recorded: a task or attempt record of that run cannot be read, "
            "and cancelling reads them. The run goes on as it is. Repair the record or wait "
            "for a newer release of the machine, then cancel again.",
        )
    if isinstance(error, DamagedControlError):
        return ApiError(
            409, "damaged_control", "That control is stored in a form the API cannot read."
        )
    if isinstance(error, DamagedNotesError):
        return ApiError(
            409, "damaged_notes", "Those notes are stored in a form the API cannot read."
        )
    if isinstance(error, DamagedRecordError):
        return ApiError(
            409,
            "damaged_record",
            "A stored record this request needs cannot be read, so it was not carried out.",
        )
    if isinstance(error, UploadError):
        return ApiError(
            422, "upload_rejected", "The uploaded files do not match the index.", error.problems
        )
    if isinstance(error, InvalidCursorError):
        return ApiError(400, "malformed_request", "The cursor is not one the API gave out.")
    if isinstance(error, StoreUnavailableError):
        return ApiError(
            503,
            "store_unavailable",
            "The store did not answer in time; try again.",
            headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
        )
    return ApiError(500, "internal_error", "The API failed unexpectedly.")


def install(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api(_: Request, error: ApiError) -> Response:
        return respond(error)

    @app.exception_handler(RequestValidationError)
    async def _invalid(_: Request, __: RequestValidationError) -> Response:
        return respond(ApiError(400, "malformed_request", "The request is not valid."))

    @app.exception_handler(StarletteHTTPException)
    async def _route(_: Request, error: StarletteHTTPException) -> Response:
        code, message = _ROUTE_ERRORS.get(error.status_code, ("error", "The request failed."))
        return respond(ApiError(error.status_code, code, message, headers=error.headers))

    @app.exception_handler(StoreError)
    async def _store(_: Request, error: StoreError) -> Response:
        mapped = from_store(error)
        if mapped.status >= 500 or isinstance(error, DamagedRecordError):
            LOG.error("store failure: %s", type(error).__name__)
        return respond(mapped)

    @app.exception_handler(StaleVersionError)
    async def _stale(_: Request, error: StaleVersionError) -> Response:
        return respond(from_store(error))

    @app.middleware("http")
    async def _unexpected(request: Request, call_next: Any) -> Response:
        try:
            response: Response = await call_next(request)
        except Exception as error:
            LOG.error("unhandled failure: %s", type(error).__name__)
            return respond(ApiError(500, "internal_error", "The API failed unexpectedly."))
        return response
