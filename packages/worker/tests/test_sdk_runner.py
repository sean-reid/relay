from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

from scripted import writes

from relay_controller.container import DockerSandbox
from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import Installed
from relay_controller.environments import Sandboxes
from relay_controller.worker import Assignment
from relay_worker import SdkWorker
from relay_worker.sdk_worker import _runner


def test_the_agent_starts_with_the_image_python_in_isolated_mode_only_when_an_install_is_mounted(
    assignment: Assignment,
) -> None:
    installed = Installed(PYTHON, "k" * 64, "d" * 64, 3, Path("/cache/entry/tree"), "i" * 64)
    assert _runner(assignment) == ["python"]
    with_install = replace(assignment, dependencies={assignment.task.environment: installed})
    assert _runner(with_install) == ["/usr/local/bin/python", "-I"]
    other = replace(assignment, dependencies={"node@26": installed})
    assert _runner(other) == ["python"]


class Recording(DockerSandbox):
    """The real sandbox class with its container left out: it records what each copy was given."""

    seen: ClassVar[list[tuple[Installed | None, list[str]]]] = []

    def run(self, argv: Sequence[str], tree: Path, **options: Any) -> int | None:
        Recording.seen.append((self._installed, list(argv)))
        options["log"].write_text("ran\n")
        return writes()(tree, options["out"])


def test_the_sandbox_of_an_attempt_has_the_install_of_its_environment(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    Recording.seen.clear()
    installed = Installed(PYTHON, "k" * 64, "d" * 64, 3, Path("/cache/entry/tree"), "i" * 64)
    sandboxes = Sandboxes(Recording("image"))
    make_worker(sandboxes).work(replace(assignment, dependencies={"shell@project": installed}))
    ((mounted, argv),) = Recording.seen
    assert mounted is installed
    assert argv[:2] == ["/usr/local/bin/python", "-I"]


def test_the_sandbox_of_an_attempt_without_an_install_is_the_plain_one(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    Recording.seen.clear()
    make_worker(Sandboxes(Recording("image"))).work(assignment)
    ((mounted, argv),) = Recording.seen
    assert mounted is None
    assert argv[0] == "python"
