"""A cache, sandboxes and a stand-in index wired together, for the tests that use real containers."""

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path

from deps_support import PYPROJECT, Index, MapSource, index, lock, wheel

from relay_controller.container import DockerSandbox
from relay_controller.deps import Dependencies
from relay_controller.deps_types import Installed
from relay_controller.environments import Sandboxes

ENV = "shell@project"
Wheels = Mapping[str, Mapping[str, bytes]]


@dataclass
class Box:
    root: Path
    image: str
    deps: Dependencies
    index: Index
    sandboxes: Sandboxes

    def prepare(self, files: Mapping[str, bytes]) -> AbstractContextManager[dict[str, Installed]]:
        return self.deps.prepare(self.sandboxes, MapSource(files), [ENV])

    def another(self) -> Dependencies:
        """A second user of the same cache, as another process would be."""
        return Dependencies(self.root / "cache", egress={"python": self.index.egress()})

    def run(self, installed: Installed | None, script: str, tree: Path | None = None) -> str:
        """The log of `sh -c script` in a sandbox that has `installed` mounted."""
        sandbox = self.sandboxes.get(ENV)
        if installed is not None:
            sandbox = sandbox.with_dependencies(installed)
        out = self.root / "out"
        out.mkdir(exist_ok=True)
        work = tree or self.root / "tree"
        work.mkdir(exist_ok=True)
        log = self.root / "run.log"
        sandbox.run(
            ["sh", "-c", script],
            work,
            env={},
            files={},
            out=out,
            gateway_port=None,
            timeout_seconds=120,
            log=log,
        )
        return log.read_text()


@contextmanager
def box(image: str, root: Path, wheels: Wheels, **options: object) -> Iterator[Box]:
    with index(root, wheels, **options) as served:  # type: ignore[arg-type]
        deps = Dependencies(root / "cache", egress={"python": served.egress()})
        yield Box(root, image, deps, served, Sandboxes(DockerSandbox(image)))


def project(**packages: tuple[str, bytes]) -> dict[str, bytes]:
    """The source files of a project with a uv.lock naming `packages`."""
    return {"uv.lock": lock(packages), "pyproject.toml": PYPROJECT}


def indexed(*built: tuple[str, bytes]) -> dict[str, dict[str, bytes]]:
    """The index contents for wheels made by `wheel`: project name to its files."""
    found: dict[str, dict[str, bytes]] = {}
    for name, data in built:
        found.setdefault(name.split("-")[0].replace("_", "-"), {})[name] = data
    return found


def simple(name: str = "relaytest_pkg") -> tuple[tuple[str, bytes], dict[str, bytes]]:
    """One wheel, and the project files that lock it."""
    built = wheel(name)
    return built, project(**{name.replace("_", "-"): built})
