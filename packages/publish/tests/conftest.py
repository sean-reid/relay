from collections.abc import Iterator

import pytest

from repo_fixture import isolated_git


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield
