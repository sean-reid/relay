"""A run takes over the finished sub-tasks of a task an earlier run split, through the real stores and
controller, and runs the rest."""

from copy import deepcopy
from decimal import Decimal
from typing import Any

import pytest
from carry_split_support import (
    GUIDE_FAILS,
    JOIN_FAILS,
    split_again,
    split_first,
    without_permission,
)
from carry_support import Clock, queue_tampered, record_of, show, states, work
from carry_support import backend as backend
from control_support import playing
from slice_support import PLANNED, SPLIT, metered, prepare_slice

from relay_cli.carry import CarryFrom
from relay_cli.review import build
from relay_cli.review_text import render
from relay_cli.submit import SubmitError
from relay_controller.taking_over import TakingOver
from relay_domain.states import AttemptState, RunState, TaskState
from relay_store.backend import Backend
from repo_fixture import Repo


def test_a_run_whose_join_failed_carries_the_sub_tasks_that_were_accepted(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)
    assert states(backend, earlier) == {
        "api": TaskState.FAILED,
        "api-reach": TaskState.ACCEPTED,
        "api-state": TaskState.ACCEPTED,
        "api-join": TaskState.FAILED,
        "guide": TaskState.CANCELLED,
    }
    repo.write("README.md", "# demo\n\nmore\n")
    repo.commit("move the source")

    run_id = split_again(backend, repo, earlier)

    found = record_of(backend, run_id)
    assert found.schema_version == "1.3"
    assert not found.carried
    assert {item.id: item.reason for item in found.open} == {
        "api": f"split as in run {earlier}",
        "guide": f"it was cancelled in run {earlier}",
    }
    (split,) = found.splits
    assert split.parent == "api"
    assert [item.id for item in split.carried] == ["api-reach", "api-state"]
    assert {item.spent_usd for item in split.carried} == {Decimal("0.0125")}
    assert [(item.id, item.reason) for item in split.open] == [
        ("api-join", f"it was failed in run {earlier}")
    ]

    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, PLANNED))

    assert seen == ["api-join-1", "guide-1"]
    assert done.state is RunState.PUBLISHING
    tasks = {task.task_id: task for task in backend.records.tasks(run_id)}
    assert {task.state for task in tasks.values()} == {TaskState.ACCEPTED}
    before = {task.task_id: task for task in backend.records.tasks(earlier)}
    for name in ("api-reach", "api-state"):
        assert tasks[name].accepted_commit == before[name].accepted_commit
        origin = tasks[name].carried
        assert origin is not None
        assert (origin.run_id, origin.attempt_id) == (earlier, f"{name}-1")
    assert tasks["api-join"].carried is None
    assert tasks["api"].joined_by == "api-join"
    (planning,) = backend.records.attempts(run_id, "api")
    assert planning.state is AttemptState.ACCEPTED
    assert planning.plan == split.plan
    candidate = backend.records.candidate(run_id)
    assert candidate is not None
    assert [step.task_id for step in candidate.integrated] == [
        "api-reach",
        "api-state",
        "api-join",
        "guide",
    ]
    assert {item.check_id for item in candidate.checks} == {"api-covers-both", "guide-covers-api"}
    assert {item.commit for item in candidate.checks} == {candidate.head}
    assert "reach(start)" in show(backend, run_id, f"{candidate.head}:src/api.txt")


def test_a_run_whose_join_was_accepted_carries_all_of_it_and_the_join_settles_the_task(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = split_first(backend, repo, clock, GUIDE_FAILS)
    assert states(backend, earlier)["api"] is TaskState.ACCEPTED

    run_id = split_again(backend, repo, earlier)

    (split,) = record_of(backend, run_id).splits
    assert [item.id for item in split.carried] == ["api-reach", "api-state", "api-join"]
    assert not split.open
    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, PLANNED))

    assert seen == ["guide-1"]
    assert done.state is RunState.PUBLISHING
    tasks = {task.task_id: task for task in backend.records.tasks(run_id)}
    assert tasks["api"].joined_by == "api-join"
    assert tasks["api"].accepted_commit == tasks["api-join"].accepted_commit
    candidate = backend.records.candidate(run_id)
    assert candidate is not None
    assert [item.check_id for item in candidate.checks] == ["api-covers-both", "guide-covers-api"]
    assert {item.commit for item in candidate.checks} == {candidate.head}


def test_the_submit_screen_shows_what_is_carried_and_what_is_open_and_the_ceiling_of_the_open_work(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)
    directory, prepared = prepare_slice(repo, carry_from=CarryFrom(earlier, backend), fixture=SPLIT)

    data = build(directory, repo.root)

    assert prepared.carried == ("api-reach", "api-state")
    assert [item["id"] for item in data["carry"]["carried"]] == ["api-reach", "api-state"]
    assert data["carry"]["spent_usd"] == "0.025"
    assert {item["id"] for item in data["carry"]["open"]} == {"api", "api-join", "guide"}
    assert data["money"]["gross_ceiling_usd"] == "4.70"
    assert data["agreeing"]["gross_ceiling_usd"] == "4.70"
    (split,) = data["carry"]["splits"]
    assert split["task"] == "api"
    assert split["sub_tasks"][0] == {"id": "api-reach", "goal": "Describe reach in src/api.txt."}
    text = render(data)
    assert "SPLIT (1)" in text
    assert "api-state: Name the task states in src/state.txt." in text


