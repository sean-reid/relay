"""Each route policy carries its own model, checked against the shipped price catalog."""

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest
from scripted import ScriptedSandbox, evidence_of, writes

from relay_controller.worker import Assignment
from relay_domain.routes import ROUTE_POLICY_NAMES
from relay_gateway.catalog import load_catalog
from relay_gateway.cost import reservation_nanos
from relay_worker import DEFAULT_ROUTES, Route, RouteError, SdkWorker
from relay_worker.models import AssignmentFile
from relay_worker.month_hold import least_request
from relay_worker.run import Overrides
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
    assert assignment.task.route_policy != policy
    tiered = replace(assignment, route_policy=policy, rung=1)
    make_worker(sandbox).work(tiered)

    (call,) = sandbox.calls
    sent = AssignmentFile.model_validate_json(call["files"]["assignment.json"])
    assert (sent.model, sent.effort) == (model, effort)
    record = evidence_of(tmp_path, tiered)
    assert (record["model"], record["effort"]) == (model, effort)


def test_the_route_follows_the_assignment_not_the_manifest_task(
    make_worker: Callable[..., SdkWorker], assignment: Assignment
) -> None:
    sandbox = ScriptedSandbox(writes())
    assert assignment.task.route_policy != "small-code@1"
    routes = {policy: route for policy, route in DEFAULT_ROUTES.items() if policy != "small-code@1"}
    worker = make_worker(sandbox, routes=routes)
    with pytest.raises(RouteError, match="no route for policy small-code@1"):
        worker.work(replace(assignment, route_policy="small-code@1"))
    assert sandbox.calls == []


def test_a_route_asking_more_output_than_the_model_allows_stops_the_start(
    make_worker: Callable[..., SdkWorker],
) -> None:
    ceiling = load_catalog().price("claude-opus-5-5").max_output_tokens
    top = DEFAULT_ROUTES["top-code@1"].model_copy(update={"max_output_tokens": ceiling + 1})
    with pytest.raises(RouteError, match=f"top-code@1: {ceiling + 1} output tokens exceeds"):
        make_worker(ScriptedSandbox(writes()), routes={**DEFAULT_ROUTES, "top-code@1": top})


def test_an_output_override_above_the_ceiling_stops_the_start(
    make_worker: Callable[..., SdkWorker],
) -> None:
    ceiling = load_catalog().price("claude-sonnet-5-5").max_output_tokens
    routes = Overrides(max_output_tokens=ceiling + 1).apply()
    with pytest.raises(RouteError, match="output tokens exceeds"):
        make_worker(ScriptedSandbox(writes()), routes=routes)
    make_worker(ScriptedSandbox(writes()), routes=Overrides(max_output_tokens=ceiling).apply())


def test_one_top_request_reserves_its_whole_output_ceiling_at_the_output_price() -> None:
    price = load_catalog().price("claude-opus-5-5")
    assert reservation_nanos(0, 32_000, price) == 640_000_000


def test_the_month_floor_is_the_cheapest_routes_reservation() -> None:
    catalog = load_catalog()
    small = reservation_nanos(0, 16_000, catalog.price("claude-haiku-5-5"))
    assert small == 40_000_000
    assert least_request(DEFAULT_ROUTES) == small
