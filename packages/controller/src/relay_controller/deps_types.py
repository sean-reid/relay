"""What every ecosystem's dependency install shares: its description, its result and its errors."""

import hashlib
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn, Protocol


class DependencyError(Exception):
    """The committed lock cannot be used: the author's to fix, never a retry."""


class DependencyOutageError(Exception):
    """The registry, the network, or the machine was away or too slow: a retry may succeed.
    `network` says the registry or the connection to it is at fault, and `hosts` is set by the
    caller that knows which registry was asked."""

    hosts: tuple[str, ...] = ()

    def __init__(self, message: str = "", *, network: bool = False) -> None:
        super().__init__(message)
        self.network = network

    def notice(self) -> str:
        """What the owner is told, in plain words and with no detail that varies."""
        if self.network:
            where = " and ".join(self.hosts) or "the package registry"
            return f"the packages could not be downloaded from {where}; relay tries again"
        return (
            "the packages could not be installed because this machine was busy; relay tries again"
        )


class DependencyTimeoutError(DependencyOutageError):
    """A step of the install ran out of time."""


class DependencyLimitError(DependencyTimeoutError):
    """A step of the install was killed by a memory limit this machine had lowered. It is counted
    with the timeouts, so the same install is given up after the same number of tries."""

    def notice(self) -> str:
        return f"the packages could not be installed: {self}; relay tries again"


def guarded[T](what: str, call: Callable[[], T]) -> T:
    """`call()`, with any exception an ecosystem's code was not written to raise turned into a
    DependencyError that names `what`; the exception's type and text go to the log."""
    try:
        return call()
    except (DependencyError, DependencyOutageError):
        raise
    except Exception as error:
        print(f"relay: reading {what} raised {type(error).__name__}: {error}", file=sys.stderr)
        raise DependencyError(f"{what} could not be read") from error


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
    """A container to run: its command, the files it reads (mounted read-only under /relay/in,
    executable when named in `executable`), and the variables it sees. A file here is how an
    ecosystem brings a program of its own that gets only the validated list."""

    argv: tuple[str, ...]
    files: Mapping[str, bytes] = field(default_factory=dict)
    env: Mapping[str, str] = field(default_factory=dict)
    executable: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Chosen:
    """The inputs of a lock found in the source commit: `export` turns them into a list with no
    network, or `text` already is the list. `lock` is what the list is checked against."""

    kind: str
    export: Step | None = None
    text: str | None = None
    lock: bytes | None = None


class Source(Protocol):
    """The pinned source commit, as an ecosystem may ask about it."""

    def read(self, path: str) -> bytes | None:
        """The bytes of the regular file at `path`, or None when the commit has none."""
        ...

    def committed(self, path: str) -> bool:
        """Whether the commit has a file or directory at `path`."""
        ...

    def paths(self) -> Sequence[str]:
        """The tracked paths of the commit, names only, at most MAX_TRACKED of them."""
        ...

    def tree(self, path: str) -> str | None:
        """The object id of the directory at `path`, or None when the commit has none."""
        ...


@dataclass(frozen=True)
class FetchContext:
    """What a failed fetch's reader is told: the requests the proxy refused, the platform, the
    hosts allowed, the fetch's variables, and a way to run one more step in the fetch network."""

    refused: list[str]
    platform: str
    hosts: tuple[str, ...]
    env: Mapping[str, str]
    probe: Callable[[Step], str]


@dataclass(frozen=True)
class Companion:
    """A second install that follows the first in the same environment, decided by what the first
    left: `inputs` reads the first install's tree under the platform and gives what to install,
    with the files that decide it for the cache key, or None when there is nothing to add.
    `ecosystem` makes the companion's ecosystem for the cache root."""

    ecosystem: Callable[[Path], "Ecosystem"]
    inputs: Callable[[Chosen, Path, str], tuple[Chosen, Mapping[str, bytes]] | None]


