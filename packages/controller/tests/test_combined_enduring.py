"""The combined check in the enduring mode and in the default one."""

import contextlib
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from enduring_support import HOUR2, go
from lean_fake import FakeSandbox, Script, built, runner_for
from lean_support import PROOF_FILE, candidate, submit_lean_proof
from loop_support import Shop
from question_support import Ticking
from slice_support import Submit, init_repo

from bundle_fixture import seam
from relay_controller.check_result import Executed, Fault, sandbox_failed_line
from relay_controller.checks import LOCAL
from relay_controller.combine import UNJUDGED
from relay_controller.local import carry
from relay_controller.loop import STEP_REASON
from relay_controller.scripted import Script as Scripted
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.session import ControllerError
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckDefinition, CheckOutcome
from relay_domain.states import RunState
from relay_store.local import LocalStore
from repo_fixture import Repo

SANDBOX = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, sandbox_failed_line("docker went away"), Fault.SANDBOX
)
IMAGE = Executed(CheckOutcome.ENVIRONMENT_ERROR, None, "the image is missing")
FAILED = Executed(CheckOutcome.FAILED, 1, "no")


class Combined:
    """Runs checks locally, except in the combined tree, where `answers` are given in turn."""

    isolated = False

    def __init__(self, *answers: Executed | None) -> None:
        self.answers = list(answers)

    def execute(self, definition: CheckDefinition, tree: Path, log: Path) -> Any:
        if not tree.name.startswith("relay-combined-"):
            return LOCAL.execute(definition, tree, log)
        answer = self.answers.pop(0) if self.answers else None
        if answer is None:
            return LOCAL.execute(definition, tree, log)
        log.write_text("")
        return answer


def head(store: LocalStore, run_id: str) -> str:
    found = store.candidate(run_id)
    assert found is not None
    return found.head


def test_a_sandbox_failure_in_the_combined_check_keeps_the_run_verifying_then_publishes(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    runner = Combined(SANDBOX)
    with pytest.raises(ControllerError, match=UNJUDGED):
        go(store, run_id, clock, enduring=True, runner=runner)
    assert store.run(run_id).state is RunState.VERIFYING
    before = head(store, run_id)
    clock.wait(HOUR2)
    assert go(store, run_id, clock, enduring=True, runner=runner).state is RunState.PUBLISHING
    assert head(store, run_id) == before


def test_an_environment_error_in_the_combined_check_is_retried_in_the_enduring_mode(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id, clock = submit_slice(), Ticking()
    runner = Combined(IMAGE)
    with pytest.raises(ControllerError) as raised:
        go(store, run_id, clock, enduring=True, runner=runner)
    assert str(raised.value) == UNJUDGED
    assert go(store, run_id, clock, enduring=True, runner=runner).state is RunState.PUBLISHING


def test_an_environment_error_in_the_combined_check_fails_the_default_mode(
    store: LocalStore, submit_slice: Submit
) -> None:
    run_id = submit_slice()
    run = go(store, run_id, Ticking(), runner=Combined(IMAGE))
    assert run.state is RunState.FAILED


@pytest.mark.parametrize("enduring", [False, True])
def test_a_failed_combined_check_fails_the_run_in_both_modes(
    store: LocalStore, submit_slice: Submit, enduring: bool
) -> None:
    run_id = submit_slice()
    run = go(store, run_id, Ticking(), enduring=enduring, runner=Combined(FAILED))
    assert run.state is RunState.FAILED


@pytest.mark.parametrize("enduring", [False, True])
def test_a_failed_check_beside_an_environment_error_fails_the_run(
    store: LocalStore, submit_slice: Submit, enduring: bool
) -> None:
    run_id = submit_slice()
    run = go(store, run_id, Ticking(), enduring=enduring, runner=Combined(IMAGE, FAILED))
    assert run.state is RunState.FAILED


class Switching(FakeSandbox):
    """Passes the first `good` calls, then fails the build with an exit status nothing explains."""

    def __init__(self, good: int) -> None:
        super().__init__(Script(writes=built().writes))
        self.good = good

    def run_finished(self, *args: Any, **named: Any) -> Any:
        if len(self.calls) >= self.good:
            self.scripts["build"] = Script(status=3)
        return super().run_finished(*args, **named)


class Proving(ScriptedWorker):
    def __init__(self, workspace: Workspace) -> None:
        steps = (Step(write={PROOF_FILE: candidate("honest")}),)
        super().__init__(Scripted(tasks={"even-add": steps}), workspace.commit_all)


def lean_run(store: LocalStore, repo: Repo, sandbox: FakeSandbox, enduring: bool) -> RunState:
    run_id = submit_lean_proof(repo, store)
    runner = runner_for(sandbox)
    with contextlib.suppress(ControllerError):
        carry(
            *seam(store),
            run_id,
            Proving,
            Ticking(),
            runner=runner,
            scripted=True,
            enduring=enduring,
        )
    return store.run(run_id).state


def test_a_lean_environment_error_in_the_combined_check_behaves_like_a_command_checks(
    store: LocalStore, repo: Repo, tmp_path: Path
) -> None:
    probe = FakeSandbox(Script(writes=built().writes))
    assert lean_run(store, repo, probe, True) is RunState.PUBLISHING
    attempt_calls = len(probe.calls) // 2
    assert attempt_calls >= 1
    enduring = LocalStore(tmp_path / "enduring")
    assert (
        lean_run(enduring, init_repo(tmp_path / "second"), Switching(attempt_calls), True)
        is RunState.VERIFYING
    )
    default = LocalStore(tmp_path / "default")
    assert (
        lean_run(default, init_repo(tmp_path / "third"), Switching(attempt_calls), False)
        is RunState.FAILED
    )


def test_the_loop_backs_a_run_off_for_a_combined_sandbox_failure_and_goes_on(shop: Shop) -> None:
    ids = [shop.submit("one"), shop.submit("two")]
    runner = Combined(SANDBOX)
    seen: list[dict[str, RunState]] = []

    def noticed() -> bool:
        if shop.heard.notices and not seen:
            seen.append(shop.states())
        return bool(seen)

    shop.until(noticed, runner=runner)
    (notice,) = shop.heard.notices
    other = next(run_id for run_id in ids if run_id != notice.run_id)
    assert seen[0][notice.run_id] is RunState.VERIFYING
    assert notice.reason == f"{STEP_REASON} (ControllerError)"
    before = head(shop.records, notice.run_id)
    shop.until(lambda: shop.states()[other] is RunState.COMPLETED_WITH_PR, runner=runner)
    shop.wall.jump(timedelta(minutes=2))
    shop.until(lambda: set(shop.states().values()) == {RunState.COMPLETED_WITH_PR}, runner=runner)
    assert len(shop.heard.notices) == 1
    assert head(shop.records, notice.run_id) == before
