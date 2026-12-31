"""Dependencies installed from the lock a source commit holds, kept in a cache on this machine.

`Dependencies.prepare` is asked once per run, with a reader of the pinned source commit and the
environments the run uses. It returns the installs to mount, one per environment whose
ecosystem found a lock, and holds each in use until the block ends.
"""

import contextlib
import hashlib
import json
import posixpath
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path
from typing import Any

from relay_controller.container import DockerSandbox
from relay_controller.deps_build import Builder
from relay_controller.deps_cache import FORMAT, TREE, Cache
from relay_controller.deps_go import GO
from relay_controller.deps_node import NODE, NODE_BROWSER
from relay_controller.deps_proxy import Egress
from relay_controller.deps_python import PYTHON
from relay_controller.deps_rust import RUST
from relay_controller.deps_tofu import TOFU
from relay_controller.deps_types import (
    MAX_MORE,
    MAX_READ_BYTES,
    Chosen,
    DependencyError,
    DependencyOutageError,
    DependencyTimeoutError,
    Ecosystem,
    Installed,
    Installs,
    Prepare,
    Resolved,
    Source,
    Step,
    guarded,
)
from relay_controller.dockerio import SandboxError, docker
from relay_controller.environments import Sandboxes
from relay_controller.sandbox_memory import MEMORY_KILLED
from relay_controller.scratch_watch import DiskShortError

__all__ = ["Dependencies", "DependencyError", "DependencyOutageError", "Installed"]

ECOSYSTEMS = (PYTHON, NODE, NODE_BROWSER, GO, RUST, TOFU)
CACHE_BYTES = 4 << 30
TIMEOUT_LIMIT = 3
WORKER_PLATFORM = "linux/aarch64"
ARCHITECTURES = {"arm64": "aarch64", "amd64": "x86_64"}


def safe_path(path: str) -> bool:
    """Whether `path` names a file inside the commit: relative, no `..`, no option-like start."""
    parts = path.split("/")
    return (
        bool(path)
        and not path.startswith(("/", "-"))
        and "\0" not in path
        and "\\" not in path
        and all(part not in ("", ".", "..", ".git") for part in parts)
    )


def read_files(ecosystem: Ecosystem, source: Source) -> dict[str, bytes]:
    """The files of the first round, then those `more` names after seeing them, at most MAX_MORE.
    A file in the ecosystem's `optional` that cannot be read counts as absent."""
    found: dict[str, bytes] = {}
    for path in ecosystem.reads:
        try:
            data = source.read(path)
        except DependencyError:
            if path in ecosystem.optional:
                continue
            raise
        if data is not None:
            found[path] = data
    asked = guarded(", ".join(found) or ecosystem.name, lambda: ecosystem.more(found, source.paths))
    wanted = [p for p in dict.fromkeys(asked) if p not in found]
    if len(wanted) > MAX_MORE:
        raise DependencyError(
            f"the lock names {len(wanted)} {ecosystem.more_what} to read; the limit is {MAX_MORE}"
        )
    total = sum(map(len, found.values()))
    for path in wanted:
        if not safe_path(path):
            raise DependencyError(f"{path!r} is not a path inside the source commit")
        try:
            data = source.read(path)
        except DependencyError:
            if ecosystem.more_optional:
                continue
            raise
        if data is not None:
            found[path] = data
            total += len(data)
            if total > MAX_READ_BYTES:
                biggest = sorted(found, key=lambda name: -len(found[name]))[:3]
                raise DependencyError(
                    f"the {ecosystem.more_what} come to {total / 1e6:.0f} MB, over the "
                    f"{MAX_READ_BYTES >> 20} MiB limit; the largest are {', '.join(biggest)}"
                )
    return found


def platform() -> str:
    """The platform this machine's Docker engine runs containers for, as `linux/aarch64`."""
    found = docker("info", "--format", "{{.Architecture}}").strip()
    return f"linux/{ARCHITECTURES.get(found, found)}"


def _step(step: Step, *, files: bool) -> list[object]:
    found: list[object] = [list(step.argv), sorted(step.env.items()), sorted(step.executable)]
    if files:
        found.append(sorted((n, hashlib.sha256(d).hexdigest()) for n, d in step.files.items()))
    return found


