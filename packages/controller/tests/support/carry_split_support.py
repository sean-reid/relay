"""Runs of the split-slice handoff that carry from one another, on the file store and the cloud store."""

from typing import Any

from carry_support import Clock, Edit, work
from slice_support import PLANNED, SPLIT, metered, submit_slice_to, write

from relay_cli.carry import CarryFrom
from relay_controller.scripted import Script
from relay_store.backend import Backend
from repo_fixture import Repo

NO_JOIN = write("src/joined.txt", "")
JOIN_FAILS = PLANNED.model_copy(update={"tasks": {**PLANNED.tasks, "api-join": (NO_JOIN, NO_JOIN)}})
GUIDE_FAILS = PLANNED.model_copy(
    update={"tasks": {name: steps for name, steps in PLANNED.tasks.items() if name != "guide"}}
)


def split_first(backend: Backend, repo: Repo, clock: Clock, script: Script) -> str:
    """Submit the split-slice handoff and work it, with each attempt costing $0.0125."""
    run_id = submit_slice_to(repo, backend.records, backend.inputs, fixture=SPLIT)
    work(backend, run_id, clock, metered(backend.evidence, script))
    return run_id


def split_again(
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
        fixture=SPLIT,
    )


def without_permission(manifest: dict[str, Any]) -> None:
    del manifest["tasks"][0]["may_split"]
    manifest["schema_version"] = "1.0"
