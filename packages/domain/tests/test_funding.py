from copy import deepcopy
from decimal import Decimal
from typing import Any

import pytest

from relay_domain.catalog import load_catalog
from relay_domain.funding import PROMPT_ALLOWANCE_TOKENS, first_request_nanos, funding_problems
from relay_domain.manifest import RunManifest
from relay_domain.money import format_usd, from_nanos
from relay_domain.routes import (
    GROUNDED_WRITING,
    GROUNDED_WRITING_1,
    SMALL_CODE,
    STANDARD_CODE,
    STANDARD_CODE_1,
    TOP_CODE,
)

CATALOG = load_catalog()
NANO = Decimal("0.000000001")


def least_usd(policy: str) -> Decimal:
    nanos = first_request_nanos(policy, CATALOG)
    assert nanos is not None
    return from_nanos(nanos)


def _problems(data: dict[str, Any]) -> list[str]:
    return funding_problems(RunManifest.model_validate(data), CATALOG)


def _task(data: dict[str, Any], task_id: str) -> dict[str, Any]:
    found: dict[str, Any] = next(task for task in data["tasks"] if task["id"] == task_id)
    return found


def _escalating(data: dict[str, Any]) -> dict[str, Any]:
    data = deepcopy(data)
    data["budget"]["escalation_model_usd"] = "12.00"
    data["execution"]["escalation"] = {"to": TOP_CODE, "task_budget_usd": "12.00"}
    return data


def _money(amount: Decimal) -> str:
    return format(amount, "f")


def test_the_figures_are_the_gateways_reservations() -> None:
    assert PROMPT_ALLOWANCE_TOKENS == 12_000
    assert least_usd(STANDARD_CODE) == Decimal("0.35")
    assert least_usd(GROUNDED_WRITING) == Decimal("0.19")
    assert least_usd(SMALL_CODE) == Decimal("0.0875")
    assert least_usd(TOP_CODE) == Decimal("0.70")
    for policy in (STANDARD_CODE, GROUNDED_WRITING, SMALL_CODE, TOP_CODE):
        assert least_usd(policy) == least_usd(policy.replace("@2", "@1"))


def test_the_reference_handoff_and_its_escalation_are_funded(run_data: dict[str, Any]) -> None:
    assert _problems(run_data) == []
    assert _problems(_escalating(run_data)) == []


@pytest.mark.parametrize(
    ("task_id", "policy"),
    [("rust-implementation", STANDARD_CODE_1), ("documentation", GROUNDED_WRITING_1)],
)
def test_a_task_budget_must_pay_for_one_request_on_its_route(
    run_data: dict[str, Any], task_id: str, policy: str
) -> None:
    least = least_usd(policy)
    at = deepcopy(run_data)
    _task(at, task_id)["model_budget_usd"] = _money(least)
    assert _problems(at) == []
    under = deepcopy(run_data)
    _task(under, task_id)["model_budget_usd"] = _money(least - NANO)
    [problem] = _problems(under)
    assert problem.startswith(f"task {task_id} model_budget_usd is ")
    assert f"it must be at least {format_usd(least)}" in problem
    assert policy in problem


def test_an_escalated_task_budget_is_held_to_the_route_it_escalates_to(
    run_data: dict[str, Any],
) -> None:
    least = least_usd(TOP_CODE)
    at = _escalating(run_data)
    at["execution"]["escalation"]["task_budget_usd"] = _money(least)
    assert _problems(at) == []
    under = _escalating(run_data)
    under["execution"]["escalation"]["task_budget_usd"] = _money(least - NANO)
    [problem] = _problems(under)
    assert problem.startswith("execution.escalation.task_budget_usd is ")
    assert f"it must be at least {format_usd(least)}" in problem
    assert TOP_CODE in problem


def test_the_manifest_holds_the_pool_and_the_run_budget_to_the_task_budgets(
    run_data: dict[str, Any],
) -> None:
    pool = _escalating(run_data)
    pool["budget"]["escalation_model_usd"] = _money(Decimal("12.00") - NANO)
    with pytest.raises(ValueError, match="smaller than the budget of one escalated task"):
        RunManifest.model_validate(pool)
    run = deepcopy(run_data)
    tasks = sum(Decimal(task["model_budget_usd"]) for task in run["tasks"])
    reserve = Decimal(run["budget"]["verification_model_reserve_usd"])
    run["budget"]["model_usd"] = _money(tasks + reserve - NANO)
    with pytest.raises(ValueError, match="exceed the run model budget"):
        RunManifest.model_validate(run)


def test_a_route_this_release_does_not_know_is_not_checked(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(run_data)
    assert funding_problems(manifest, CATALOG, {}) == []


def _breaking(data: dict[str, Any], usd: str) -> dict[str, Any]:
    data = deepcopy(data)
    data["schema_version"] = "1.4"
    data["budget"]["breaker_model_usd"] = usd
    return data


def test_a_breaker_budget_must_pay_for_one_request_on_the_cheapest_tier(
    run_data: dict[str, Any],
) -> None:
    least = least_usd(SMALL_CODE)
    assert _problems(_breaking(run_data, _money(least))) == []
    (problem,) = _problems(_breaking(run_data, _money(least - NANO)))
    assert problem.startswith("budget.breaker_model_usd is ")
    assert f"under the {format_usd(least)} one {SMALL_CODE} request reserves" in problem
