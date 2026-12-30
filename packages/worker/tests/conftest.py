import itertools
import subprocess
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sandbox_fixtures import own_session as own_session
from sandbox_fixtures import pinned_machine as pinned_machine
from sandbox_fixtures import sandbox_image
from slice_support import init_repo, submit_local_slice

from cloud_fixtures import cloud as cloud
from cloud_fixtures import cloud_environment as cloud_environment
from cloud_fixtures import cloud_settings as cloud_settings
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import evidence_bucket as evidence_bucket
from cloud_fixtures import evidence_s3 as evidence_s3
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from relay_controller.worker import Assignment, Feedback
from relay_controller.workspace import Workspace
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest, Task
from relay_gateway.fake_provider import COUNTED_TOKENS, FakeUpstream
from relay_gateway.serve import Serving, run_app, serving
from relay_store.local import LocalStore
from relay_worker import SdkWorker
from relay_worker.sandbox import Sandbox
from repo_fixture import isolated_git

MANIFEST = Path(__file__).parents[3] / "fixtures/handoffs/local-slice/run.yaml"
T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
MONTH_LIMIT = Decimal("50.00")
_ATTEMPTS = itertools.count(1)


@pytest.fixture(autouse=True)
def no_env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The developer's ~/.relay/env must not supply a key to a test."""
    monkeypatch.setenv("RELAY_ENV_FILE", str(tmp_path / "no-env"))


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


async def _count(body: Any, betas: tuple[str, ...]) -> int:
    return COUNTED_TOKENS


@pytest.fixture(scope="module")
def upstream() -> Iterator[tuple[FakeUpstream, str]]:
    fake = FakeUpstream()
    with run_app(fake.app) as port:
        yield fake, f"http://127.0.0.1:{port}"


@pytest.fixture(scope="module")
def gateway(upstream: tuple[FakeUpstream, str]) -> Iterator[Serving]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("RELAY_PROVIDER_API_KEY", "sk-ant-provider-secret-for-tests")
        with serving(api_base=upstream[1], count_tokens=_count) as handle:
            yield handle


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def submit_one(tmp_path: Path, store: LocalStore) -> Callable[..., str]:
    """Submit the first task of the local-slice handoff, alone, optionally altered."""
    repo = init_repo(tmp_path / "project")

    def submit(
        acceptance: Callable[[dict[str, Any]], None] | None = None,
        manifest: Callable[[dict[str, Any]], None] | None = None,
        unfunded: bool = False,
    ) -> str:
        def first_task(run: dict[str, Any]) -> None:
            run["tasks"] = run["tasks"][:1]
            run["execution"]["max_semantic_attempts_per_task"] = 1
            if manifest is not None:
                manifest(run)

        def only_its_check(checks: dict[str, Any]) -> None:
            checks["checks"] = checks["checks"][:1]
            if acceptance is not None:
                acceptance(checks)

        return submit_local_slice(
            repo, store, first_task, only_its_check, datetime.now(UTC), unfunded=unfunded
        )

    return submit


@pytest.fixture(scope="session")
def docker_image() -> str:
    return sandbox_image()


@pytest.fixture(scope="module")
def manifest() -> RunManifest:
    return RunManifest.model_validate(load_yaml(MANIFEST.read_text(encoding="utf-8")))


@pytest.fixture
def task(manifest: RunManifest) -> Task:
    return manifest.tasks[0]


@pytest.fixture
def commit(tmp_path: Path) -> Callable[[Path, str], str]:
    return Workspace(tmp_path / "workspace", T0).commit_all


@pytest.fixture
def tree(tmp_path: Path, commit: Callable[[Path, str], str]) -> Path:
    path = tmp_path / "tree"
    (path / "src").mkdir(parents=True)
    (path / "src/api.txt").write_text("nothing yet\n")
    subprocess.run(["git", "init", "--quiet", str(path)], check=True)
    commit(path, "initial")
    return path


@pytest.fixture
def assignment(task: Task, tree: Path) -> Assignment:
    return Assignment(
        run_id="run-0001",
        task=task,
        route_policy=task.route_policy,
        rung=0,
        attempt_id=f"{task.id}-{next(_ATTEMPTS)}",
        number=1,
        base_commit="b" * 40,
        tree=tree,
        brief="Add the reach function notes.",
        feedback=(Feedback(attempt=1, check_id="api-has-reach", lines=("exited with status 1",)),),
    )


@pytest.fixture
def make_worker(
    gateway: Serving,
    manifest: RunManifest,
    commit: Callable[[Path, str], str],
    tmp_path: Path,
) -> Callable[..., SdkWorker]:
    def build(sandbox: Sandbox, **options: Any) -> SdkWorker:
        return SdkWorker(
            sandbox,
            gateway,
            commit,
            budget=manifest.budget,
            execution=manifest.execution,
            month_limit_usd=MONTH_LIMIT,
            evidence_dir=tmp_path / "evidence",
            clock=lambda: T0,
            **options,
        )

    return build
