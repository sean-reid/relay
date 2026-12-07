"""Who a setup that fails before a check is blamed on, through verify, the combined check and the
Lean branch, with a sandbox stand-in whose setup fails and everything else the real controller."""

import dataclasses
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from check_support import definition
from slice_support import GOOD, Clock, Submit, altered, planting, write

from bundle_fixture import seam
from relay_controller import lean_checks
from relay_controller.container import DockerSandbox, SetupError, SetupOutageError
from relay_controller.container_checks import ContainerRunner
from relay_controller.container_start import Finished
from relay_controller.environments import ENVIRONMENTS
from relay_controller.lean_checks import run_all_checks
from relay_controller.local import carry
from relay_controller.session import ControllerError
from relay_domain.acceptance import CheckAdapter, CheckOutcome
from relay_domain.states import AttemptState, FailureCategory, RunState
from relay_domain.tasks import CheckRecord
from relay_store.local import LocalStore

FAILED_SETUP = "setup exited with status 1: npm error code EUSAGE"


class SetupFails:
    """A sandbox whose setup raises `error` on every call from the `after`th, and whose check
    program, if it ever ran, would pass."""

    def __init__(self, error: SetupError, after: int = 0) -> None:
        self.error, self.after, self.calls = error, after, 0

    def set_up(self, tree: Path) -> None:
        self.calls += 1
        if self.calls > self.after:
            raise self.error

    def runnable(self, program: str, tree: Path) -> bool:
        return True

    def run_in_place(self, argv: Any, tree: Path, *, log: Path, **options: Any) -> Finished:
        log.touch()
        return Finished(0)


def runner_with(sandbox: SetupFails) -> ContainerRunner:
    return ContainerRunner(cast(DockerSandbox, sandbox))


@pytest.fixture(autouse=True)
def shell_setup_reads_package_files(monkeypatch: pytest.MonkeyPatch) -> None:
    """The environment of the slice's checks reads package files in its setup, as node@26's does."""
    shell = dataclasses.replace(ENVIRONMENTS["shell@project"], setup_reads=("**/package.json",))
    monkeypatch.setitem(ENVIRONMENTS, "shell@project", shell)


def one_task(run: dict[str, Any]) -> None:
    run["tasks"] = run["tasks"][:1]
    run["tasks"][0]["writable_paths"] = ["**"]


def everything_writable(run: dict[str, Any]) -> None:
    for task in run["tasks"]:
        task["writable_paths"] = ["**"]


def add(*paths: str) -> Callable[[Path], None]:
    def plant(tree: Path) -> None:
        for path in paths:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_text("{}\n")

    return plant


def first_check(store: LocalStore, run_id: str) -> tuple[CheckRecord, Any]:
    (attempt, *_) = store.attempts(run_id, "api")
    assert attempt.state is AttemptState.REJECTED or attempt.checks
    return attempt.checks[0], attempt


@pytest.mark.parametrize(
    ("changed", "outcome", "category"),
    [
        ("package.json", CheckOutcome.FAILED, FailureCategory.SEMANTIC),
        ("src/api.txt", CheckOutcome.ENVIRONMENT_ERROR, FailureCategory.INFRASTRUCTURE),
    ],
    ids=["the candidate changed package.json", "the candidate changed only source"],
)
def test_through_verify_a_failed_setup_is_the_candidates_only_when_it_changed_what_setup_reads(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    changed: str,
    outcome: CheckOutcome,
    category: FailureCategory,
) -> None:
    run_id = submit_slice(manifest=one_task)
    runner = runner_with(SetupFails(SetupError(FAILED_SETUP)))
    carry(*seam(store), run_id, planting(api=add(changed)), clock, runner=runner)
    record, attempt = first_check(store, run_id)
    assert (record.outcome, attempt.failure_category) == (outcome, category)
    if outcome is CheckOutcome.FAILED:
        assert record.detail == f"api-has-reach could not be set up: {FAILED_SETUP}"
    else:
        assert record.detail == FAILED_SETUP


@pytest.mark.parametrize("cause", ["timed out after 600 seconds", "killed by the memory limit"])
def test_through_verify_a_setup_that_ran_out_of_time_or_memory_is_never_the_candidates(
    store: LocalStore, submit_slice: Submit, clock: Clock, cause: str
) -> None:
    run_id = submit_slice(manifest=one_task)
    runner = runner_with(SetupFails(SetupOutageError(f"setup {cause}")))
    carry(*seam(store), run_id, planting(api=add("package.json")), clock, runner=runner)
    record, attempt = first_check(store, run_id)
    assert record.outcome is CheckOutcome.ENVIRONMENT_ERROR
    assert record.detail == f"the sandbox failed: setup {cause}"
    assert attempt.failure_category is FailureCategory.INFRASTRUCTURE


