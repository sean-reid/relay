"""What the tests of short-disk holds share."""

from pathlib import Path
from typing import Any

from host_cut_support import Cut, Shell
from kept_support import Scene
from slice_support import GOOD, OWNER, altered

from relay_controller.container_checks import ContainerRunner
from relay_controller.crashes import MAX_SHORT_HOLDS, DiskFullError
from relay_controller.environments import Sandboxes
from relay_controller.scratch_watch import DiskShortError
from relay_controller.scripted import Step
from relay_domain.results import ResultStatus

SCRIPT = altered(api=(GOOD.tasks["api"][0],) * (MAX_SHORT_HOLDS + 3))
TOO_BIG = Step(status=ResultStatus.FAILED, summary="too big for one attempt", too_big=True)


class Enough(BaseException):
    """The script of holds and verdicts is over; the record is read as it stands."""


def short(nobody: bool = True) -> DiskShortError:
    return DiskShortError("no space left on device", unattributed=nobody)


class Then:
    """The combined check is held `holds` times, then runs."""

    isolated = False

    def __init__(self, holds: int) -> None:
        self.holds = holds
        self.inner = ContainerRunner(Sandboxes(Shell(Cut(), False)))

    def execute(self, definition: Any, tree: Path, log: Path) -> Any:
        if log.parent.name == "combined" and self.holds:
            self.holds -= 1
            raise DiskFullError("the disk is full") from short()
        return self.inner.execute(definition, tree, log)


def answered(run: Scene, text: str) -> None:
    (question,) = [q for q in run.store.questions(run.run_id) if q.pending]
    run.store.answer_question(question, text, OWNER, run.clock())
