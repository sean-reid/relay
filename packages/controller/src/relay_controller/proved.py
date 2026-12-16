"""What the handoff's proof says about the run's source commit, read from the run's inputs."""

import hashlib
from collections.abc import Mapping

from relay_domain.loading import load_json
from relay_domain.manifest import RunManifest
from relay_domain.proof import SCOPING_FILE, SCOPING_MAX_BYTES, ScopingRecord, scoping_problems
from relay_store.errors import StoreError
from relay_store.inputs import Inputs


def failing_at_source(
    inputs: Inputs, revision: str, manifest: RunManifest, source_commit: str
) -> Mapping[str, frozenset[str]]:
    """For each task, the checks the scoping record found failing at `source_commit`. Empty when
    the run has no record, or one that describes another handoff or commit."""
    if all(entry.path != SCOPING_FILE for entry in inputs.index(revision).files):
        return {}
    try:
        data = inputs.input_file(revision, SCOPING_FILE).read_bytes()
        acceptance = inputs.input_file(revision, manifest.acceptance.checks_manifest).read_bytes()
        if len(data) > SCOPING_MAX_BYTES or scoping_problems(
            data, manifest, hashlib.sha256(acceptance).hexdigest()
        ):
            return {}
        record = ScopingRecord.model_validate(load_json(data.decode("utf-8")))
    except (StoreError, OSError, ValueError):
        return {}
    if record.commit != source_commit:
        return {}
    return {
        task.id: frozenset(check.id for check in task.checks if check.classification == "fails")
        for task in record.tasks
    }
