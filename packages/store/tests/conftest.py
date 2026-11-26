from pathlib import Path

import pytest

from bundle_fixture import Bundle
from relay_store.local import LocalStore


@pytest.fixture
def store(tmp_path: Path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def bundle() -> Bundle:
    return Bundle()
