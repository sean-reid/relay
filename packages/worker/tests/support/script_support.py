"""What the `--script` tests share: the script file, the command line, `relay-worker run` in
process, and a run no script of ours was written for."""

import contextlib
from pathlib import Path
from typing import Any

import pytest
from loop_harness import NOVEMBER, Machine
from slice_support import SLICE, init_repo, submit_local_slice

from relay_controller.checks import LOCAL
from relay_gateway.serve import serving as real_serving
from relay_store.local import LocalStore
from relay_worker import run as run_module

SCRIPT = str(SLICE / "script.json")


def argv(machine: Machine, command: str, *more: str, target: str | None = None) -> list[str]:
    head = [command] if target is None else [command, target]
    return [*head, "--store", str(machine.store.root), "--month-limit-usd", "50", *more]


@pytest.fixture
def one_shot(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """`relay-worker run` in process: Docker answers, the checks run on this machine, and each
    gateway the run starts is recorded."""
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(run_module, "available", lambda: True)
    monkeypatch.setattr(run_module, "bind_address", lambda: "127.0.0.1")
    monkeypatch.setattr(run_module, "build_image", lambda: "relay-python:test")
    monkeypatch.setattr(run_module, "DockerSandbox", lambda image: object())
    monkeypatch.setattr(run_module, "ContainerRunner", lambda sandboxes: LOCAL)

    @contextlib.contextmanager
    def serving(**options: Any) -> Any:
        seen.append(options)
        with real_serving(**options) as handle:
            yield handle

    monkeypatch.setattr(run_module, "serving", serving)
    return seen


def submit_foreign(tmp_path: Path, store: LocalStore) -> str:
    """A queued run whose only task is named `foreign-task`, which the slice script lacks."""

    def renamed(run: dict[str, Any]) -> None:
        run["project_id"] = "foreign"
        run["tasks"] = run["tasks"][:1]
        run["tasks"][0]["id"] = "foreign-task"

    def only_its_check(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:1]

    repo = init_repo(tmp_path / "foreign-project")
    return submit_local_slice(repo, store, renamed, only_its_check, NOVEMBER)
