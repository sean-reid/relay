"""Dependencies installed from the lock a source commit holds, kept in a cache on this machine.

`Dependencies.prepare` is asked once per run, with a reader of the pinned source commit and the
environments the run uses. It returns the installs to mount, one per environment whose
ecosystem found a lock, and holds each in use until the block ends.
"""

import contextlib
import hashlib
import json
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

from relay_controller.container import DockerSandbox
from relay_controller.deps_build import Builder
from relay_controller.deps_cache import FORMAT, TREE, Cache
from relay_controller.deps_proxy import Egress
from relay_controller.deps_python import PYTHON
from relay_controller.deps_rust import RUST
from relay_controller.deps_types import (
    MAX_MORE,
    Chosen,
    DependencyError,
    DependencyOutageError,
    Ecosystem,
    Installed,
    Prepare,
    Source,
)
from relay_controller.dockerio import SandboxError, docker
from relay_controller.environments import Sandboxes

__all__ = ["Dependencies", "DependencyError", "DependencyOutageError", "Installed"]

CACHE_BYTES = 4 << 30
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
    """The files of the first round, then those `more` names after seeing them, at most MAX_MORE."""
    found = {n: d for n in ecosystem.reads if (d := source.read(n)) is not None}
    wanted = [p for p in dict.fromkeys(ecosystem.more(found, source.paths)) if p not in found]
    if len(wanted) > MAX_MORE:
        raise DependencyError(
            f"the lock names {len(wanted)} more files to read; the limit is {MAX_MORE}"
        )
    for path in wanted:
        if not safe_path(path):
            raise DependencyError(f"{path!r} is not a path inside the source commit")
        if (data := source.read(path)) is not None:
            found[path] = data
    return found


def platform() -> str:
    """The platform this machine's Docker engine runs containers for, as `linux/aarch64`."""
    found = docker("info", "--format", "{{.Architecture}}").strip()
    return f"linux/{ARCHITECTURES.get(found, found)}"


def cache_key(
    ecosystem: Ecosystem, environment: str, image: str, where: str, files: Mapping[str, bytes]
) -> str:
    """A hash over the format, the ecosystem, the environment, the image's content id, the
    platform, and each lock file's name and content."""
    parts = [
        FORMAT,
        ecosystem.name,
        environment,
        image,
        where,
        sorted((name, hashlib.sha256(data).hexdigest()) for name, data in files.items()),
    ]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Dependencies:
    def __init__(
        self,
        root: Path,
        ecosystems: Iterable[Ecosystem] = (PYTHON, RUST),
        egress: Mapping[str, Egress] | None = None,
        max_bytes: int = CACHE_BYTES,
    ) -> None:
        self.cache = Cache(root, max_bytes)
        self._ecosystems = tuple(ecosystems)
        self._egress = dict(egress or {})

    @contextlib.contextmanager
    def prepare(
        self,
        sandboxes: Sandboxes,
        source: Source,
        environments: Iterable[str],
    ) -> Iterator[dict[str, Installed]]:
        """The install for each environment of `environments` whose ecosystem finds a lock among
        the files `source` holds.

        Raises DependencyError for a lock that cannot be used, and DependencyOutageError when
        the registry, the network or the machine was away."""
        wanted = set(environments)
        found: dict[str, Installed] = {}
        with contextlib.ExitStack() as stack:
            for ecosystem in self._ecosystems:
                names = sorted(ecosystem.environments & wanted)
                files = read_files(ecosystem, source) if names else {}
                chosen = ecosystem.choose(files, source.committed) if names else None
                if chosen is None:
                    continue
                for name in names:
                    got = self._one(stack, sandboxes.get(name), ecosystem, name, files, chosen)
                    if got is not None:
                        found[name] = got
            self.cache.prune(frozenset(i.key for i in found.values()))
            yield found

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
        key = cache_key(ecosystem, environment, image, where, files)
        builder = Builder(sandbox, ecosystem, self._egress.get(ecosystem.name), where)
        try:
            manifest = self.cache.acquire(stack, key, lambda work: builder.build(chosen, work))
        except DependencyError as error:
            note = (
                ""
                if where == WORKER_PLATFORM
                else (f" (checked here for {where}; workers run {WORKER_PLATFORM})")
            )
            raise DependencyError(f"{error}{note}") from error
        if manifest.get("empty"):
            return None
        return Installed(
            ecosystem, key, manifest["digest"], manifest["count"], self.cache.entry(key) / TREE
        )


def prepare_for(root: Path, sandboxes: Sandboxes) -> Prepare:
    """What a worker hands the controller: the dependencies cached under `root`, installed
    through `sandboxes`."""
    found = Dependencies(root / "dependencies")
    return lambda source, environments: found.prepare(sandboxes, source, environments)
