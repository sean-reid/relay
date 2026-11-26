import json
import os
import shutil
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from sandbox_fixtures import Run, leftovers, serving, stop

from relay_cli.prepare import prepare
from relay_cli.submit import submit
from relay_controller.container import DockerSandbox, bind_address, build_image
from relay_controller.container import available as docker_available
from relay_domain.events import Actor, ActorKind
from relay_store.local import LocalStore
from repo_fixture import Repo, isolated_git

SLICE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "local-slice"
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
OWNER = Actor(kind=ActorKind.OWNER, id="owner")

Submit = Callable[..., str]


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    root = tmp_path / "project"
    root.mkdir()
    made = Repo(root)
    made.git("init", "--quiet")
    made.write("README.md", "# demo\n")
    made.write("src/api.txt", "nothing yet\n")
    made.commit("initial")
    return made


@pytest.fixture
def clock() -> Callable[[], datetime]:
    ticks = iter(range(100_000))
    return lambda: T0 + timedelta(seconds=next(ticks))


@pytest.fixture
def submit_slice(repo: Repo, store: LocalStore) -> Submit:
    """Prepare and submit the local-slice handoff from a real checkout, optionally altered."""

    def make(
        manifest: Callable[[dict[str, Any]], None] | None = None,
        acceptance: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        directory = repo.root / ".relay" / "handoffs" / "slice"
        directory.mkdir(parents=True)
        run = yaml.safe_load((SLICE / "run.yaml").read_text())
        checks = json.loads((SLICE / "acceptance.json").read_text())
        if manifest is not None:
            manifest(run)
        if acceptance is not None:
            acceptance(checks)
        (directory / "run.yaml").write_text(yaml.safe_dump(run, sort_keys=False))
        (directory / "acceptance.json").write_text(json.dumps(checks))
        (directory / "brief.md").write_text("# Goal\n\nDescribe reach in three places.\n")
        (directory / "context.json").write_text('{"schema_version": "1.0", "tasks": {}}')
        decision = {"id": "wording", "summary": "Call it reach.", "status": "decided"}
        (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
        prepared = prepare(directory, repo.root)
        assert prepared.ready, prepared.problems
        run_id = submit(directory, store, OWNER, T0).run.run_id
        shutil.rmtree(directory)
        return run_id

    return make


@pytest.fixture(scope="session")
def docker_image() -> str:
    """The sandbox image, or a skip when Docker is missing unless RELAY_REQUIRE_DOCKER=1."""
    if "DOCKER_CONFIG" not in os.environ:
        os.environ["DOCKER_CONFIG"] = str(Path.home() / ".docker")
    if not docker_available():
        message = "Docker is not available"
        if os.environ.get("RELAY_REQUIRE_DOCKER") == "1":
            pytest.fail(message)
        pytest.skip(message)
    return build_image()


@pytest.fixture
def sandbox(docker_image: str) -> Iterator[DockerSandbox]:
    yield DockerSandbox(docker_image)
    assert leftovers() == []


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    root = tmp_path / "tree"
    (root / "src").mkdir(parents=True)
    (root / "src" / "api.txt").write_text("nothing yet\n")
    (root / "README.md").write_text("# demo\n")
    (root / "run.sh").write_text("#!/bin/sh\n")
    (root / "run.sh").chmod(0o755)
    (root / "link").symlink_to("src/api.txt")
    (root / ".git").write_text("gitdir: /elsewhere\n")
    return root


@pytest.fixture
def out(tmp_path: Path) -> Path:
    path = tmp_path / "out"
    path.mkdir()
    return path


@pytest.fixture
def run(sandbox: DockerSandbox, tree: Path, out: Path, tmp_path: Path) -> Run:
    def go(script: str, **options: object) -> tuple[int | None, str]:
        log = tmp_path / "log"
        settings: dict[str, object] = {
            "env": {},
            "files": {},
            "out": out,
            "gateway_port": None,
            "timeout_seconds": 60,
            "log": log,
        }
        settings.update(options)
        argv = settings.pop("argv", None) or ["sh", "-c", script]
        chosen = settings.pop("sandbox", sandbox)
        assert isinstance(chosen, DockerSandbox)
        status = chosen.run(argv, tree, **settings)  # type: ignore[arg-type]
        return status, log.read_text()

    return go


@pytest.fixture
def listeners() -> Iterator[tuple[int, int]]:
    servers = [serving(bind_address(), body) for body in (b"gateway-ok", b"other-port")]
    yield servers[0].server_port, servers[1].server_port
    for server in servers:
        stop(server)
