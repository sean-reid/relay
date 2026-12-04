import hashlib
import json
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from idp_fixture import FakeIdp

from api_server import make_app, serve
from cloud_fixtures import cloud as cloud
from cloud_fixtures import cloud_environment as cloud_environment
from cloud_fixtures import cloud_settings as cloud_settings
from cloud_fixtures import dynamodb as dynamodb
from cloud_fixtures import dynamodb_endpoint as dynamodb_endpoint
from cloud_fixtures import evidence_bucket as evidence_bucket
from cloud_fixtures import s3 as s3
from cloud_fixtures import s3_endpoint as s3_endpoint
from cloud_fixtures import table as table
from relay_store.backend import Backend
from repo_fixture import Repo, isolated_git

REFERENCE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "finite-model-demo"


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture(autouse=True)
def auth_directory(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    directory = tmp_path / "auth"
    monkeypatch.setenv("RELAY_AUTH_DIR", str(directory))
    return directory


@pytest.fixture(autouse=True)
def env_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / "relay-config" / "env"
    monkeypatch.setenv("RELAY_ENV_FILE", str(path))
    return path


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    root = tmp_path / "project"
    root.mkdir()
    made = Repo(root)
    made.git("init", "--quiet")
    made.git("remote", "add", "origin", "git@github.com:OWNER/REPO.git")
    made.write("src/lib.rs", "pub fn reach() {}\n")
    made.write("README.md", "# demo\n")
    made.write(".gitignore", "target/\n")
    made.commit("initial")
    return made


@pytest.fixture
def handoff(repo: Repo) -> Path:
    directory = repo.root / ".relay" / "handoffs" / "demo"
    directory.mkdir(parents=True)
    for name in ("run.yaml", "acceptance.json"):
        shutil.copy(REFERENCE / name, directory / name)
    shutil.copytree(REFERENCE / "heldout", directory / "heldout")
    (directory / "brief.md").write_text("# Goal\n\nImplement the reachability API.\n")
    digest = hashlib.sha256((repo.root / "src/lib.rs").read_bytes()).hexdigest()
    context = {
        "schema_version": "1.0",
        "tasks": {"rust-implementation": [{"path": "src/lib.rs", "sha256": digest}]},
    }
    (directory / "context.json").write_text(json.dumps(context))
    decision = {"id": "api-shape", "summary": "Use an iterator API.", "status": "decided"}
    (directory / "decisions.jsonl").write_text(json.dumps(decision) + "\n")
    return directory


@pytest.fixture
def idp() -> Iterator[FakeIdp]:
    with FakeIdp() as server:
        yield server


@pytest.fixture
def api(cloud: Backend, idp: FakeIdp) -> Iterator[str]:
    """The real API over DynamoDB Local and the S3 server, trusting the local identity provider."""
    with serve(make_app(cloud, idp)) as url:
        yield url
