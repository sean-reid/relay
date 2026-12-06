"""The cap on environment errors for held-out command checks: what hiding keeps and what it hides."""

from datetime import timedelta
from pathlib import Path
from typing import Any, cast

from check_support import sh
from held_out_support import SCRIPT, SECRET, submit_held_out
from question_support import Ticking

from bundle_fixture import seam
from relay_controller.check_result import is_sandbox_failure
from relay_controller.checks import run_check
from relay_controller.container import DockerSandbox
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.dockerio import SandboxError
from relay_controller.enduring import ENVIRONMENT_ERROR_LIMIT, environment_error
from relay_controller.local import carry
from relay_controller.scripted import Script, ScriptedWorker
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

LIMIT = ENVIRONMENT_ERROR_LIMIT
HOUR = timedelta(hours=1)


class Standin:
    def __init__(self, raises: bool, found: bool = True) -> None:
        self.raises, self.found = raises, found

    def set_up(self, tree: Path) -> None:
        return None

    def runnable(self, program: str, tree: Path) -> bool:
        return self.found

    def run_in_place(self, argv: Any, tree: Path, *, log: Path, **options: Any) -> Finished:
        log.write_text(SECRET)
        if self.raises:
            raise SandboxError(f"docker went away {SECRET}")
        return Finished(0)


def attempts_until(store: LocalStore, repo: Repo, standin: Standin, count: int) -> tuple[str, Any]:
    run_id = submit_held_out(repo, store)
    steps = SCRIPT.tasks["api"][:1] * (count + 2)
    script = Script(tasks={"api": steps})
    runner = ContainerRunner(cast(DockerSandbox, standin))
    clock = Ticking()
    for _ in range(count):
        clock.wait(HOUR)
        carry(
            *seam(store),
            run_id,
            lambda workspace: ScriptedWorker(script, workspace.commit_all),
            clock,
            runner,
            scripted=True,
            enduring=True,
        )
    (found,) = [t for t in store.tasks(run_id) if t.task_id == "api"]
    return run_id, found


def test_a_sandbox_failure_on_a_held_out_check_keeps_retrying_and_asks_nothing(
    store: LocalStore, repo: Repo
) -> None:
    run_id, found = attempts_until(store, repo, Standin(raises=True), 2 * LIMIT)
    assert (found.attempts, found.state) == (2 * LIMIT, TaskState.READY)
    assert store.questions(run_id) == ()
    attempts = store.attempts(run_id, "api")
    assert not any(environment_error(a) for a in attempts)
    held = [c for a in attempts for c in a.checks if c.held_out]
    assert held
    assert all(is_sandbox_failure(c.detail) for c in held)
    assert all(SECRET not in c.detail and "docker" not in c.detail for c in held)


def test_a_real_environment_error_on_a_held_out_check_blocks_at_five(
    store: LocalStore, repo: Repo
) -> None:
    run_id, found = attempts_until(store, repo, Standin(raises=False, found=False), LIMIT)
    assert (found.attempts, found.state) == (LIMIT, TaskState.BLOCKED)
    assert all(environment_error(a) for a in store.attempts(run_id, "api"))
    assert len([q for q in store.questions(run_id) if q.pending]) == 1


def test_an_overlay_that_cannot_be_laid_is_an_environment_error_that_counts(
    tmp_path: Path,
) -> None:
    tree, run_dir = tmp_path / "tree", tmp_path / "run"
    tree.mkdir()
    run_dir.mkdir()
    item = sh("true", id="held", held_out="heldout/x")
    record = run_check(item, tree, "c" * 40, run_dir, "evidence", held_out={})
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert not is_sandbox_failure(record.detail)
