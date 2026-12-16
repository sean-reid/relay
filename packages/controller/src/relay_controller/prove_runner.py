"""The runner `prove` runs checks with: the worker's container runner, or this machine."""

import os
import sys
from pathlib import Path

from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.container import available
from relay_controller.container_checks import ContainerRunner
from relay_controller.environments import container_sandboxes
from relay_controller.prove_handoff import Handoff
from relay_controller.sandbox_labels import sandbox_labels
from relay_domain.acceptance import CheckAdapter
from relay_domain.proof import Runner

CONTAINER: Runner = "container"
LOCAL_RUNNER: Runner = "local"
RUNNERS = (CONTAINER, LOCAL_RUNNER)


class DockerUnavailableError(Exception):
    """The container runner was asked for and no Docker daemon answers."""


def cache_root() -> Path:
    """Where this machine keeps what it has installed, apart from the scratch a command removes."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base, "relay")


def command_environments(handoff: Handoff) -> list[str]:
    """The environments of the command checks that some task runs, sorted. Lean checks are
    not run by prove, so a Lean image is never among them."""
    wanted = {check for task in handoff.manifest.tasks for check in task.acceptance_checks}
    return sorted(
        {
            check.environment
            for check in handoff.acceptance.checks
            if check.id in wanted and check.adapter is CheckAdapter.COMMAND
        }
    )


def runner_for(kind: str, handoff: Handoff, scratch: Path) -> tuple[CheckRunner, Runner | None]:
    """The runner named `kind`, and the name to record for it: none when the handoff has no
    command check, which needs no runner and no Docker. The container runner is the worker's, over the images of the
    environments the handoff's command checks name, built before any check starts.

    Raises DockerUnavailableError when `kind` is container and Docker does not answer, and
    SandboxError, UnknownEnvironmentError or OSError when an image cannot be had.
    """
    names = command_environments(handoff)
    if not names:
        return LOCAL, None
    return runner_in(kind, names, scratch), (LOCAL_RUNNER if kind == LOCAL_RUNNER else CONTAINER)


def runner_in(kind: str, names: list[str], scratch: Path) -> CheckRunner:
    """The runner named `kind` for checks in the environments `names`, with their images built."""
    if kind == LOCAL_RUNNER:
        return LOCAL
    if not available():
        raise DockerUnavailableError(
            "Docker is not answering, so the checks cannot run in the worker's image; "
            "start Docker, or pass --runner local to run them on this machine"
        )
    sandboxes = container_sandboxes(sandbox_labels(scratch))
    for name in names:
        print(f"relay-controller: preparing the {name} image", file=sys.stderr, flush=True)
        sandboxes.get(name)
    return ContainerRunner(sandboxes)
