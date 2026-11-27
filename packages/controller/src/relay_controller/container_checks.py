"""Run acceptance checks in a container with no network."""

import contextlib
from pathlib import Path

from relay_controller.checks import _is_regular
from relay_controller.container import DockerSandbox, SandboxError
from relay_domain.acceptance import CheckDefinition, CheckOutcome

ENVIRONMENT = {"LANG": "C.UTF-8", "PYTHONPYCACHEPREFIX": "/tmp/pycache"}

Result = tuple[CheckOutcome, int | None, str]


class ContainerRunner:
    def __init__(self, sandbox: DockerSandbox) -> None:
        self._sandbox = sandbox

    isolated = True

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Result:
        try:
            return self._execute(definition, tree, log)
        except (SandboxError, ValueError, OSError) as error:
            with contextlib.suppress(OSError):
                log.touch()
            return CheckOutcome.ENVIRONMENT_ERROR, None, f"the sandbox failed: {error}"

    def _execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Result:
        program = definition.argv[0]
        if not self._sandbox.runnable(program, tree):
            log.touch()
            return CheckOutcome.ENVIRONMENT_ERROR, None, f"could not start {program}: not found"
        finished = self._sandbox.run_in_place(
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
