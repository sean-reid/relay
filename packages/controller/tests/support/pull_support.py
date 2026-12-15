"""A handoff run from init to the pull request GitHub receives, against a local store, a scripted
worker and the fake GitHub."""

import subprocess
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import yaml
from fake_github import APP_ID, FakeGitHub, private_pem
from slice_support import GOOD, OWNER, init_repo, scripted
from typer.testing import CliRunner

from bundle_fixture import seam
from relay_cli.init import initialize
from relay_cli.main import app
from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.checks import LOCAL, CheckRunner, LocalRunner
from relay_controller.local import carry
from relay_controller.scripted import Script
from relay_controller.worker import Worker
from relay_controller.workspace import Workspace
from relay_domain.states import RunState
from relay_store.local import LocalStore

START = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
cli = CliRunner()


class Sandboxed(LocalRunner):
    """Runs each command for real on this machine, as the local runner does, and says it is
    isolated, for the tests of what a controller does with a runner it trusts with a command."""

    isolated = True


CHECKS = [
    {"id": "api-has-reach", "argv": ["grep", "-q", "reach", "src/api.txt"], "timeout_seconds": 30},
    {"id": "cli-present", "argv": ["test", "-s", "cli/main.txt"], "timeout_seconds": 30},
]
TASKS = [
    {
        "id": "api",
        "kind": "code",
        "goal": "Add the reach function to the API notes.",
        "writable_paths": ["src/**"],
        "checks": ["api-has-reach"],
    },
    {
        "id": "cli",
        "kind": "code",
        "goal": "Add the command-line entry notes.",
        "writable_paths": ["cli/**"],
        "checks": ["cli-present"],
    },
]


class Delivered(NamedTuple):
    pull: dict[str, Any]
    review: str
    run_yaml: str
    run_id: str
    store: LocalStore


@pytest.fixture
def github(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    fake.installed.add("OWNER/REPO")
    fake.start()
    key = tmp_path / "app.pem"
    key.write_bytes(private_pem(fake.key))
    key.chmod(0o600)
    monkeypatch.setenv("RELAY_GITHUB_APP_ID", APP_ID)
    monkeypatch.setenv("RELAY_GITHUB_APP_KEY_FILE", str(key))
    monkeypatch.setenv("RELAY_GITHUB_API", fake.url)
    yield fake
    fake.stop()


def git(directory: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(directory), *args], capture_output=True, check=True)


def handoff(tmp_path: Path, raw: str = "", **fields: Any) -> tuple[Path, Path, list[str]]:
    """Init into `tmp_path/handoff`; returns the checkout, the handoff and what init refused."""
    repo = init_repo(tmp_path / "project")
    spec = tmp_path / "spec"
    spec.mkdir(parents=True)
    (spec / "brief.md").write_text("# Goal\n\nDescribe reach in two places.\n")
    document = {"brief": "brief.md", "tasks": TASKS, "checks": CHECKS} | fields
    (spec / "spec.yaml").write_text(yaml.safe_dump(document, sort_keys=False) + raw)
    done = initialize(spec / "spec.yaml", tmp_path / "handoff", repo.root)
    return repo.root, tmp_path / "handoff", done.problems


def deliver(
    tmp_path: Path,
    script: Script = GOOD,
    worker: Callable[[Workspace], Worker] | None = None,
    runner: CheckRunner = LOCAL,
    **fields: Any,
) -> Delivered:
    project, out, problems = handoff(tmp_path, **fields)
    assert not problems, problems
    prepared = prepare(out, project)
    assert prepared.ready, prepared.problems
    assert prepared.manifest is not None
    screen = cli.invoke(app, ["review", str(out), "--repo", str(project)])
    assert screen.exit_code == 0, screen.output
    store = LocalStore(tmp_path / "store")
    ceiling = str(prepared.manifest.budget.gross_ceiling_usd)
    queued = submit(out, store, store, OWNER, START, approve_ceiling=ceiling)
    ticks = iter(range(100_000))
    run = carry(
        *seam(store),
        queued.run.run_id,
        worker or scripted(script),
        lambda: START + timedelta(seconds=next(ticks)),
        runner=runner,
    )
    assert run.state is RunState.PUBLISHING
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--quiet", "--bare", str(remote))
    git(project, "push", "--quiet", str(remote), "HEAD:refs/heads/main")
    return Delivered({}, screen.output, (out / "run.yaml").read_text(), run.run_id, store)


def publish(tmp_path: Path, github: FakeGitHub, done: Delivered) -> dict[str, Any]:
    result = cli.invoke(
        app,
        [
            "publish",
            done.run_id,
            "--remote",
            str(tmp_path / "remote.git"),
            "--store",
            str(tmp_path / "store"),
        ],
    )
    assert result.exit_code == 0, result.output
    (pull,) = github.pulls
    assert pull["title"] is not None
    pulled: dict[str, Any] = pull
    return pulled
