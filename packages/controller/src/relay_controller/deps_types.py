"""What every ecosystem's dependency install shares: its description, its result and its errors."""

from collections.abc import Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path


class DependencyError(Exception):
    """The committed lock cannot be used: the author's to fix, never a retry."""


class DependencyOutageError(Exception):
    """The registry, the network, or the machine was away or too slow: a retry may succeed."""


@dataclass(frozen=True)
class Resolved:
    """The hashed list of what to install: the text, its package names, and its sha256."""

    text: str
    names: frozenset[str]
    digest: str

    @property
    def count(self) -> int:
        return len(self.names)


@dataclass(frozen=True)
class Step:
    """A container to run: its command, the files it reads, and the variables it sees."""

    argv: tuple[str, ...]
    files: Mapping[str, bytes] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Chosen:
    """The inputs of a lock found in the source commit: `export` turns them into a list with no
    network, or `text` already is the list. `lock` is what the list is checked against."""

    kind: str
    export: Step | None = None
    text: str | None = None
    lock: bytes | None = None


@dataclass(frozen=True)
class Ecosystem:
    """One ecosystem's whole part: the files it reads from the source commit, the hosts it may
    reach, how a list is made, fetched and installed, and what a sandbox gets."""

    name: str
    environments: frozenset[str]
    reads: tuple[str, ...]
    hosts: tuple[str, ...]
    mount: str
    path_dirs: tuple[str, ...]
    variables: Mapping[str, str]
    choose: Callable[[Mapping[str, bytes]], Chosen | None]
    resolve: Callable[[Chosen, str], Resolved]
    fetch: Callable[[Resolved], Step]
    install: Callable[[Resolved], Step]
    note: str


@dataclass(frozen=True)
class Installed:
    """A finished install a sandbox can mount: where it is on the host, and what it says."""

    ecosystem: Ecosystem
    key: str
    digest: str
    count: int
    path: Path

    def line(self) -> str:
        return f"relay: dependencies key={self.key} list={self.digest} packages={self.count}"


Prepare = Callable[
    [Callable[[str], bytes | None], Iterable[str]], AbstractContextManager[dict[str, Installed]]
]


def refused(error: DependencyError) -> str:
    """The sentence a run and `prove` both give for a lock that cannot be used."""
    return f"dependencies cannot be installed: {error}"
