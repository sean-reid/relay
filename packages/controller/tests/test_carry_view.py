"""The run detail the API serves for a run that carries tasks or splits one, over both stores."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, cast

import httpx2
import pytest
from carry_support import WITHOUT_GUIDE, Clock, again, first, installing, record_of, work
from carry_support import backend as backend
from idp_fixture import FakeIdp
from local_api import local_app
from slice_support import GOOD, PLANNED, SPLIT, Metered, metered, submit_slice_to

from api_server import access_token, call, make_app, serve, unreachable_inputs
from relay_api.deps import Services
from relay_api.reports import carry_view
from relay_cli.carry import CarryFrom
from relay_cli.remote import ApiClient
from relay_controller.session import Session
from relay_controller.worker import Assignment
from relay_domain.carry import CARRY_FILE
from relay_domain.events import EntityKind
from relay_domain.results import TaskResult
from relay_domain.states import RunState, TaskState
from relay_store.backend import Backend
from relay_store.calls import counting
from relay_store.errors import StoreUnavailableError
from relay_store.gitio import GitError
from relay_store.local import FILES_DIR, LocalStore
from relay_store.report import build, render, status
from relay_store.s3 import S3Inputs
from relay_store.s3_uploads import cache_path, inputs_prefix
from repo_fixture import Repo


@contextmanager
def api_over(backend: Backend, idp: FakeIdp) -> Iterator[str]:
    records = backend.records
    served = (
        local_app(backend, records, idp)
        if isinstance(records, LocalStore)
        else make_app(backend, idp)
    )
    with serve(served) as url:
        yield url


def detail(backend: Backend, run_id: str) -> dict[str, Any]:
    with FakeIdp() as idp, api_over(backend, idp) as url:
        found: httpx2.Response = call(url, idp, "GET", f"/runs/{run_id}")
    assert found.status_code == 200, found.text
    body: dict[str, Any] = found.json()
    return body


def slower(checks: dict[str, Any]) -> None:
    checks["checks"][0]["timeout_seconds"] = 31


def task_of(body: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = next(task for task in body["tasks"] if task["id"] == name)
    return found


def test_a_run_that_carries_says_from_where_and_what_was_spent(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    carrying = again(backend, repo, earlier)
    work(backend, carrying, clock, metered(backend.evidence, GOOD))

    body = detail(backend, carrying)

    assert body["carry"] == {
        "from_run": earlier,
        "merge_untried": False,
        "carried": [
            {
                "id": name,
                "from_run": earlier,
                "from_task": name,
                "attempt": f"{name}-1",
                "spent_usd": "0.0125",
            }
            for name in ("api", "cli")
        ],
        "reopened": [],
    }
    record = task_of(body, "api")["record"]
    assert record["carried"]["run_id"] == earlier
    assert record["carried"]["attempt_id"] == "api-1"
    assert "carried" not in task_of(body, "guide")["record"]


def test_a_task_whose_check_changed_is_reopened_with_the_reason_recorded(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    carrying = again(backend, repo, earlier, acceptance=slower)

    body = detail(backend, carrying)

    assert [item["id"] for item in body["carry"]["carried"]] == ["cli"]
    assert body["carry"]["reopened"] == [
        {"id": "api", "reason": "check api-has-reach changed"},
        {"id": "guide", "reason": "its dependency api runs again"},
    ]


def test_a_run_that_carries_nothing_has_no_carry_block(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)

    assert "carry" not in detail(backend, earlier)


def test_a_split_task_gives_its_plan_and_the_sub_task_that_joined_it(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = submit_slice_to(repo, backend.records, backend.inputs, fixture=SPLIT)
    work(backend, run_id, clock, metered(backend.evidence, PLANNED))

    body = detail(backend, run_id)

    parent = task_of(body, "api")
    assert parent["plan"]["tasks"] == ["api-reach", "api-state", "api-join"]
    assert parent["plan"]["summary"] == PLANNED.plans["api"].summary
    assert parent["record"]["joined_by"] == "api-join"
    assert [task["id"] for task in body["tasks"]] == [
        "api",
        "api-reach",
        "api-state",
        "api-join",
        "guide",
    ]
    assert "plan" not in task_of(body, "guide")
    assert "carry" not in body


def overwrite(backend: Backend, run_id: str, data: bytes) -> None:
    """Replace the stored carry record with `data`, and drop any copy the API process kept."""
    revision = backend.records.run(run_id).input_revision
    inputs = backend.inputs
    if isinstance(inputs, S3Inputs):
        key = f"{inputs_prefix(revision)}{FILES_DIR}/{CARRY_FILE}"
        inputs.client.put_object(Bucket=inputs.bucket, Key=key, Body=data)
        cache_path(inputs.cache, revision, CARRY_FILE).unlink(missing_ok=True)
    else:
        path = inputs.input_file(revision, CARRY_FILE)
        path.chmod(0o644)
        path.write_bytes(data)


def carrying_run(backend: Backend, repo: Repo, clock: Clock) -> str:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    return again(backend, repo, earlier)


def test_a_carry_record_that_is_not_json_is_flagged_and_the_run_still_answers(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = carrying_run(backend, repo, clock)
    overwrite(backend, run_id, b"{broken")

    body = detail(backend, run_id)

    assert body["carry_damaged"] is True
    assert "carry" not in body
    assert [task["id"] for task in body["tasks"]] == ["api", "cli", "guide"]


def test_a_carry_record_that_fails_validation_is_flagged(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    if isinstance(backend.inputs, S3Inputs):
        pytest.skip("the cloud store checks each file against its index, so it cannot hold this")
    run_id = carrying_run(backend, repo, clock)
    stored = record_of(backend, run_id).model_dump(mode="json")
    stored["merge_untried"] = True
    stored["schema_version"] = "1.0"
    overwrite(backend, run_id, json.dumps(stored).encode())

    body = detail(backend, run_id)

    assert body["carry_damaged"] is True
    assert "carry" not in body


def test_a_reopened_reason_comes_through_with_control_characters_removed(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    if isinstance(backend.inputs, S3Inputs):
        pytest.skip("the cloud store checks each file against its index, so it cannot hold this")
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier, acceptance=slower)
    stored = record_of(backend, run_id).model_dump(mode="json")
    stored["open"][0]["reason"] = "red \x1b[31mtext\u202e"
    overwrite(backend, run_id, json.dumps(stored).encode())

    body = detail(backend, run_id)

    assert body["carry"]["reopened"][0]["reason"] == "red [31mtext"
    assert "carry_damaged" not in body


def test_a_run_whose_carry_was_prepared_through_the_api_says_the_merge_was_untried(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock, WITHOUT_GUIDE)
    with FakeIdp() as idp, api_over(backend, idp) as url:
        client = ApiClient(url, lambda: access_token(idp))
        run_id = submit_slice_to(
            repo, backend.records, backend.inputs, carry_from=CarryFrom(earlier, client=client)
        )

    body = detail(backend, run_id)

    assert body["carry"]["merge_untried"] is True
    assert "carry_damaged" not in body


def test_a_store_that_cannot_answer_raises_and_is_not_read_as_a_run_without_carry(
    backend: Backend, repo: Repo, clock: Clock, tmp_path: Any
) -> None:
    if not isinstance(backend.inputs, S3Inputs):
        pytest.skip("the file store has no outage to meet")
    run_id = carrying_run(backend, repo, clock)
    data = {"run": backend.records.run(run_id).model_dump(mode="json")}
    stores = cast(Services, SimpleNamespace(inputs=unreachable_inputs(tmp_path / "away")))
    with pytest.raises(StoreUnavailableError):
        carry_view(stores, data)


def test_a_run_without_carry_costs_one_index_read_and_the_next_costs_none(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    run_id = first(backend, repo, clock)
    data = {"run": backend.records.run(run_id).model_dump(mode="json")}
    stores = cast(Services, SimpleNamespace(inputs=backend.inputs))
    if isinstance(backend.inputs, S3Inputs):
        backend.inputs.keep_verified(8)
    with counting() as cold:
        assert carry_view(stores, data) == (None, False)
    with counting() as warm:
        assert carry_view(stores, data) == (None, False)
    assert cold.count["s3"] <= 1
    assert warm.count["s3"] == 0


SHELL = "shell@project"
CHANGED = "dependencies changed in environment shell@project"
STAYS = "its dependency api stays open"


def reasons(backend: Backend, run_id: str) -> dict[str, str | None]:
    return {task.task_id: task.reopened for task in backend.records.tasks(run_id)}


def reopened_events(backend: Backend, run_id: str) -> list[str]:
    return [
        event.task_id or ""
        for event in backend.records.events(run_id)
        if event.entity is EntityKind.TASK and event.prior_state == event.new_state == "pending"
    ]


def refusing(monkeypatch: pytest.MonkeyPatch, task: str, error: Exception | None = None) -> None:
    """The first merge of `task`'s commit, which is the carried one: a conflict, or `error`."""
    merged = Session._merged
    asked: list[str] = []

    def merge(self: Session, task_id: str, candidate: str) -> Any:
        if task_id != task or asked:
            return merged(self, task_id, candidate)
        asked.append(task_id)
        if error is not None:
            raise error
        return None

    monkeypatch.setattr(Session, "_merged", merge)


