"""Each route policy carries its own model, checked against the shipped price catalog."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from scripted import ScriptedSandbox, evidence_of, writes

from relay_controller.worker import Assignment
from relay_domain.routes import ROUTE_POLICY_NAMES
from relay_gateway.catalog import load_catalog
from relay_worker import DEFAULT_ROUTES, Route, RouteError, SdkWorker
from relay_worker.models import AssignmentFile
from relay_worker.sdk_worker import check_route

TABLE = {
    "standard-code@1": ("claude-sonnet-5-5", "medium", 60, 16_000),
    "grounded-writing@1": ("claude-sonnet-5-5", "medium", 60, 16_000),
    "small-code@1": ("claude-haiku-5-5", "medium", 60, 16_000),
    "top-code@1": ("claude-opus-5-5", "high", 120, 32_000),
}


def test_the_table_is_the_policies_a_handoff_may_name() -> None:
    assert set(DEFAULT_ROUTES) == set(ROUTE_POLICY_NAMES)
    assert {
        policy: (route.model, route.effort, route.max_turns, route.max_output_tokens)
        for policy, route in DEFAULT_ROUTES.items()
    } == TABLE


def test_every_route_is_priced_and_within_the_catalog_ceiling() -> None:
    catalog = load_catalog()
    for policy, route in DEFAULT_ROUTES.items():
        check_route(catalog, policy, route)
        assert route.max_output_tokens <= catalog.price(route.model).max_output_tokens


def test_a_table_entry_naming_an_unpriced_model_stops_the_start(
    make_worker: Callable[..., SdkWorker],
) -> None:
    top = DEFAULT_ROUTES["top-code@1"].model_copy(update={"model": "claude-opus-9"})
    routes: dict[str, Route] = {**DEFAULT_ROUTES, "top-code@1": top}
    with pytest.raises(RouteError, match="top-code@1: claude-opus-9 is not in price catalog"):
        make_worker(ScriptedSandbox(writes()), routes=routes)


@pytest.mark.parametrize("policy", ["small-code@1", "top-code@1"])
def test_an_attempt_runs_and_is_recorded_on_its_policys_model(
    policy: str,
    make_worker: Callable[..., SdkWorker],
    assignment: Assignment,
    tmp_path: Path,
) -> None:
    model, effort, _, _ = TABLE[policy]
    sandbox = ScriptedSandbox(writes())
    task = assignment.task.model_copy(update={"route_policy": policy})
    tiered = replace(assignment, task=task)
    make_worker(sandbox).work(tiered)

    (call,) = sandbox.calls
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    assert (sent.model, sent.effort) == (model, effort)
    record = evidence_of(tmp_path, tiered)
    assert (record["model"], record["effort"]) == (model, effort)
