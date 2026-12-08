import dataclasses
import os
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from app_github import FakeGitHub
from stand_in_state import STANDARD, Standard, build_once, digest, snapshot, without_key

from aws_sandbox import PROVIDER_KEY, REGION, Sandbox, make_sandbox
from stand_in_world import (
    ACCOUNT,
    Moto,
    Terminal,
    end_open_terminals,
    require_programs,
)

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


@pytest.fixture(autouse=True, scope="session")
def _session_sandbox(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """The stand-in server and the shared install are made before any module's own fixtures."""
    with pytest.MonkeyPatch.context() as monkeypatch:
        _isolate(monkeypatch, tmp_path_factory.mktemp("session") / "home")
        yield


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


@pytest.fixture(scope="session")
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
    build_once()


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


KEY_PARAMETER = "/relay/secrets/provider-api-key"
STANDARD_ARGS = [
    "--profile",
    "stand-in",
    "--region",
    REGION,
    "--email",
    "owner@example.com",
    "--month-limit-usd",
    "5",
]


def _shims(folder: Path, records: Path) -> Path:
    """Stand-ins for the programs `up` starts, which write their arguments and environment to a
    file and then run the real program."""
    folder.mkdir()
    records.mkdir()
    for name in ("git", "tofu", "node", "npm", "uv", "zip"):
        real = shutil.which(name)
        assert real
        shim = folder / name
        shim.write_text(
            f'#!/bin/bash\n{{ echo "ARGS: $*"; env; }} >"{records}/{name}.$$"\nexec "{real}" "$@"\n'
        )
        shim.chmod(0o755)
    return folder


@pytest.fixture(scope="session")
def standard(stand_in_server: Moto, tmp_path_factory: pytest.TempPathFactory) -> Standard:
    """The first install of a session builds the packages itself, which is the command's own
    build, answers the key's hidden prompt, and starts every program through a shim that records
    its environment. Runs after it reuse the build."""
    require_programs()
    shared_build = os.environ.get("RELAY_TEST_SHARED_BUILD") == "1"
    if shared_build:
        build_once()
    stand_in_server.reset()
    iam = stand_in_server.client("iam")
    iam.create_user(UserName="owner")
    key = iam.create_access_key(UserName="owner")["AccessKey"]
    home = tmp_path_factory.mktemp("standard") / "home"
    sandbox = make_sandbox(home, stand_in_server.endpoint)
    sandbox.use_keys(key["AccessKeyId"], key["SecretAccessKey"])
    sandbox.env["RELAY_TEST_BEAT_POLL"] = "1"
    if shared_build:
        sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    records = tmp_path_factory.mktemp("records") / "first"
    shims = _shims(tmp_path_factory.mktemp("shims") / "bin", records)
    plain = sandbox.env["PATH"]
    sandbox.env["PATH"] = f"{shims}:{plain}"
    stand_in_server.beats = False
    terminal = Terminal(without_key(sandbox), STANDARD_ARGS)
    terminal.wait_for("Model provider API key (hidden)")
    terminal.send(PROVIDER_KEY)
    terminal.wait_for("Type yes to go ahead")
    screen = terminal.output
    if os.environ.get("RELAY_TEST_BUILT_FLAG"):
        Path(os.environ["RELAY_TEST_BUILT_FLAG"]).touch()
    ssm = stand_in_server.client("ssm")
    with pytest.raises(ssm.exceptions.ParameterNotFound):
        ssm.get_parameter(Name=KEY_PARAMETER, WithDecryption=True)
    terminal.send("yes")
    terminal.wait_for("Waiting for the worker's first beat")
    terminal.wait_for("the machine is running; no beat yet")
    stand_in_server.beats = True
    first = terminal.finish()
    assert first.code == 0, first.output[-4000:]
    sandbox.env["PATH"] = plain
    sandbox.env["RELAY_TEST_REUSE_BUILD"] = "1"
    keep = tmp_path_factory.mktemp("standard-kept") / "home"
    snapshot(stand_in_server, home, STANDARD, keep)
    return Standard(stand_in_server, sandbox, first, screen, keep, digest(stand_in_server), records)


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    yield fake
    fake.stop()


@pytest.fixture
def restored(standard: Standard) -> Standard:
    """The shared install, put back as it was made."""
    standard.restore()
    return standard


def account_arn(path: str) -> str:
    return f"arn:aws:iam::{ACCOUNT}:{path}"
