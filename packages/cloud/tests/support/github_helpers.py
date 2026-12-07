"""What the GitHub App tests share: a scripted terminal, a Parameter Store reader, a write that
fails and a key file."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from app_github import FakeGitHub
from botocore.exceptions import ClientError
from browser_stand_in import Browser

from relay_cloud import github_params
from relay_cloud.github_host import GitHubHost
from relay_cloud.github_types import Request, Tools


class Terminal:
    """Answers the questions in order and keeps what was asked."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.asked: list[str] = []

    def __call__(self, label: str) -> str:
        self.asked.append(label)
        return self.answers.pop(0) if self.answers else ""


def stored(ssm: Any) -> tuple[str, str] | None:
    held = github_params.read(ssm)
    if held.key is None:
        assert not held.anything
        return None
    return held.key.app_id, held.key.pem.decode()


class FailingPuts:
    """The real client, except that a write to one of `names` fails. The first failure is the
    only one unless `hard` is set, so a put back can work while the first write did not."""

    def __init__(self, real: Any, names: set[str], *, hard: bool = False) -> None:
        self._real = real
        self._names = names
        self._hard = hard
        self._failed = False
        self.writes: list[str] = []

    def put_parameter(self, **kwargs: Any) -> Any:
        name = kwargs["Name"]
        self.writes.append(name)
        if name in self._names and (not self._failed or self._hard):
            self._failed = True
            raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutParameter")
        return self._real.put_parameter(**kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class BrokenWrites:
    """The real client for everything but writes, which fail after `before` has run."""

    def __init__(self, real: Any, before: Callable[[], None] | None = None) -> None:
        self._real = real
        self._before = before

    def put_parameter(self, **_: Any) -> None:
        if self._before:
            self._before()
        raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "PutParameter")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def key_file(directory: Path, pem: str, mode: int = 0o600) -> Path:
    path = directory / "app.pem"
    path.write_text(pem)
    os.chmod(path, mode)
    return path


def req(**given: Any) -> Request:
    """A request that allows every installed repository unless the test says otherwise."""
    given.setdefault("allow", "all")
    return Request(**given)


REPOS = ["owner/one", "owner/two"]


def tools_for(host: GitHubHost, browser: Browser, terminal: Terminal, **more: Any) -> Tools:
    options: dict[str, Any] = {
        "opener": browser.open,
        "read": terminal,
        "environ": {},
        "poll_seconds": 0.05,
        "callback_seconds": 20,
        "install_seconds": 10,
    }
    options.update(more)
    return Tools(host=host, **options)


def install_on_open(github: FakeGitHub, browser: Browser, repos: list[str] | None = None) -> None:
    names = REPOS if repos is None else repos
    browser.installs = lambda: github.install(list(github.apps.values())[-1], "owner", names)
