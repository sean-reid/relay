"""What opening an attempt on the owner's machine reads: the attempt and its checks, and its bundle."""

import hashlib
import tempfile
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Response
from fastapi import Path as Segment

from relay_api.deps import Stores
from relay_api.errors import ApiError
from relay_api.runs import known_run
from relay_domain.identifiers import SLUG_PATTERN
from relay_store.bundles import MAX_ATTEMPT_BUNDLE_BYTES as MAX_BUNDLE_BYTES
from relay_store.errors import NoBundleError
from relay_store.opening import attempt_bundle, attempt_log, read_attempt

router = APIRouter()
TaskId = Annotated[str, Segment(pattern=SLUG_PATTERN)]
Attempt = Annotated[str, Segment(pattern=r"^(last|[0-9]{1,6})$")]


def _number(attempt: str) -> int | None:
    return None if attempt == "last" else int(attempt)


@router.get("/runs/{run_id}/tasks/{task_id}/attempts/{attempt}")
def get_attempt(stores: Stores, run_id: str, task_id: TaskId, attempt: Attempt) -> dict[str, Any]:
    """The attempt, its task, and the task's checks, a held-out check reduced to its name. An
    attempt of `last` is the task's latest."""
    found = read_attempt(
        stores.records, stores.inputs, known_run(stores, run_id), task_id, _number(attempt)
    )
    return found.model_dump(mode="json")


@router.get("/runs/{run_id}/tasks/{task_id}/attempts/{attempt}/bundle", response_model=None)
def get_bundle(stores: Stores, run_id: str, task_id: TaskId, attempt: Attempt) -> Response:
    """The git bundle of the attempt's commit and what it needs beyond the run's source commit,
    checked against the size and SHA-256 the record holds. At most 4 MiB."""
    run = known_run(stores, run_id)
    kept = attempt_bundle(stores.records, run, task_id, _number(attempt))
    if kept.size > MAX_BUNDLE_BYTES:
        raise ApiError(
            413,
            "too_large",
            f"The bundle is {kept.size} bytes and the API serves at most {MAX_BUNDLE_BYTES}.",
        )
    if stores.bundles is None:
        raise NoBundleError("this API keeps no bundles")
    with tempfile.TemporaryDirectory(prefix="relay-bundle-") as directory:
        target = Path(directory, "attempt.bundle")
        if not stores.bundles.fetch(run, kept, target):
            raise NoBundleError(f"the bundle {kept.name} is no longer stored")
        data = target.read_bytes()
    return Response(
        data,
        media_type="application/octet-stream",
        headers={"X-Bundle-Sha256": hashlib.sha256(data).hexdigest()},
    )


@router.get("/runs/{run_id}/tasks/{task_id}/attempts/{attempt}/checks/{check_id}/log")
def get_log(
    stores: Stores, run_id: str, task_id: TaskId, attempt: Attempt, check_id: TaskId
) -> Response:
    """The log a check of the attempt wrote, at most 1 MiB with its tail kept. A check that holds
    out files has none."""
    data = attempt_log(
        stores.records,
        stores.inputs,
        stores.bundles,
        known_run(stores, run_id),
        task_id,
        _number(attempt),
        check_id,
    )
    return Response(data, media_type="application/octet-stream")