@pytest.mark.parametrize(
    ("edit", "reason"),
    [
        ("goal", "its goal changed"),
        ("check", "check api-covers-both changed"),
    ],
)
def test_a_changed_goal_or_check_of_the_split_task_reopens_every_piece(
    backend: Backend, repo: Repo, clock: Clock, edit: str, reason: str
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)

    def goal(run: dict[str, Any]) -> None:
        run["tasks"][0]["goal"] = "Describe reach and the state names, and say what they are for."

    def check(checks: dict[str, Any]) -> None:
        checks["checks"][0]["timeout_seconds"] = 31

    found = record_of(
        backend,
        split_again(
            backend,
            repo,
            earlier,
            manifest=goal if edit == "goal" else None,
            acceptance=check if edit == "check" else None,
        ),
    )

    assert not found.splits
    assert not found.carried
    reasons = {item.id: (item.reason, item.changed) for item in found.open}
    assert reasons["api"] == (reason, True)


@pytest.mark.parametrize(
    ("name", "edit", "reason"),
    [
        ("permission", without_permission, "the task may not be split"),
        (
            "budget",
            lambda run: run["tasks"][0].update(model_budget_usd="1.50"),
            "the task's budget is now less than the $1.975 the plan shares",
        ),
        (
            "name",
            lambda run: run["tasks"].append(
                {**deepcopy(run["tasks"][1]), "id": "api-reach", "depends_on": []}
            ),
            "sub-task reach would be named api-reach, which is too long or in use",
        ),
    ],
)
def test_a_plan_that_no_longer_holds_inside_the_task_reopens_every_piece(
    backend: Backend, repo: Repo, clock: Clock, name: str, edit: Any, reason: str
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)

    found = record_of(backend, split_again(backend, repo, earlier, manifest=edit))

    assert not found.splits
    assert not [item for item in found.carried if item.id.startswith("api-")]
    (api,) = (item for item in found.open if item.id == "api")
    assert api.reason.startswith("its plan does not hold: ")
    assert reason in api.reason
    assert api.changed


def test_a_plan_the_earlier_run_did_not_accept_is_refused_at_queue(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)
    runs = len(backend.records.runs().runs)

    def other_plan(data: dict[str, Any]) -> None:
        data["splits"][0]["plan"]["summary"] = "another plan"

    def other_fingerprint(data: dict[str, Any]) -> None:
        data["splits"][0]["carried"][0]["source"]["fingerprint"] = "e" * 64

    def other_parent(data: dict[str, Any]) -> None:
        data["splits"][0]["fingerprint"] = "e" * 64

    def other_commit(data: dict[str, Any]) -> None:
        data["splits"][0]["carried"][1]["source"]["commit"] = "e" * 40

    for change, said in (
        (other_plan, "task api was not split by that plan"),
        (other_parent, "task api does not have the fingerprint it says"),
        (other_fingerprint, "task api-reach does not have the fingerprint it says"),
        (other_commit, "task api-state is not accepted in run"),
    ):
        with pytest.raises(SubmitError, match=said):
            queue_tampered(backend, repo, clock, earlier, change, fixture=SPLIT)
    assert len(backend.records.runs().runs) == runs


def test_a_sub_task_that_does_not_apply_onto_the_new_source_reopens_with_what_builds_on_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = split_first(backend, repo, clock, GUIDE_FAILS)
    repo.write("src/api.txt", "another line\n")
    repo.commit("edit the same file")

    run_id = split_again(backend, repo, earlier)

    (split,) = record_of(backend, run_id).splits
    assert [item.id for item in split.carried] == ["api-state"]
    reasons = {item.id: item.reason for item in split.open}
    assert reasons["api-reach"].startswith("it does not apply onto the new source")
    assert reasons["api-join"] == "its dependency api-reach runs again"
    seen: list[str] = []
    done = work(backend, run_id, clock, playing(seen, PLANNED))
    assert seen == ["api-reach-1", "api-join-1", "guide-1"]
    assert done.state is RunState.PUBLISHING


def test_a_sub_task_that_changes_a_path_the_new_run_protects_reopens(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)

    def protect(checks: dict[str, Any]) -> None:
        checks["checks"][1]["protected_paths"] = ["src/state.txt"]

    found = record_of(backend, split_again(backend, repo, earlier, acceptance=protect))

    (split,) = found.splits
    assert [item.id for item in split.carried] == ["api-reach"]
    reasons = {item.id: item.reason for item in split.open}
    assert reasons["api-state"] == "it changes src/state.txt, which check guide-covers-api protects"


def test_a_sub_task_carried_twice_keeps_the_run_that_accepted_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)
    second = split_again(backend, repo, earlier)
    assert (
        work(backend, second, clock, metered(backend.evidence, PLANNED)).state
        is RunState.PUBLISHING
    )

    third = split_again(backend, repo, second)

    (split,) = record_of(backend, third).splits
    assert [item.id for item in split.carried] == ["api-reach", "api-state", "api-join"]
    assert {item.id: item.source.run_id for item in split.carried} == {
        "api-reach": earlier,
        "api-state": earlier,
        "api-join": second,
    }
    assert {item.id: item.spent_usd for item in split.carried} == {
        "api-reach": Decimal("0.0125"),
        "api-state": Decimal("0.0125"),
        "api-join": Decimal("0.0125"),
    }
    seen: list[str] = []
    assert work(backend, third, clock, playing(seen, PLANNED)).state is RunState.PUBLISHING
    assert seen == ["guide-1"]


def test_a_carry_record_the_controller_cannot_read_fails_the_run_with_the_reason(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = split_first(backend, repo, clock, JOIN_FAILS)
    run_id = split_again(backend, repo, earlier)

    def unreadable(self: Any) -> None:
        raise ValueError("schema_version 1.9 is a newer format than this version of relay reads")

    monkeypatch.setattr(TakingOver, "_carried", unreadable)
    done = work(backend, run_id, clock, playing([], PLANNED))

    assert done.state is RunState.FAILED
    events = [event.rationale for event in backend.records.events(run_id)]
    assert any("attachments/carry.json cannot be read" in e and "newer format" in e for e in events)