def how_made(ecosystem: Ecosystem, chosen: Chosen) -> list[object]:
    """What decides how an install comes out besides what it installs: the commands, variables and
    program files of the steps, run for an empty list, and the setup, mount, path and variables
    the ecosystem gives a sandbox. A change to any of them is a new key."""
    empty = Resolved("", frozenset(), hashlib.sha256(b"").hexdigest())
    steps = [
        _step(ecosystem.fetch(empty), files=True),
        _step(ecosystem.install(empty), files=True),
        [] if chosen.export is None else _step(chosen.export, files=False),
    ]
    return [
        steps,
        ecosystem.setup,
        ecosystem.mount,
        list(ecosystem.path_dirs),
        sorted(ecosystem.variables.items()),
    ]


def lock_hashes(files: Mapping[str, bytes]) -> list[tuple[str, str]]:
    return sorted((name, hashlib.sha256(data).hexdigest()) for name, data in files.items())


def _locks(ecosystem: Ecosystem, files: Mapping[str, bytes]) -> dict[str, bytes]:
    return {
        name: data for name, data in files.items() if posixpath.basename(name) in ecosystem.locks
    }


def install_digest(ecosystem: Ecosystem, files: Mapping[str, bytes], listed: str) -> str:
    """What an install is, apart from the machine it was made on: the ecosystem, each lock file's
    name and content, and the digest of the list they resolve to, which is where a manifest's
    part shows. The image and the platform are not in it."""
    parts = [ecosystem.name, lock_hashes(_locks(ecosystem, files)), listed]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def kept_digest(ecosystem: Ecosystem, files: Mapping[str, bytes], source: Source) -> str | None:
    """The digest of what an environment is left with when no install is made: the lock files
    found and the object id of each committed copy that is used as it is. None when there are
    neither."""
    held: set[str] = set()
    if ecosystem.copies:
        for path in source.paths():
            parts = path.split("/")[:-1]
            held |= {
                "/".join(parts[: i + 1]) for i, part in enumerate(parts) if part in ecosystem.copies
            }
    trees = sorted(
        (name, source.tree(name))
        for name in held
        if not any(name.startswith(f"{other}/") for other in held)
    )
    locks = _locks(ecosystem, files)
    if not locks and not trees:
        return None
    return install_digest(ecosystem, locks, hashlib.sha256(json.dumps(trees).encode()).hexdigest())


