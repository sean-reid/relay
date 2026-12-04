"""The environments a task or check names: each selects a sandbox image and its limits."""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from relay_controller.container import DockerSandbox, build_image, check_variables
from relay_controller.dockerio import IMAGES
from relay_domain.acceptance import AcceptanceManifest
from relay_domain.manifest import RunManifest


class UnknownEnvironmentError(ValueError):
    pass


@dataclass(frozen=True)
class Environment:
    image_dir: Path
    image_name: str
    memory: str
    tmp_size: str
    home_size: str
    max_output_bytes: int = 256 << 20
    build_seconds: int = 1800
    env: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        check_variables(self.env)
        object.__setattr__(self, "env", MappingProxyType(dict(self.env)))


def declare(name: str, *args: Any, **options: Any) -> Environment:
    """An environment for the table, a refusal of its variables naming `name`."""
    try:
        return Environment(*args, **options)
    except ValueError as error:
        raise ValueError(f"the environment {name} is wrong: {error}") from None


ENVIRONMENTS: dict[str, Environment] = {
    "shell@project": declare(
        "shell@project", IMAGES / "python", "relay-python", "2g", "512m", "256m"
    ),
    "generic@1": declare("generic@1", IMAGES / "generic", "relay-generic", "2g", "512m", "256m"),
    "lean@4.36.0": declare(
        "lean@4.36.0",
        IMAGES / "lean",
        "relay-lean-sandbox",
        "10g",
        "2g",
        "256m",
        max_output_bytes=2 << 30,
        build_seconds=3 * 3600,
    ),
}


def environment(name: str) -> Environment:
    try:
        return ENVIRONMENTS[name]
    except KeyError:
        raise UnknownEnvironmentError(f"there is no environment named {name}") from None


_UNSET: Any = object()


class Sandboxes:
    """One sandbox per environment. `shell@project` runs in `default` when one is given, even
    a default that is falsy; every other environment's image is built the first time it is
    asked for."""

    def __init__(
        self,
        default: Any = _UNSET,
        build: Callable[[Path, str, float], str] = build_image,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        self._built: dict[str, Any] = {} if default is _UNSET else {"shell@project": default}
        self._build = build
        self._labels = labels

    def get(self, name: str) -> DockerSandbox:
        if name not in self._built:
            spec = environment(name)
            tag = self._build(spec.image_dir / "Dockerfile", spec.image_name, spec.build_seconds)
            self._built[name] = DockerSandbox(
                tag,
                memory=spec.memory,
                tmp_size=spec.tmp_size,
                home_size=spec.home_size,
                max_bytes=spec.max_output_bytes,
                labels=self._labels,
                variables=spec.env,
            )
        return self._built[name]  # type: ignore[no-any-return]

    def ready(self, names: Iterable[str]) -> None:
        """Build the image of each environment now, so a run does not stop to build one."""
        for name in sorted(set(names)):
            self.get(name)


def names_in(manifest: RunManifest, acceptance: AcceptanceManifest) -> set[str]:
    """Every environment the tasks and the checks of a run name."""
    return {task.environment for task in manifest.tasks} | {
        check.environment for check in acceptance.checks
    }


def sandbox_of(sandboxes: Any, name: str) -> Any:
    """The sandbox for environment `name`: one of `sandboxes` if it is a set of them, else the
    single sandbox given."""
    return sandboxes.get(name) if isinstance(sandboxes, Sandboxes) else sandboxes
