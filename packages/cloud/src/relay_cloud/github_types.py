"""What `set_up` takes and returns, and what it talks through."""

import os
import webbrowser
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from relay_cloud.github_host import GitHubHost
from relay_domain.commandline import from_checkout

COMMAND = from_checkout("cloud up")
AGAIN = COMMAND
_again: ContextVar[str] = ContextVar("again", default=COMMAND)


def again() -> str:
    """The command the owner is told to run again: `up`, or the one that is running."""
    return _again.get()


@contextmanager
def telling(command: str) -> Iterator[None]:
    token = _again.set(command)
    try:
        yield
    finally:
        _again.reset(token)


SSH_VARIABLES = ("SSH_CONNECTION", "SSH_TTY", "SSH_CLIENT")

Status = Literal[
    "ready",
    "not_listed",
    "not_installed",
    "permissions_missing",
    "skipped",
    "key_rejected",
    "key_lost",
    "clock_skewed",
    "unchecked",
]


@dataclass(frozen=True)
class Request:
    """What the command line already answered. None means ask."""

    choice: str | None = None
    organization: str | None = None
    personal: bool = False
    name: str | None = None
    app_id: str | None = None
    key_file: Path | None = None
    replace: bool = False
    wanted: tuple[str, ...] = ()
    allow: str | None = None
    key_pem: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Outcome:
    """`repositories` are the ones in both the installation and relay's list, the only ones
    relay can open pull requests in."""

    status: Status
    name: str = ""
    accounts: tuple[str, ...] = ()
    repositories: tuple[str, ...] = ()
    unlisted: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    changed: bool = False


@dataclass
class Tools:
    """What the flow talks through. The defaults are real; a test replaces them."""

    host: GitHubHost = field(default_factory=GitHubHost)
    read: Callable[[str], str] = input
    opener: Callable[[str], bool] | None = None
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    callback_seconds: float = 900
    install_seconds: float = 600
    poll_seconds: float = 3
    sleep: Callable[[float], None] | None = None
    monotonic: Callable[[], float] | None = None
    wall: Callable[[], float] | None = None

    def open(self, url: str) -> bool:
        if self.opener is not None:
            return self.opener(url)
        if any(self.environ.get(name) for name in SSH_VARIABLES):
            return False
        try:
            return bool(webbrowser.open(url))
        except webbrowser.Error:
            return False
