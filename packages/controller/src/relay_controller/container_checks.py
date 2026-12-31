"""Run acceptance checks in a container with no network."""

import contextlib
import logging
import math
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
    SetupOverfilledError,
)
from relay_controller.crashes import DiskFullError, host_disk_full
from relay_controller.deps import prepare_for
from relay_controller.deps_types import Installed, Prepare
from relay_controller.environments import Sandboxes
from relay_controller.lean_cache import LeanCache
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

    def __init__(
        self, sandboxes: DockerSandbox | Sandboxes, lean_cache: LeanCache | None = None
    ) -> None:
        self._sandboxes = sandboxes if isinstance(sandboxes, Sandboxes) else Sandboxes(sandboxes)
        self._lean_cache = lean_cache

    isolated = True

    def with_lean_cache(self, cache: LeanCache) -> "ContainerRunner":
        """This runner keeping compiled Lean modules in `cache`."""
        return ContainerRunner(self._sandboxes, cache)

    def bound(self, installed: Mapping[str, Installed]) -> "ContainerRunner":
        """This runner with `installed` mounted in the environments they name."""
        return ContainerRunner(self._sandboxes.bound(installed), self._lean_cache)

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
            containers = LeanContainers(self._sandboxes.get(plan.environment), self._lean_cache)
            return containers.run(plan, definitions, tree, trusted, logs, reuse)
        except (SandboxError, ValueError, OSError) as error:
            _full(error)
            detail = sandbox_failed_line(error)
            failed = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, detail, Fault.SANDBOX)
            return dict.fromkeys(logs, failed)

    def warm(self, plan: Plan, left: Callable[[], float] = lambda: math.inf) -> int:
        """Compile and keep the project modules of `plan` for the tasks that import them. A run
        goes on whatever happens here."""
        if self._lean_cache is None:
            return 0
        try:
            containers = LeanContainers(self._sandboxes.get(plan.environment), self._lean_cache)
            return containers.warm(plan, left)
        except OSError as error:
            _full(error)
            logging.getLogger("relay.lean-cache").warning("the warm step failed", exc_info=True)
            return 0
        except Exception:
            logging.getLogger("relay.lean-cache").warning("the warm step failed", exc_info=True)
            return 0

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Executed:
        try:
            return self._execute(definition, tree, log)
        except SetupError as error:
            with contextlib.suppress(OSError):
                log.write_text(f"relay: {error}\n", encoding="utf-8")
            if isinstance(error, SetupOutageError):
                detail = sandbox_failed_line(error)
                return Executed(CheckOutcome.ENVIRONMENT_ERROR, None, detail, Fault.SANDBOX)
            if isinstance(error, SetupOverfilledError):
                return Executed(CheckOutcome.FAILED, None, str(error))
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
        finished = sandbox.run_in_place(
            definition.argv,
            tree,
            env=ENVIRONMENT | replay_variables(definition),
            timeout_seconds=definition.timeout_seconds,
            log=log,
        )
        status = finished.status
        if finished.overfilled:
            return Executed(CheckOutcome.FAILED, status, finished.over_scratch())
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
