"""Run acceptance checks in a container with no network."""

import contextlib
from collections.abc import Mapping, Sequence
from pathlib import Path

from relay_controller.checks import _is_regular
from relay_controller.container import DockerSandbox, SandboxError
from relay_controller.environments import Sandboxes
from relay_controller.lean_container import LeanContainers
from relay_controller.lean_steps import Plan
from relay_domain.acceptance import CheckDefinition, CheckOutcome

ENVIRONMENT = {"LANG": "C.UTF-8", "PYTHONPYCACHEPREFIX": "/tmp/pycache"}

Result = tuple[CheckOutcome, int | None, str]


class ContainerRunner:
    """Runs each check in the sandbox of its own environment."""

    def __init__(self, sandboxes: DockerSandbox | Sandboxes) -> None:
        self._sandboxes = (
            Sandboxes(sandboxes) if isinstance(sandboxes, DockerSandbox) else sandboxes
        )

    isolated = True

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
    ) -> dict[str, Result]:
        try:
            containers = LeanContainers(self._sandboxes.get(plan.environment))
            return containers.run(plan, definitions, tree, trusted, logs)
        except (SandboxError, ValueError, OSError) as error:
            detail = f"the sandbox failed: {error}"
            return dict.fromkeys(logs, (CheckOutcome.ENVIRONMENT_ERROR, None, detail))

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Result:
        try:
            return self._execute(definition, tree, log)
        except (SandboxError, ValueError, OSError) as error:
            with contextlib.suppress(OSError):
                log.touch()
            return CheckOutcome.ENVIRONMENT_ERROR, None, f"the sandbox failed: {error}"

    def _execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Result:
        sandbox = self._sandboxes.get(definition.environment)
        program = definition.argv[0]
        if not sandbox.runnable(program, tree):
            log.touch()
            return CheckOutcome.ENVIRONMENT_ERROR, None, f"could not start {program}: not found"
        finished = sandbox.run_in_place(
            definition.argv,
            tree,
            env=ENVIRONMENT,
            timeout_seconds=definition.timeout_seconds,
            log=log,
        )
        status = finished.status
        if status is None:
            detail = f"timed out after {definition.timeout_seconds} seconds"
            return CheckOutcome.INCONCLUSIVE, None, detail
        if finished.oom_killed:
            return CheckOutcome.FAILED, status, "killed by the memory limit"
        if status != 0:
            return CheckOutcome.FAILED, status, f"exited with status {status}"
        missing = [path for path in definition.required_outputs if not _is_regular(tree, path)]
        if missing:
            return CheckOutcome.FAILED, 0, f"missing required outputs: {', '.join(missing)}"
        return CheckOutcome.PASSED, 0, ""
