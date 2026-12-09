"""Enduring mode stops retrying a task whose attempts keep ending in an environment error."""

import stat
from pathlib import Path
from typing import Any

from enduring_support import HOUR2, api, default_limits, go
from lean_fake import FakeSandbox, Script, runner_for
from lean_support import PROOF_FILE, candidate, submit_lean_proof
from question_support import Ticking
from slice_support import GOOD, OWNER, Submit, altered

from bundle_fixture import seam
from relay_controller.candidate_scan import CandidateScan
from relay_controller.container import SandboxError
from relay_controller.enduring import ENVIRONMENT_ERROR_LIMIT, environment_error
from relay_controller.local import carry
from relay_controller.sandbox_memory import GIB, limit_for
from relay_controller.scripted import Script as Scripted
from relay_controller.scripted import ScriptedWorker, Step
from relay_controller.workspace import Workspace
from relay_domain.acceptance import CheckOutcome
from relay_domain.questions import TRY_AGAIN
from relay_domain.states import RunState, TaskState
from relay_store.local import LocalStore
from repo_fixture import Repo

CRASH = Step(crash=True)
SECOND = GOOD.tasks["api"][0]
LIMIT = ENVIRONMENT_ERROR_LIMIT


def scanner(tmp_path: Path, present: bool) -> CandidateScan:
    """A candidate scan whose program is missing, which no candidate can have caused."""
    program = tmp_path / "scan.sh"
    if present:
        program.write_text("#!/bin/sh\nexit 0\n")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
    return CandidateScan((str(program),))


def many(*steps: Step) -> Scripted:
    return altered(
        api=(*steps, *([SECOND] * 20), *GOOD.tasks["api"]),
        cli=GOOD.tasks["cli"] * 30,
        guide=GOOD.tasks["guide"] * 30,
    )


def attempt(
    store: LocalStore, run_id: str, clock: Ticking, script: Scripted, scan: CandidateScan
) -> int:
    clock.wait(HOUR2)
    go(store, run_id, clock, script, enduring=True, candidate_scan=scan)
    return api(store, run_id).attempts


def questions_of(store: LocalStore, run_id: str) -> list[Any]:
    return [q for q in store.questions(run_id) if q.task_id == "api"]


def test_the_limit_is_five() -> None:
    assert LIMIT == 5


