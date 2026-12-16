"""The runner the vet flags that run checks in containers share."""

import contextlib
import sys
from collections.abc import Iterator

from relay_controller.checks import CheckRunner
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps_source import CommitSource
from relay_controller.dockerio import docker
from relay_controller.environments import Sandboxes
from relay_controller.prove_handoff import Handoff
from relay_controller.prove_runner import cache_root, command_environments
from relay_controller.sandbox_labels import INSTANCE, SANDBOX, THIS_PROCESS
from relay_controller.workspace import Workspace


def say(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def container_runner(sandboxes: Sandboxes, handoff: Handoff) -> CheckRunner:
    """The runner the proof uses, over the images of the handoff's command checks."""
    sandboxes.ready(command_environments(handoff))
    return ContainerRunner(sandboxes)


@contextlib.contextmanager
def installed_runner(
    runner: CheckRunner, handoff: Handoff, workspace: Workspace
) -> Iterator[CheckRunner]:
    """`runner` with the dependencies of the pinned commit's lock mounted, when it can mount
    them."""
    prepare = getattr(runner, "prepare", None)
    if prepare is None:
        yield runner
        return
    with prepare(cache_root(), say)(
        CommitSource(workspace, handoff.commit), command_environments(handoff)
    ) as installed:
        bound = getattr(runner, "bound", None)
        yield bound(installed) if installed and bound else runner


def remove_ours() -> None:
    """Remove the sandbox containers this process started, found by its instance label and
    nothing broader."""
    found = docker(
        "ps",
        "--all",
        "--quiet",
        "--filter",
        f"label={SANDBOX}=1",
        "--filter",
        f"label={INSTANCE}={THIS_PROCESS}",
        check=False,
    )
    for name in found.split():
        docker("rm", "--force", "--volumes", name, check=False)
