"""The escalation block of a manifest: its shape, its problems, and that its absence changes nothing."""

from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from relay_domain.acceptance import AcceptanceManifest, bundle_problems
from relay_domain.hashing import manifest_hash
from relay_domain.loading import load_yaml
from relay_domain.manifest import RunManifest

FIXTURES = Path(__file__).resolve().parents[3] / "fixtures" / "handoffs"
PINNED = {
    "finite-model-demo": "92bec1d26c088b97a623b81d90e2caf4bb3dc33178f808ed3b32bb91f4c54e7d",
    "held-out": "efdcda922e8592d0cd12399de35f5497b4fd149e729539e76dc72b0e029d51a5",
    "lean-proof": "049386dd48624cbeb8750e5dfdbd1507b5b00bf3a85d5d04934a76deda838e56",
    "local-slice": "8e717ad5f85eea00ce9b4cbd2300a23a302ce10171c7ecbd6a901b661c98ed53",
}


def escalating(run_data: dict[str, Any], pool: str = "12.00", **block: Any) -> dict[str, Any]:
    run_data["execution"]["escalation"] = {"to": "top-code@1", **block}
    if pool:
        run_data["budget"]["escalation_model_usd"] = pool
    return run_data


@pytest.mark.parametrize("name", sorted(PINNED))
def test_a_manifest_without_the_block_keeps_the_hash_it_always_had(name: str) -> None:
    text = (FIXTURES / name / "run.yaml").read_text(encoding="utf-8")
    manifest = RunManifest.model_validate(load_yaml(text))
    assert manifest_hash(manifest) == PINNED[name]
    dumped = manifest.model_dump(mode="json")
    assert "escalation" not in dumped["execution"]
    assert "escalation_model_usd" not in dumped["budget"]


def test_the_block_defaults_to_twelve_dollars_and_two_attempts(run_data: dict[str, Any]) -> None:
    manifest = RunManifest.model_validate(escalating(run_data))
    assert manifest.execution.escalation is not None
    assert manifest.execution.escalation.task_budget_usd == Decimal("12.00")
    assert manifest.execution.escalation.max_attempts == 2
    dumped = manifest.model_dump(mode="json")
    assert dumped["execution"]["escalation"]["task_budget_usd"] == "12.00"
    assert dumped["budget"]["escalation_model_usd"] == "12.00"
    assert RunManifest.model_validate(dumped) == manifest


def test_the_pool_is_outside_the_model_budget_and_the_gross_ceiling_includes_it(
    run_data: dict[str, Any],
) -> None:
    plain = RunManifest.model_validate(run_data)
    manifest = RunManifest.model_validate(escalating(run_data, pool="30.00"))
    assert manifest.budget.model_usd == plain.budget.model_usd
    assert plain.budget.gross_ceiling_usd == Decimal("20.00")
    assert manifest.budget.gross_ceiling_usd == Decimal("50.00")


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda d: escalating(d, pool=""), "needs a positive budget.escalation_model_usd"),
        (lambda d: escalating(d, pool="0.00"), "needs a positive budget.escalation_model_usd"),
        (lambda d: escalating(d, pool="11.99"), "smaller than the budget of one escalated task"),
        (lambda d: escalating(d, task_budget_usd="0.00"), "needs a positive budget"),
        (lambda d: escalating(d, max_attempts=0), "greater than or equal to 1"),
        (lambda d: escalating(d, max_attempts=6), "less than or equal to 5"),
        (lambda d: escalating(d, depth=2), "Extra inputs are not permitted"),
        (
            lambda d: d["budget"].update(escalation_model_usd="12.00"),
            "budget.escalation_model_usd is set but execution.escalation is not",
        ),
    ],
)
def test_a_bad_block_or_pool_is_refused(run_data: dict[str, Any], edit: Any, message: str) -> None:
    edit(run_data)
    with pytest.raises(ValidationError, match=message):
        RunManifest.model_validate(run_data)


def problems(run_data: dict[str, Any], acceptance_data: dict[str, Any]) -> list[str]:
    return bundle_problems(
        RunManifest.model_validate(run_data), AcceptanceManifest.model_validate(acceptance_data)
    )


def test_a_valid_block_adds_no_problem(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    assert problems(escalating(run_data), acceptance_data) == []


def test_a_target_that_is_not_a_route_policy_is_a_problem(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    escalating(run_data, to="giant-code@1")
    (found,) = problems(run_data, acceptance_data)
    assert found.startswith("execution.escalation names the route policy giant-code@1")


def test_a_task_already_on_the_target_is_a_problem_naming_the_task(
    run_data: dict[str, Any], acceptance_data: dict[str, Any]
) -> None:
    escalating(run_data, to="grounded-writing@1")
    found = problems(run_data, acceptance_data)
    assert len(found) == 1
    assert found[0].startswith("task documentation already runs on grounded-writing@1")
