"""spent_history under a spent time budget and over a manifest shared by runs."""

from pathlib import Path
from unittest.mock import patch

from spend_history_fixture import finish

from bundle_fixture import Bundle
from records_fixture import submit_run
from relay_store.backend import Backend, file_backend
from relay_store.budget import request_budget
from relay_store.history import spent_history
from relay_store.local import LocalStore


def stored(backend: Backend, bundle: Bundle) -> None:
    assert isinstance(backend.records, LocalStore)
    bundle.store_in(backend.records)


def test_runs_not_reached_when_the_time_is_spent_are_not_counted(tmp_path: Path) -> None:
    backend = file_backend(tmp_path / "store")
    bundle = Bundle()
    stored(backend, bundle)
    runs = [submit_run(backend.records, bundle, f"k{number}") for number in range(3)]
    for run_id in runs:
        finish(backend, run_id, "rust-implementation", ["0.10"])
    with request_budget(0.0):
        spent = spent_history(backend.records, backend.inputs, backend.evidence)
    assert (spent.runs_read, spent.items) == (0, ())
    assert spent_history(backend.records, backend.inputs, backend.evidence).runs_read == 3


def test_runs_of_one_input_revision_read_their_manifest_once(tmp_path: Path) -> None:
    backend = file_backend(tmp_path / "store")
    bundle = Bundle()
    stored(backend, bundle)
    runs = [submit_run(backend.records, bundle, f"k{number}") for number in range(3)]
    for run_id in runs:
        finish(backend, run_id, "rust-implementation", ["0.10"])
    with patch.object(backend.inputs, "manifest", wraps=backend.inputs.manifest) as read:
        spent = spent_history(backend.records, backend.inputs, backend.evidence)
    assert spent.runs_read == 3
    assert read.call_count == 1
