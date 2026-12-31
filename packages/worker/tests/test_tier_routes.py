"""Each route policy carries its own model, checked against the shipped price catalog."""

from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest
from scripted import ScriptedSandbox, evidence_of, writes

from relay_cli.init import budget_block
from relay_cli.init_spec import CODE_ROUTES, TIER_BUDGETS, Tier
from relay_controller.worker import Assignment
from relay_domain.catalog import load_catalog
from relay_domain.cost import reservation_nanos
from relay_domain.money import to_nanos
from relay_domain.routes import ROUTE_POLICY_NAMES, STANDARD_CODE
from relay_gateway.admission import Admitter, AttemptBinding
from relay_gateway.ledger import InsufficientFundsError, MemoryLedger
from relay_worker import DEFAULT_ROUTES, Route, RouteError, SdkWorker
from relay_worker.models import AssignmentFile
from relay_worker.month_hold import least_request
from relay_worker.run import Overrides
from relay_worker.sdk_worker import check_route

USD = 1_000_000_000

TABLE = {
    "standard-code@2": ("claude-sonnet-5-6", "medium", 60, 32_000),
    "grounded-writing@2": ("claude-sonnet-5-6", "medium", 60, 16_000),
    "small-code@2": ("claude-haiku-5-5", "medium", 60, 32_000),
    "top-code@2": ("claude-opus-5-6", "high", 120, 32_000),
    "standard-code@1": ("claude-sonnet-5-5", "medium", 60, 32_000),
    "grounded-writing@1": ("claude-sonnet-5-5", "medium", 60, 16_000),
    "small-code@1": ("claude-haiku-5-5", "medium", 60, 32_000),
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
    tiered = replace(assignment, route_policy=policy)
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
    ceiling = load_catalog().price("claude-opus-5-6").max_output_tokens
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
    price = load_catalog().price("claude-opus-5-6")
    assert reservation_nanos(0, 32_000, price) == 640_000_000


def test_the_month_floor_is_the_cheapest_routes_reservation() -> None:
    catalog = load_catalog()
    small = reservation_nanos(0, 32_000, catalog.price("claude-haiku-5-5"))
    assert small == 80_000_000
    assert least_request(DEFAULT_ROUTES) == small


def test_the_routes_output_maxima() -> None:
    maxima = {policy: route.max_output_tokens for policy, route in DEFAULT_ROUTES.items()}
    assert maxima == {
        "small-code@1": 32_000,
        "standard-code@1": 32_000,
        "top-code@1": 32_000,
        "grounded-writing@1": 16_000,
        "small-code@2": 32_000,
        "standard-code@2": 32_000,
        "top-code@2": 32_000,
        "grounded-writing@2": 16_000,
    }


def test_grounded_writing_does_not_share_the_standard_route() -> None:
    standard = DEFAULT_ROUTES["standard-code@1"]
    grounded = DEFAULT_ROUTES["grounded-writing@1"]
    assert grounded is not standard
    assert grounded.max_output_tokens != standard.max_output_tokens


def _standard_attempt(task_left: int) -> tuple[Admitter, AttemptBinding, MemoryLedger]:
    route = DEFAULT_ROUTES[STANDARD_CODE]
    task_limit = to_nanos(TIER_BUDGETS[Tier.STANDARD])
    run_limit = to_nanos(Decimal(budget_block([TIER_BUDGETS[Tier.STANDARD]])["model_usd"]))
    binding = AttemptBinding(
        run_id="r1",
        task_id="t1",
        attempt_id="a1",
        month="2026-11",
        model=route.model,
        max_output_tokens=route.max_output_tokens,
    )
    month, run, task, attempt = binding.scopes
    ledger = MemoryLedger({month: 50 * USD, run: run_limit, task: task_limit, attempt: task_limit})
    for scope in (run, task, attempt):
        ledger.seed(scope, task_limit - task_left)
    return Admitter(ledger, load_catalog()), binding, ledger


def _standard_reservation(prompt_tokens: int) -> int:
    route = DEFAULT_ROUTES[STANDARD_CODE]
    return reservation_nanos(
        prompt_tokens, route.max_output_tokens, load_catalog().price(route.model)
    )


def test_a_standard_first_request_with_a_large_prompt_is_admitted_under_the_default_budget() -> (
    None
):
    task_limit = to_nanos(TIER_BUDGETS[Tier.STANDARD])
    admitter, binding, ledger = _standard_attempt(task_limit)
    held = admitter.admit(
        binding,
        "q1",
        model=binding.model,
        prompt_tokens=300_000,
        max_tokens=binding.max_output_tokens,
    )
    assert held.reserved == _standard_reservation(300_000)
    assert ledger.allowance(binding.scopes[2]).available == task_limit - held.reserved


def test_a_standard_request_is_refused_by_the_task_below_its_reservation_and_admitted_at_it() -> (
    None
):
    need = _standard_reservation(0)
    admitter, binding, _ = _standard_attempt(need - 1)
    with pytest.raises(InsufficientFundsError) as refused:
        admitter.admit(
            binding,
            "q1",
            model=binding.model,
            prompt_tokens=0,
            max_tokens=binding.max_output_tokens,
        )
    assert refused.value.scope == binding.scopes[2]
    assert refused.value.scope.startswith("task:")
    admitter, binding, _ = _standard_attempt(need)
    admitter.admit(
        binding, "q1", model=binding.model, prompt_tokens=0, max_tokens=binding.max_output_tokens
    )


def test_one_first_request_reserves_at_most_an_eighth_of_its_default_budget() -> None:
    catalog = load_catalog()
    for tier, policy in CODE_ROUTES.items():
        route = DEFAULT_ROUTES[policy]
        reserved = reservation_nanos(0, route.max_output_tokens, catalog.price(route.model))
        budget = to_nanos(TIER_BUDGETS[tier])
        assert reserved * 8 <= budget, (
            f"{policy} reserves {reserved} nanodollars for one first request, "
            f"over an eighth of its {budget} nanodollar default budget"
        )
