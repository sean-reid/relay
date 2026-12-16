"""Runs that carry tasks from earlier ones, on the file store and the cloud store."""

import contextlib
import json
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from slice_support import GOOD, SLICE, metered, prepare_slice, submit_slice_to

from relay_cli.carry import CarryFrom
from relay_cli.gates import gross_ceiling
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import Installed, Installs, Prepare
from relay_controller.local import carry
from relay_controller.scripted import Script
from relay_domain.carry import CARRY_FILE, CarryRecord
from relay_domain.events import Actor, ActorKind
from relay_domain.loading import load_json
from relay_domain.runs import RunRecord
from relay_domain.states import TaskState
from relay_store.backend import Backend, file_backend
from relay_store.bundles import Bundles, S3Bundles, bundle_name
from relay_store.notes import NoteRecords
from repo_fixture import Repo

OWNER = Actor(kind=ActorKind.OWNER, id="owner")
WITHOUT_GUIDE = Script(tasks={name: steps for name, steps in GOOD.tasks.items() if name != "guide"})
Clock = Callable[[], datetime]
Edit = Callable[[dict[str, Any]], None]


@pytest.fixture(params=["file", "cloud"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Backend:
    if request.param == "file":
        return file_backend(tmp_path / "store")
    chosen: Backend = request.getfixturevalue("cloud")
    return chosen


def installing(digests: dict[str, str]) -> Prepare:
    """A `prepare` that gives each environment of `digests` an install with that digest."""
    found = Installs(
        {
            name: Installed(PYTHON, "k" * 64, "d" * 64, 1, Path("/tree"), digest)
            for name, digest in digests.items()
        }
    )
    return lambda source, names: contextlib.nullcontext(found)


def work(
    backend: Backend,
    run_id: str,
    clock: Clock,
    make: Any,
    bundles: Bundles | None = None,
    dependencies: Prepare | None = None,
    notes: NoteRecords | None = None,
) -> RunRecord:
    return carry(
        backend.records,
        backend.inputs,
        backend.scratch,
        run_id,
        make,
        clock,
        evidence=backend.evidence,
        bundles=bundles or backend.bundles,
        dependencies=dependencies,
        notes=notes,
    )


def first(backend: Backend, repo: Repo, clock: Clock, script: Script = GOOD) -> str:
    """Submit the local-slice handoff and work it, with each attempt costing $0.0125."""
    run_id = submit_slice_to(repo, backend.records, backend.inputs)
    work(backend, run_id, clock, metered(backend.evidence, script))
    return run_id


def again(
    backend: Backend,
    repo: Repo,
    from_run: str,
    manifest: Edit | None = None,
    acceptance: Edit | None = None,
) -> str:
    return submit_slice_to(
        repo,
        backend.records,
        backend.inputs,
        manifest,
        acceptance,
        carry_from=CarryFrom(from_run, backend),
    )


def record_of(backend: Backend, run_id: str) -> CarryRecord:
    run = backend.records.run(run_id)
    path = backend.inputs.input_file(run.input_revision, CARRY_FILE)
    return CarryRecord.model_validate(load_json(path.read_text("utf-8")))


def states(backend: Backend, run_id: str) -> dict[str, TaskState]:
    return {task.task_id: task.state for task in backend.records.tasks(run_id)}


def show(backend: Backend, run_id: str, spec: str) -> str:
    repo = backend.scratch.workspace(run_id) / "repo.git"
    done = subprocess.run(
        ["git", "-C", str(repo), "show", spec], capture_output=True, text=True, check=True
    )
    return done.stdout


def remove_bundle(backend: Backend, run_id: str, task_id: str) -> None:
    """Delete the stored bundle of a task, as the lifecycle rule or an owner would."""
    if isinstance(backend.bundles, S3Bundles):
        backend.bundles.client.delete_object(
            Bucket=backend.bundles.bucket, Key=f"bundles/{run_id}/{task_id}.bundle"
        )
    else:
        (backend.scratch.run_directory(run_id) / bundle_name(task_id)).unlink()


def queue_tampered(
    backend: Backend,
    repo: Repo,
    clock: Clock,
    earlier: str,
    change: Edit,
    fixture: Path = SLICE,
) -> None:
    """Prepare a handoff that carries from `earlier`, change what its carry record says, and
    queue it."""
    directory, prepared = prepare_slice(
        repo, carry_from=CarryFrom(earlier, backend), fixture=fixture
    )
    path = directory / CARRY_FILE
    data = load_json(path.read_text("utf-8"))
    change(data)
    path.write_text(json.dumps(data))
    assert prepare(directory, repo.root).ready
    assert prepared.manifest is not None
    ceiling = str(gross_ceiling(prepared.manifest, prepared.carried, prepared.shares))
    submit(directory, backend.records, backend.inputs, OWNER, clock(), approve_ceiling=ceiling)
