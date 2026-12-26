"""Run acceptance checks in a container with no network."""

import contextlib
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from relay_controller.check_replay import replay_variables
from relay_controller.check_result import (
    SIGNALS,
    Executed,
    Fault,
    limit_line,
    sandbox_failed_line,
)
from relay_controller.checks import is_regular
from relay_controller.container import (
    DockerSandbox,
    SandboxError,
    SetupError,
    SetupLimitError,
    SetupOutageError,
)
from relay_controller.crashes import DiskFullError, host_disk_full
from relay_controller.deps import prepare_for
from relay_controller.deps_types import Installed, Prepare
from relay_controller.environments import Sandboxes
from relay_controller.evidence_pytest_config import PRELUDE_STATUS, Reading
from relay_controller.lean_container import Decide, LeanContainers
from relay_controller.lean_steps import Plan
from relay_domain.acceptance import CheckDefinition, CheckOutcome

ENVIRONMENT = {"LANG": "C.UTF-8", "PYTHONPYCACHEPREFIX": "/tmp/pycache"}


def _full(error: Exception) -> None:
    """Raise `DiskFullError` when relay's own call failed because this machine's disk is full."""
    if host_disk_full(error):
        raise DiskFullError(str(error)) from error


class ContainerRunner:
    """Runs each check in the sandbox of its own environment."""

    def __init__(self, sandboxes: DockerSandbox | Sandboxes) -> None:
        self._sandboxes = sandboxes if isinstance(sandboxes, Sandboxes) else Sandboxes(sandboxes)

    isolated = True

    def bound(self, installed: Mapping[str, Installed]) -> "ContainerRunner":
        """This runner with `installed` mounted in the environments they name."""
        return ContainerRunner(self._sandboxes.bound(installed))

    def prepare(self, root: Path, say: Callable[[str], None] = lambda text: None) -> Prepare:
        """The installs of a source commit's lock, cached under `root`, in these sandboxes."""
        return prepare_for(root, self._sandboxes, say)

    def lean(
        self,
        plan: Plan,
        definitions: Sequence[CheckDefinition],
        tree: Path,
        trusted: Path,
        logs: Mapping[str, Path],
        reuse: Decide | None = None,
    ) -> dict[str, Executed]:
        try:
            containers = LeanContainers(self._sandboxes.get(plan.environment))
            return containers.run(plan, definitions, tree, trusted, logs, reuse)
        except (SandboxError, ValueError, OSError) as error:
            _full(error)
            detail = sandbox_failed_line(error)
            failed = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, detail, Fault.SANDBOX)
            return dict.fromkeys(logs, failed)

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        try:
            return self._execute(definition, tree, log)
        except SetupError as error:
            with contextlib.suppress(OSError):
                log.write_text(f"relay: {error}\n", encoding="utf-8")
            if isinstance(error, SetupOutageError):
                detail = sandbox_failed_line(error)
                return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, detail, Fault.SANDBOX)
            if isinstance(error, SetupLimitError):
                return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, str(error))
            return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, str(error), Fault.SETUP)
        except (SandboxError, ValueError, OSError) as error:
            _full(error)
            with contextlib.suppress(OSError):
                log.touch()
            detail = sandbox_failed_line(error)
            return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, detail, Fault.SANDBOX)

    def _execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        sandbox = self._sandboxes.get(definition.environment)
        sandbox.set_up(tree)
        program = definition.argv[0]
        if not sandbox.runnable(program, tree):
            log.touch()
            return Executed(
                CheckOutcome.ENVIRONMENT_ERROR,
                None,
                f"could not start {program}: not found",
                Fault.UNSTARTABLE,
            )
        env = ENVIRONMENT | replay_variables(definition, True)
        argv = Reading.wrap(definition.argv) if "RELAY_PYTEST_NONCE" in env else definition.argv
        finished = sandbox.run_in_place(
            argv,
            tree,
            env=env,
            timeout_seconds=definition.timeout_seconds,
            log=log,
        )
        status = finished.status
        if argv is not definition.argv and status == PRELUDE_STATUS:
            return Executed(
                CheckOutcome.ENVIRONMENT_ERROR,
                status,
                "relay could not write its pytest plugin in the sandbox",
                Fault.SANDBOX,
            )
        if status is None:
            return Executed(
                CheckOutcome.INCONCLUSIVE,
                None,
                limit_line(definition.timeout_seconds),
                Fault.TIMED_OUT,
            )
        if finished.lowered_kill:
            return Executed(CheckOutcome.ENVIRONMENT_ERROR, status, finished.killed())
        if finished.memory_killed:
            return Executed(CheckOutcome.FAILED, status, finished.killed())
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
        missing = [path for path in definition.required_outputs if not is_regular(tree, path)]
        if missing:
            return Executed(
                CheckOutcome.FAILED, 0, f"missing required outputs: {', '.join(missing)}"
            )
        return Executed(CheckOutcome.PASSED, 0, "")
