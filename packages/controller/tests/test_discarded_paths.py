"""A candidate may not commit a path its task's environment discards, and a failed setup is the
candidate's only when it changed what the setup reads."""

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from check_support import definition
from slice_support import Clock, Submit, planting, states

from bundle_fixture import seam
from relay_controller.check_result import Executed, Fault, blamed
from relay_controller.local import carry
from relay_controller.verify import candidate_setups
from relay_domain.acceptance import CheckOutcome
from relay_domain.states import AttemptState, FailureCategory, RunState, TaskState
from relay_store.local import LocalStore

NODE = "node@26"


def one_task(environment: str) -> Callable[[dict[str, Any]], None]:
    def change(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:1]
        run["tasks"][0].update(environment=environment, writable_paths=["**"])

    return change


def checks_that_pass_anywhere(checks: dict[str, Any]) -> None:
    for check in checks["checks"]:
        check["argv"] = ["true"]
        check["environment"] = "shell@project"


def add(*paths: str) -> Callable[[Path], None]:
    def plant(tree: Path) -> None:
        for path in paths:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_text("added\n")

    return plant


@pytest.mark.parametrize(
    "path", ["node_modules/pkg/index.js", "packages/a/node_modules/.bin/tool", "Node_Modules/x.js"]
)
def test_a_candidate_that_commits_a_node_modules_path_is_refused_with_a_plain_line(
    store: LocalStore, submit_slice: Submit, clock: Clock, path: str
) -> None:
    run_id = submit_slice(manifest=one_task(NODE), acceptance=checks_that_pass_anywhere)
    run = carry(*seam(store), run_id, planting(api=add(path, "src/api.txt")), clock)
    assert run.state is RunState.FAILED
    first, *_ = store.attempts(run_id, "api")
    assert (first.state, first.failure_category) == (
        AttemptState.REJECTED,
        FailureCategory.SEMANTIC,
    )
    assert first.checks == ()
    assert first.detail == f"{path} is a path the sandbox discards, so no candidate may commit it"


def test_the_same_commit_is_not_refused_in_an_environment_that_discards_nothing(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(manifest=one_task("shell@project"), acceptance=checks_that_pass_anywhere)
    run = carry(
        *seam(store), run_id, planting(api=add("node_modules/pkg/index.js", "src/api.txt")), clock
    )
    assert run.state is RunState.PUBLISHING
    assert set(states(store, run_id).values()) == {TaskState.ACCEPTED}


def test_a_candidate_in_a_node_task_that_commits_no_such_path_passes(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(manifest=one_task(NODE), acceptance=checks_that_pass_anywhere)
    run = carry(*seam(store), run_id, planting(api=add("src/new.ts", "src/api.txt")), clock)
    assert run.state is RunState.PUBLISHING


def check(environment: str, check_id: str) -> Any:
    return definition("true", id=check_id, environment=environment)


@pytest.mark.parametrize(
    ("changed", "named"),
    [
        (["package.json"], True),
        (["package-lock.json"], True),
        (["packages/a/package.json"], True),
        ([".npm-cache/_cacache/index-v5/ab/cd"], True),
        ([".npmrc"], True),
        (["src/index.ts", "test/a.test.ts"], False),
        (["src/package-lock.json.bak"], False),
        ([], False),
    ],
)
def test_a_check_is_the_candidates_when_the_candidate_changed_a_file_its_setup_reads(
    changed: list[str], named: bool
) -> None:
    found = candidate_setups([check(NODE, "node"), check("shell@project", "shell")], changed)
    assert found == (frozenset({"node"}) if named else frozenset())


def test_a_check_in_an_environment_that_is_not_in_the_table_never_is() -> None:
    assert candidate_setups([check("host@1", "x")], ["package.json"]) == frozenset()


FAILED_SETUP = Executed(
    CheckOutcome.ENVIRONMENT_ERROR, None, "setup exited with status 1", Fault.SETUP
)


def test_a_failed_setup_is_blamed_on_the_candidate_only_when_told_to() -> None:
    assert blamed("unit", 10, FAILED_SETUP, False, True) is None
    assert blamed("unit", 10, FAILED_SETUP, True, True) is None
    assert (
        blamed("unit", 10, FAILED_SETUP, False, True, setup=True)
        == "unit could not be set up: setup exited with status 1"
    )


def node_check_in_a_shell_task(checks: dict[str, Any]) -> None:
    for check in checks["checks"]:
        check["argv"] = ["true"]
        check["environment"] = NODE


def shell_task(run: dict[str, Any]) -> None:
    one_task("shell@project")(run)


def test_a_candidate_in_a_shell_task_is_refused_a_node_modules_its_node_check_would_discard(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(manifest=shell_task, acceptance=node_check_in_a_shell_task)
    path = "node_modules/pkg/index.js"
    carry(*seam(store), run_id, planting(api=add(path, "src/api.txt")), clock)
    first, *_ = store.attempts(run_id, "api")
    assert first.state is AttemptState.REJECTED
    assert first.detail == f"{path} is a path the sandbox discards, so no candidate may commit it"


def test_the_combined_check_refuses_a_node_modules_the_task_checks_would_discard(
    store: LocalStore,
    submit_slice: Submit,
    clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import relay_controller.verify

    monkeypatch.setattr(relay_controller.verify, "discarded_problems", lambda *args: [])
    run_id = submit_slice(manifest=shell_task, acceptance=node_check_in_a_shell_task)
    path = "node_modules/pkg/index.js"
    run = carry(*seam(store), run_id, planting(api=add(path, "src/api.txt")), clock)
    assert run.state is RunState.FAILED
    assert store.events(run_id)[-1].rationale == (
        "the combined candidate changed protected paths: "
        f"{path} is a path the sandbox discards, so no candidate may commit it"
    )


def test_a_shell_task_with_shell_checks_may_commit_the_same_path(
    store: LocalStore, submit_slice: Submit, clock: Clock
) -> None:
    run_id = submit_slice(manifest=shell_task, acceptance=checks_that_pass_anywhere)
    run = carry(
        *seam(store),
        run_id,
        planting(api=add("node_modules/pkg/index.js", "src/api.txt")),
        clock,
    )
    assert run.state is RunState.PUBLISHING
