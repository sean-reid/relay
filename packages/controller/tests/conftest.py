from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from slice_support import Submit, submit_local_slice

from relay_store.local import LocalStore
from repo_fixture import Repo, isolated_git

T0 = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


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
    return lambda manifest=None, acceptance=None: submit_local_slice(
        repo, store, manifest, acceptance
    )
