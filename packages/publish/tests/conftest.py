from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fake_github import APP_ID, FakeGitHub, ManualClock, private_pem

from relay_publish.appconfig import AppConfig
from repo_fixture import isolated_git


@pytest.fixture(autouse=True)
def git_isolation(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    with isolated_git(tmp_path_factory.mktemp("home")):
        yield


@pytest.fixture(scope="session")
def app_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def github(app_key: rsa.RSAPrivateKey) -> Iterator[FakeGitHub]:
    fake = FakeGitHub(app_key, ManualClock())
    fake.installed.add("sean-reid/relay")
    fake.start()
    yield fake
    fake.stop()


@pytest.fixture
def config(github: FakeGitHub, tmp_path: Path) -> AppConfig:
    key = tmp_path / "app.pem"
    key.write_bytes(private_pem(github.key))
    key.chmod(0o600)
    return AppConfig(APP_ID, key, github.url)