@dataclass(frozen=True)
class Ecosystem:
    """One ecosystem's whole part: the files it reads from the source commit, the hosts it may
    reach, how a list is made, fetched, checked and installed, how its failures read, and what a
    sandbox gets.

    `more` names files to read once the first ones are known and the tracked paths can be asked for
    (at most MAX_MORE paths, named in `more_what` when there are too many), and
    `choose` may return None to let a committed copy win. `verify` checks what was fetched against
    the lock on the host, over the whole download folder, and returns how many files came for this
    platform: it must account for every file, accept nothing extra and no links, and never unpack
    an archive to disk. A relay-owned fetch program ends with FETCH_REFUSED and a line starting
    `relay-fetch: refused` for an author's error, or FETCH_OUTAGE for an outage; otherwise
    `fetch_failed` reads the output. An ecosystem's `variables` replace the environment's own of the
    same name while an install is mounted. `fetch_failed` and
    `install_failed` raise DependencyError or DependencyOutageError from a container's output, and
    `oversize` words the size message. `setup` replaces the environment's setup while an install is
    mounted; None keeps it. A file of the second round that cannot be read counts as absent when `more_optional`.
    A file in `optional` that is a link, a directory or too large to read
    counts as absent, and `why_not` says in one line why a lock that was found is not used.

    `locks` are the names of the files read that are locks, and `copies` the names of directories
    that, when committed, are used as they are. They are what a run records of its dependencies
    besides the list; a manifest edit that leaves the list alone changes nothing recorded.
    `reuse` is called with the empty download folder before the fetch, to put there what an
    earlier build kept, and `accept` with the download once its install has worked.
    A `companion` is installed after this ecosystem's install, into its own cache entry."""

    name: str
    environments: frozenset[str]
    reads: tuple[str, ...]
    hosts: tuple[str, ...]
    mount: str
    path_dirs: tuple[str, ...]
    variables: Mapping[str, str]
    choose: Callable[[Mapping[str, bytes], Callable[[str], bool]], Chosen | None]
    resolve: Callable[[Chosen, str], Resolved]
    fetch: Callable[[Resolved], Step]
    install: Callable[[Resolved], Step]
    verify: Callable[[Resolved, Path], int]
    fetch_failed: Callable[[str, FetchContext], NoReturn]
    install_failed: Callable[[str], NoReturn]
    oversize: Callable[[Path, int], str]
    note: str
    more: Callable[[Mapping[str, bytes], Callable[[], Sequence[str]]], tuple[str, ...]] = (
        lambda found, tracked: ()
    )
    setup: tuple[str, ...] | None = None
    optional: tuple[str, ...] = ()
    more_what: str = "more files"
    more_optional: bool = False
    why_not: Callable[[Mapping[str, bytes], Callable[[str], bool]], str] = lambda files, committed: (
        ""
    )
    locks: tuple[str, ...] = ()
    copies: tuple[str, ...] = ()
    companion: Companion | None = None
    accept: Callable[[Resolved, Path], None] | None = None
    reuse: Callable[[Resolved, Path], None] | None = None


@dataclass(frozen=True)
class Installed:
    """A finished install a sandbox can mount: where it is on the host, and what it says.
    `dependency_digest` is what a run records of it, and what carry compares."""

    ecosystem: Ecosystem
    key: str
    digest: str
    count: int
    path: Path
    dependency_digest: str
    also: tuple["Installed", ...] = ()

    def line(self) -> str:
        return f"relay: dependencies key={self.key} list={self.digest} packages={self.count}"

    def lines(self) -> str:
        return "".join(f"{each.line()}\n" for each in (self, *self.also))


NO_DEPENDENCIES = hashlib.sha256(b"").hexdigest()


class Installs(dict[str, Installed]):
    """The installs of a run by environment. `kept` holds, for each environment whose lock or
    committed copy is used as it is, the digest of what it was left with."""

    def __init__(self, found: Mapping[str, Installed] | None = None) -> None:
        super().__init__(found or {})
        self.kept: dict[str, str] = {}


Prepare = Callable[[Source, Iterable[str]], AbstractContextManager[dict[str, Installed]]]
FETCH_REFUSED = 3
FETCH_OUTAGE = 4
MAX_MORE = 256
MAX_READ_BYTES = 32 << 20
MAX_TRACKED = 200_000


def refused(error: DependencyError) -> str:
    """The sentence a run and `prove` both give for a lock that cannot be used."""
    return f"dependencies cannot be installed: {error}"
