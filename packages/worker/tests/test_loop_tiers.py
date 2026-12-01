"""One loop carries tasks of different route policies, each on its own model."""

from pathlib import Path
from typing import Any

from loop_harness import NOVEMBER, Machine
from loop_harness import machine as machine
from slice_support import init_repo, submit_local_slice

from relay_domain.states import RunState
from relay_store.local import LocalStore
from relay_worker.models import AssignmentFile


def test_two_tasks_of_one_run_each_reach_the_provider_on_their_policys_model(
    machine: Machine, store: LocalStore, tmp_path: Path
) -> None:
    def two_tiers(run: dict[str, Any]) -> None:
        run["tasks"] = run["tasks"][:2]
        run["tasks"][0]["route_policy"] = "small-code@1"
        run["tasks"][1]["route_policy"] = "top-code@1"

    def their_checks(checks: dict[str, Any]) -> None:
        checks["checks"] = checks["checks"][:2]

    run_id = submit_local_slice(
        init_repo(tmp_path / "project"), store, two_tiers, their_checks, NOVEMBER
    )
    assert [machine.run(), machine.run()] == [0, 0]

    assert store.run(run_id).state is not RunState.QUEUED
    sent = [
        AssignmentFile.model_validate_json(call["files"]["assignment.json"])
        for call in machine.sandbox.calls
    ]
    assert [(item.task_id, item.model, item.effort) for item in sent] == [
        ("api", "claude-haiku-5-5", "medium"),
        ("cli", "claude-opus-5-5", "high"),
    ]
    assert [request["body"]["model"] for request in machine.fake.sent()] == [
        "claude-haiku-5-5",
        "claude-opus-5-5",
    ]
    assert [
        (record["task_id"], record["model"], record["effort"])
        for record in machine.evidence(run_id)
    ] == [
        ("api", "claude-haiku-5-5", "medium"),
        ("cli", "claude-opus-5-5", "high"),
    ]
    assert sent[1].max_output_tokens == 32_000
