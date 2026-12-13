"""The estimate a run was submitted with, for the run view: what each task was likely to cost, and
its chance of passing when the owner asked for it."""

from typing import Any

from relay_api.deps import Services
from relay_domain.estimate import (
    ESTIMATE_FILE,
    ESTIMATE_MAX_BYTES,
    EstimateRecord,
    estimate_data,
    estimate_problems,
)
from relay_domain.loading import load_json
from relay_domain.runs import RunRecord
from relay_store.errors import StoreError


def estimate_of(stores: Services, run: RunRecord) -> dict[str, Any] | None:
    """The run's estimate when it was submitted with one that describes its manifest, else None.
    Remembered per run and input revision once read, which a failed read is not. Never raises: a
    run is shown without what cannot be read."""
    memo = stores.pass_chance
    key = (run.run_id, run.input_revision)
    if memo is not None:
        known, shown = memo.view(key)
        if known:
            return shown
    try:
        shown = _read(stores, run)
    except (OSError, StoreError, ValueError, StopIteration):
        return None
    if memo is not None:
        memo.remember_view(key, shown)
    return shown


def _read(stores: Services, run: RunRecord) -> dict[str, Any] | None:
    index = stores.inputs.index(run.input_revision)
    if not any(entry.path == ESTIMATE_FILE for entry in index.files):
        return None
    manifest = stores.inputs.manifest(run.input_revision)
    acceptance = next(
        entry for entry in index.files if entry.path == manifest.acceptance.checks_manifest
    )
    path = stores.inputs.input_file(run.input_revision, ESTIMATE_FILE, index)
    with path.open("rb") as handle:
        data = handle.read(ESTIMATE_MAX_BYTES + 1)
    if estimate_problems(data, manifest, acceptance.sha256):
        return None
    return estimate_data(EstimateRecord.model_validate(load_json(data.decode("utf-8"))))
