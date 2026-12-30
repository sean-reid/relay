from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from lean_attack_support import attack_plan as attack_plan
from lean_attack_support import attack_sandbox as attack_sandbox
from lean_attack_support import exports as exports
from lean_attack_support import judge as judge
from lean_attack_support import judged as judged
from lean_image import lean_sandboxes as lean_sandboxes
from lean_image import unmarked
from loop_support import shop as shop
from sandbox_fixtures import Run, leftovers, sandbox_image, serving, stop
from sandbox_fixtures import net_mode as net_mode
from sandbox_fixtures import own_session as own_session
from sandbox_fixtures import pinned_machine as pinned_machine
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
from relay_controller import sandbox_memory
from relay_controller.container import DockerSandbox, bind_address
from relay_store.local import LocalStore
from repo_fixture import Repo, isolated_git

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def machine_unread(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(sandbox_memory, "PLATFORM", "linux")
    sandbox_memory.forget()
    yield
    sandbox_memory.forget()


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture(autouse=True)
def no_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The developer's ~/.relay/env must not supply a key to a test."""
    monkeypatch.setenv("RELAY_ENV_FILE", str(tmp_path / "no-env"))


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


@pytest.fixture
def submit_now(repo: Repo, store: LocalStore) -> Submit:
    """Like submit_slice, dated now, for commands that read the wall clock."""
    return lambda manifest=None, acceptance=None: submit_local_slice(
        repo, store, manifest, acceptance, at=datetime.now(UTC)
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


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    found = [item.nodeid for item in unmarked(items)]
    if found:
        raise pytest.UsageError(
            "tests that use the real Lean image need @pytest.mark.lean_image: " + ", ".join(found)
        )
