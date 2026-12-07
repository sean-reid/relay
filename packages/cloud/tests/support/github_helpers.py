"""What the GitHub App tests share: a scripted terminal, a Parameter Store reader, a write that
fails and a key file."""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from botocore.exceptions import ClientError

from relay_cloud import github_params


class Terminal:
    """Answers the questions in order and keeps what was asked."""

    def __init__(self) -> None:
        self.answers: list[str] = []
        self.asked: list[str] = []

    def __call__(self, label: str) -> str:
        self.asked.append(label)
        return self.answers.pop(0) if self.answers else ""


def stored(ssm: Any) -> tuple[str, str] | None:
    key, anything = github_params.read(ssm)
    if key is None:
        assert not anything
        return None
    return key.app_id, key.pem.decode()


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
