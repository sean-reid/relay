"""The command a container check runs when the pytest plugin is written first, with a fake sandbox."""

import base64
from collections.abc import Mapping, Sequence
from pathlib import Path

from check_support import definition

from relay_controller.check_replay import with_plugin
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import Sandboxes
from relay_controller.evidence_pytest_config import (
    DIRECTORY,
    MODULE,
    PASSED_AS,
    PLUGIN_DIR,
    PRELUDE_STATUS,
    WRITE,
    Reading,
)
from relay_domain.acceptance import CheckOutcome


class Sandbox:
    def __init__(self, status: int) -> None:
        self.status = status
        self.argv: Sequence[str] = ()
        self.env: Mapping[str, str] = {}

    def set_up(self, tree: Path) -> None:
        pass

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(
        self, argv: Sequence[str], tree: Path, *, env: Mapping[str, str], **_: object
    ) -> Finished:
        self.argv, self.env = argv, env
        return Finished(self.status)


def run(status: int, tmp_path: Path) -> tuple[Sandbox, CheckOutcome]:
    box = Sandbox(status)
    read = Reading("a" * 32)
    with with_plugin(read, tmp_path):
        found = ContainerRunner(Sandboxes(box)).execute(
            definition("pytest", "-q"), tmp_path, tmp_path / "log"
        )
    return box, found[0]


def test_the_check_runs_after_a_prelude_that_writes_the_plugin_outside_the_tree(
    tmp_path: Path,
) -> None:
    box, outcome = run(0, tmp_path)
    assert tuple(box.argv) == ("sh", "-c", WRITE, "sh", "pytest", "-q")
    assert box.env["PYTHONPATH"] == DIRECTORY
    assert not DIRECTORY.startswith("/work")
    sent = base64.b64decode(box.env[PASSED_AS])
    assert sent == (PLUGIN_DIR / f"{MODULE}.py").read_bytes()
    assert outcome is CheckOutcome.PASSED


def test_a_prelude_that_cannot_write_the_plugin_is_an_environment_error(tmp_path: Path) -> None:
    _, outcome = run(PRELUDE_STATUS, tmp_path)
    assert outcome is CheckOutcome.ENVIRONMENT_ERROR


def test_a_check_that_exits_with_that_status_is_still_a_failure_when_no_plugin_was_wrapped(
    tmp_path: Path,
) -> None:
    box = Sandbox(PRELUDE_STATUS)
    found = ContainerRunner(Sandboxes(box)).execute(
        definition("pytest", "-q"), tmp_path, tmp_path / "log"
    )
    assert tuple(box.argv) == ("pytest", "-q")
    assert found[0] is CheckOutcome.FAILED