def test_five_environment_errors_in_a_row_block_the_task_and_ask_with_the_fifths_detail(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    run_id, clock, script = submit_slice(default_limits), Ticking(), many()
    absent = scanner(tmp_path, present=False)
    for expected in range(1, LIMIT):
        assert attempt(store, run_id, clock, script, absent) == expected
        assert (api(store, run_id).state, questions_of(store, run_id)) == (TaskState.READY, [])
    assert attempt(store, run_id, clock, script, absent) == LIMIT
    found = api(store, run_id)
    assert found.state is TaskState.BLOCKED
    (question,) = questions_of(store, run_id)
    assert question.pending
    fifth = store.attempts(run_id, "api")[-1]
    assert environment_error(fifth)
    assert fifth.detail in question.text
    assert found.blocker == fifth.detail


def test_four_environment_errors_then_a_pass_do_not_block(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    run_id, clock, script = submit_slice(default_limits), Ticking(), many()
    absent = scanner(tmp_path, present=False)
    for _ in range(LIMIT - 1):
        attempt(store, run_id, clock, script, absent)
    clock.wait(HOUR2)
    run = go(store, run_id, clock, script, enduring=True, candidate_scan=scanner(tmp_path, True))
    assert run.state is RunState.PUBLISHING
    assert questions_of(store, run_id) == []


def test_an_infrastructure_failure_in_the_middle_resets_the_count(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    script = many(*([SECOND] * (LIMIT - 1)), CRASH)
    run_id, clock = submit_slice(default_limits), Ticking()
    absent = scanner(tmp_path, present=False)
    for _ in range(LIMIT):
        attempt(store, run_id, clock, script, absent)
    assert [a.checks != () for a in store.attempts(run_id, "api")] == [True] * (LIMIT - 1) + [False]
    for _ in range(LIMIT - 1):
        attempt(store, run_id, clock, script, absent)
    assert api(store, run_id).state is TaskState.READY
    assert questions_of(store, run_id) == []
    assert attempt(store, run_id, clock, script, absent) == 2 * LIMIT
    assert api(store, run_id).state is TaskState.BLOCKED


def test_a_restart_between_the_errors_does_not_reset_the_count(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    run_id, clock, script = submit_slice(default_limits), Ticking(), many()
    absent = scanner(tmp_path, present=False)
    for _ in range(LIMIT):
        reopened = LocalStore(tmp_path / "store")
        attempt(reopened, run_id, clock, script, absent)
    assert api(LocalStore(tmp_path / "store"), run_id).state is TaskState.BLOCKED


def test_after_the_owner_answers_the_task_retries_at_once_and_needs_five_more(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    run_id, clock, script = submit_slice(default_limits), Ticking(), many()
    absent = scanner(tmp_path, present=False)
    for _ in range(LIMIT):
        attempt(store, run_id, clock, script, absent)
    (question,) = questions_of(store, run_id)
    store.answer_question(question, TRY_AGAIN, OWNER, clock())
    assert attempt(store, run_id, clock, script, absent) == LIMIT + 1
    for number in range(LIMIT + 2, 2 * LIMIT):
        assert attempt(store, run_id, clock, script, absent) == number
        assert api(store, run_id).state is TaskState.READY
    assert attempt(store, run_id, clock, script, absent) == 2 * LIMIT
    assert api(store, run_id).state is TaskState.BLOCKED
    assert len(questions_of(store, run_id)) == 2


def test_the_default_mode_blocks_at_the_first_environment_error(
    store: LocalStore, submit_slice: Submit, tmp_path: Path
) -> None:
    run_id, clock = submit_slice(), Ticking()
    carry(
        *seam(store),
        run_id,
        lambda workspace: ScriptedWorker(many(), workspace.commit_all),
        clock,
        candidate_scan=scanner(tmp_path, present=False),
    )
    found = api(store, run_id)
    assert (found.state, found.attempts) == (TaskState.BLOCKED, 1)
    assert len(questions_of(store, run_id)) == 1


class Proving(ScriptedWorker):
    def __init__(self, workspace: Workspace) -> None:
        text = candidate("honest")
        steps = tuple(Step(write={PROOF_FILE: text}) for _ in range(3 * LIMIT))
        super().__init__(Scripted(tasks={"even-add": steps}), workspace.commit_all)


def test_a_lean_environment_error_counts_like_a_command_checks(
    store: LocalStore, repo: Repo
) -> None:
    run_id = submit_lean_proof(repo, store)
    runner = runner_for(FakeSandbox(Script(status=3)))
    ticking = Ticking()

    def once() -> None:
        ticking.wait(HOUR2)
        carry(
            *seam(store),
            run_id,
            Proving,
            ticking,
            runner=runner,
            scripted=True,
            enduring=True,
        )

    def proof() -> Any:
        (found,) = [t for t in store.tasks(run_id) if t.task_id == "even-add"]
        return found

    for number in range(1, LIMIT):
        once()
        assert (proof().attempts, proof().state) == (number, TaskState.READY)
    once()
    assert (proof().attempts, proof().state) == (LIMIT, TaskState.BLOCKED)
    attempts = store.attempts(run_id, "even-add")
    assert all(environment_error(a) for a in attempts)
    assert {c.outcome for a in attempts for c in a.checks} >= {CheckOutcome.ENVIRONMENT_ERROR}
    assert [q.task_id for q in store.questions(run_id) if q.pending] == ["even-add"]


def test_a_lean_build_the_lowered_limit_keeps_killing_is_capped_and_never_the_proofs_fault(
    store: LocalStore, repo: Repo
) -> None:
    run_id = submit_lean_proof(repo, store)
    limit = limit_for("10g", 8 * GIB)
    killed = Script(status=137, oom=True, limit=limit, phase=True)
    runner = runner_for(FakeSandbox(killed))
    ticking = Ticking()
    for _ in range(LIMIT):
        ticking.wait(HOUR2)
        carry(*seam(store), run_id, Proving, ticking, runner=runner, scripted=True, enduring=True)
    (found,) = [t for t in store.tasks(run_id) if t.task_id == "even-add"]
    assert (found.attempts, found.state) == (LIMIT, TaskState.BLOCKED)
    attempts = store.attempts(run_id, "even-add")
    assert all(environment_error(a) for a in attempts)
    outcomes = {
        c.outcome for a in attempts for c in a.checks if c.outcome is not CheckOutcome.NOT_RUN
    }
    assert outcomes == {CheckOutcome.ENVIRONMENT_ERROR}
    assert limit.line() in attempts[-1].detail
    (asked,) = [q for q in store.questions(run_id) if q.pending]
    assert limit.line() in asked.text
    assert "help" not in asked.text


def test_a_sandbox_that_failed_is_not_an_environment_error_and_keeps_retrying(
    store: LocalStore, repo: Repo
) -> None:
    run_id = submit_lean_proof(repo, store)
    runner = runner_for(FakeSandbox(Script(raises=SandboxError("docker went away"))))
    ticking = Ticking()
    for _ in range(2 * LIMIT):
        ticking.wait(HOUR2)
        carry(*seam(store), run_id, Proving, ticking, runner=runner, scripted=True, enduring=True)
    (found,) = [t for t in store.tasks(run_id) if t.task_id == "even-add"]
    assert (found.attempts, found.state) == (2 * LIMIT, TaskState.READY)
    assert not any(environment_error(a) for a in store.attempts(run_id, "even-add"))
