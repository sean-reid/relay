"""A check sandbox the host cuts off, and a worker that reports the cut."""

import subprocess
from pathlib import Path
from typing import Any

from relay_controller.container import SandboxError
from relay_controller.container_start import Finished
from relay_controller.scripted import ScriptedWorker


class Cut:
    def __init__(self, after_work: bool = False) -> None:
        self.on = False
        self.after_work = after_work


class Shell:
    """A check sandbox that, while `cutting`, is cut off as it starts: the host sets the cut and
    the container's removal raises, as the stop does."""

    def __init__(self, cut: Cut, cutting: bool) -> None:
        self.cut, self.cutting = cut, cutting

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(
        self, argv: list[str], tree: Path, *, env: dict[str, str], timeout_seconds: float, log: Path
    ) -> Finished:
        if self.cutting:
            self.cut.on = True
            raise SandboxError("No such container")
        done = subprocess.run(argv, cwd=tree, capture_output=True)
        log.write_bytes(done.stdout + done.stderr)
        return Finished(done.returncode, False)


def plain(cut: Cut) -> Any:
    class Worker(ScriptedWorker):
        def __init__(self, workspace: Any, store: Any, script: Any) -> None:
            super().__init__(script, workspace.commit_all)

        def work(self, assignment: Any) -> Any:
            result = super().work(assignment)
            cut.on = cut.on or cut.after_work
            return result

        def host_stopped(self) -> bool:
            return cut.on

    return Worker
