from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sandbox_fixtures import Run, leftovers, sandbox_image, serving, stop
from sandbox_fixtures import net_mode as net_mode
from slice_support import Submit, init_repo, submit_local_slice

from cloud_fixtures import cloud as cloud
from cloud_fixtures import cloud_environment as cloud_environment
from cloud_fixtures import cloud_settings as cloud_settings
from cloud_fixtures import dynamo as dynamo
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import evidence_bucket as evidence_bucket
from cloud_fixtures import evidence_s3 as evidence_s3
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from relay_controller import main as controller_main
from relay_controller.container import DockerSandbox, bind_address
from relay_controller.local import carry
from relay_domain.runs import RunRecord
from relay_store.local import LocalStore
from repo_fixture import Repo, isolated_git

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture(autouse=True)
def command_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scripted command reads time from the run's own era, as its submissions are dated."""
    ticks = iter(range(1_000_000))

    def now() -> datetime:
        return T0 + timedelta(seconds=next(ticks))

    def carry_at(*args: Any, **kwargs: Any) -> RunRecord:
        return carry(*args, **{**kwargs, "clock": now})

    monkeypatch.setattr(controller_main, "carry", carry_at)


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return init_repo(tmp_path / "project")


@pytest.fixture
def clock() -> Callable[[], datetime]:
    ticks = iter(range(100_000))
    return lambda: T0 + timedelta(seconds=next(ticks))


@pytest.fixture
def submit_slice(repo: Repo, store: LocalStore) -> Submit:
    """Prepare and submit the local-slice handoff from a real checkout, optionally altered."""
    return lambda manifest=None, acceptance=None: submit_local_slice(
        repo, store, manifest, acceptance
    )


@pytest.fixture(scope="session")
def docker_image() -> str:
    return sandbox_image()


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
def listeners(net_mode: str) -> Iterator[tuple[int, int]]:
    servers = [serving(bind_address(), body) for body in (b"gateway-ok", b"other-port")]
    yield servers[0].server_port, servers[1].server_port
    for server in servers:
        stop(server)