def cache_key(
    ecosystem: Ecosystem,
    environment: str,
    image: str,
    where: str,
    files: Mapping[str, bytes],
    chosen: Chosen,
) -> str:
    """A hash over the format, the ecosystem, the environment, the image's content id, the
    platform, each lock file's name and content, and how the install is made."""
    parts = [
        FORMAT,
        ecosystem.name,
        environment,
        image,
        where,
        lock_hashes(files),
        guarded(ecosystem.name, lambda: how_made(ecosystem, chosen)),
    ]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Dependencies:
    def __init__(
        self,
        root: Path,
        ecosystems: Iterable[Ecosystem] = ECOSYSTEMS,
        egress: Mapping[str, Egress] | None = None,
        max_bytes: int = CACHE_BYTES,
        say: Callable[[str], None] = lambda text: None,
    ) -> None:
        self.say = say
        self.cache = Cache(root, max_bytes)
        self._ecosystems = tuple(ecosystems)
        self._egress = dict(egress or {})

    @contextlib.contextmanager
    def prepare(
        self,
        sandboxes: Sandboxes,
        source: Source,
        environments: Iterable[str],
    ) -> Iterator[Installs]:
        """The install for each environment of `environments` whose ecosystem finds a lock among
        the files `source` holds.

        Raises DependencyError for a lock that cannot be used, and DependencyOutageError when
        the registry, the network or the machine was away."""
        wanted = set(environments)
        found = Installs()
        with contextlib.ExitStack() as stack:
            for ecosystem in self._ecosystems:
                found |= self._ecosystem(stack, sandboxes, ecosystem, source, wanted, found.kept)
            self.cache.prune(frozenset(each.key for i in found.values() for each in (i, *i.also)))
            yield found

    def _ecosystem(
        self,
        stack: contextlib.ExitStack,
        sandboxes: Sandboxes,
        ecosystem: Ecosystem,
        source: Source,
        wanted: set[str],
        kept: dict[str, str],
    ) -> dict[str, Installed]:
        names = sorted(ecosystem.environments & wanted)
        if not names:
            return {}
        files = read_files(ecosystem, source)
        what = ", ".join(files) or ecosystem.name
        chosen = guarded(what, lambda: ecosystem.choose(files, source.committed))
        if chosen is None:
            if why := guarded(what, lambda: ecosystem.why_not(files, source.committed)):
                self.say(why)
            if (left := guarded(what, lambda: kept_digest(ecosystem, files, source))) is not None:
                kept |= dict.fromkeys(names, left)
            return {}
        found: dict[str, Installed] = {}
        for name in names:
            got = self._one(stack, sandboxes.get(name), ecosystem, name, files, chosen)
            if got is not None:
                found[name] = got
        return found

    @staticmethod
    def _given_up(last: str, count: int) -> str:
        verb = "hit the memory limit" if MEMORY_KILLED in last else "timed out"
        return (
            f"{last}; the same install has {verb} {count} times in a row, so it will not be "
            "tried again until the lock changes"
        )

    def _one(
        self,
        stack: contextlib.ExitStack,
        sandbox: DockerSandbox,
        ecosystem: Ecosystem,
        environment: str,
        files: Mapping[str, bytes],
        chosen: Chosen,
    ) -> Installed | None:
        image = sandbox.image_id()
        if image is None:
            raise DependencyOutageError("the image of the environment has no id yet")
        try:
            where = platform()
        except SandboxError as error:
            raise DependencyOutageError(str(error)) from error
        key = cache_key(ecosystem, environment, image, where, files, chosen)
        manifest = self._acquire(stack, sandbox, ecosystem, key, chosen, files, where)
        if manifest.get("empty"):
            return None
        tree = self.cache.entry(key) / TREE
        digest = install_digest(ecosystem, files, manifest["digest"])
        also = self._companion(stack, sandbox, ecosystem, environment, image, where, chosen, tree)
        if also:
            digest = hashlib.sha256(
                json.dumps([digest, [each.dependency_digest for each in also]]).encode()
            ).hexdigest()
        return Installed(
            ecosystem, key, manifest["digest"], manifest["count"], tree, digest, also=also
        )

    def _acquire(
        self,
        stack: contextlib.ExitStack,
        sandbox: DockerSandbox,
        ecosystem: Ecosystem,
        key: str,
        chosen: Chosen,
        files: Mapping[str, bytes],
        where: str,
    ) -> dict[str, Any]:
        """The manifest of the entry for `key`, built when there is none; a build that fails is
        counted and worded as `_one` has always done."""
        builder = Builder(sandbox, ecosystem, self._egress.get(ecosystem.name), where, tuple(files))
        count, last = self.cache.timeouts(key)
        if count >= TIMEOUT_LIMIT:
            raise DependencyError(self._given_up(last, count))
        try:
            manifest = self.cache.acquire(stack, key, lambda work: builder.build(chosen, work))
        except DependencyTimeoutError as error:
            error.hosts = ecosystem.hosts
            count = self.cache.timed_out(key, str(error))
            if count >= TIMEOUT_LIMIT:
                raise DependencyError(self._given_up(str(error), count)) from error
            raise
        except DependencyOutageError as error:
            if not isinstance(error.__cause__, DiskShortError):
                error.hosts = ecosystem.hosts
            raise
        except DependencyError as error:
            note = (
                ""
                if where == WORKER_PLATFORM
                else (f" (checked here for {where}; workers run {WORKER_PLATFORM})")
            )
            raise DependencyError(f"{error}{note}") from error
        self.cache.succeeded(key)
        return manifest

    def _companion(
        self,
        stack: contextlib.ExitStack,
        sandbox: DockerSandbox,
        ecosystem: Ecosystem,
        environment: str,
        image: str,
        where: str,
        chosen: Chosen,
        tree: Path,
    ) -> tuple[Installed, ...]:
        """The install that follows `ecosystem`'s, made from what that one left in `tree`."""
        if ecosystem.companion is None:
            return ()
        made = guarded(
            ecosystem.name,
            lambda: ecosystem.companion.inputs(chosen, tree, where),  # type: ignore[union-attr]
        )
        if made is None:
            return ()
        inner, files = made
        second = ecosystem.companion.ecosystem(self.cache.root)
        key = cache_key(second, environment, image, where, files, inner)
        manifest = self._acquire(stack, sandbox, second, key, inner, files, where)
        if manifest.get("empty"):
            return ()
        return (
            Installed(
                second,
                key,
                manifest["digest"],
                manifest["count"],
                self.cache.entry(key) / TREE,
                install_digest(second, files, manifest["digest"]),
            ),
        )


def prepare_for(
    root: Path, sandboxes: Sandboxes, say: Callable[[str], None] = lambda text: None
) -> Prepare:
    """What a worker hands the controller: the dependencies cached under `root`, installed
    through `sandboxes`. `say` hears one line for each lock that was found and is not used."""
    found = Dependencies(root / "dependencies", say=say)
    return lambda source, environments: found.prepare(sandboxes, source, environments)
