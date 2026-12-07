"""Setup for the GitHub App tests: a fake GitHub, the AWS stand-in's Parameter Store, a scripted
terminal and a browser."""

from collections.abc import Iterator
from typing import Any

import pytest
from app_github import FakeGitHub
from browser_stand_in import Browser
from github_helpers import Terminal

from aws_sandbox import PROFILE, REGION, Sandbox
from relay_cloud import prompts
from relay_cloud.aws import Connection
from relay_cloud.github_host import GitHubHost
from relay_cloud.standin import StandIn
from stand_in_world import Moto


@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    fake = FakeGitHub()
    yield fake
    fake.stop()


@pytest.fixture
def host(github: FakeGitHub) -> GitHubHost:
    return GitHubHost(github.url, github.url)


@pytest.fixture
def ssm(world: tuple[Moto, Sandbox]) -> Any:
    moto, _ = world
    client = Connection(PROFILE, REGION, StandIn(moto.endpoint)).client("ssm", quick=True)
    client.put_parameter(Name="/relay/config/broker_repositories", Value=",", Type="String")
    return client


@pytest.fixture
def browser(github: FakeGitHub) -> Browser:
    return Browser(github.url)


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> Terminal:
    monkeypatch.setattr(prompts, "interactive", lambda: True)
    return Terminal()