COMBINED_AFTER = 3


@pytest.mark.parametrize("package_json", [True, False], ids=["package.json changed", "unchanged"])
def test_at_combine_a_failed_setup_is_an_environment_error_whatever_the_candidates_changed(
    store: LocalStore, submit_slice: Submit, clock: Clock, package_json: bool
) -> None:
    script = altered(api=(write("src/api.txt", "reach\n"),))
    if package_json:
        step = GOOD.tasks["api"][0].model_copy(
            update={"write": {**GOOD.tasks["api"][0].write, "package.json": "{}\n"}}
        )
        script = altered(api=(step,))
    run_id = submit_slice(manifest=everything_writable)
    sandbox = SetupFails(SetupError(FAILED_SETUP), after=COMBINED_AFTER)
    run = carry(
        *seam(store),
        run_id,
        lambda workspace: _scripted(workspace, script),
        clock,
        runner=runner_with(sandbox),
    )
    assert sandbox.calls > COMBINED_AFTER
    assert run.state is RunState.FAILED
    rationale = store.events(run_id)[-1].rationale
    assert rationale.startswith("the combined candidate did not pass: ")
    assert "environment_error" in rationale
    assert "could not be set up" not in rationale


def _scripted(workspace: Any, script: Any) -> Any:
    from relay_controller.scripted import ScriptedWorker

    return ScriptedWorker(script, workspace.commit_all)


@pytest.mark.parametrize("package_json", [True, False], ids=["package.json changed", "unchanged"])
def test_the_unattended_loop_keeps_its_retry_path_for_a_setup_that_fails_at_combine(
    store: LocalStore, submit_slice: Submit, clock: Clock, package_json: bool
) -> None:
    step = GOOD.tasks["api"][0]
    if package_json:
        step = step.model_copy(update={"write": {**step.write, "package.json": "{}\n"}})
    run_id = submit_slice(manifest=everything_writable)
    sandbox = SetupFails(SetupError(FAILED_SETUP), after=COMBINED_AFTER)
    with pytest.raises(ControllerError, match="the controller will try again"):
        carry(
            *seam(store),
            run_id,
            lambda workspace: _scripted(workspace, altered(api=(step,))),
            clock,
            runner=runner_with(sandbox),
            enduring=True,
        )


def lean_and_command() -> tuple[Any, Any]:
    proof = definition(
        "lake",
        id="proof",
        adapter=CheckAdapter.LEAN_BUILD.value,
        proof_file="P.lean",
        environment="lean@4.36.0",
    )
    return proof, definition("true", id="unit")


class LeanToo(ContainerRunner):
    """The real container runner, also able to verify proofs, as the lean branch needs."""

    def lean(
        self, plan: Any, definitions: Any, tree: Any, trusted: Any, logs: Any, *rest: Any
    ) -> Any:
        raise AssertionError("the proof is stubbed out below")


@pytest.mark.parametrize(
    ("named", "outcome"),
    [(True, CheckOutcome.FAILED), (False, CheckOutcome.ENVIRONMENT_ERROR)],
    ids=["named as the candidate's", "not named"],
)
def test_the_lean_branch_passes_the_candidates_setups_to_the_command_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, named: bool, outcome: CheckOutcome
) -> None:
    proof, unit = lean_and_command()
    stub = CheckRecord(
        check_id="proof",
        version=2,
        adapter=CheckAdapter.LEAN_BUILD,
        outcome=CheckOutcome.PASSED,
        commit="c" * 40,
    )
    monkeypatch.setattr(lean_checks, "run_lean_checks", lambda *args, **kwargs: [stub])
    sandbox = SetupFails(SetupError(FAILED_SETUP))
    runner = LeanToo(cast(DockerSandbox, sandbox))
    tree = tmp_path / "tree"
    tree.mkdir()
    records = run_all_checks(
        [proof, unit],
        tree,
        "c" * 40,
        tmp_path / "run",
        "evidence",
        runner,
        candidate_setups=frozenset({"unit"}) if named else frozenset(),
    )
    by_id = {record.check_id: record for record in records}
    assert by_id["proof"].outcome is CheckOutcome.PASSED
    assert by_id["unit"].outcome is outcome
