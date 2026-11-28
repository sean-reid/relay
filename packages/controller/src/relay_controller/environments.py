"""The environments a task or check names: each selects a sandbox image and its limits."""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from relay_controller.container import DockerSandbox, build_image
from relay_controller.dockerio import IMAGES


class UnknownEnvironmentError(ValueError):
    pass


@dataclass(frozen=True)
class Environment:
    image_dir: Path
    image_name: str
    memory: str
    tmp_size: str
    home_size: str


ENVIRONMENTS: dict[str, Environment] = {
    "shell@project": Environment(IMAGES / "python", "relay-python", "2g", "512m", "256m"),
    "lean@4.36.0": Environment(IMAGES / "lean", "relay-lean-sandbox", "10g", "512m", "64m"),
}


def environment(name: str) -> Environment:
    try:
        return ENVIRONMENTS[name]
    except KeyError:
        raise UnknownEnvironmentError(f"there is no environment named {name}") from None


class Sandboxes:
    """One sandbox per environment. `shell@project` runs in `default` when one is given; any
    other environment's image is built the first time it is asked for."""

    def __init__(
        self,
        default: DockerSandbox | None = None,
        build: Callable[[Path, str], str] = build_image,
    ) -> None:
        self._built: dict[str, DockerSandbox] = (
            {} if default is None else {"shell@project": default}
        )
        self._build = build

    def get(self, name: str) -> DockerSandbox:
        if name not in self._built:
            spec = environment(name)
            tag = self._build(spec.image_dir / "Dockerfile", spec.image_name)
            self._built[name] = DockerSandbox(
                tag, memory=spec.memory, tmp_size=spec.tmp_size, home_size=spec.home_size
            )
        return self._built[name]

    def ready(self, names: Iterable[str]) -> None:
        """Build the image of each environment now, so a run does not stop to build one."""
        for name in sorted(set(names)):
            self.get(name)
