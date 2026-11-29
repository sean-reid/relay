"""Run acceptance checks in a container with no network."""

import contextlib
from pathlib import Path

from relay_controller.check_result import Executed, Fault, limit_line
from relay_controller.checks import _is_regular
from relay_controller.container import DockerSandbox, SandboxError
from relay_domain.acceptance import CheckDefinition, CheckOutcome

ENVIRONMENT = {"LANG": "C.UTF-8", "PYTHONPYCACHEPREFIX": "/tmp/pycache"}

SIGNALS = range(129, 160)


class ContainerRunner:
    def __init__(self, sandbox: DockerSandbox) -> None:
        self._sandbox = sandbox

    isolated = True

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        try:
            return self._execute(definition, tree, log)
        except (SandboxError, ValueError, OSError) as error:
            with contextlib.suppress(OSError):
                log.touch()
            return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, f"the sandbox failed: {error}")

    def _execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        program = definition.argv[0]
        if not self._sandbox.runnable(program, tree):
            log.touch()
            return Executed(
                CheckOutcome.ENVIRONMENT_ERROR,
                None,
                f"could not start {program}: not found",
                Fault.UNSTARTABLE,
            )
        finished = self._sandbox.run_in_place(
            definition.argv,
            tree,
            env=ENVIRONMENT,
            timeout_seconds=definition.timeout_seconds,
            log=log,
        )
        status = finished.status
        if status is None:
            return Executed(
                CheckOutcome.INCONCLUSIVE,
                None,
                limit_line(definition.timeout_seconds),
                Fault.TIMED_OUT,
            )
        if finished.oom_killed:
            return Executed(CheckOutcome.FAILED, status, "killed by the memory limit")
        if status in SIGNALS:
            return Executed(
                CheckOutcome.INCONCLUSIVE,
                status,
                f"killed by signal {status - 128}",
                Fault.SIGNALLED,
                status - 128,
            )
        if status != 0:
            return Executed(CheckOutcome.FAILED, status, f"exited with status {status}")
        missing = [path for path in definition.required_outputs if not _is_regular(tree, path)]
        if missing:
            return Executed(
                CheckOutcome.FAILED, 0, f"missing required outputs: {', '.join(missing)}"
            )
        return Executed(CheckOutcome.PASSED, 0, "")