def test_a_task_reopened_when_the_run_starts_says_why_in_the_detail_and_the_report(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)

    work(
        backend,
        run_id,
        clock,
        metered(backend.evidence, GOOD),
        dependencies=installing({SHELL: "b" * 64}),
    )

    assert record_of(backend, run_id).open == ()
    assert reasons(backend, run_id) == {"api": CHANGED, "cli": CHANGED, "guide": STAYS}
    assert detail(backend, run_id)["carry"]["reopened"] == [
        {"id": "api", "reason": CHANGED},
        {"id": "cli", "reason": CHANGED},
        {"id": "guide", "reason": STAYS},
    ]
    text = status(build(backend.records, backend.inputs, backend.evidence, run_id))
    lines = text.splitlines()
    for name, why in (("api", CHANGED), ("cli", CHANGED), ("guide", STAYS)):
        at = next(n for n, line in enumerate(lines) if line.startswith(f"  {name}  "))
        assert lines[at + 1] == f"    run again: {why}"
    assert reopened_events(backend, run_id) == ["api", "cli", "guide"]


def test_a_commit_that_conflicts_with_the_run_branch_is_the_reason_and_its_dependants_follow(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    refusing(monkeypatch, "cli")

    work(backend, run_id, clock, metered(backend.evidence, GOOD))

    held = reasons(backend, run_id)
    head = backend.records.candidate(run_id)
    assert head is not None
    assert held["api"] is None
    assert held["cli"] is not None
    assert held["cli"].startswith("its commit conflicts with the run branch at ")
    assert held["guide"] == "its dependency cli stays open"
    assert [item["id"] for item in detail(backend, run_id)["carry"]["reopened"]] == ["cli", "guide"]


def test_a_reason_over_five_hundred_characters_is_cut_to_exactly_five_hundred(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    refusing(monkeypatch, "cli", GitError("x" * 700))
    why = f"git could not process its commit: {'x' * 700}"

    work(backend, run_id, clock, metered(backend.evidence, GOOD))

    cut = reasons(backend, run_id)["cli"]
    assert cut == why[:497] + "..."
    assert cut is not None
    assert len(cut) == 500


def dear(run: dict[str, Any]) -> None:
    for task in run["tasks"]:
        task["model_budget_usd"] = "14.00"
    run["budget"].update(total_usd="45.00", model_usd="43.00")


def test_a_reason_from_git_is_scrubbed_before_it_is_logged_stored_asked_or_printed(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    earlier = submit_slice_to(repo, backend.records, backend.inputs, dear)
    work(backend, earlier, clock, metered(backend.evidence, GOOD))
    run_id = again(backend, repo, earlier, manifest=dear)
    raw = "bad \x1b[31mpath\x07 `rm -rf` [click](http://example.org) @someone owner/repo#1 :tada:"
    refusing(monkeypatch, "cli", GitError(raw))

    held = work(backend, run_id, clock, metered(backend.evidence, GOOD))

    clean = "git could not process its commit: bad [31mpath `rm -rf` [click](http://example.org) @someone owner/repo#1 :tada:"
    assert held.state is RunState.NEEDS_INPUT
    cli = next(task for task in backend.records.tasks(run_id) if task.task_id == "cli")
    assert cli.reopened == clean
    assert clean in cli.blocker
    (asked,) = backend.records.questions(run_id)
    assert clean in asked.text
    (event,) = [
        e
        for e in backend.records.events(run_id)
        if e.task_id == "cli" and e.prior_state == e.new_state == "pending"
    ]
    assert event.rationale == f"not carried from run {earlier}"
    data = build(backend.records, backend.inputs, backend.evidence, run_id)
    plain = status(data)
    assert f"run again: {clean}" in plain
    assert clean in capsys.readouterr().err
    line = next(row for row in render(data).splitlines() if "was reopened at start" in row)
    for text in (plain, line, asked.text, cli.blocker, event.rationale):
        assert "\x1b" not in text
        assert "\x07" not in text
    assert "`rm -rf`" not in line
    assert "[click](" not in line
    assert "@someone" not in line
    assert "#1" not in line
    assert ":tada:" not in line
    assert "http://" not in line


class Stopping(Metered):
    def work(self, assignment: Assignment) -> TaskResult:
        raise KeyboardInterrupt


def stopped(backend: Backend, run_id: str, clock: Clock, digests: Any) -> None:
    with pytest.raises(KeyboardInterrupt):
        work(
            backend,
            run_id,
            clock,
            lambda space: Stopping(backend.evidence, GOOD, space),
            None,
            digests,
        )


def test_a_restart_keeps_the_first_reason_even_when_the_cause_has_changed(
    backend: Backend, repo: Repo, clock: Clock, capsys: Any
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    down = installing({SHELL: "b" * 64})
    stopped(backend, run_id, clock, down)
    before = reasons(backend, run_id)
    assert before == {"api": CHANGED, "cli": CHANGED, "guide": STAYS}
    capsys.readouterr()

    work(backend, run_id, clock, metered(backend.evidence, GOOD), dependencies=down)

    assert f"task guide is not carried from run {earlier}: {CHANGED}" in capsys.readouterr().err
    assert reasons(backend, run_id) == before
    assert sorted(reopened_events(backend, run_id)) == ["api", "cli", "guide"]


def test_a_task_that_carries_on_a_restart_no_longer_says_it_was_reopened(
    backend: Backend, repo: Repo, clock: Clock
) -> None:
    earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    stopped(backend, run_id, clock, installing({SHELL: "b" * 64}))
    assert reasons(backend, run_id)["guide"] == STAYS

    work(backend, run_id, clock, metered(backend.evidence, GOOD))

    guide = next(task for task in backend.records.tasks(run_id) if task.task_id == "guide")
    assert guide.state is TaskState.ACCEPTED
    assert guide.carried is not None
    assert guide.reopened is None
    data = build(backend.records, backend.inputs, backend.evidence, run_id)
    assert "run again: its dependency api stays open" not in status(data)
    assert "Task `guide` was reopened" not in render(data)
    assert [item["id"] for item in detail(backend, run_id)["carry"]["reopened"]] == ["api", "cli"]


def test_a_task_the_prepared_record_already_lists_is_not_listed_twice(
    backend: Backend, repo: Repo, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as old:
        old.setattr(Session, "install_digests", lambda self: {})
        earlier = first(backend, repo, clock)
    run_id = again(backend, repo, earlier)
    run = backend.records.run(run_id).model_dump(mode="json")
    started = {"id": "api", "record": {"reopened": "stored at start"}}
    data = {"run": run, "tasks": [started, {"id": "x", "record": {"reopened": "stored too"}}]}
    stores = cast(Services, SimpleNamespace(inputs=backend.inputs))

    view, damaged = carry_view(stores, data)

    assert not damaged
    assert view is not None
    assert view["reopened"] == [
        {"id": "api", "reason": "its dependencies were not recorded"},
        {"id": "cli", "reason": "its dependencies were not recorded"},
        {"id": "guide", "reason": "its dependency api runs again"},
        {"id": "x", "reason": "stored too"},
    ]
