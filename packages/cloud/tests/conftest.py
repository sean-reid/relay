import dataclasses
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

from aws_sandbox import Sandbox, make_sandbox
from stand_in_world import ACCOUNT, Moto

REQUIRED = ("tofu", "node", "npm", "uv", "zip", "git")
DEAD_ENDPOINT = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    """No test in this package can read the real ~/.aws or reach a real endpoint."""
    for name in list(os.environ):
        if name.startswith(("AWS_", "RELAY_AWS")):
            monkeypatch.delenv(name)
    box = make_sandbox(tmp_path / "home", DEAD_ENDPOINT)
    for name, value in box.env.items():
        if name != "PATH":
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("AWS_ENDPOINT_URL", DEAD_ENDPOINT)
    return box


@pytest.fixture(scope="module")
def stand_in_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Moto]:
    moto = Moto(tmp_path_factory.mktemp("moto") / "server.log")
    yield moto
    moto.stop()


@pytest.fixture(autouse=True)
def _programs(request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("tofu") is None:
        return
    missing = [name for name in REQUIRED if shutil.which(name) is None]
    if missing:
        message = f"{', '.join(missing)} not installed, so the end-to-end tests cannot run"
        if os.environ.get("RELAY_REQUIRE_TOFU") == "1":
            pytest.fail(message)
        pytest.skip(message)


@pytest.fixture
def world(stand_in_server: Moto, sandbox: Sandbox) -> tuple[Moto, Sandbox]:
    """A reset stand-in with the owner's IAM user as the profile."""
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    box = dataclasses.replace(sandbox, endpoint=stand_in_server.endpoint)
    box.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    return stand_in_server, box


def account_arn(path: str) -> str:
    return f"arn:aws:iam::{ACCOUNT}:{path}"
