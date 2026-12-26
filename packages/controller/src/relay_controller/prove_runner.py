"""The runner `prove` runs checks with: the worker's container runner, or this machine."""

import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.checks import LOCAL, CheckRunner
from relay_controller.container import available
from relay_controller.container_checks import ContainerRunner
from relay_controller.deps_types import Installed
from relay_controller.dockerio import SandboxError
from relay_controller.environments import Sandboxes, UnknownEnvironmentError, container_sandboxes
from relay_controller.lean_container import Decide
from relay_controller.lean_steps import Plan
from relay_controller.prove_classify import Kind
from relay_controller.prove_handoff import Handoff
from relay_controller.prove_report import Report
from relay_controller.sandbox_labels import sandbox_labels
from relay_domain.acceptance import LEAN_ADAPTERS, RUNS_ARGV, CheckDefinition, CheckOutcome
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
    """The environments of the command and snapshot checks that some task runs, sorted. A Lean
    image is never among them, since no install is made for it."""
    wanted = {check for task in handoff.manifest.tasks for check in task.acceptance_checks}
    return sorted(
        {
            check.environment
            for check in handoff.acceptance.checks
            if check.id in wanted and check.adapter in RUNS_ARGV
        }
    )


def lean_environments(handoff: Handoff) -> list[str]:
    """The environments of the Lean checks that some task runs, sorted."""
    wanted = {check for task in handoff.manifest.tasks for check in task.acceptance_checks}
    return sorted(
        {
            check.environment
            for check in handoff.acceptance.checks
            if check.id in wanted and check.adapter in LEAN_ADAPTERS
        }
    )


def recorded_runner(handoff: Handoff, recorded: Runner | None, report: Report) -> Runner | None:
    """`recorded`, or none when the handoff has no command check and every Lean check fell back
    to its structure, so nothing ran in a container."""
    if recorded != CONTAINER or command_environments(handoff):
        return recorded
    ran = any(line.classification is not Kind.NOT_EXECUTED for line in report.lines)
    return recorded if ran else None


def runner_for(kind: str, handoff: Handoff, scratch: Path) -> tuple[CheckRunner, Runner | None]:
    """The runner named `kind`, and the name to record for it: none when the handoff has no
    command check and no Lean image can be had, which needs no runner. The container runner is
    the worker's, over the images of the environments the handoff's command checks name, built
    before any check starts. A Lean image that cannot be built is not an error: its checks are
    read for structure alone.

    Raises DockerUnavailableError when `kind` is container and Docker does not answer, and
    SandboxError, UnknownEnvironmentError or OSError when an image cannot be had.
    """
    names = command_environments(handoff)
    proofs = lean_environments(handoff)
    if kind == LOCAL_RUNNER:
        return LOCAL, (LOCAL_RUNNER if names else None)
    if not names and not (proofs and available()):
        return LOCAL, None
    return runner_in(kind, names, scratch, proofs), CONTAINER


NOT_BUILT = "the Lean image was not built: "


class UnbuiltLean(ContainerRunner):
    """The container runner for a handoff whose Lean image could not be built: it answers each
    proof with that failure, so the image is not built a second time."""

    def __init__(self, sandboxes: Sandboxes, why: str) -> None:
        super().__init__(sandboxes)
        self._why = why

    def bound(self, installed: Mapping[str, Installed]) -> "UnbuiltLean":
        return UnbuiltLean(self._sandboxes.bound(installed), self._why)

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Decide | None = None,
    ) -> dict[str, Executed]:
        failed = Executed(
            CheckOutcome.ENVIRONMENT_ERROR,
            None,
            sandbox_failed_line(f"{NOT_BUILT}{self._why}"),
            Fault.SANDBOX,
        )
        return dict.fromkeys(logs, failed)


def runner_in(
    kind: str, names: list[str], scratch: Path, optional: Sequence[str] = ()
) -> CheckRunner:
    """The runner named `kind` for checks in the environments `names`, with their images built,
    and those of `optional` when they can be."""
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
    unbuilt = None
    for name in optional:
        print(f"relay-controller: preparing the {name} image", file=sys.stderr, flush=True)
        try:
            sandboxes.get(name)
        except (SandboxError, UnknownEnvironmentError, OSError) as error:
            print(f"relay-controller: the {name} image is not available: {error}", file=sys.stderr)
            unbuilt = unbuilt or str(error)
    return ContainerRunner(sandboxes) if unbuilt is None else UnbuiltLean(sandboxes, unbuilt)
