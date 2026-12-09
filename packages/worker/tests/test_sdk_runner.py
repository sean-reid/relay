from dataclasses import replace
from pathlib import Path

from relay_controller.deps_python import PYTHON
from relay_controller.deps_types import Installed
from relay_controller.worker import Assignment
from relay_worker.sdk_worker import _runner


def test_the_agent_starts_with_the_image_python_in_isolated_mode_only_when_an_install_is_mounted(
    assignment: Assignment,
) -> None:
    installed = Installed(PYTHON, "k" * 64, "d" * 64, 3, Path("/cache/entry/tree"))
    assert _runner(assignment) == ["python"]
    with_install = replace(assignment, dependencies={assignment.task.environment: installed})
    assert _runner(with_install) == ["/usr/local/bin/python", "-I"]
    other = replace(assignment, dependencies={"node@26": installed})
    assert _runner(other) == ["python"]
