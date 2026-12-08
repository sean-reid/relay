import dataclasses
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from aws_sandbox import Sandbox, make_sandbox
from stand_in_world import ACCOUNT, Moto, end_open_terminals, require_programs

REQUIRED = ("tofu", "node", "npm", "uv", "zip", "git")
DEAD_ENDPOINT = "http://127.0.0.1:9"


def _isolate(monkeypatch: pytest.MonkeyPatch, home: Path) -> Sandbox:
    for name in list(os.environ):
        if name.startswith(("AWS_", "RELAY_AWS")):
            monkeypatch.delenv(name)
    box = make_sandbox(home, DEAD_ENDPOINT)
    for name, value in box.env.items():
        if name != "PATH":
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("AWS_ENDPOINT_URL", DEAD_ENDPOINT)
    return box


@pytest.fixture(autouse=True, scope="module")
def _module_sandbox(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Module-scoped fixtures run before any test's own, so they get the same protection."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        _isolate(monkeypatch, tmp_path_factory.mktemp("module") / "home")
        yield


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Sandbox:
    """No test in this package can read the real ~/.aws or reach a real endpoint."""
    return _isolate(monkeypatch, tmp_path / "home")


@pytest.fixture(scope="module")
def stand_in_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Moto]:
    folder = tmp_path_factory.mktemp("moto")
    moto = Moto(folder / "server.log", folder)
    yield moto
    moto.stop()


@pytest.fixture(autouse=True)
def _no_command_left_running() -> Iterator[None]:
    """A test that fails or gives up does not leave `up` or OpenTofu running behind it."""
    yield
    end_open_terminals()


@pytest.fixture(autouse=True)
def _programs(request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("tofu") is None:
        return
    require_programs()


@pytest.fixture
def world(stand_in_server: Moto, sandbox: Sandbox) -> tuple[Moto, Sandbox]:
    """A reset stand-in with the owner's IAM user as the profile."""
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    box = dataclasses.replace(sandbox, endpoint=stand_in_server.endpoint)
    box.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    box.env["RELAY_TEST_REUSE_BUILD"] = "1"
    return stand_in_server, box


def account_arn(path: str) -> str:
    return f"arn:aws:iam::{ACCOUNT}:{path}"
