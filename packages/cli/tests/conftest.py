import hashlib
import json
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from repo_fixture import Repo

REFERENCE = Path(__file__).parents[3] / "fixtures" / "handoffs" / "finite-model-demo"


@pytest.fixture(autouse=True)
def isolated_git(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Give the temporary repositories their own identity and no user or system config."""
    home = tmp_path_factory.mktemp("home")
    saved = dict(os.environ)
    os.environ.update(
        HOME=str(home),
        GIT_CONFIG_GLOBAL=str(home / "gitconfig"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_COUNT="4",
        GIT_CONFIG_KEY_0="user.name",
        GIT_CONFIG_VALUE_0="Fixture Author",
        GIT_CONFIG_KEY_1="user.email",
        GIT_CONFIG_VALUE_1="fixture@example.invalid",
        GIT_CONFIG_KEY_2="init.defaultBranch",
        GIT_CONFIG_VALUE_2="main",
        GIT_CONFIG_KEY_3="protocol.file.allow",
        GIT_CONFIG_VALUE_3="always",
    )
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    root = tmp_path / "project"
    root.mkdir()
    made = Repo(root)
    made.git("init", "--quiet")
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
